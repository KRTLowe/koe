"""ACP 桥接：WebSocket ↔ opencode serve HTTP API（流式透传）。"""
import asyncio
import json
import logging
import os
import sqlite3 as _sqlite3
import uuid
from urllib import request, error

logger = logging.getLogger("acp_bridge")
OPENCODE_BIN = os.environ.get("OPENCODE_BIN", "/root/.opencode/bin/opencode")
SERVE_PORT = 4097
SERVE_BASE = f"http://127.0.0.1:{SERVE_PORT}"
CWD = os.environ.get("KAYA_CWD", "/kaya/tmp_workplace/kaya-beam")
OPCODE_DB = os.environ.get("OPCODE_DB", "/root/.local/share/opencode/opencode.db")


# ACP 白名单 IP，逗号分隔。白名单外如设了 ACP_TOKEN 可用 Bearer token 认证。
ACP_ALLOWED_IPS = os.environ.get("ACP_ALLOWED_IPS", "").strip()
ACP_TOKEN = os.environ.get("ACP_TOKEN", "").strip()


def _check_acp_auth(connection, request):
    """websockets process_request 回调：白名单或 Bearer token 认证。"""
    host = connection.remote_address[0] if connection.remote_address else ""

    # 白名单放行
    if ACP_ALLOWED_IPS:
        allowed = {ip.strip() for ip in ACP_ALLOWED_IPS.split(",") if ip.strip()}
        if host in allowed:
            return None

    # Bearer token 认证
    if ACP_TOKEN:
        auth = request.headers.get("Authorization", "")
        if auth == f"Bearer {ACP_TOKEN}":
            return None
        logger.warning("ACP bridge: rejected connection from %s (bad token)", host)
    elif ACP_ALLOWED_IPS:
        logger.warning("ACP bridge: rejected connection from %s (not in whitelist, no token configured)", host)
    else:
        return None  # 无白名单无 token，正常放行

    from websockets.datastructures import Headers
    from websockets.http11 import Response
    return Response(403, "Forbidden", Headers([("Content-Type", "text/plain")]), b"Forbidden")


def _get_session_history(session_id: str) -> list | None:
    """从 opencode SQLite 读取会话消息历史。

    消息内容存在 part 表（type=text），角色和时间在 message 表。
    按时间排序将每个 text part 组装成 ACP history entry。
    """
    try:
        conn = _sqlite3.connect(OPCODE_DB)
        conn.row_factory = _sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("""
            SELECT json_extract(m.data, '$.role') AS role,
                   json_extract(m.data, '$.time.created')/1000 AS created_ts,
                   json_extract(p.data, '$.text') AS text
            FROM message m
            JOIN part p ON p.message_id = m.id AND p.session_id = m.session_id
            WHERE m.session_id = ?
              AND json_extract(p.data, '$.type') = 'text'
            ORDER BY json_extract(m.data, '$.time.created'), p.rowid
        """, (session_id,))
        history = []
        for row in cursor.fetchall():
            role = row["role"]
            text = row["text"]
            if role and text:
                entry = {"role": role, "content": text}
                ts = row["created_ts"]
                if ts:
                    entry["timestamp"] = int(ts)
                history.append(entry)
        conn.close()
        return history if history else None
    except Exception:
        return None

def _api(method: str, path: str, body: dict | None = None, timeout: int = 180) -> dict:
    url = f"{SERVE_BASE}{path}"
    data = json.dumps(body).encode() if body else None
    req = request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("X-OpenCode-Directory", CWD)
    try:
        with request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if not body:
                return {}
            return json.loads(body)
    except error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode(errors="replace")[:200]}
    except json.JSONDecodeError:
        return {}


def create_session(title: str = "kaya-mind prompt", cwd: str | None = None) -> str | None:
    """创建新 OpenCode serve session，返回 session_id 或 None。"""
    cwd = cwd or CWD
    result = _api("POST", "/session", {"title": title, "cwd": cwd}, timeout=10)
    return result.get("id")


async def inject_prompt(session_id: str, text: str) -> None:
    """向 OpenCode serve 直接注入信号 prompt（不经过客户端）。

    由 SignalDispatcher 调用 —— 替代旧的 acp_inject 绕路。
    """
    import asyncio as _asyncio
    parts = [{"type": "text", "text": text}]
    await _asyncio.to_thread(
        _api, "POST", f"/session/{session_id}/prompt_async",
        {"parts": parts}, 30,
    )


def _format_questions(questions: list) -> str:
    """将 question 工具的参数格式化成纯文本，用于作为普通消息发送给客户端。"""
    lines = []
    for q in questions or []:
        q_text = q.get("question", "").strip()
        header = q.get("header", "").strip()
        if header:
            lines.append(f"[{header}] {q_text}")
        elif q_text:
            lines.append(f"[问题] {q_text}")
        else:
            lines.append("[问题]")
        for opt in q.get("options") or []:
            label = opt.get("label", "").strip()
            desc = opt.get("description", "").strip()
            if label and desc:
                lines.append(f"  - {label} — {desc}")
            elif label:
                lines.append(f"  - {label}")
    if lines:
        lines.append("")
        lines.append("请在输入框中回复你的选择或答案。")
    return "\n".join(lines)


async def start_acp_bridge(port: int = 8765, session_ref: dict | None = None) -> None:
    import websockets
    import aiohttp

    while True:
        logger.info("ACP bridge: spawning %s serve --port %d", OPENCODE_BIN, SERVE_PORT)
        proc = await asyncio.create_subprocess_exec(
            OPENCODE_BIN, "serve", "--port", str(SERVE_PORT),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        for _ in range(30):
            await asyncio.sleep(1)
            if proc.returncode is not None:
                break
            try:
                await asyncio.to_thread(_api, "GET", "/global/health", timeout=3)
                logger.info("ACP bridge: serve ready on port %d", SERVE_PORT)
                break
            except Exception:
                pass
        else:
            logger.error("ACP bridge: serve failed to start, restarting")
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            await asyncio.sleep(2)
            continue

        server_ref = [None]

        async def _watch_proc():
            code = await proc.wait()
            logger.warning("ACP bridge: serve exited (%d), restarting...", code)
            await asyncio.sleep(0.5)
            if server_ref[0]:
                server_ref[0].close()

        watch_task = asyncio.create_task(_watch_proc())

        _sessions: dict[str, list] = {}
        _reasoning_parts: set[str] = set()
        # session_id → WS client，用于 inject_prompt 等 HTTP 入口的 SSE 转发
        _session_to_ws: dict[str, WebSocketServerProtocol] = {}
        # session_id → question request_id，记录 pending question 用于拦截回答
        _pending_questions: dict[str, str] = {}

        # ── SSE reader ──

        async def _sse_reader():
            """连接 /global/event SSE 流，分发事件到对应客户端。"""
            backoff = 1
            while True:
                try:
                    async with aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=None, sock_read=None),
                    ) as session:
                        async with session.get(
                            f"{SERVE_BASE}/global/event",
                            headers={"X-OpenCode-Directory": CWD},
                        ) as resp:
                            if resp.status != 200:
                                logger.warning("SSE: unexpected status %d", resp.status)
                                await asyncio.sleep(backoff)
                                backoff = min(backoff * 2, 30)
                                continue
                            backoff = 1
                            buf = ""
                            async for chunk in resp.content:
                                buf += chunk.decode(errors="replace")
                                while "\n\n" in buf:
                                    raw, buf = buf.split("\n\n", 1)
                                    event = _parse_sse(raw)
                                    if event:
                                        await _dispatch_sse(event)
                except asyncio.CancelledError:
                    return
                except Exception as e:
                    logger.warning("SSE: connection error (%s), reconnect in %ds", e, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30)

        def _parse_sse(raw: str) -> dict | None:
            """解析单个 SSE 事件块。"""
            event_type = None
            data_str = None
            for line in raw.split("\n"):
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_str = line[5:].strip()
            if data_str:
                try:
                    obj = json.loads(data_str)
                    if event_type:
                        obj["_sse_type"] = event_type
                    return obj
                except json.JSONDecodeError:
                    pass
            return None

        async def _dispatch_sse(event: dict):
            """将 SSE 事件路由到对应的 ACP 客户端。"""
            # serve 的 SSE 格式: {"payload": {"type": "...", "properties": {...}}}
            payload = event.get("payload", event)
            props = payload.get("properties", {})
            sid = props.get("sessionID", "")

            if not sid:
                return

            # 通过 session/prompt 注册的 session 优先
            pending = _sessions.get(sid)
            if pending:
                etype = payload.get("type", "")

                # 跟踪 part 类型，用于区分 thinking delta 和 text delta
                if etype == "message.part.updated":
                    part = props.get("part", {})
                    part_type = part.get("type", "")
                    part_id = part.get("id", "")
                    if part_type == "reasoning":
                        _reasoning_parts.add(part_id)
                    elif part_type in ("text", "step-finish"):
                        _reasoning_parts.discard(part_id)

                if etype == "question.asked":
                    ws, _ = pending[0]
                    request_id = props.get("id", "")
                    questions = props.get("questions", [])
                    if request_id:
                        _pending_questions[sid] = request_id
                    text = _format_questions(questions)
                    try:
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": text},
                                },
                            },
                        }))
                        logger.info("SSE: question.asked -> text for session %s (qid=%s)", sid, request_id)
                    except Exception:
                        pass
                    return

                if etype == "question.replied":
                    _pending_questions.pop(sid, None)
                    return

                if etype == "message.part.delta":
                    delta = props.get("delta", "")
                    if not delta or not pending:
                        return
                    ws, req_id = pending[0]
                    part_id = props.get("partID", "")
                    is_thinking = part_id in _reasoning_parts
                    update_type = "agent_thought_chunk" if is_thinking else "agent_message_chunk"
                    try:
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": update_type,
                                    "content": {"type": "text", "text": delta},
                                },
                            },
                        }))
                    except Exception:
                        pending.pop(0)

                elif etype == "session.idle":
                    if not pending:
                        return
                    ws, req_id = pending.pop(0)
                    if not pending:
                        del _sessions[sid]
                    try:
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"stopReason": "end_turn"},
                        }))
                    except Exception:
                        pass
                return

            # 未在 _sessions 中（HTTP inject 等入口）→ 通过 _session_to_ws 转发
            ws = _session_to_ws.get(sid)
            if ws is None:
                return

            etype = payload.get("type", "")

            if etype == "message.part.updated":
                part = props.get("part", {})
                part_type = part.get("type", "")
                part_id = part.get("id", "")
                if part_type == "reasoning":
                    _reasoning_parts.add(part_id)
                elif part_type in ("text", "step-finish"):
                    _reasoning_parts.discard(part_id)

            if etype == "question.asked":
                request_id = props.get("id", "")
                questions = props.get("questions", [])
                if request_id:
                    _pending_questions[sid] = request_id
                text = _format_questions(questions)
                try:
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": text},
                            },
                        },
                    }))
                    logger.info("SSE: question.asked -> text for session %s (inject, qid=%s)", sid, request_id)
                except Exception:
                    _session_to_ws.pop(sid, None)
                return

            if etype == "question.replied":
                _pending_questions.pop(sid, None)
                return

            if etype == "message.part.delta":
                delta = props.get("delta", "")
                if not delta:
                    return
                part_id = props.get("partID", "")
                is_thinking = part_id in _reasoning_parts
                update_type = "agent_thought_chunk" if is_thinking else "agent_message_chunk"
                try:
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {
                                "sessionUpdate": update_type,
                                "content": {"type": "text", "text": delta},
                            },
                        },
                    }))
                except Exception:
                    _session_to_ws.pop(sid, None)

        sse_task = asyncio.create_task(_sse_reader())

        # ── Keepalive（防止客户端僵尸检测触发） ──────────
        # 每 30s 向活跃 session 发送空 session/update，
        # 让客户端重置 last_real_activity，避免 idle > 60s 触发健康检查。
        async def _keepalive():
            while True:
                await asyncio.sleep(30)
                for sid, clients in list(_sessions.items()):
                    if not clients:
                        continue
                    ws, _ = clients[0]
                    try:
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "keepalive",
                                    "content": {"type": "text", "text": ""},
                                },
                            },
                        }))
                    except Exception:
                        pass

        keepalive_task = asyncio.create_task(_keepalive())

        # ── handle_client ──

        async def handle_client(ws):
            cid = uuid.uuid4().hex[:8]
            logger.info("ACP client connected: %s", cid)

            session_id: str | None = None

            try:
                async for raw in ws:
                    if not isinstance(raw, str):
                        continue
                    try:
                        req = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    method = req.get("method", "")
                    req_id = req.get("id")

                    if method == "initialize":
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0", "id": req_id,
                            "result": {
                                "protocolVersion": 1,
                                "agentCapabilities": {
                                    "loadSession": True,
                                    "listSessions": True,
                                    "sessionCapabilities": {"close": {}},
                                },
                                "agentInfo": {"name": "kaya-bridge", "version": "1"},
                                "serverInfo": {"name": "opencode-serve", "version": "1.17.4"},
                            },
                        }))
                        # P0: initialized 通知 — ACP 协议要求，Agmente 客户端等待此通知确认初始化完成
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0",
                            "method": "initialized",
                            "params": {},
                        }))
                        continue

                    if method == "session/new":
                        params = req.get("params", {})
                        old_sid = params.get("sessionId")
                        title = params.get("title", "kaya-beam chat")
                        session_cwd = params.get("cwd", CWD)

                        if old_sid:
                            info = await asyncio.to_thread(_api, "GET", f"/session/{old_sid}", timeout=5)
                            if "error" not in info:
                                session_id = old_sid
                                logger.info("ACP client %s: loaded session %s", cid, session_id)
                            else:
                                result = await asyncio.to_thread(_api, "POST", "/session", {"title": title, "cwd": session_cwd}, 10)
                                session_id = result.get("id", "?")
                        else:
                            result = await asyncio.to_thread(_api, "POST", "/session", {"title": title, "cwd": session_cwd}, 10)
                            session_id = result.get("id", "?")

                        await ws.send(json.dumps({
                            "jsonrpc": "2.0", "id": req_id,
                            "result": {"sessionId": session_id},
                        }))
                        if session_ref is not None:
                            session_ref["session_id"] = session_id
                        if session_id:
                            _session_to_ws[session_id] = ws
                        continue

                    if method == "session/prompt":
                        params = req.get("params", {})
                        # 优先用请求参数中的 sessionId，支持 Agmente 直接对会话发 prompt
                        prompt_sid = params.get("sessionId") or session_id
                        if not prompt_sid:
                            await ws.send(json.dumps({
                                "jsonrpc": "2.0", "id": req_id,
                                "error": {"code": -32000, "message": "No active session"},
                            }))
                            continue
                        session_id = prompt_sid
                        prompt_items = params.get("prompt", [])
                        parts = []
                        for item in prompt_items:
                            if item.get("type") == "text":
                                parts.append({"type": "text", "text": item["text"]})

                        # ── pending question 拦截 ──
                        # 如果当前 session 有未回答的 question，把此 prompt 作为 answer 提交
                        pending_q = _pending_questions.get(session_id)
                        if pending_q:
                            prompt_text = parts[0]["text"] if parts else ""
                            # 按换行拆分用户输入，每行作为一个答案选项
                            answer_options = [line.strip() for line in prompt_text.split("\n") if line.strip()]
                            if not answer_options:
                                answer_options = [prompt_text]
                            logger.info(
                                "ACP client %s: answering pending question %s for session %s (options=%d)",
                                cid, pending_q, session_id, len(answer_options),
                            )
                            await asyncio.to_thread(
                                _api, "POST", f"/question/{pending_q}/reply",
                                {"answers": [answer_options]}, 15,
                            )
                            # 替换等待队列条目（用当前请求替代旧的），session.idle 时回复此请求
                            _sessions[session_id] = [(ws, req_id)]
                            try:
                                await ws.send(json.dumps({
                                    "jsonrpc": "2.0",
                                    "method": "session/update",
                                    "params": {
                                        "sessionId": session_id,
                                        "update": {
                                            "sessionUpdate": "keepalive",
                                            "content": {"type": "text", "text": ""},
                                        },
                                    },
                                }))
                            except Exception:
                                pass
                            continue

                        # 加入等待队列
                        _sessions.setdefault(session_id, []).append((ws, req_id))

                        # 立即发送一次 keepalive，重置客户端空闲计时
                        try:
                            await ws.send(json.dumps({
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": session_id,
                                    "update": {
                                        "sessionUpdate": "keepalive",
                                        "content": {"type": "text", "text": ""},
                                    },
                                },
                            }))
                        except Exception:
                            pass

                        # 异步发送（立即返回）
                        await asyncio.to_thread(
                            _api, "POST", f"/session/{session_id}/prompt_async",
                            {"parts": parts}, 30,
                        )
                        logger.info("ACP client %s: async prompt to %s (%d parts)", cid, session_id, len(parts))
                        # 不立即回复——等 SSE 事件
                        continue

                    if method == "session/cancel":
                        if session_id:
                            await asyncio.to_thread(_api, "POST", f"/session/{session_id}/abort", None, 5)
                        await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}))
                        continue

                    if method == "session/list":
                        params = req.get("params", {})
                        try:
                            resp = await asyncio.to_thread(_api, "GET", "/api/session", timeout=10)
                            sessions_data = resp.get("data", []) if isinstance(resp, dict) else []
                        except Exception:
                            sessions_data = []
                        sessions_list = []
                        for s in sessions_data:
                            sid = s.get("id", "")
                            if not sid:
                                continue
                            entry = {"sessionId": sid}
                            title = s.get("title", "")
                            if title:
                                entry["title"] = title
                            loc = s.get("location", {})
                            cwd = loc.get("directory", "") if isinstance(loc, dict) else ""
                            if cwd:
                                entry["cwd"] = cwd
                            t = s.get("time", {})
                            updated_ms = t.get("updated", 0) if isinstance(t, dict) else 0
                            if updated_ms:
                                entry["updatedAt"] = updated_ms
                            sessions_list.append(entry)
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0", "id": req_id,
                            "result": {"sessions": sessions_list},
                        }))
                        continue

                    if method in ("session/load", "session/resume"):
                        sid = req.get("params", {}).get("sessionId", "")
                        info = await asyncio.to_thread(_api, "GET", f"/session/{sid}", timeout=5)
                        if "error" not in info:
                            session_id = sid
                            _session_to_ws[session_id] = ws
                            # 先回复 session/load 结果
                            result = {"sessionId": sid}
                            history = await asyncio.to_thread(_get_session_history, sid)
                            if history:
                                result["history"] = history
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}))
                            # 然后以 session/update 通知回放历史消息，
                            # 让 ACPSessionViewModel.applySessionUpdateEvent 将其填入 chatMessages
                            if history:
                                for entry in history:
                                    role = entry.get("role", "")
                                    content = entry.get("content", "")
                                    if not content:
                                        continue
                                    kind = "user_message_chunk" if role == "user" else "agent_message_chunk"
                                    notif = {
                                        "jsonrpc": "2.0",
                                        "method": "session/update",
                                        "params": {
                                            "sessionId": sid,
                                            "update": {
                                                "sessionUpdate": kind,
                                                "content": {"type": "text", "text": content},
                                            },
                                        },
                                    }
                                    await ws.send(json.dumps(notif))
                                    await asyncio.sleep(0)  # 让事件循环有机会刷新
                            if session_ref is not None:
                                session_ref["session_id"] = session_id
                        else:
                            await ws.send(json.dumps({
                                "jsonrpc": "2.0", "id": req_id,
                                "error": {"code": -32000, "message": "Session not found"},
                            }))
                        continue

                    # 其他方法
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0", "id": req_id,
                        "error": {"code": -32601, "message": f"Method not supported: {method}"},
                    }))

            except Exception:
                pass
            finally:
                # 清理该客户端相关的等待队列
                for sid in list(_sessions):
                    _sessions[sid] = [(w, r) for w, r in _sessions[sid] if w is not ws]
                    if not _sessions[sid]:
                        del _sessions[sid]
                # 清理 session→WS 映射
                for sid in list(_session_to_ws):
                    if _session_to_ws.get(sid) is ws:
                        del _session_to_ws[sid]
                # 清理此客户端关联的 pending questions
                for sid in list(_pending_questions):
                    if sid not in _sessions and sid not in _session_to_ws:
                        del _pending_questions[sid]
                logger.info("ACP client disconnected: %s", cid)

        server = await websockets.serve(
            handle_client, "0.0.0.0", port,
            ping_interval=20, ping_timeout=10,
            max_size=10 * 1024 * 1024,
            process_request=_check_acp_auth,
        )
        server_ref[0] = server
        logger.info("ACP bridge listening on ws://0.0.0.0:%d", port)

        await server.wait_closed()
        sse_task.cancel()
        keepalive_task.cancel()
        watch_task.cancel()

        if proc.returncode is None:
            proc.kill()
            await proc.wait()

        logger.info("ACP bridge: restarting in 2s...")
        await asyncio.sleep(2)

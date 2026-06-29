"""ACP 桥接：WebSocket ↔ opencode serve HTTP API（流式透传）。"""
import asyncio
import json
import logging
import os
import uuid
from urllib import request, error

logger = logging.getLogger("acp_bridge")
OPENCODE_BIN = os.environ.get("OPENCODE_BIN", "/root/.opencode/bin/opencode")
SERVE_PORT = 4097
SERVE_BASE = f"http://127.0.0.1:{SERVE_PORT}"
CWD = os.environ.get("KAYA_CWD", "/kaya/tmp_workplace/kaya-beam")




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

            if not sid or sid not in _sessions:
                return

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

            if etype == "message.part.delta":
                delta = props.get("delta", "")
                if not delta or not _sessions.get(sid):
                    return
                ws, req_id = _sessions[sid][0]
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
                    _sessions[sid].pop(0)

            elif etype == "session.idle":
                if not _sessions.get(sid):
                    return
                ws, req_id = _sessions[sid].pop(0)
                if not _sessions[sid]:
                    del _sessions[sid]
                try:
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"stopReason": "end_turn"},
                    }))
                except Exception:
                    pass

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
            await ws.send(json.dumps({"type": "connected", "clientId": cid}))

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
                                    "sessionCapabilities": {"close": {}},
                                },
                                "agentInfo": {"name": "kaya-bridge", "version": "1"},
                                "serverInfo": {"name": "opencode-serve", "version": "1.17.4"},
                            },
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
                        continue

                    if method == "session/prompt":
                        if not session_id:
                            await ws.send(json.dumps({
                                "jsonrpc": "2.0", "id": req_id,
                                "error": {"code": -32000, "message": "No active session"},
                            }))
                            continue

                        params = req.get("params", {})
                        prompt_items = params.get("prompt", [])
                        parts = []
                        for item in prompt_items:
                            if item.get("type") == "text":
                                parts.append({"type": "text", "text": item["text"]})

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

                    if method == "session/load":
                        sid = req.get("params", {}).get("sessionId", "")
                        info = await asyncio.to_thread(_api, "GET", f"/session/{sid}", timeout=5)
                        if "error" not in info:
                            session_id = sid
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}}))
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
                logger.info("ACP client disconnected: %s", cid)

        server = await websockets.serve(
            handle_client, "0.0.0.0", port,
            ping_interval=20, ping_timeout=10,
            max_size=10 * 1024 * 1024,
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

"""ACP 桥接：WebSocket ↔ opencode serve HTTP API（流式透传）。"""
import asyncio
import json
import logging
import os
import time
import uuid
from urllib import request, error

logger = logging.getLogger("acp_bridge")
OPENCODE_BIN = os.environ.get("OPENCODE_BIN", "/root/.opencode/bin/opencode")
SERVE_PORT = 4097
SERVE_BASE = f"http://127.0.0.1:{SERVE_PORT}"
RESPONSE_TIMEOUT = 300
CWD = "/kaya/tmp_workplace/kaya-beam"


def _api(method: str, path: str, body: dict | None = None, timeout: int = 180) -> dict:
    url = f"{SERVE_BASE}{path}"
    data = json.dumps(body).encode() if body else None
    req = request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("X-OpenCode-Directory", CWD)
    try:
        with request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode(errors="replace")[:200]}


async def start_acp_bridge(port: int = 8765) -> None:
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

        # sessionId → list[(ws, req_id, wd)]
        # 一个 session 可能同时有多个 prompt 在排队，按 req_id 分发最终响应
        _sessions: dict[str, list] = {}

        # ── SSE reader ──

        async def _sse_reader():
            """连接 /global/event SSE 流，分发事件到对应客户端。"""
            backoff = 1
            while True:
                try:
                    async with aiohttp.ClientSession() as session:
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

            if etype == "message.part.delta":
                delta = props.get("delta", "")
                if delta:
                    for ws, req_id, wd in _sessions[sid][:]:
                        try:
                            await ws.send(json.dumps({
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": sid,
                                    "update": {
                                        "sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": delta},
                                    },
                                },
                            }))
                        except Exception:
                            _sessions[sid] = [(w, r, d) for w, r, d in _sessions[sid] if w is not ws]

            elif etype == "session.idle":
                clients = _sessions.pop(sid, [])
                for ws, req_id, wd in clients:
                    try:
                        wd["pending"] = False
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"stopReason": "end_turn"},
                        }))
                    except Exception:
                        pass

        sse_task = asyncio.create_task(_sse_reader())

        # ── handle_client ──

        async def handle_client(ws):
            cid = uuid.uuid4().hex[:8]
            logger.info("ACP client connected: %s", cid)
            await ws.send(json.dumps({"type": "connected", "clientId": cid}))

            session_id: str | None = None
            wd = {"pending": False, "last_write": 0.0}
            watchdog_task = None

            async def _response_watchdog():
                try:
                    while True:
                        await asyncio.sleep(60)
                        if proc.returncode is not None:
                            return
                        if wd["pending"] and (time.monotonic() - wd["last_write"] > RESPONSE_TIMEOUT):
                            logger.warning("ACP client %s: no response for %ds", cid, RESPONSE_TIMEOUT)
                            try:
                                await ws.close()
                            except Exception:
                                pass
                            return
                except asyncio.CancelledError:
                    pass

            watchdog_task = asyncio.create_task(_response_watchdog())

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

                        if old_sid:
                            info = await asyncio.to_thread(_api, "GET", f"/session/{old_sid}", timeout=5)
                            if "error" not in info:
                                session_id = old_sid
                                logger.info("ACP client %s: loaded session %s", cid, session_id)
                            else:
                                result = await asyncio.to_thread(_api, "POST", "/session", {"title": title}, 10)
                                session_id = result.get("id", "?")
                        else:
                            result = await asyncio.to_thread(_api, "POST", "/session", {"title": title}, 10)
                            session_id = result.get("id", "?")

                        await ws.send(json.dumps({
                            "jsonrpc": "2.0", "id": req_id,
                            "result": {"sessionId": session_id},
                        }))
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
                        _sessions.setdefault(session_id, []).append((ws, req_id, wd))

                        wd["last_write"] = time.monotonic()
                        wd["pending"] = True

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
                if watchdog_task:
                    watchdog_task.cancel()
                # 清理该客户端相关的等待队列
                for sid in list(_sessions):
                    _sessions[sid] = [(w, r, d) for w, r, d in _sessions[sid] if w is not ws]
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
        watch_task.cancel()

        if proc.returncode is None:
            proc.kill()
            await proc.wait()

        logger.info("ACP bridge: restarting in 2s...")
        await asyncio.sleep(2)

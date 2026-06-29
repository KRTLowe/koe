"""信号注册与调度系统。

管理粘性/一次性信号的队列、优先级排序、通知间隔控制。
"""
import asyncio
import enum
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Coroutine

logger = logging.getLogger(__name__)


class Priority(enum.IntEnum):
    """优先级（值越小优先级越高）。"""
    CRITICAL = 0
    HIGH = 1
    NORMAL = 2
    LOW = 3

    @classmethod
    def from_str(cls, s: str) -> "Priority":
        mapping = {
            "critical": cls.CRITICAL,
            "high": cls.HIGH,
            "normal": cls.NORMAL,
            "low": cls.LOW,
        }
        return mapping.get(s.lower(), cls.NORMAL)


@dataclass
class SignalEntry:
    """队列中的信号条目。"""
    client_id: str
    name: str
    data: dict
    priority: Priority = Priority.NORMAL
    sticky: bool = False
    notify_once: bool = False
    created_at: float = field(default_factory=time.monotonic)
    last_notified: float | None = None


# 队列内部条目：(priority, seq, entry)，asyncio.PriorityQueue 按元组排序
_QueueItem = tuple[int, int, SignalEntry]


class SignalRegistry:
    """信号注册器。

    管理两类信号：
    - 一次性信号：入队列→通知→丢弃
    - 粘性信号：入队列→通知→保留直到收到 clear
    """

    def __init__(self):
        # 粘性信号: client_id → { signal_name → SignalEntry }
        self._sticky: dict[str, dict[str, SignalEntry]] = {}
        # 调度队列
        self._queue: asyncio.PriorityQueue[_QueueItem] = asyncio.PriorityQueue()
        self._seq = 0

    # ── 公开 API ──

    def push(
        self,
        client_id: str,
        name: str,
        data: dict,
        *,
        sticky: bool = False,
        priority: Priority = Priority.NORMAL,
        notify_once: bool = False,
    ) -> SignalEntry:
        """将信号入队。

        - 粘性信号：替换同名旧条目，保持最后活跃状态
        - 一次性信号：每次独立入队
        - notify_once：粘性信号只通知一次，之后不再重新入队（但仍保留在注册表中供查询）
        """
        entry = SignalEntry(
            client_id=client_id,
            name=name,
            data=data,
            priority=priority if isinstance(priority, Priority) else Priority.from_str(str(priority)),
            sticky=sticky,
            notify_once=notify_once,
        )
        if sticky:
            if client_id not in self._sticky:
                self._sticky[client_id] = {}
            self._sticky[client_id][name] = entry

        self._put(entry)
        return entry

    def clear(self, client_id: str, name: str) -> bool:
        """清除指定粘性信号。返回是否存在目标信号。"""
        if client_id not in self._sticky:
            return False
        found = self._sticky[client_id].pop(name, None)
        if not self._sticky[client_id]:
            del self._sticky[client_id]
        return found is not None

    def get_active(self, client_id: str) -> list[SignalEntry]:
        """获取某客户端所有活跃粘性信号。"""
        if client_id in self._sticky:
            return list(self._sticky[client_id].values())
        return []

    def clear_client(self, client_id: str):
        """客户端断开时清理所有信号。"""
        self._sticky.pop(client_id, None)

    def has_pending(self, client_id: str) -> bool:
        """客户端是否有待处理的信号。"""
        return client_id in self._sticky and bool(self._sticky[client_id])

    # ── 内部 ──

    def _put(self, entry: SignalEntry):
        self._seq += 1
        self._queue.put_nowait((entry.priority.value, self._seq, entry))


class SignalDispatcher:
    """信号调度循环。

    按优先级从队列取信号，通过 session_inject_cb 直接注入 OpenCode serve。
    受最小通知间隔控制，避免刷屏。
    粘性信号按 TTL 重新入队，直到被 clear。

    client_session_map: client_id → session_id，由 WS handler 维护。
    客户端通过 session_bind / session_unbind 消息同步。
    """

    def __init__(
        self,
        registry: SignalRegistry,
        tool_registry,
        *,
        min_interval: float = 5.0,
        sticky_ttl: float = 30.0,
        client_session_map: dict[str, str] | None = None,
        active_session_ref: dict[str, str | None] | None = None,
    ):
        self.registry = registry
        self.tool_registry = tool_registry
        self.min_interval = min_interval
        self.sticky_ttl = sticky_ttl
        self.client_session_map = client_session_map or {}
        self.active_session_ref = active_session_ref

        self._task: asyncio.Task | None = None
        self._last_notified: float = 0
        # inject_prompt(session_id, text) -> Coroutine
        self._session_inject_cb: Callable[[str, str], Coroutine] | None = None

    def set_session_inject_callback(self, cb: Callable[[str, str], Coroutine]):
        """设置直接注入 OpenCode serve 的回调。由 run_and_send.py 提供。"""
        self._session_inject_cb = cb

    async def start(self):
        self._task = asyncio.create_task(self._dispatch_loop())
        logger.info("SignalDispatcher started (interval=%ss, sticky_ttl=%ss)", self.min_interval, self.sticky_ttl)

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    # ── 调度循环 ──

    async def _dispatch_loop(self):
        while True:
            now = time.monotonic()
            since_last = now - self._last_notified
            wait = max(0.0, self.min_interval - since_last)

            try:
                _, _, entry = await asyncio.wait_for(
                    self.registry._queue.get(),
                    timeout=max(wait, 0.5),
                )
            except asyncio.TimeoutError:
                self._requeue_stale_sticky()
                continue

            if entry.sticky and not self._is_active(entry):
                continue

            elapsed = time.monotonic() - self._last_notified
            if entry.priority != Priority.CRITICAL and elapsed < self.min_interval:
                await asyncio.sleep(self.min_interval - elapsed)
                if entry.sticky and not self._is_active(entry):
                    continue

            msg = self.tool_registry.handle_signal(
                entry.client_id, entry.name, entry.data,
            )
            if msg is None:
                continue

            # 发送通知：通过 session 直接注入 OpenCode serve
            if entry.client_id:
                # 指定客户端 → 注入该客户端的 session
                session_id = self.client_session_map.get(entry.client_id)
                if not session_id and self.active_session_ref and self.active_session_ref.get("session_id"):
                    session_id = self.active_session_ref["session_id"]
                    self.client_session_map[entry.client_id] = session_id
                    logger.info("SignalDispatcher: fallback bind %s → %s", entry.client_id, session_id)
                if session_id and self._session_inject_cb:
                    try:
                        await self._session_inject_cb(session_id, msg)
                    except Exception as e:
                        logger.error("SignalDispatcher session inject failed (client=%s session=%s): %s",
                                     entry.client_id, session_id, e)
                else:
                    logger.warning("SignalDispatcher: no session bound for client %s, signal %s dropped",
                                   entry.client_id, entry.name)
            else:
                # 未指定客户端 → 广播到全部活跃 session
                if not self.client_session_map:
                    logger.warning("SignalDispatcher: no sessions available, signal %s dropped", entry.name)
                elif self._session_inject_cb:
                    for sid in set(self.client_session_map.values()):
                        try:
                            await self._session_inject_cb(sid, msg)
                        except Exception as e:
                            logger.error("SignalDispatcher broadcast inject failed (session=%s): %s", sid, e)

            self._last_notified = time.monotonic()
            entry.last_notified = self._last_notified

    # ── 辅助 ──

    def _is_active(self, entry: SignalEntry) -> bool:
        """检查粘性信号是否仍在 registry 中。"""
        client_signals = self.registry._sticky.get(entry.client_id)
        if client_signals is None:
            return False
        stored = client_signals.get(entry.name)
        return stored is not None and stored is entry

    def _requeue_stale_sticky(self):
        """将超过 TTL 未重新通知的粘性信号再次入队。notify_once 信号跳过。"""
        now = time.monotonic()
        for client_id, signals in list(self.registry._sticky.items()):
            for name, entry in list(signals.items()):
                if entry.notify_once and entry.last_notified is not None:
                    continue  # 已通知过，不再重复推送
                if entry.last_notified is None:
                    # 从未通知过 → 入队
                    self.registry._put(entry)
                    entry.last_notified = now
                elif now - entry.last_notified > self.sticky_ttl:
                    # 超过 TTL → 重新入队
                    self.registry._put(entry)
                    entry.last_notified = now

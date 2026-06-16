import ipaddress
import time
from collections import defaultdict
from collections.abc import Iterable


class SlidingWindowCounter:
    """滑动窗口计数器，基于单调时钟，用于速率限制。"""

    def __init__(self, max_count: int, window_sec: float = 60.0):
        self.max_count = max_count
        self.window_sec = window_sec
        self._entries: list[float] = []

    def allow(self) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_sec
        self._entries = [t for t in self._entries if t > cutoff]
        if len(self._entries) >= self.max_count:
            return False
        self._entries.append(now)
        return True

    @property
    def count(self) -> int:
        now = time.monotonic()
        cutoff = now - self.window_sec
        return sum(1 for t in self._entries if t > cutoff)


class RateLimiter:
    """基于 IP 的速率限制器，适用于 WebSocket 连接层。

    限制项：
    - 连接频率（/min）
    - 认证失败频率（/min）
    - 每 IP 最大并发连接数
    """

    def __init__(
        self,
        max_connections_per_min: int = 30,
        max_auth_failures_per_min: int = 5,
        max_concurrent_per_ip: int = 3,
    ):
        self._conn_counters: dict[str, SlidingWindowCounter] = {}
        self._auth_fail_counters: dict[str, SlidingWindowCounter] = {}
        self._concurrent: dict[str, int] = defaultdict(int)
        self._max_conn = max_connections_per_min
        self._max_auth_fail = max_auth_failures_per_min
        self._max_concurrent = max_concurrent_per_ip

    def check_connection(self, ip: str) -> bool:
        """检查此 IP 的连接频率是否未超限。"""
        if ip not in self._conn_counters:
            self._conn_counters[ip] = SlidingWindowCounter(self._max_conn)
        return self._conn_counters[ip].allow()

    def check_concurrent(self, ip: str) -> bool:
        """检查此 IP 的并发连接数是否未超限。"""
        return self._concurrent[ip] < self._max_concurrent

    def add_connection(self, ip: str) -> None:
        self._concurrent[ip] += 1

    def remove_connection(self, ip: str) -> None:
        if self._concurrent.get(ip, 0) > 0:
            self._concurrent[ip] -= 1

    def check_auth_failure(self, ip: str) -> bool:
        """检查此 IP 的认证失败频率是否未超限。"""
        if ip not in self._auth_fail_counters:
            self._auth_fail_counters[ip] = SlidingWindowCounter(self._max_auth_fail)
        return self._auth_fail_counters[ip].allow()


class IPFilter:
    """IP 白名单/黑名单过滤器，支持 CIDR 表示法。

    规则优先级：黑名单 > 白名单。
    有白名单时，仅白名单内的 IP 通过。
    无白名单时，仅黑名单内的 IP 被拒绝。
    """

    def __init__(self, allow: Iterable[str] | None = None, deny: Iterable[str] | None = None):
        self._allow: list[ipaddress.IPv4Network | ipaddress.IPv6Network] | None = None
        self._deny: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []

        if allow is not None:
            self._allow = [ipaddress.ip_network(cidr, strict=False) for cidr in allow if cidr]
        for cidr in (deny or []):
            if cidr:
                self._deny.append(ipaddress.ip_network(cidr, strict=False))

    def is_allowed(self, ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False

        for net in self._deny:
            if addr in net:
                return False

        if self._allow is not None:
            for net in self._allow:
                if addr in net:
                    return True
            return False

        return True

"""Bounded, per-application sliding-window admission control."""
from collections import OrderedDict, deque
from ipaddress import ip_address
from math import ceil
from threading import Lock
from time import monotonic


def client_key(host, forwarded, trust_proxy):
    if trust_proxy and forwarded:
        try:
            return str(ip_address(forwarded.split(",", 1)[0].strip()))
        except ValueError:
            pass
    return host or "unknown"


class RateLimiter:
    def __init__(self, requests=20, window_seconds=60, max_clients=4096, clock=monotonic):
        if requests < 0 or window_seconds <= 0 or max_clients <= 0:
            raise ValueError("Invalid rate limit settings")
        self.requests, self.window = requests, window_seconds
        self.max_clients, self.clock = max_clients, clock
        self._clients = OrderedDict()
        self._lock = Lock()

    def check(self, key):
        """Return retry seconds, or zero on admission. Never evict active quotas."""
        if self.requests == 0:
            return 0
        with self._lock:
            now = self.clock()
            for client, timestamps in list(self._clients.items()):
                while timestamps and timestamps[0] <= now - self.window:
                    timestamps.popleft()
                if not timestamps:
                    del self._clients[client]
            timestamps = self._clients.get(key)
            if timestamps is None:
                if len(self._clients) >= self.max_clients:
                    return max(1, ceil(min(q[-1] for q in self._clients.values()) + self.window - now))
                timestamps = self._clients[key] = deque()
            if len(timestamps) >= self.requests:
                return max(1, ceil(timestamps[0] + self.window - now))
            timestamps.append(now)
            return 0

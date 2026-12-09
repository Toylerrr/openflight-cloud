"""In-memory sliding-window rate limiter (§2/§3/§4b limits).

Limits per the upstream spec:
  link start          10 / 15 min  per client IP
  link poll           30 / 60 s    per poll_token
  session upload     120 / hour    per device
  capture upload    1200 / hour    per device

A single process (gunicorn/waitress workers each get their own counter) is
fine for a self-hosted box; counters reset on restart.
"""

import threading
import time
from collections import defaultdict, deque


class SlidingWindow:
    def __init__(self) -> None:
        self._hits: dict = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_s: float, now: float = None):
        """Allow the event, or return the seconds until the window frees up."""
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits[key]
            cutoff = now - window_s
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                retry_after = int(window_s - (now - hits[0])) + 1
                return retry_after
            hits.append(now)
            return None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


# §3: session upload; §4b: captures; §2: link endpoints.
UPLOAD_RATE = (120, 3600)
CAPTURE_RATE = (1200, 3600)
LINK_START_RATE = (10, 15 * 60)
LINK_POLL_RATE = (30, 60)

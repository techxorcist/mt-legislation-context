"""Counts of rejected requests, served by ``GET /auth-stats``.

In memory only, so everything resets when the process restarts; ``since`` in
the snapshot says from when the counts run. Holds client addresses and token
fingerprints, never token values.
"""

from __future__ import annotations

import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mcp_server.auth import FailureLimiter


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RejectionStats:
    """Totals since start, plus detail for the most recently seen clients.

    ``max_clients`` bounds the detail table (least recently seen out first);
    the totals count every rejection regardless.
    """

    def __init__(
        self, max_clients: int = 1024, clock: Callable[[], float] = time.time
    ) -> None:
        if max_clients < 1:
            raise ValueError("max_clients must be positive")
        self.max_clients = max_clients
        self._clock = clock
        self._since = clock()
        self._by_status: Counter[int] = Counter()
        self._by_reason: Counter[str] = Counter()
        self._clients: OrderedDict[str, dict] = OrderedDict()

    def record(
        self, client: str, status: int, reason: str, fingerprint: str | None
    ) -> None:
        now = self._clock()
        self._by_status[status] += 1
        self._by_reason[reason] += 1
        entry = self._clients.setdefault(client, {"rejected": 0, "first_seen": now})
        self._clients.move_to_end(client)
        entry["rejected"] += 1
        entry["last_seen"] = now
        entry["last_reason"] = reason
        entry["last_fingerprint"] = fingerprint
        while len(self._clients) > self.max_clients:
            self._clients.popitem(last=False)

    def snapshot(self, limiter: FailureLimiter, top: int = 20) -> dict:
        """JSON-ready view. ``throttled`` is longest-running first."""
        episodes = limiter.episodes()
        busiest = sorted(
            self._clients.items(), key=lambda kv: kv[1]["rejected"], reverse=True
        )
        return {
            "since": _iso(self._since),
            "now": _iso(self._clock()),
            "rejected": sum(self._by_status.values()),
            "by_status": {str(k): v for k, v in sorted(self._by_status.items())},
            "by_reason": dict(self._by_reason.most_common()),
            "throttled_count": len(episodes),
            "throttled": [
                {"client": client, "for_seconds": int(seconds), "rejected": rejected}
                for client, seconds, rejected in episodes[:top]
            ],
            "clients_tracked": len(self._clients),
            "top_clients": [
                {
                    "client": client,
                    **entry,
                    "first_seen": _iso(entry["first_seen"]),
                    "last_seen": _iso(entry["last_seen"]),
                }
                for client, entry in busiest[:top]
            ],
        }

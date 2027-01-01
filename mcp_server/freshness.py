"""When upstream was last confirmed to match the data being served.

A scrape that finds nothing new commits nothing (that keeps the repo, the DB
artifact and the volume snapshots quiet), so ``meta.built_at`` can be days old
while the data is current -- and a client cannot tell that apart from a
scrape that stopped running. To close the gap, scrape.yml reports every
run that scraped all bills (even if a document failed to download) to the remote server's ``POST /checked`` with the hash of the
committed data tree it left on main (``git rev-parse HEAD:data``) and the time
the scrape started. :class:`CheckStore` keeps those reports, and
:func:`freshness` answers, for the DB being served (its ``meta.data_tree``),
when upstream was last seen to match it.

Keying on the data tree rather than the commit means a code-only merge after
a scrape does not orphan the report, and a scrape that commits new data
reports a tree the server only starts serving once it installs that DB: until
then the served tree's last check is what ``_meta`` shows, which is the
honest answer.

The stdio server has no ``/checked`` route; its ``_meta`` carries the same
keys with ``upstream_checked_at`` null.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# A pre-session scrape runs daily (12:17 UTC); 26 h allows one late run.
# In session the cadence is 30 minutes, so set this lower then (RUNBOOK §12).
STALE_AFTER_HOURS = float(os.environ.get("MT_LEG_STALE_AFTER_HOURS", "26"))

# Data trees remembered; older reports can only describe data no longer served.
_MAX_TREES = 50

_TREE_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")

# Clock skew tolerated on a reported time before it is refused as future.
_FUTURE_SLACK = timedelta(minutes=10)


class CheckError(ValueError):
    """A ``/checked`` report that cannot be recorded (bad tree or time)."""


def _parse_aware(value: Any) -> datetime:
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        raise CheckError(f"checked_at {value!r} is not an ISO datetime") from None
    if dt.tzinfo is None:
        raise CheckError("checked_at must carry a UTC offset")
    return dt.astimezone(timezone.utc)


class CheckStore:
    """``data_tree -> newest checked_at``, persisted as one small JSON file.

    Loaded once at construction; :meth:`record` updates memory and rewrites
    the file atomically. Only the remote process writes it.
    """

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._checks: dict[str, str] = {}
        if self.path is not None and self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._checks = {
                        str(k): str(v) for k, v in loaded.items() if _TREE_RE.match(str(k))
                    }
            except (OSError, json.JSONDecodeError):
                self._checks = {}

    def checked_at(self, data_tree: str | None) -> str | None:
        if not data_tree:
            return None
        with self._lock:
            return self._checks.get(data_tree)

    def record(
        self, data_tree: Any, checked_at: Any, *, now: datetime | None = None
    ) -> str:
        """Record a report; returns the stored (newest) time for the tree."""
        tree = str(data_tree or "").strip()
        if not _TREE_RE.match(tree):
            raise CheckError(f"data_tree {data_tree!r} is not a git object id")
        when = _parse_aware(checked_at)
        now = now or datetime.now(timezone.utc)
        if when > now + _FUTURE_SLACK:
            raise CheckError(f"checked_at {checked_at!r} is in the future")
        stamp = when.isoformat()
        with self._lock:
            prev = self._checks.get(tree)
            if prev is None or prev < stamp:
                self._checks[tree] = stamp
            # Drop the oldest trees beyond the cap (by their newest check).
            for old in sorted(self._checks, key=self._checks.get)[:-_MAX_TREES]:
                del self._checks[old]
            stored = self._checks[tree]
            self._write()
        return stored

    def _write(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._checks, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


def freshness(
    store: CheckStore | None,
    data_tree: str | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The ``_meta`` freshness keys for the served data tree.

    ``upstream_checked_at``: newest time a scrape confirmed upstream matched
    this data (null when unknown: stdio server, or no scrape has reported the
    tree yet). ``stale``: that time is older than ``stale_after_hours``
    (null when unknown).
    """
    checked = store.checked_at(data_tree) if store is not None else None
    stale: bool | None = None
    if checked is not None:
        now = now or datetime.now(timezone.utc)
        stale = now - datetime.fromisoformat(checked) > timedelta(hours=STALE_AFTER_HOURS)
    return {
        "upstream_checked_at": checked,
        "stale": stale,
        "stale_after_hours": STALE_AFTER_HOURS,
    }

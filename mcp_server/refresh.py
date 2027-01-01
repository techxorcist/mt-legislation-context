"""Data refresher for the remote MCP server.

``Refresher.refresh()`` serializes (via an asyncio.Lock) the cycle:
``git pull --ff-only`` -> compare HEAD to the DB's ``meta.git_commit`` ->
obtain a DB for HEAD -> swap the module-global read-only connection in
``mcp_server.server``. The replaced connection is closed at once: its only
reader is ``/healthz``, which takes the new connection atomically, and tool
threads re-open their own on the next call.

"Obtain a DB" is, by default, a download: ``build-db.yml`` builds the DB for
every commit of main on a GitHub runner and publishes it as a release asset
(``pipeline.jobs.db_artifact``), and installing that takes about a minute of
I/O. Building it here instead took ~13 minutes on the Fly machine's
throttled vCPU and left it too starved to answer queries for minutes
afterwards (issue #4). The local build remains, guarded:

``MT_LEG_DB_SOURCE``
    ``auto`` (default): install the artifact; if none is published for HEAD
    and HEAD is older than ``MT_LEG_ARTIFACT_GRACE`` seconds (default two
    hours -- the build workflow is broken or GitHub is unreachable), build
    locally as before. ``artifact``: never build here; keep retrying.
    ``build``: never look for an artifact (the behaviour before #4; the
    test suite runs this way).

An artifact built for another schema version (a schema bump merged but not
deployed yet) is never installed and never triggers a build: the current DB
keeps being served and ``/healthz`` says so, because the remedy is
``fly deploy``, not a rebuild. Every outcome is kept in ``last_result``, and
a local build that happened as a fallback in ``last_local_build``, so the
uptime probe can raise it even after a later install succeeds.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pipeline.db import build as build_mod
from pipeline.db.build import SCHEMA_VERSION
from pipeline.jobs import db_artifact, release_assets

from mcp_server import server

logger = logging.getLogger("mcp_server.refresh")

# Poll cadence while no DB is servable. Short, because the server is 503 for
# the duration: a transient git failure at boot should cost a minute, not a
# full MT_LEG_POLL_INTERVAL.
UNREADY_POLL_INTERVAL = 60.0
# Poll cadence while the artifact for HEAD is not published yet (CI still
# running) or the last download failed: a pull plus one small GET.
PENDING_POLL_INTERVAL = 120.0
# How long a commit may go without a published artifact before `auto` builds
# locally. The build workflow takes ~5 minutes; two hours means it is broken.
DEFAULT_ARTIFACT_GRACE = 7200.0

SOURCES = ("auto", "artifact", "build")
SOURCE_ENV = "MT_LEG_DB_SOURCE"
GRACE_ENV = "MT_LEG_ARTIFACT_GRACE"
RETRY_ENV = "MT_LEG_ARTIFACT_RETRY_INTERVAL"

_RETRY_STATUSES = ("artifact_pending", "artifact_failed")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Refresher:
    def __init__(
        self,
        repo_root: Path,
        db_path: Path,
        *,
        db_source: str | None = None,
        artifact_base_url: str | None = None,
        artifact_grace: float | None = None,
        pending_interval: float | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.repo_root = repo_root
        self.db_path = db_path
        source = db_source or os.environ.get(SOURCE_ENV, "auto")
        if source not in SOURCES:
            raise ValueError(
                f"{SOURCE_ENV}={source!r}; expected one of {', '.join(SOURCES)}"
            )
        self.db_source = source
        self.artifact_base_url = artifact_base_url or db_artifact.base_url()
        self.artifact_grace = float(
            artifact_grace
            if artifact_grace is not None
            else os.environ.get(GRACE_ENV, DEFAULT_ARTIFACT_GRACE)
        )
        self.pending_interval = float(
            pending_interval
            if pending_interval is not None
            else os.environ.get(RETRY_ENV, PENDING_POLL_INTERVAL)
        )
        self._clock = clock
        #: The last refresh outcome (its status dict plus ``finished_at``).
        self.last_result: dict[str, Any] | None = None
        #: The last local build done as a FALLBACK (``{at, commit, reason}``),
        #: kept apart from ``last_result`` so a later successful install does
        #: not erase the evidence. Never set in ``build`` mode: that is the
        #: operator's choice, not a fallback.
        self.last_local_build: dict[str, Any] | None = None
        self._lock = asyncio.Lock()
        # Keep strong refs to fire-and-forget tasks so they aren't GC'd.
        self._tasks: set[asyncio.Task] = set()
        # Refreshes queued by trigger() but not yet holding the lock.
        self._pending = 0

    @property
    def rebuilding(self) -> bool:
        """True from the moment a refresh is queued until it finishes.

        Deliberately not just ``_lock.locked()``: ``trigger()`` schedules a
        task that does not acquire the lock until the event loop next runs
        it, so a lock-only check reports "idle" for a rebuild that is
        certainly going to happen. That window is exactly the first moments
        after boot, when ``/healthz`` is most likely to be scraped.
        """
        return self._pending > 0 or self._lock.locked()

    async def refresh(self, *, pull: bool = True) -> dict[str, Any]:
        """Pull, and install or rebuild + swap the connection if the repo moved.

        ``pull=False`` skips the fetch and compares the DB against the local
        HEAD as-is — the boot path, where the deploy entrypoint has just
        pulled (and which must still obtain a missing DB when the origin is
        unreachable). Never raises — for a failed pull, an unreadable
        checkout, or a repo root that has gone missing entirely; returns a
        status dict, always with ``status`` and usually ``commit``:

        * ``pull_failed`` | ``head_unknown`` | ``unchanged``;
        * ``installed`` (the published artifact; ``source: artifact``,
          ``bytes``, ``seconds``);
        * ``rebuilt`` (built here; ``source: build``, plus ``reason``
          ``artifact_overdue`` | ``artifact_failed`` when it was a fallback);
        * ``artifact_pending`` | ``artifact_failed`` (nothing changed yet;
          ``head_age`` seconds, ``error`` for a failure);
        * ``artifact_schema_mismatch`` (nothing changed; deploy needed).
        """
        async with self._lock:
            result = await self._refresh_locked(pull=pull)
        self.last_result = {**result, "finished_at": _now_iso()}
        return result

    async def _refresh_locked(self, *, pull: bool) -> dict[str, Any]:
        # Checked before any git call so a vanished repo root gets its own
        # diagnosis. Otherwise the pull runs first and reports
        # `pull_failed`, sending an operator to the network when the real
        # problem is an unmounted volume.
        if not self.repo_root.is_dir():
            logger.warning(
                "repo root %s is not a directory; cannot determine HEAD "
                "(unmounted volume, or a bad MT_LEG_REPO_ROOT)",
                self.repo_root,
            )
            return {"status": "head_unknown"}

        if pull:
            pull_proc = await self._git("pull", "--ff-only")
            if pull_proc.returncode != 0:
                logger.warning(
                    "git pull failed (rc=%d): %s",
                    pull_proc.returncode,
                    pull_proc.stderr.strip(),
                )
                return {"status": "pull_failed"}

        head_proc = await self._git("rev-parse", "HEAD")
        head = head_proc.stdout.strip()
        if head_proc.returncode != 0 or not head:
            # Distinct from pull_failed: nothing was pulled, and on the
            # pull=False boot path no pull was even attempted. This means
            # the checkout itself is unreadable -- a different diagnosis
            # (bad MT_LEG_REPO_ROOT, damaged volume) than "origin is
            # unreachable", and it should not be logged as the latter.
            logger.warning(
                "git rev-parse HEAD failed in %s (rc=%d): %s",
                self.repo_root,
                head_proc.returncode,
                head_proc.stderr.strip(),
            )
            return {"status": "head_unknown"}

        # Schema is checked alongside the commit, not folded into it: a DB
        # whose meta.git_commit was edited by hand (the old code-only deploy
        # playbook did that) can match HEAD and still be the wrong shape.
        # Without this, prepare_connection refuses to serve the old-shaped
        # DB while every refresh reports "unchanged" and never replaces it.
        if (
            head == server._db_git_commit(self.db_path)
            and server._db_schema_version(self.db_path) == SCHEMA_VERSION
        ):
            return {"status": "unchanged", "commit": head}

        return await self._install(head)

    async def _install(self, head: str) -> dict[str, Any]:
        """Get a DB for ``head`` by the configured route; see the module doc."""
        if self.db_source == "build":
            return await self._build_and_swap(head)

        res = await asyncio.to_thread(
            db_artifact.fetch_db,
            self.db_path,
            head,
            base_url=self.artifact_base_url,
            token=release_assets.github_token(),
        )
        if res.status == db_artifact.STATUS_INSTALLED:
            self._swap(server._open_ro(self.db_path))
            logger.info(
                "DB artifact for %s installed and connection swapped "
                "(%d bytes in %.1fs)",
                head[:12],
                res.bytes,
                res.seconds,
            )
            return {
                "status": "installed",
                "commit": head,
                "source": "artifact",
                "bytes": res.bytes,
                "seconds": round(res.seconds, 1),
            }
        if res.status == db_artifact.STATUS_SCHEMA_MISMATCH:
            artifact_schema = (res.descriptor or {}).get("schema_version")
            logger.warning(
                "DB artifact for %s was built for schema_version %r; this image "
                "expects %r. Keeping the current DB. Run `fly deploy` so the "
                "image matches the code that built the artifact; no local "
                "rebuild will be attempted",
                head[:12],
                artifact_schema,
                SCHEMA_VERSION,
            )
            return {
                "status": "artifact_schema_mismatch",
                "commit": head,
                "artifact_schema": artifact_schema,
                "error": res.error,
            }

        pending = res.status == db_artifact.STATUS_PENDING
        if pending:
            logger.info("DB artifact for %s is not published yet", head[:12])
        else:
            logger.warning("DB artifact for %s: %s", head[:12], res.error)
        age = await self._head_age()
        if self.db_source == "auto" and age > self.artifact_grace:
            reason = "artifact_overdue" if pending else "artifact_failed"
            logger.warning(
                "no usable DB artifact for %s after %.0fs (grace %.0fs; %s); "
                "falling back to a local rebuild",
                head[:12],
                age,
                self.artifact_grace,
                "not published" if pending else res.error,
            )
            return await self._build_and_swap(head, reason=reason)
        out: dict[str, Any] = {
            "status": "artifact_pending" if pending else "artifact_failed",
            "commit": head,
            "head_age": round(age),
        }
        if res.error:
            out["error"] = res.error
        return out

    async def _build_and_swap(
        self, head: str, *, reason: str | None = None
    ) -> dict[str, Any]:
        logger.info("repo moved to %s; rebuilding DB %s", head[:12], self.db_path)
        await asyncio.to_thread(
            build_mod.build, self.db_path, self.repo_root / "data"
        )
        self._swap(server._open_ro(self.db_path))
        logger.info("DB rebuilt and connection swapped (%s)", head[:12])
        result: dict[str, Any] = {"status": "rebuilt", "commit": head, "source": "build"}
        if reason:
            result["reason"] = reason
            self.last_local_build = {"at": _now_iso(), "commit": head, "reason": reason}
        return result

    def _swap(self, new_conn: sqlite3.Connection) -> None:
        old = server.set_connection(new_conn)
        if old is not None:
            # Immediately: nothing reads the old handle after the swap,
            # and holding it pins the unlinked multi-GB inode on a volume
            # that already needs 2x the DB free to install or rebuild.
            try:
                old.close()
            except sqlite3.Error:  # pragma: no cover - defensive
                pass

    async def _head_age(self) -> float:
        """Seconds since HEAD was committed; infinite if that cannot be read.

        Infinite fails open to the resilient path: a checkout whose history
        cannot be read is not a reason to serve stale data forever.
        """
        proc = await self._git("log", "-1", "--format=%ct", "HEAD")
        try:
            committed = int(proc.stdout.strip())
        except ValueError:
            return float("inf")
        return max(0.0, self._clock() - committed)

    def trigger(self, *, pull: bool = True) -> bool:
        """Fire-and-forget refresh; False if one is queued or already running.

        Gating on ``rebuilding`` rather than the lock alone is what makes
        coalescing real: two triggers arriving before the first task starts
        would both pass a lock-only check and queue two back-to-back full
        rebuilds of the same commit.
        """
        if self.rebuilding:
            return False
        self._pending += 1
        self._spawn(self._refresh_and_log(pull=pull))
        return True

    async def poll_loop(
        self, interval: float, *, unready_interval: float = UNREADY_POLL_INTERVAL
    ) -> None:
        """Refresh every ``interval`` seconds, forever. Never dies.

        While nothing is servable — no DB yet, or one refused for its schema —
        every MCP request is a 503, so the loop switches to
        ``unready_interval`` and skips the pull. Both parts matter: a boot
        refresh that failed on a transient would otherwise leave the server
        down for a full poll interval (an hour in production), and retrying
        with ``pull=True`` would re-gate the rebuild on reaching the origin,
        which is the very coupling the boot path uses ``pull=False`` to avoid.

        While the last refresh found no artifact for HEAD (or its download
        failed) the loop retries every ``pending_interval`` instead, and
        keeps pulling: by then main may have moved on to a commit whose
        artifact exists.

        Callers skip starting this when ``interval == 0``.
        """
        while True:
            if server._CONN is None:
                delay = unready_interval
            elif (self.last_result or {}).get("status") in _RETRY_STATUSES:
                delay = self.pending_interval
            else:
                delay = interval
            await asyncio.sleep(delay)
            unready = server._CONN is None
            try:
                result = await self.refresh(pull=not unready)
                logger.info(
                    "poll refresh%s: %s",
                    " (unready, local HEAD only)" if unready else "",
                    result,
                )
            except Exception:
                logger.exception("poll refresh failed; loop continues")

    # --- internals -------------------------------------------------------

    async def _git(self, *args: str) -> subprocess.CompletedProcess:
        """Run git against the repo root, off the event loop.

        Uses ``-C`` rather than ``cwd``: subprocess *raises* OSError when cwd
        does not exist, while ``-C`` on a missing directory is an ordinary
        nonzero exit. Every caller here wants a status dict rather than a
        traceback, so the OSError catch covers what is left — a root that
        disappears between the is_dir() check and this call, or is present
        but unreadable.
        """
        argv = ["git", "-C", str(self.repo_root), *args]
        try:
            return await asyncio.to_thread(
                subprocess.run, argv, capture_output=True, text=True
            )
        except OSError as exc:
            return subprocess.CompletedProcess(
                argv, returncode=-1, stdout="", stderr=str(exc)
            )

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _refresh_and_log(self, *, pull: bool = True) -> None:
        try:
            result = await self.refresh(pull=pull)
            logger.info("triggered refresh: %s", result)
        except Exception:
            logger.exception("triggered refresh failed")
        finally:
            self._pending -= 1

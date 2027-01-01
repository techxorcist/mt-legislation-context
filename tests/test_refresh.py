"""Tests for mcp_server.refresh.Refresher against a real bare origin + clone.

These tests mutate the module-global connection in mcp_server.server, so it
is saved/restored around every test regardless of pass/fail or ordering.
"""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pipeline.db.build import build

from mcp_server import server
from mcp_server.refresh import Refresher
from tests.remote_helpers import run_git, write_data_tree


@pytest.fixture(autouse=True)
def _restore_conn():
    old = server._CONN
    yield
    server.set_connection(old)


@pytest.fixture
async def env(tmp_path: Path):
    """Bare origin + working clone (with built DB) + second clone for pushes."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    run_git(origin, "init", "--bare", "-b", "main", ".")

    seed = tmp_path / "seed"
    run_git(tmp_path, "clone", str(origin), "seed")
    run_git(seed, "checkout", "-B", "main")
    write_data_tree(seed / "data")
    run_git(seed, "add", "-A")
    run_git(seed, "commit", "-m", "seed data")
    run_git(seed, "push", "-u", "origin", "main")

    clone = tmp_path / "clone"  # the "server's" checkout
    run_git(tmp_path, "clone", str(origin), "clone")
    db = clone / "data" / "db" / "mt.db"
    build(db, clone / "data")
    server.set_connection(server._open_ro(db))

    refresher = Refresher(clone, db)
    yield {
        "origin": origin,
        "clone": clone,
        "seed": seed,  # second clone, used to push upstream changes
        "db": db,
        "refresher": refresher,
    }
    for task in list(refresher._tasks):
        task.cancel()
    await asyncio.gather(*refresher._tasks, return_exceptions=True)


def _push_upstream_change(seed: Path) -> str:
    """Commit + push a data change from the second clone; return new HEAD."""
    write_data_tree(seed / "data", title="Amended marijuana study")
    run_git(seed, "add", "-A")
    run_git(seed, "commit", "-m", "amend data")
    run_git(seed, "push", "origin", "main")
    return run_git(seed, "rev-parse", "HEAD")


async def test_unchanged(env):
    conn_before = server._CONN
    result = await env["refresher"].refresh()
    assert result["status"] == "unchanged"
    assert result["commit"] == run_git(env["clone"], "rev-parse", "HEAD")
    assert server._CONN is conn_before


async def test_rebuilt_on_upstream_change(env):
    conn_before = server._CONN
    new_head = _push_upstream_change(env["seed"])

    result = await env["refresher"].refresh()

    assert result == {"status": "rebuilt", "commit": new_head, "source": "build"}
    assert server._CONN is not conn_before
    row = server._CONN.execute(
        "SELECT value FROM meta WHERE key = 'git_commit'"
    ).fetchone()
    assert row[0] == new_head


async def test_worker_thread_connection_follows_the_swap(env):
    """Tool threads must land on the rebuilt DB, not the unlinked old one.

    Tools no longer read through the module-global connection -- each worker
    thread opens its own (server._conn). The rebuild writes a temp file and
    os.replace()s it, so a thread that kept its connection would go on
    serving the previous inode: correct-looking rows, silently frozen at the
    old commit, and a multi-GB file the filesystem cannot reclaim.
    """
    pool = ThreadPoolExecutor(max_workers=1)  # pin one thread-local
    try:
        before = pool.submit(server._conn).result(timeout=10)
        new_head = _push_upstream_change(env["seed"])

        result = await env["refresher"].refresh()
        assert result == {"status": "rebuilt", "commit": new_head, "source": "build"}

        after = pool.submit(server._conn).result(timeout=10)
        assert after is not before
        row = after.execute(
            "SELECT value FROM meta WHERE key = 'git_commit'"
        ).fetchone()
        assert row[0] == new_head
        with pytest.raises(sqlite3.ProgrammingError):
            before.execute("SELECT 1")
    finally:
        pool.shutdown(wait=True)


async def test_concurrent_refreshes_serialize(env):
    _push_upstream_change(env["seed"])
    r = env["refresher"]

    results = await asyncio.gather(r.refresh(), r.refresh())

    statuses = sorted(res["status"] for res in results)
    assert statuses == ["rebuilt", "unchanged"]


async def test_trigger_false_while_lock_held(env):
    r = env["refresher"]
    async with r._lock:
        assert r.trigger() is False


async def test_trigger_runs_refresh(env):
    r = env["refresher"]
    assert r.trigger() is True
    await asyncio.gather(*r._tasks, return_exceptions=True)
    # Nothing changed upstream, so the triggered refresh was a no-op.
    assert server._CONN is not None


async def test_rebuilding_is_true_before_the_task_starts(env):
    """The queued-but-unstarted window must not read as idle.

    trigger() only schedules a task; it does not acquire the lock. A
    lock-only `rebuilding` reports False here, which is precisely when
    /healthz gets scraped after a boot that flagged a rebuild.
    """
    r = env["refresher"]
    assert r.rebuilding is False

    assert r.trigger() is True
    assert r.rebuilding is True  # no await yet: the task has not run

    await asyncio.gather(*r._tasks, return_exceptions=True)
    assert r.rebuilding is False


async def test_trigger_coalesces_before_the_task_starts(env):
    """Two triggers in one tick must not queue two full rebuilds."""
    r = env["refresher"]
    assert r.trigger() is True
    assert r.trigger() is False
    assert len(r._tasks) == 1

    await asyncio.gather(*r._tasks, return_exceptions=True)


async def test_head_unknown_is_distinct_from_pull_failure(env):
    """An unreadable checkout is a different diagnosis than an offline origin.

    Reporting it as pull_failed sends the operator to the network when the
    problem is the volume -- and on the pull=False boot path, no pull was
    even attempted.
    """
    conn_before = server._CONN

    result = await env["refresher"].refresh(pull=False)
    assert result["status"] == "unchanged"  # baseline: checkout is readable

    not_a_repo = env["clone"].parent / "not-a-git-repo"
    not_a_repo.mkdir()
    env["refresher"].repo_root = not_a_repo

    result = await env["refresher"].refresh(pull=False)

    assert result == {"status": "head_unknown"}
    assert server._CONN is conn_before


@pytest.mark.parametrize("pull", [True, False])
async def test_missing_repo_root_returns_status_not_traceback(env, pull):
    """A vanished repo root is a status, not an exception.

    subprocess raises OSError when cwd does not exist, so this used to come
    out as a logged traceback rather than a diagnosis. It must also not be
    reported as pull_failed: an unmounted volume sends an operator to the
    network for a disk problem.
    """
    conn_before = server._CONN
    env["refresher"].repo_root = env["clone"].parent / "vanished"

    result = await env["refresher"].refresh(pull=pull)

    assert result == {"status": "head_unknown"}
    assert server._CONN is conn_before


async def test_git_oserror_becomes_a_status(env, monkeypatch):
    """Covers the gap between the is_dir() check and the git call itself.

    The root can be unmounted in between, or be present but unreadable; the
    caller still gets a diagnosis rather than an exception.
    """
    def boom(*args, **kwargs):
        raise NotADirectoryError(20, "Not a directory")

    monkeypatch.setattr(subprocess, "run", boom)

    result = await env["refresher"].refresh(pull=False)

    assert result == {"status": "head_unknown"}


async def test_poll_loop_retries_fast_and_locally_while_unready(env, monkeypatch):
    """No servable DB means every request is a 503 -- do not wait an hour.

    The retry must also skip the pull: re-gating the rebuild on reaching the
    origin is the coupling the boot path uses pull=False to avoid.
    """
    slept: list[float] = []
    calls: list[bool] = []

    async def fake_sleep(d):
        slept.append(d)
        if len(slept) >= 2:
            raise asyncio.CancelledError

    async def fake_refresh(*, pull=True):
        calls.append(pull)
        return {"status": "head_unknown"}

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(env["refresher"], "refresh", fake_refresh)
    server.set_connection(None)

    with pytest.raises(asyncio.CancelledError):
        await env["refresher"].poll_loop(3600.0, unready_interval=60.0)

    assert slept == [60.0, 60.0]  # not 3600
    assert calls == [False]  # local HEAD only


async def test_poll_loop_uses_full_interval_once_servable(env, monkeypatch):
    slept: list[float] = []

    async def fake_sleep(d):
        slept.append(d)
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    assert server._CONN is not None

    with pytest.raises(asyncio.CancelledError):
        await env["refresher"].poll_loop(3600.0)

    assert slept == [3600.0]


async def test_pull_failure(env):
    conn_before = server._CONN
    env["origin"].rename(env["origin"].with_name("origin-gone"))

    result = await env["refresher"].refresh()

    assert result == {"status": "pull_failed"}
    assert server._CONN is conn_before
    # Old connection still usable.
    n = conn_before.execute("SELECT count(*) FROM bills").fetchone()[0]
    assert n == 1


async def test_refresh_without_pull_rebuilds_from_local_head(env):
    """The boot path (pull=False) rebuilds against the local checkout even
    with the origin unreachable — a stale DB on an offline machine still
    converges to HEAD."""
    conn_before = server._CONN
    write_data_tree(env["clone"] / "data", title="Local-only amendment")
    run_git(env["clone"], "add", "-A")
    run_git(env["clone"], "commit", "-m", "local change")
    head = run_git(env["clone"], "rev-parse", "HEAD")
    env["origin"].rename(env["origin"].with_name("origin-gone"))

    result = await env["refresher"].refresh(pull=False)

    assert result == {"status": "rebuilt", "commit": head, "source": "build"}
    assert server._CONN is not conn_before


async def test_rebuilding_property_tracks_lock(env):
    r = env["refresher"]
    assert r.rebuilding is False
    async with r._lock:
        assert r.rebuilding is True

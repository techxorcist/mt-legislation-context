"""The Refresher's artifact path: install the prebuilt DB, wait for it, or fall back.

Same bare-origin + clone setup as test_refresh.py, plus a directory standing
in for the GitHub Release (``file://`` base) into which the "CI" publishes
with ``db_artifact.pack``. The Refresher is built with explicit settings so
the conftest default (``MT_LEG_DB_SOURCE=build``) does not apply.
"""

from __future__ import annotations

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pipeline.db.build import SCHEMA_VERSION, build
from pipeline.jobs import db_artifact as da

from mcp_server import refresh as refresh_mod
from mcp_server import server
from mcp_server.refresh import Refresher
from tests.remote_helpers import run_git, write_data_tree

GRACE = 7200.0


@pytest.fixture(autouse=True)
def _restore_conn():
    old = server._CONN
    yield
    server.set_connection(old)


@pytest.fixture
async def env(tmp_path: Path):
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

    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", str(origin), "clone")
    db = clone / "data" / "db" / "mt.db"
    build(db, clone / "data")
    server.set_connection(server._open_ro(db))

    artifacts = tmp_path / "release"
    artifacts.mkdir()
    state = {
        "origin": origin,
        "clone": clone,
        "seed": seed,
        "db": db,
        "artifacts": artifacts,
        "clock": [time.time()],
        "refreshers": [],
    }

    def make(**overrides) -> Refresher:
        kwargs = dict(
            db_source="auto",
            artifact_base_url=artifacts.as_uri(),
            artifact_grace=GRACE,
            clock=lambda: state["clock"][0],
        )
        kwargs.update(overrides)
        r = Refresher(clone, db, **kwargs)
        state["refreshers"].append(r)
        return r

    state["make"] = make
    yield state
    for r in state["refreshers"]:
        for task in list(r._tasks):
            task.cancel()
        await asyncio.gather(*r._tasks, return_exceptions=True)


def _push_upstream_change(seed: Path, title: str = "Amended marijuana study") -> str:
    write_data_tree(seed / "data", title=title)
    run_git(seed, "add", "-A")
    run_git(seed, "commit", "-m", "amend data")
    run_git(seed, "push", "origin", "main")
    return run_git(seed, "rev-parse", "HEAD")


def _publish(seed: Path, artifacts: Path) -> dict:
    """What build-db.yml does: build the DB for the seed's HEAD and pack it."""
    scratch = seed / "data" / "db" / "ci.db"
    build(scratch, seed / "data")
    try:
        return da.pack(scratch, artifacts)
    finally:
        scratch.unlink()


def _overdue(env) -> None:
    env["clock"][0] = time.time() + GRACE + 60


def _building_files(db: Path) -> list[str]:
    return [p.name for p in db.parent.glob(".mt.db.building-*")]


async def test_installs_the_published_artifact(env):
    conn_before = server._CONN
    new_head = _push_upstream_change(env["seed"])
    _publish(env["seed"], env["artifacts"])
    r = env["make"]()

    result = await r.refresh()

    assert result["status"] == "installed" and result["source"] == "artifact"
    assert result["commit"] == new_head and result["bytes"] > 0
    assert server._CONN is not conn_before
    assert server._db_git_commit(env["db"]) == new_head
    assert r.last_result["status"] == "installed" and r.last_result["finished_at"]
    assert r.last_local_build is None
    assert _building_files(env["db"]) == []


async def test_worker_thread_connection_follows_the_install(env):
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        before = pool.submit(server._conn).result(timeout=10)
        new_head = _push_upstream_change(env["seed"])
        _publish(env["seed"], env["artifacts"])
        assert (await env["make"]().refresh())["status"] == "installed"
        after = pool.submit(server._conn).result(timeout=10)
        assert after is not before
        row = after.execute("SELECT value FROM meta WHERE key = 'git_commit'").fetchone()
        assert row[0] == new_head
    finally:
        pool.shutdown(wait=True)


async def test_waits_while_the_artifact_is_pending(env):
    """A fresh commit with no artifact yet: keep serving, do not build."""
    conn_before = server._CONN
    new_head = _push_upstream_change(env["seed"])
    r = env["make"]()

    result = await r.refresh()

    assert result["status"] == "artifact_pending" and result["commit"] == new_head
    assert result["head_age"] < GRACE
    assert server._CONN is conn_before
    assert server._db_git_commit(env["db"]) != new_head
    assert _building_files(env["db"]) == []
    assert r.last_local_build is None


async def test_falls_back_to_a_local_build_once_overdue(env):
    conn_before = server._CONN
    new_head = _push_upstream_change(env["seed"])
    r = env["make"]()
    _overdue(env)

    result = await r.refresh()

    assert result == {
        "status": "rebuilt",
        "commit": new_head,
        "source": "build",
        "reason": "artifact_overdue",
    }
    assert server._CONN is not conn_before
    assert server._db_git_commit(env["db"]) == new_head
    assert r.last_local_build["commit"] == new_head
    assert r.last_local_build["reason"] == "artifact_overdue"
    assert r.last_local_build["at"]
    # A later successful install does not erase the record of the fallback.
    newer = _push_upstream_change(env["seed"], title="Second amendment")
    _publish(env["seed"], env["artifacts"])
    assert (await r.refresh())["status"] == "installed"
    assert r.last_local_build["commit"] == new_head and newer != new_head


async def test_schema_mismatch_neither_installs_nor_builds(env):
    conn_before = server._CONN
    new_head = _push_upstream_change(env["seed"])
    _publish(env["seed"], env["artifacts"])
    _, descriptor_name = da.asset_names(new_head)
    desc_path = env["artifacts"] / descriptor_name
    desc = json.loads(desc_path.read_text())
    desc["schema_version"] = "0"
    desc_path.write_text(json.dumps(desc))
    r = env["make"]()
    _overdue(env)  # even an overdue commit must not trigger a build here

    result = await r.refresh()

    assert result["status"] == "artifact_schema_mismatch"
    assert result["artifact_schema"] == "0"
    assert server._CONN is conn_before
    assert _building_files(env["db"]) == []
    assert r.last_local_build is None


async def test_failed_download_retries_then_falls_back(env):
    conn_before = server._CONN
    new_head = _push_upstream_change(env["seed"])
    _publish(env["seed"], env["artifacts"])
    db_asset, _ = da.asset_names(new_head)
    with (env["artifacts"] / db_asset).open("ab") as f:
        f.write(b"corruption")
    r = env["make"]()

    result = await r.refresh()
    # Trailing garbage trips the decompressor before the sha check gets its
    # turn; either way it is a failure, with the cause in `error`.
    assert result["status"] == "artifact_failed" and db_asset in result["error"]
    assert server._CONN is conn_before
    assert _building_files(env["db"]) == []

    _overdue(env)
    result = await r.refresh()
    assert result["status"] == "rebuilt" and result["reason"] == "artifact_failed"
    assert server._db_git_commit(env["db"]) == new_head


async def test_artifact_only_mode_never_builds(env):
    conn_before = server._CONN
    _push_upstream_change(env["seed"])
    r = env["make"](db_source="artifact")
    _overdue(env)

    result = await r.refresh()

    assert result["status"] == "artifact_pending"
    assert server._CONN is conn_before and r.last_local_build is None


async def test_build_mode_ignores_a_published_artifact(env):
    new_head = _push_upstream_change(env["seed"])
    _publish(env["seed"], env["artifacts"])
    r = env["make"](db_source="build")

    result = await r.refresh()

    assert result == {"status": "rebuilt", "commit": new_head, "source": "build"}
    assert r.last_local_build is None  # the operator's choice, not a fallback


async def test_unchanged_is_recorded_too(env):
    r = env["make"]()
    result = await r.refresh()
    assert result["status"] == "unchanged"
    assert r.last_result["status"] == "unchanged" and "finished_at" in r.last_result


async def test_poll_loop_retries_sooner_while_pending(env, monkeypatch):
    slept: list[float] = []

    async def fake_sleep(d):
        slept.append(d)
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    r = env["make"](pending_interval=120.0)
    assert server._CONN is not None

    r.last_result = {"status": "artifact_pending"}
    with pytest.raises(asyncio.CancelledError):
        await r.poll_loop(3600.0)
    r.last_result = {"status": "installed"}
    with pytest.raises(asyncio.CancelledError):
        await r.poll_loop(3600.0)

    assert slept == [120.0, 3600.0]


def test_source_comes_from_the_environment_and_is_validated(tmp_path, monkeypatch):
    monkeypatch.setenv(refresh_mod.SOURCE_ENV, "artifact")
    monkeypatch.setenv(refresh_mod.GRACE_ENV, "60")
    monkeypatch.setenv(refresh_mod.RETRY_ENV, "15")
    r = Refresher(tmp_path, tmp_path / "mt.db")
    assert r.db_source == "artifact"
    assert r.artifact_grace == 60.0 and r.pending_interval == 15.0
    assert r.artifact_base_url.endswith("/releases/download/db")
    monkeypatch.setenv(refresh_mod.SOURCE_ENV, "bogus")
    with pytest.raises(ValueError, match="MT_LEG_DB_SOURCE"):
        Refresher(tmp_path, tmp_path / "mt.db")


def test_boot_on_an_empty_volume_installs_the_artifact(tmp_path, monkeypatch):
    """First boot / volume loss: no DB at all. prepare_connection leaves the
    server 'building'; the boot refresh (pull=False) downloads rather than
    spending minutes rebuilding."""
    from mcp_server.remote import prepare_connection

    write_data_tree(tmp_path / "data")
    run_git(tmp_path, "init", "-b", "main", ".")
    run_git(tmp_path, "add", "-A")
    run_git(tmp_path, "commit", "-m", "seed data")
    head = run_git(tmp_path, "rev-parse", "HEAD")
    artifacts = tmp_path / "release"
    scratch = tmp_path / "ci.db"
    build(scratch, tmp_path / "data")
    da.pack(scratch, artifacts)
    db = tmp_path / "data" / "db" / "mt.db"
    monkeypatch.setenv("MT_LEG_REPO_ROOT", str(tmp_path))

    server.set_connection(None)
    assert prepare_connection(db) is True and server._CONN is None
    r = Refresher(tmp_path, db, db_source="auto", artifact_base_url=artifacts.as_uri())
    result = asyncio.run(r.refresh(pull=False))

    assert result["status"] == "installed" and result["commit"] == head
    assert server._CONN is not None
    assert server._db_schema_version(db) == SCHEMA_VERSION
    # The installed artifact carries the schema-2 staff table (#71).
    assert server._CONN.execute(
        "SELECT display_name FROM staff WHERE session_ordinal = 20251 AND id = 58"
    ).fetchone()[0] == "Julie Johnson"
    assert prepare_connection(db) is False

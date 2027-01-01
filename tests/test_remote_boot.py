"""Boot semantics for the remote server: never block on a DB rebuild.

Covers prepare_connection's three outcomes (fresh / stale-but-served /
missing), the building-phase HTTP contract (healthz 200 "building", MCP 503,
/refresh reachable), and the initial_refresh trigger wiring. These tests
mutate the module-global connection in mcp_server.server, so it is
saved/restored around every test.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from starlette.testclient import TestClient

from pipeline.db.build import SCHEMA_VERSION, build

from mcp_server import server
from mcp_server.refresh import Refresher
from mcp_server.remote import build_app, prepare_connection
from tests.remote_helpers import run_git, write_data_tree

TOKEN = "remoteboottesttoken0123456789abc"

MCP_HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


@pytest.fixture(autouse=True)
def _restore_conn():
    old = server._CONN
    yield
    server.set_connection(old)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A committed data tree with a built, fresh DB."""
    write_data_tree(tmp_path / "data")
    run_git(tmp_path, "init", "-b", "main", ".")
    run_git(tmp_path, "add", "-A")
    run_git(tmp_path, "commit", "-m", "seed data")
    db = tmp_path / "data" / "db" / "mt.db"
    build(db, tmp_path / "data")
    monkeypatch.setenv("MT_LEG_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("MT_LEG_DB_PATH", str(db))
    return {"root": tmp_path, "db": db}


def test_prepare_connection_fresh(repo):
    server.set_connection(None)
    assert prepare_connection(repo["db"]) is False
    assert server._CONN is not None


def test_prepare_connection_stale_still_serves(repo):
    """A DB from an older commit is served immediately AND flagged for rebuild."""
    (repo["root"] / "note.txt").write_text("advance HEAD\n")
    run_git(repo["root"], "add", "-A")
    run_git(repo["root"], "commit", "-m", "advance HEAD past the built DB")

    server.set_connection(None)
    assert prepare_connection(repo["db"]) is True
    assert server._CONN is not None  # old DB is being served, not gated
    n = server._CONN.execute("SELECT count(*) FROM bills").fetchone()[0]
    assert n == 1


def test_prepare_connection_missing(repo):
    server.set_connection(None)
    missing = repo["root"] / "data" / "db" / "nope.db"
    assert prepare_connection(missing) is True
    assert server._CONN is None


def _restamp(db_path, key, value):
    """Overwrite one `meta` row in place, as the code-only deploy playbook does."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = ?", (value, key)
        )
        conn.commit()
    finally:
        conn.close()


def test_prepare_connection_refuses_schema_mismatch(repo):
    """A DB of a different shape is NOT served: its rows would answer wrong.

    Stale data is a tolerable trade for availability; a stale *schema* is not,
    because every query written against the new shape raises instead.
    """
    _restamp(repo["db"], "schema_version", "0")

    server.set_connection(None)
    assert prepare_connection(repo["db"]) is True
    assert server._CONN is None  # gated, unlike a merely stale DB


def test_refresh_rebuilds_when_only_the_schema_moved(repo):
    """Guards the code-only deploy playbook against a schema change.

    That playbook re-stamps meta.git_commit to HEAD without rebuilding. Run
    across a schema bump it leaves commit matching but shape stale — which
    would deadlock a commit-only freshness check: refused by
    prepare_connection, reported "unchanged" by every refresh, never rebuilt.
    """
    _restamp(repo["db"], "schema_version", "0")
    head = run_git(repo["root"], "rev-parse", "HEAD").strip()
    _restamp(repo["db"], "git_commit", head)

    result = asyncio.run(Refresher(repo["root"], repo["db"]).refresh(pull=False))

    assert result["status"] == "rebuilt"
    assert server._db_schema_version(repo["db"]) == SCHEMA_VERSION


@pytest.fixture
def building_client(repo):
    """An app booted with no DB at all: the 'building' phase."""
    server.set_connection(None)
    refresher = Refresher(repo["root"], repo["db"])
    app = build_app(
        tokens={TOKEN: "tester"}, refresher=refresher, poll_interval=0
    )
    with TestClient(app) as c:
        yield c


def test_building_healthz_is_200(building_client):
    r = building_client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "building"


def test_building_mcp_is_503_with_retry_after(building_client):
    r = building_client.post(
        "/mcp",
        headers=MCP_HEADERS,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r.status_code == 503
    assert r.json()["error"] == "database_building"
    assert r.headers["retry-after"]


def test_building_still_401_without_token(building_client):
    """Auth wraps the readiness gate: no state leaks to anonymous callers."""
    r = building_client.post(
        "/mcp",
        headers={k: v for k, v in MCP_HEADERS.items() if k != "Authorization"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r.status_code == 401


def test_building_refresh_still_reachable(building_client):
    r = building_client.post(
        "/refresh", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert r.status_code == 202


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/.well-known/oauth-protected-resource"),
        ("GET", "/.well-known/oauth-authorization-server"),
        ("GET", "/.well-known/oauth-protected-resource/mcp"),
        ("POST", "/register"),
    ],
)
def test_building_discovery_still_404s(building_client, method, path):
    """The readiness gate must not swallow the discovery 404 (see #8).

    A client probing for OAuth reads 503 no more clearly than 401: neither
    says "this server has no OAuth, use the credentials you were given". The
    building phase is a whole corpus rebuild long, so a 503 here would break
    every new connector setup for that window -- and only new ones, which is
    what makes it hard to notice.
    """
    r = building_client.request(method, path)
    assert r.status_code == 404


def test_healthz_ok_carries_rebuilding_flag(repo):
    prepare_connection(repo["db"])
    refresher = Refresher(repo["root"], repo["db"])
    app = build_app(
        tokens={TOKEN: "tester"}, refresher=refresher, poll_interval=0
    )
    with TestClient(app) as c:
        body = c.get("/healthz").json()
        assert body["status"] == "ok"
        assert body["rebuilding"] is False


def test_initial_refresh_triggers_on_startup(repo, monkeypatch):
    refresher = Refresher(repo["root"], repo["db"])
    calls: list[dict] = []
    monkeypatch.setattr(
        refresher, "trigger", lambda **kw: calls.append(kw) or True
    )
    app = build_app(
        tokens={TOKEN: "tester"},
        refresher=refresher,
        poll_interval=0,
        initial_refresh=True,
    )
    with TestClient(app):
        pass
    assert calls == [{"pull": False}]

"""End-to-end tests for the remote streamable-HTTP app (build_app).

One module-scoped app + TestClient: the underlying StreamableHTTP session
manager's run() is once-per-instance, so the lifespan is entered exactly once
for the whole module.
"""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from pipeline.db.build import build

from mcp_server import server
from mcp_server.freshness import CheckStore
from mcp_server.refresh import Refresher
from mcp_server.remote import build_app
from tests.remote_helpers import run_git, write_data_tree

TOKEN = "remotetesttoken0123456789abcdef0"

MCP_HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    repo = tmp_path_factory.mktemp("remote-repo")
    write_data_tree(repo / "data")
    run_git(repo, "init", "-b", "main", ".")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-m", "seed data")
    head = run_git(repo, "rev-parse", "HEAD")

    db = repo / "data" / "db" / "mt.db"
    build(db, repo / "data")

    mp = pytest.MonkeyPatch()
    mp.setenv("MT_LEG_REPO_ROOT", str(repo))
    mp.setenv("MT_LEG_DB_PATH", str(db))
    mp.setenv("MCP_AUTH_TOKENS", f"{TOKEN}:tester")
    old_conn = server._CONN
    old_checks = server._CHECKS
    server.set_connection(server._open_ro(db))
    server.set_check_store(CheckStore(repo / "data" / "db" / "checks.json"))
    tree = run_git(repo, "rev-parse", "HEAD:data")
    yield {"repo": repo, "db": db, "head": head, "tree": tree}
    server.set_connection(old_conn)
    server.set_check_store(old_checks)
    mp.undo()


@pytest.fixture(scope="module")
def client(env):
    refresher = Refresher(env["repo"], env["db"])
    app = build_app(
        tokens={TOKEN: "tester"}, refresher=refresher, poll_interval=0
    )
    with TestClient(app) as c:
        yield c


def test_healthz_no_auth(client, env):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["git_commit"] == env["head"]
    assert body["built_at"]


def test_oauth_discovery_404_not_401(client):
    # End-to-end through the real app: a connector probing for OAuth support
    # must get a clean "not an OAuth server", not an auth challenge.
    r = client.get("/.well-known/oauth-protected-resource")
    assert r.status_code == 404


def test_refresh_requires_auth(client):
    r = client.post("/refresh")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_refresh_with_token(client):
    r = client.post(
        "/refresh", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert r.status_code == 202
    assert r.json()["status"] in {"started", "already_running"}


def _call_tool(client, name, arguments=None):
    r = client.post(
        "/mcp",
        headers=MCP_HEADERS,
        json={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
              "params": {"name": name, "arguments": arguments or {}}},
    )
    assert r.status_code == 200, r.text
    return json.loads(r.json()["result"]["content"][0]["text"])


def test_checked_records_a_scrape_report_into_meta(client, env):
    auth = {"Authorization": f"Bearer {TOKEN}"}
    body = {"data_tree": env["tree"], "checked_at": "2026-10-25T12:17:05Z"}
    assert client.post("/checked", json=body).status_code == 401
    assert client.post(
        "/checked", headers=auth, json={**body, "data_tree": "nope"}
    ).status_code == 400
    assert client.post("/checked", headers=auth, content=b"not json").status_code == 400

    r = client.post("/checked", headers=auth, json=body)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "status": "recorded",
        "checked_at": "2026-10-25T12:17:05+00:00",
        "serving_this_tree": True,
    }
    meta = _call_tool(client, "list_sessions")["_meta"]
    assert meta["upstream_checked_at"] == "2026-10-25T12:17:05+00:00"
    assert meta["stale"] in (True, False)

    # A report for data not being served yet (the scrape just committed it)
    # does not move the served data's check.
    r = client.post("/checked", headers=auth, json={
        "data_tree": "c" * 40, "checked_at": "2026-10-25T13:00:00Z",
    })
    assert r.json()["serving_this_tree"] is False
    assert _call_tool(client, "list_sessions")["_meta"]["upstream_checked_at"] == (
        "2026-10-25T12:17:05+00:00"
    )


def test_mcp_requires_auth(client):
    r = client.post(
        "/mcp",
        headers={k: v for k, v in MCP_HEADERS.items() if k != "Authorization"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r.status_code == 401


def test_mcp_initialize_carries_instructions(client):
    """The hosted app reuses ``server.mcp``, so the string ships with it."""
    r = client.post(
        "/mcp",
        headers=MCP_HEADERS,
        json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["result"]["instructions"] == server.SERVER_INSTRUCTIONS


def test_mcp_tools_list(client):
    r = client.post(
        "/mcp",
        headers=MCP_HEADERS,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    tools = {t["name"] for t in body["result"]["tools"]}
    assert tools == {
        "list_sessions",
        "search_bills",
        "get_bill",
        "get_bill_actions",
        "get_vote",
        "get_bill_text",
        "search_bill_text",
        "get_legislator",
        "get_committee",
        "whats_new",
        "search_drafts",
        "facet_counts",
    }
    search = next(t for t in body["result"]["tools"] if t["name"] == "search_bills")
    assert "drafter" in search["inputSchema"]["properties"]
    assert "drafter" in search["description"]


def test_mcp_via_path_token(client):
    """The /t/<token>/mcp URL form works end-to-end (mobile connectors)."""
    r = client.post(
        f"/t/{TOKEN}/mcp",
        headers={k: v for k, v in MCP_HEADERS.items() if k != "Authorization"},
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["result"]["tools"]) == 12


def test_access_log_filter_scrubs_path_tokens():
    import logging

    from mcp_server.remote import AccessLogTokenScrubber

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("1.2.3.4:5", "POST", f"/t/{TOKEN}/mcp", "1.1", 200),
        exc_info=None,
    )
    assert AccessLogTokenScrubber().filter(record)
    formatted = record.getMessage()
    assert TOKEN not in formatted
    assert "/t/<redacted>/mcp" in formatted


def test_access_log_filter_scrubs_token_mid_path():
    # Regression: the OAuth discovery probe puts the token mid-path, which
    # the old startswith("/t/") pre-check skipped entirely.
    import logging

    from mcp_server.remote import AccessLogTokenScrubber

    probe = f"/.well-known/oauth-protected-resource/t/{TOKEN}/mcp"
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("1.2.3.4:5", "GET", probe, "1.1", 404),
        exc_info=None,
    )
    assert AccessLogTokenScrubber().filter(record)
    formatted = record.getMessage()
    assert TOKEN not in formatted
    assert "/t/<redacted>/mcp" in formatted


@pytest.mark.parametrize("status, kept", [(200, True), (401, True), (429, False)])
def test_access_log_drops_only_throttled_requests(status, kept):
    import logging

    from mcp_server.remote import AccessLogThrottleFilter

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("1.2.3.4:5", "POST", "/mcp", "1.1", status),
        exc_info=None,
    )
    assert AccessLogThrottleFilter().filter(record) is kept


def test_access_log_throttle_filter_keeps_records_without_args():
    import logging

    from mcp_server.remote import AccessLogThrottleFilter

    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "hi", None, None)
    assert AccessLogThrottleFilter().filter(record)


def test_mcp_nonlocal_host_header_accepted(client):
    """Proves the TransportSecuritySettings override took effect."""
    r = client.post(
        "/mcp",
        headers={**MCP_HEADERS, "Host": "example.fly.dev"},
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["result"]["tools"]) == 12

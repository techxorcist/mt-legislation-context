"""Tool calls must leave the event loop, and overlap once they have.

Neither property shows up in a functional test: a tool that runs on the event
loop returns exactly the right answer, it just stops the process answering
``/healthz`` while it does -- and enough failed checks in a row is a Fly
restart, which on this single-machine deploy is an outage (issue #13). So the
tests here assert timing and interleaving rather than results, by holding a
query open and watching what the rest of the server can still do.

These tests mutate the module-global connection in mcp_server.server, so it is
saved/restored around the module.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from pipeline.db.build import build

from mcp_server import queries as q
from mcp_server import server
from mcp_server.refresh import Refresher
from mcp_server.remote import build_app
from tests.remote_helpers import run_git, write_data_tree

TOKEN = "concurrencytesttoken0123456789ab"

MCP_HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

# Ceiling on how long a blocked tool is allowed to hold the test up. Every
# rendezvous below is bounded by it, so a regression (tool back on the event
# loop, or every thread on one connection) fails the assertions instead of
# hanging the suite.
RENDEZVOUS_TIMEOUT = 5.0


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    repo = tmp_path_factory.mktemp("concurrency-repo")
    write_data_tree(repo / "data")
    run_git(repo, "init", "-b", "main", ".")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-m", "seed data")

    db = repo / "data" / "db" / "mt.db"
    build(db, repo / "data")

    mp = pytest.MonkeyPatch()
    mp.setenv("MT_LEG_REPO_ROOT", str(repo))
    mp.setenv("MT_LEG_DB_PATH", str(db))
    old_conn = server.set_connection(server._open_ro(db))
    yield {"repo": repo, "db": db}
    server.set_connection(old_conn)
    mp.undo()


@pytest.fixture(scope="module")
def client(env):
    refresher = Refresher(env["repo"], env["db"])
    app = build_app(
        tokens={TOKEN: "tester"}, refresher=refresher, poll_interval=0
    )
    with TestClient(app) as c:
        yield c


def _call_tool(client, name: str, arguments: dict) -> None:
    """POST a tools/call and discard the result (the timing is the assertion)."""
    client.post(
        "/mcp",
        headers=MCP_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


def test_healthz_answers_during_a_slow_tool_call(client, monkeypatch):
    """A query held open must not delay the liveness probe.

    This is the whole outage mode: `search_bill_text('the')` measured at
    ~2s locally and extrapolates to tens of seconds on shared-cpu, against a
    5s health-check timeout.
    """
    started = threading.Event()
    release = threading.Event()

    def slow_list_sessions(conn):
        started.set()
        # Bounded, so a tool back on the event loop makes /healthz late
        # rather than making this test hang forever.
        release.wait(timeout=RENDEZVOUS_TIMEOUT)
        return []

    monkeypatch.setattr(q, "list_sessions", slow_list_sessions)

    caller = threading.Thread(
        target=_call_tool, args=(client, "list_sessions", {}), daemon=True
    )
    caller.start()
    try:
        assert started.wait(timeout=RENDEZVOUS_TIMEOUT), "tool never started"
        began = time.monotonic()
        response = client.get("/healthz")
        elapsed = time.monotonic() - began
        # Sampled before the finally releases the tool.
        tool_still_running = started.is_set() and not release.is_set()
    finally:
        release.set()
        caller.join(timeout=RENDEZVOUS_TIMEOUT)

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    # The structural signal: the probe came back while the tool was still
    # mid-query (started, not yet released). The timing bound is only there
    # to name the regression -- a tool back on the event loop holds /healthz
    # for the whole RENDEZVOUS_TIMEOUT -- and is loose enough for a busy CI
    # runner.
    assert tool_still_running
    assert elapsed < RENDEZVOUS_TIMEOUT / 2, (
        f"/healthz took {elapsed:.2f}s behind a slow tool"
    )


async def test_concurrent_tool_calls_overlap(env, monkeypatch):
    """Two tool calls must be in flight at once, on two connections.

    The barrier is the proof: it only clears when both calls are inside the
    query at the same moment. Serialized execution -- either back on the event
    loop, or threads queueing on one shared sqlite connection -- breaks it and
    surfaces as a ToolError here.
    """
    barrier = threading.Barrier(2, timeout=RENDEZVOUS_TIMEOUT)
    seen: list[int] = []
    lock = threading.Lock()

    def rendezvous(conn):
        with lock:
            seen.append(id(conn))
        barrier.wait()
        return []

    monkeypatch.setattr(q, "list_sessions", rendezvous)

    await asyncio.gather(
        server.mcp.call_tool("list_sessions", {}),
        server.mcp.call_tool("list_sessions", {}),
    )

    assert len(seen) == 2
    assert len(set(seen)) == 2, "both threads used the same connection"
    # And neither of them is the event loop's connection, which /healthz and
    # the readiness gate read while tools are running.
    assert id(server._CONN) not in seen


def test_tool_limiter_is_dedicated_and_capped():
    """Tools run under their own limiter, sized for one shared vCPU.

    Dedicated, so the cap needs no startup hook and does not shrink anyio's
    default pool for anything else in the process.
    """
    assert server._TOOL_LIMITER.total_tokens == server.TOOL_THREAD_LIMIT
    assert server.TOOL_THREAD_LIMIT < 40  # anyio's default


async def test_tool_timeout_interrupts_the_query(env, monkeypatch):
    """A tool past TOOL_TIMEOUT fails the caller and aborts the statement.

    The query is an unbounded recursive CTE, so it only ends if the worker's
    connection is interrupted. The caller must get a ToolError promptly, and
    the thread must come back (statement aborted, token released) rather than
    spin on a result nobody will read.
    """
    finished = threading.Event()
    errors: list[str] = []

    def hang(conn):
        try:
            conn.execute(
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c)"
                " SELECT count(*) FROM c"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            errors.append(str(exc))
        finally:
            finished.set()

    monkeypatch.setattr(q, "list_sessions", hang)
    monkeypatch.setattr(server, "TOOL_TIMEOUT", 0.3)

    began = time.monotonic()
    with pytest.raises(ToolError, match="exceeded"):
        await server.mcp.call_tool("list_sessions", {})
    assert time.monotonic() - began < RENDEZVOUS_TIMEOUT / 2

    assert finished.wait(timeout=RENDEZVOUS_TIMEOUT), "worker never returned"
    assert errors and "interrupted" in errors[0]


def test_worker_connection_is_replaced_after_a_swap(env):
    """A thread must not keep reading through a connection the refresher retired.

    Pinned to one worker thread so the before/after connections belong to the
    same thread-local -- which is exactly the case where a generation check is
    the only thing that notices the swap.
    """
    original = server._CONN
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        before = pool.submit(server._conn).result(timeout=RENDEZVOUS_TIMEOUT)
        assert before is not server._CONN

        server.set_connection(server._open_ro(env["db"]))
        after = pool.submit(server._conn).result(timeout=RENDEZVOUS_TIMEOUT)

        assert after is not before
        # Closed, not merely dropped: a live handle on an os.replace()d DB
        # pins the unlinked inode for the life of the process.
        with pytest.raises(sqlite3.ProgrammingError):
            before.execute("SELECT 1")
        assert after.execute("SELECT count(*) FROM bills").fetchone()[0] == 1
    finally:
        pool.shutdown(wait=True)
        # set_connection hands back the intermediate connection; close it
        # rather than leak a read-only handle on env["db"] for the rest of
        # the session.
        server.set_connection(original).close()

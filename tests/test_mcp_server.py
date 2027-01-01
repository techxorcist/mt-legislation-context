"""MCP integration tests: spawn the real server over stdio via the mcp SDK
client and exercise the tools against the real derived DB.

Skipped when the real DB is absent (it is a gitignored build artifact).

The client is entered inline in each test (not via a yielding fixture) so the
``stdio_client`` anyio cancel scope is entered and exited in the same task.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DB = _REPO_ROOT / "data" / "db" / "mt_legislation.db"

pytestmark = pytest.mark.skipif(
    not _DB.exists(), reason="real derived DB not built"
)


def _text(result) -> dict:
    """Extract the JSON payload from a CallToolResult."""
    assert not result.isError, result.content
    return json.loads(result.content[0].text)


@asynccontextmanager
async def _connect():
    """Yield ``(session, initialize_result)`` for a freshly spawned server."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command="uv",
        args=[
            "--directory", str(_REPO_ROOT),
            "run", "python", "-m", "mcp_server.server", "--no-rebuild",
        ],
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            yield session, await session.initialize()


@asynccontextmanager
async def _client():
    async with _connect() as (session, _init):
        yield session


async def test_initialize_carries_instructions():
    from mcp_server.server import SERVER_INSTRUCTIONS

    async with _connect() as (_session, init):
        assert init.instructions == SERVER_INSTRUCTIONS


async def test_lists_twelve_tools():
    async with _client() as client:
        tools = await client.list_tools()
    names = {t.name for t in tools.tools}
    assert names == {
        "list_sessions", "search_bills", "get_bill", "get_bill_actions",
        "get_vote", "get_bill_text", "search_bill_text", "get_legislator",
        "get_committee", "whats_new", "search_drafts", "facet_counts",
    }


async def test_list_sessions():
    async with _client() as client:
        out = _text(await client.call_tool("list_sessions", {}))
    assert "_meta" in out
    ordinals = {s["ordinal"] for s in out["sessions"]}
    assert 20251 in ordinals


async def test_search_bills_marijuana():
    async with _client() as client:
        out = _text(await client.call_tool("search_bills", {"query": "marijuana"}))
    assert out["bills"], "expected at least one marijuana bill"


async def test_get_bill_text_hb2():
    async with _client() as client:
        out = _text(await client.call_tool("get_bill_text", {"bill_key": "HB 2", "session": 20251}))
    assert out["total_chars"] > 10000
    assert len(out["text"]) <= 20000


async def test_get_vote_with_ballots():
    async with _client() as client:
        votes = _text(await client.call_tool("get_vote", {"bill_key": "HB 2", "session": 20251}))
        assert votes["votes"], "HB 2 should have floor votes"
        vid = votes["votes"][0]["vote_id"]
        detail = _text(
            await client.call_tool(
                "get_vote", {"bill_key": "HB 2", "session": 20251, "vote_id": vid}
            )
        )
    assert "ballots" in detail
    total = sum(len(v) for v in detail["ballots"].values())
    assert total > 0


async def test_whats_new():
    async with _client() as client:
        out = _text(await client.call_tool("whats_new", {"since": "2026-01-01"}))
    assert "changes" in out

"""The MCP server renders query-layer lookup failures as in-band errors.

``mcp_server.queries`` raises :class:`QueryError` subclasses for a session that
is not in the catalog and for a bill the session lacks. The threaded tool
wrapper must turn those into the same ``{"error": ..., "_meta": ...}`` body
the tools already use for not-found, not into an MCP protocol error -- clients
that only check ``isError`` would otherwise see two different failure shapes
for what is one kind of mistake.

Runs the real FastMCP tool dispatch in-process against the one-bill fixture
tree (``tests.remote_helpers.write_data_tree``): session 20251, HB 1, one
legislator.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from mcp_server import server
from pipeline.db.build import build
from tests.remote_helpers import write_data_tree


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("error-shape")
    write_data_tree(root / "data")
    db = root / "data" / "db" / "mt.db"
    build(db, root / "data")
    mp = pytest.MonkeyPatch()
    mp.setenv("MT_LEG_REPO_ROOT", str(root))
    mp.setenv("MT_LEG_DB_PATH", str(db))
    old_conn = server.set_connection(server._open_ro(db))
    yield {"db": db}
    server.set_connection(old_conn)
    mp.undo()


async def _call(name: str, arguments: dict) -> dict:
    result = await server.mcp.call_tool(name, arguments)
    # FastMCP hands back a list of content blocks (or a (content, structured)
    # pair on newer versions); the JSON body is the first text block.
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


async def test_unknown_session_is_an_in_band_error_on_every_tool(env):
    calls = {
        "search_bills": {"session": 3},
        "get_bill": {"bill_key": "HB 1", "session": 3},
        "get_bill_actions": {"bill_key": "HB 1", "session": 3},
        "get_vote": {"bill_key": "HB 1", "session": 3},
        "get_bill_text": {"bill_key": "HB 1", "session": 3},
        "search_bill_text": {"query": "act", "session": 3},
        "get_legislator": {"name_or_district": "HD 1", "session": 3},
        "get_committee": {"name": "Judiciary", "session": 3},
        "whats_new": {"since": "2020-01-01", "session": 3},
        "search_drafts": {"session": 3},
        "facet_counts": {"group_by": "status", "session": 3},
    }
    for tool, args in calls.items():
        out = await _call(tool, args)
        assert set(out) == {"error", "_meta"}, (tool, out)
        assert out["error"].startswith("unknown session 3; pass a session ordinal"), tool
        assert "20251" in out["error"], tool
        assert "data_git_commit" in out["_meta"], tool


async def test_missing_bill_is_the_same_error_on_every_bill_tool(env):
    expected = "bill 'HB 999' not found in session 20251"
    for tool in ("get_bill", "get_bill_actions", "get_vote", "get_bill_text"):
        out = await _call(tool, {"bill_key": "HB 999", "session": 20251})
        assert out["error"] == expected, tool
        assert "_meta" in out, tool
    # A bill that exists but has no votes is still an empty list, not an error.
    out = await _call("get_vote", {"bill_key": "HB 1", "session": 20251})
    assert "error" not in out and isinstance(out["votes"], list)
    # The promise holds for an LC number too, in the LC spelling on all four.
    for tool in ("get_bill", "get_bill_actions", "get_vote", "get_bill_text"):
        out = await _call(tool, {"bill_key": "LC 999", "session": 20251})
        assert out["error"] == "bill 'LC0999' not found in session 20251", tool
        assert set(out) == {"error", "_meta"}, tool
    # And an introduced LC is its bill: HB 1 was LC0001.
    out = await _call("get_bill_actions", {"bill_key": "LC0001"})
    assert [a["description"] for a in out["actions"]] == ["(H) Introduced"]
    out = await _call("get_vote", {"bill_key": "lc 1"})
    assert out["bill_key"] == "HB 1" and out["votes"] == []


async def test_empty_search_in_an_empty_session_carries_a_note(env):
    """A session provisioned with bill_count 0 explains an empty result."""
    # Tool threads read through their own read-only connections; seed the
    # row on a separate writer and remove it again afterwards.
    w = sqlite3.connect(env["db"])
    w.execute(
        "INSERT INTO sessions (ordinal, session_id, name, plane, coverage, bill_count)"
        " VALUES (20271, 3, '2027', 'live', '[]', 0)"
    )
    w.commit()
    try:
        out = await _call("search_bills", {"session": 20271})
        assert out["bills"] == [] and "no bills yet" in out["note"]
        out = await _call("search_bill_text", {"query": "act", "session": 20271})
        assert out["results"] == [] and "no extracted documents" in out["note"]
        # The session with data gets no note: an empty result there is a miss.
        out = await _call("search_bills", {"session": 20251, "query": "zzzzqqq"})
        assert out["bills"] == [] and "note" not in out
        # And now that 20271 exists, passing 3 names the trap.
        out = await _call("search_bills", {"session": 3})
        assert "3 is the api.legmt.gov session_id of ordinal 20271" in out["error"]
    finally:
        w.execute("DELETE FROM sessions WHERE ordinal = 20271")
        w.commit()
        w.close()


async def test_search_bill_text_says_when_it_did_not_rank(env, monkeypatch):
    """Issue #14: the degradation is stated in the payload, never hidden."""
    # The one-bill fixture has no document text; add a row on a separate
    # writer and remove it again afterwards.
    w = sqlite3.connect(env["db"])
    w.execute(
        "INSERT INTO bill_texts_fts (bill_key, content, session_ordinal, doc_type, version_label)"
        " VALUES ('HB 1', 'elk herds', 20251, 'bill_text', '1')"
    )
    w.commit()
    try:
        out = await _call("search_bill_text", {"query": "elk", "session": 20251})
        assert out["ranked"] is True and "ranking_note" not in out
        assert [r["bill_key"] for r in out["results"]] == ["HB 1"]
        monkeypatch.setattr(server.q, "FTS_RANK_BUDGET", 0)
        out = await _call("search_bill_text", {"query": "elk", "session": 20251})
        assert out["ranked"] is False and "document order" in out["ranking_note"]
        assert [r["bill_key"] for r in out["results"]] == ["HB 1"]
    finally:
        w.execute("DELETE FROM bill_texts_fts WHERE session_ordinal = 20251")
        w.commit()
        w.close()


async def test_search_tools_report_total_and_next_offset(env):
    """Issue #85: a capped page must say how many rows exist and where to resume."""
    out = await _call("search_bills", {"session": 20251, "limit": 1})
    assert [b["bill_key"] for b in out["bills"]] == ["HB 1"]
    assert out["total"] == 1 and out["next_offset"] is None
    # Past the end: empty page, total still reported, and no "empty session" note.
    out = await _call("search_bills", {"session": 20251, "offset": 5})
    assert out["bills"] == [] and out["total"] == 1
    assert out["next_offset"] is None and "note" not in out
    out = await _call("search_drafts", {"session": 20251})
    assert out["drafts"] == [] and out["total"] == 0 and out["next_offset"] is None


def test_page_info_next_offset():
    assert server._page_info(880, 0, 200) == {"total": 880, "next_offset": 200}
    assert server._page_info(880, 800, 80) == {"total": 880, "next_offset": None}
    assert server._page_info(880, 900, 0) == {"total": 880, "next_offset": None}
    assert server._page_info(0, 0, 0) == {"total": 0, "next_offset": None}


async def test_match_reaches_the_query_through_the_tool_layer(env):
    """``match`` is passed through by both tools, on worker-thread connections."""
    # The fixture's one bill is titled "Marijuana study".
    args = {"group_by": "status", "scope": "bills", "session": 20251}
    out = await _call("facet_counts", {**args, "query": "mari"})
    assert out["total"] == 1
    out = await _call("facet_counts", {**args, "query": "mari", "match": "word"})
    assert out["total"] == 0
    out = await _call("facet_counts", {**args, "query": "mari*", "match": "word"})
    assert out["total"] == 1
    out = await _call(
        "search_drafts", {"session": 20251, "query": "study", "match": "word"}
    )
    assert out["drafts"] == [] and out["total"] == 0
    for tool, extra in (("search_drafts", {}), ("facet_counts", {"group_by": "status"})):
        out = await _call(tool, {"session": 20251, "match": "regex", **extra})
        assert set(out) == {"error", "_meta"}, tool
        assert out["error"].startswith("match must be one of substring, word"), tool

"""The MCP ``instructions`` string: present, complete, and free of facts that
go stale. Needs no derived DB (importing the server opens nothing).

That the string reaches a client is checked over the wire in
``test_mcp_server.py`` (stdio) and ``test_remote_app.py`` (HTTP).
"""

from __future__ import annotations

import re

from mcp_server import server

# Tools deliberately not named in the instructions. A new tool fails
# test_every_tool_is_named_or_exempt until it is mentioned there or added
# here, so leaving it out is a decision rather than an oversight.
EXEMPT_TOOLS: frozenset[str] = frozenset()


def test_instructions_are_set_from_the_constant():
    assert isinstance(server.SERVER_INSTRUCTIONS, str)
    assert server.SERVER_INSTRUCTIONS.strip()
    assert server.mcp.instructions == server.SERVER_INSTRUCTIONS


async def test_every_tool_is_named_or_exempt():
    names = {t.name for t in await server.mcp.list_tools()}
    assert names, "no tools registered"
    assert EXEMPT_TOOLS <= names, "exempt list names a tool that no longer exists"
    unnamed = {
        n for n in names - EXEMPT_TOOLS
        if not re.search(rf"`{re.escape(n)}[`(]", server.SERVER_INSTRUCTIONS)
    }
    assert not unnamed, f"tools missing from SERVER_INSTRUCTIONS: {sorted(unnamed)}"


def test_instructions_state_rules_not_session_facts():
    # "The default session has no votes" is true one month and false the
    # next; the tools supply ordinals, years and counts, the string must not.
    assert re.search(r"\b(19|20)\d{2,3}\b", server.SERVER_INSTRUCTIONS) is None


def test_instructions_stay_short():
    # Sent on every initialize, and clients may truncate.
    assert len(server.SERVER_INSTRUCTIONS.split()) <= 400

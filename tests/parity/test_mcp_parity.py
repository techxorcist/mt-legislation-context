"""Parity: every LC draft of the active session, upstream vs the MCP server.

Network. Skipped unless ``MT_LEG_PARITY=1``. Run nightly after the scrape has
landed (``.github/workflows/parity.yml``, dispatched) and after every deploy::

    MT_LEG_PARITY=1 MT_LEG_MCP_URL=https://mt-legislation-mcp.fly.dev/mcp \\
    MT_LEG_MCP_TOKEN=... uv run pytest tests/parity -q

Without ``MT_LEG_MCP_URL`` the MCP side is the local DB
(``MT_LEG_DB_PATH``, default ``data/db/mt_legislation.db``) through
``mcp_server.queries`` -- the same functions the tools wrap.

The upstream side is read here with its own parsing, NOT the pipeline's
normalizers, so a normalizer bug cannot hide itself: one bills-search pull for
the session (the endpoint the scrape uses), cross-checked against the per-LC
endpoint bills.legmt.gov itself calls for a random sample, and names resolved
from the legislator, staff, organization and committee tables.

What fails:

* any per-LC difference in title, current status and its time, drafter name,
  requester type/id/name, or subjects -- unless upstream changed it after the
  MCP last checked upstream (``_meta.upstream_checked_at``, else the session's
  ``last_scraped``): that is lag, reported but not failed. Title, subjects,
  drafter and requester carry no upstream time, so a difference in one of
  them fails only once the MCP has checked upstream after a parity run first
  saw it (``tests/parity/confirm.py``; ``MT_LEG_PARITY_PREVIOUS`` names the
  previous run's report). More than ``MT_LEG_PARITY_MAX_UNCONFIRMED`` (5) of
  those in one run fail at once;
* ``list_sessions`` ``draft_count`` != the upstream count (same lag rule);
* a draft whose current status falls in the ``whats_new`` window with no
  changelog event for that status entry (the feed silently dropping
  changes). The event must carry the status's own upstream time, so an
  earlier event reaching a status of the same name does not stand in for a
  status entered a second time (``confirm.status_reported``);
* a ``whats_new`` entry marked ``detail.backfilled`` for a status set after
  ``MT_LEG_PARITY_BACKFILL_CUTOFF``: the scrape's diff missed a status and
  only the reconcile step caught it (the scrape summary's
  ``draft_statuses_backfilled`` should be zero);
* ``facet_counts`` disagreeing with a tally of the drafts ``search_drafts``
  returned from the same build (subject, status, drafter, requester,
  requester type). Skipped, with the reason, against a deployed server that
  predates the tool;
* the MCP's last upstream check older than ``MT_LEG_PARITY_MAX_AGE_HOURS``.

``MT_LEG_PARITY_REPORT`` names a JSON file to write every divergence to; the
next run reads it back through ``MT_LEG_PARITY_PREVIOUS``.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tests.parity.confirm import (
    Divergence,
    confirm,
    late_backfills,
    load_previous,
    split,
    status_reported,
    write_report,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("MT_LEG_PARITY") != "1",
    reason="network parity check; set MT_LEG_PARITY=1",
)

UPSTREAM_TZ = ZoneInfo("America/Denver")
MAX_AGE_HOURS = float(os.environ.get("MT_LEG_PARITY_MAX_AGE_HOURS", "26"))
WINDOW_DAYS = float(os.environ.get("MT_LEG_PARITY_WINDOW_DAYS", "7"))
SPOT_CHECKS = int(os.environ.get("MT_LEG_PARITY_SPOT", "25"))
MAX_UNCONFIRMED = int(os.environ.get("MT_LEG_PARITY_MAX_UNCONFIRMED", "5"))
DRAFT_EVENTS = ["draft_requested", "draft_status_changed"]
# The last scrape made with a diff known to drop statuses (see
# confirm.late_backfills). Every status those diffs dropped was set before it;
# the backfill of those is expected, a backfill of anything set later is not.
BACKFILL_CUTOFF = datetime.fromisoformat(
    os.environ.get("MT_LEG_PARITY_BACKFILL_CUTOFF", "2026-12-03T12:19:11+00:00")
)


# --- upstream ----------------------------------------------------------------


def _name(*parts: Any) -> str | None:
    text = " ".join(" ".join(str(p) for p in parts if p).split())
    return text or None


def _upstream_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UPSTREAM_TZ)
    return dt.astimezone(timezone.utc)


def _newest_status(record: dict) -> dict | None:
    statuses = (record.get("draft") or {}).get("billStatuses") or []
    dated = [s for s in statuses if s.get("timeStamp")]
    if not dated:
        return None
    return max(dated, key=lambda s: (datetime.fromisoformat(s["timeStamp"]), str(s.get("id"))))


def _is_draft(record: dict) -> bool:
    return not ((record.get("billType") or {}).get("code") and record.get("billNumber") is not None)


async def _fetch_upstream() -> dict[str, Any]:
    from pipeline.fetch.client import LegmtClient

    async with LegmtClient() as c:
        active = await c.get_json("/bills/v1/activeSessions/getActiveSession")
        session_id = int(active["sessionId"])
        sessions = await c.get_json("/legislators/v1/sessions")
        session = next(s for s in sessions if int(s["id"]) == session_id)
        ordinal = int(session["ordinals"])
        legislature_id = int(session["legislature"]["id"])

        records: list[dict] = []
        page = 0
        while True:
            env = await c.post_json(
                "/bills/v1/bills/search",
                json={"sessionIds": [session_id]},
                params={"limit": 1000, "offset": page},  # offset is a page index
            )
            records += env.get("content") or []
            if not env.get("content") or len(records) >= env["totalElements"]:
                break
            page += 1
        drafts = {r["draft"]["draftNumber"]: r for r in records if _is_draft(r)}

        legislators = await c.get_json("/legislators/v1/legislators")
        staff = await c.get_json("/legislators/v1/staffMembers")
        orgs = await c.get_json("/legislators/v1/organizations")
        committees: list[dict] = list(
            await c.get_json(
                "/committees/v1/standingCommittees/findBySessionId",
                params={"sessionId": session_id},
            )
        )
        for leg_id in {legislature_id, legislature_id - 1}:
            env = await c.post_json(
                "/committees/v1/nonStandingCommittees/search",
                json={"legislatureIds": [leg_id]},
                params={"limit": 500, "offset": 0},
            )
            committees += env["content"]

        # The per-LC endpoint bills.legmt.gov calls must agree with search.
        sample = random.sample(sorted(drafts), min(SPOT_CHECKS, len(drafts)))
        spot = {}
        for lc in sample:
            spot[lc] = await c.get_json(
                "/bills/v1/bills/findBySessionIdAndDraftNumber",
                params={"sessionId": session_id, "draftNumber": lc},
            )

    names = {
        "LEGISLATOR": {r["id"]: _name(r.get("firstName"), r.get("lastName")) for r in legislators},
        "AGENCY": {r["id"]: _name(r.get("name")) for r in orgs},
        "COMMITTEE": {
            r["id"]: _name(((r.get("committeeDetails") or {}).get("committeeCode") or {}).get("name"))
            for r in committees
        },
        "STAFF": {r["id"]: _name(r.get("firstName"), r.get("lastName")) for r in staff},
    }
    return {
        "session_id": session_id,
        "ordinal": ordinal,
        "drafts": drafts,
        "spot": spot,
        "names": names,
        "fetched_at": datetime.now(timezone.utc),
    }


def _expected(record: dict, names: dict) -> dict[str, Any]:
    draft = record.get("draft") or {}
    newest = _newest_status(record)
    rtype, rid = draft.get("requesterType"), draft.get("requesterId")
    table = "COMMITTEE" if (rtype or "").endswith("COMMITTEE") else rtype
    return {
        "title": draft.get("shortTitle"),
        "status": ((newest or {}).get("billStatusCode") or {}).get("name"),
        "status_date": newest["timeStamp"] if newest else None,
        "drafter": names["STAFF"].get(record.get("drafterStaffMemberId")),
        "requester_type": rtype,
        "requester_id": rid,
        "requester_name": names.get(table, {}).get(rid),
        "subjects": sorted(
            (s.get("subjectCode") or {}).get("description")
            for s in draft.get("subjects") or []
            if (s.get("subjectCode") or {}).get("description")
        ),
    }


# --- MCP side ----------------------------------------------------------------


class LocalMcp:
    """The tool payloads, from a local DB through ``mcp_server.queries``."""

    def __init__(self, db_path: Path) -> None:
        from mcp_server import queries

        self.q = queries
        self.conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row

    def call(self, name: str, **args: Any) -> dict[str, Any]:
        q, conn = self.q, self.conn
        if name == "list_sessions":
            out: dict[str, Any] = {"sessions": q.list_sessions(conn)}
        elif name == "search_drafts":
            # Same payload as the server tool: rows plus total/next_offset.
            session, offset = args.pop("session"), args.pop("offset", 0)
            drafts = q.search_drafts(
                conn, session=session, limit=args.pop("limit"), offset=offset, **args
            )
            total = q.count_drafts(conn, session=session, **args)
            end = offset + len(drafts)
            out = {
                "drafts": drafts,
                "total": total,
                "next_offset": end if drafts and end < total else None,
            }
        elif name == "whats_new":
            # Same payload as the server tool: rows plus total/next_offset.
            offset = args.pop("offset", 0)
            changes = q.whats_new(conn, offset=offset, **args)
            args.pop("limit", None)
            total = q.count_changes(conn, **args)
            end = offset + len(changes)
            out = {
                "changes": changes,
                "total": total,
                "next_offset": end if changes and end < total else None,
            }
        elif name == "facet_counts":
            out = q.facet_counts(conn, **args)
        else:  # pragma: no cover - only the four above are used
            raise ValueError(name)
        out["_meta"] = q.build_meta(conn)
        return out


class RemoteMcp:
    """The tool payloads from the deployed server over streamable HTTP."""

    def __init__(self, url: str, token: str) -> None:
        self.url, self.token = url, token

    async def _call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        headers = {"Authorization": f"Bearer {self.token}"}
        async with streamablehttp_client(self.url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(name, args)
        if result.isError:
            raise AssertionError(f"{name} failed: {result.content}")
        return json.loads(result.content[0].text)

    def call(self, name: str, **args: Any) -> dict[str, Any]:
        return asyncio.run(self._call(name, args))


def _mcp() -> LocalMcp | RemoteMcp:
    url = os.environ.get("MT_LEG_MCP_URL")
    if url:
        return RemoteMcp(url, os.environ.get("MT_LEG_MCP_TOKEN", ""))
    root = Path(__file__).resolve().parents[2]
    return LocalMcp(Path(os.environ.get("MT_LEG_DB_PATH") or root / "data/db/mt_legislation.db"))


def _all_changes(mcp, **filters: Any) -> list[dict]:
    """Every ``whats_new`` entry for the filters, paging with ``next_offset``.

    One scrape can add a new batch between two pages, which shifts every
    offset; ``total`` moving says so, and the walk starts over.
    """
    for _ in range(3):
        out: list[dict] = []
        total, offset = None, 0
        while True:
            args = {"offset": offset} if offset else {}
            page = mcp.call("whats_new", limit=1000, **filters, **args)
            assert "error" not in page, page
            assert "total" in page, (
                "the MCP server's whats_new does not page (no total): "
                "deploy the current server"
            )
            if total is None:
                total = page["total"]
            if page["total"] != total:
                break  # the feed grew mid-walk
            out.extend(page["changes"])
            if page["next_offset"] is None:
                assert len(out) == total, "paging lost rows"
                return out
            offset = page["next_offset"]
    raise AssertionError("whats_new kept changing while it was being paged")


def _all_drafts(mcp, ordinal: int) -> tuple[dict[str, dict], dict]:
    """Every draft of the session, paging with ``next_offset``."""
    out: dict[str, dict] = {}
    offset = 0
    while True:
        page = mcp.call("search_drafts", session=ordinal, limit=100, offset=offset)
        assert "error" not in page, page
        for d in page["drafts"]:
            assert d["lc_identifier"] not in out, "paging repeated a row"
            out[d["lc_identifier"]] = d
        if page["next_offset"] is None:
            assert len(out) == page["total"], "paging lost rows"
            return out, page["_meta"]
        offset = page["next_offset"]


def _actual(d: dict) -> dict[str, Any]:
    requester = d.get("requester") or {}
    return {
        "title": d["title"],
        "status": d["draft_status"],
        "status_date": d["draft_status_date"],
        "drafter": (d.get("drafter") or {}).get("name"),
        "requester_type": requester.get("type"),
        "requester_id": requester.get("id"),
        "requester_name": requester.get("name"),
        "subjects": sorted(d.get("subjects") or []),
    }


# --- the check ---------------------------------------------------------------


def _same(field: str, a: Any, b: Any) -> bool:
    if field == "status_date" and a and b:
        return datetime.fromisoformat(a) == datetime.fromisoformat(b)
    if isinstance(a, str) and isinstance(b, str):
        return " ".join(a.split()) == " ".join(b.split())
    return a == b


@pytest.fixture(scope="module")
def sides():
    upstream = asyncio.run(_fetch_upstream())
    mcp = _mcp()
    drafts, meta = _all_drafts(mcp, upstream["ordinal"])
    checked = meta.get("upstream_checked_at") or (meta.get("sessions") or {}).get(
        str(upstream["ordinal"])
    )
    return {
        "upstream": upstream,
        "mcp": mcp,
        "drafts": drafts,
        "meta": meta,
        "checked_at": datetime.fromisoformat(checked) if checked else None,
    }


def _fail_on(divergences: list[Divergence], what: str) -> None:
    hard, waiting = split(divergences, MAX_UNCONFIRMED)
    for d in waiting:
        # parity.yml turns these lines into warnings on the run.
        print(
            f"UNCONFIRMED {d.lc} {d.field}: upstream={d.upstream!r} mcp={d.mcp!r} "
            f"(first seen {d.first_seen}; fails if the next scrape does not pick it up)"
        )
    lines = [
        f"{d.lc} {d.field}: upstream={d.upstream!r} mcp={d.mcp!r}" for d in hard[:25]
    ]
    assert not hard, f"{len(hard)} {what} divergence(s):\n" + "\n".join(lines)


def test_search_endpoint_agrees_with_the_per_lc_endpoint(sides):
    up = sides["upstream"]
    names = up["names"]
    for lc, single in up["spot"].items():
        assert _expected(single, names) == _expected(up["drafts"][lc], names), lc


def test_every_draft_matches(sides):
    up, drafts, checked = sides["upstream"], sides["drafts"], sides["checked_at"]
    divergences: list[Divergence] = []

    def lagging(record: dict) -> bool:
        newest = _newest_status(record)
        return bool(
            checked and newest and _upstream_utc(newest["timeStamp"]) > checked
        )

    for lc, record in sorted(up["drafts"].items()):
        expected = _expected(record, up["names"])
        if lc not in drafts:
            divergences.append(Divergence(lc, "missing", "present", None, lagging(record)))
            continue
        actual = _actual(drafts[lc])
        for field, value in expected.items():
            if not _same(field, value, actual[field]):
                divergences.append(
                    Divergence(lc, field, value, actual[field], lagging(record))
                )
    for lc in sorted(set(drafts) - set(up["drafts"])):
        # Introduced since (the bill carries it now) or withdrawn upstream.
        divergences.append(Divergence(lc, "extra", None, "present", False))
    # Undated fields (title, subjects, drafter, requester) wait for the MCP's
    # next upstream check before they fail; see tests/parity/confirm.py.
    confirm(
        divergences,
        previous=load_previous(os.environ.get("MT_LEG_PARITY_PREVIOUS")),
        checked_at=checked,
        now=up["fetched_at"],
    )
    report = os.environ.get("MT_LEG_PARITY_REPORT")
    if report:
        write_report(report, divergences, checked_at=checked, now=up["fetched_at"])
    _fail_on(divergences, "draft")


def _requested_after(record: dict, checked: datetime | None) -> bool:
    """First status after the MCP's last look: a draft it cannot have yet."""
    stamps = [
        _upstream_utc(s["timeStamp"])
        for s in (record.get("draft") or {}).get("billStatuses") or []
        if s.get("timeStamp")
    ]
    return bool(checked and stamps and min(stamps) > checked)


def test_draft_count_matches(sides):
    up, checked = sides["upstream"], sides["checked_at"]
    sessions = sides["mcp"].call("list_sessions")["sessions"]
    row = next(s for s in sessions if s["ordinal"] == up["ordinal"])
    assert row["draft_count"] == len(sides["drafts"])
    too_new = sum(
        1
        for lc, r in up["drafts"].items()
        if lc not in sides["drafts"] and _requested_after(r, checked)
    )
    assert row["draft_count"] == len(up["drafts"]) - too_new, (
        f"MCP holds {row['draft_count']} drafts, upstream {len(up['drafts'])} "
        f"({too_new} requested after the MCP's last upstream check)"
    )


def _tally(drafts: dict[str, dict], group_by: str) -> dict[Any, int]:
    """The facet computed here from full draft rows, not by the server."""
    out: dict[Any, int] = {}
    for d in drafts.values():
        requester = d.get("requester") or {}
        values: list[Any] = {
            "subject": sorted(set(d.get("subjects") or [])) or [None],
            "status": [d["draft_status"]],
            "drafter": [(d.get("drafter") or {}).get("name")],
            "requester": [(requester.get("type"), requester.get("id"))],
            "requester_type": [requester.get("type")],
        }[group_by]
        for v in values:
            out[v] = out.get(v, 0) + 1
    return out


@pytest.mark.parametrize(
    "group_by", ["subject", "status", "drafter", "requester", "requester_type"]
)
def test_facet_counts_agree_with_the_drafts(sides, group_by):
    """The aggregate is a second query over the same rows; it must count
    what ``search_drafts`` lists."""
    drafts = sides["drafts"]
    try:
        out = sides["mcp"].call(
            "facet_counts", group_by=group_by, session=sides["upstream"]["ordinal"],
            limit=500,
        )
    except AssertionError as exc:
        if "unknown tool" in str(exc).lower():
            pytest.skip("the deployed MCP server predates facet_counts")
        raise
    assert "error" not in out, out
    if out["_meta"].get("data_git_commit") != sides["meta"].get("data_git_commit"):
        pytest.skip("a new build landed between the draft walk and this call")
    assert out["total"] == len(drafts)
    assert out["group_count"] == len(out["groups"]), "raise the limit"
    if group_by == "requester":
        actual = {
            (g["requester_type"], g["requester_id"]): g["count"] for g in out["groups"]
        }
    else:
        actual = {g["value"]: g["count"] for g in out["groups"]}
    assert actual == _tally(drafts, group_by)


def test_whats_new_has_an_event_for_every_recent_status(sides):
    """The feed regression: each draft whose current status (as the MCP holds
    it) falls in the window must have a changelog event for that very status
    entry, matched by its upstream time."""
    up, drafts = sides["upstream"], sides["drafts"]
    since = up["fetched_at"] - timedelta(days=WINDOW_DAYS)
    changes = _all_changes(
        sides["mcp"], since=since.isoformat(), session=up["ordinal"],
        change_types=DRAFT_EVENTS,
    )
    missing = [
        Divergence(lc, "whats_new", d["draft_status"], None, False)
        for lc, d in sorted(drafts.items())
        if d["draft_status_date"]
        and _upstream_utc(d["draft_status_date"]) >= since
        and not status_reported(lc, d["draft_status"], d["draft_status_date"], changes)
    ]
    _fail_on(missing, "changelog")


def test_the_diff_left_nothing_to_backfill(sides):
    """A scrape's ``draft_statuses_backfilled`` should be zero: the feed is
    complete either way, but a non-zero count means the diff is dropping
    statuses again and the reconcile step is covering for it."""
    up = sides["upstream"]
    since = up["fetched_at"] - timedelta(days=WINDOW_DAYS)
    changes = _all_changes(
        sides["mcp"], since=since.isoformat(), session=up["ordinal"],
        change_types=["draft_status_changed"],
    )
    late = late_backfills(changes, BACKFILL_CUTOFF)
    lines = [
        f"{c['bill_key']} {c['detail']['new_draft_status']!r} set {c['detail']['status_date']}, "
        f"backfilled by the scrape of {c['ts']}"
        for c in late[:25]
    ]
    assert not late, f"{len(late)} status(es) the diff missed:\n" + "\n".join(lines)


def test_mcp_checked_upstream_recently(sides):
    checked = sides["checked_at"]
    assert checked is not None, "MCP reports no upstream check and no last_scraped"
    age = sides["upstream"]["fetched_at"] - checked
    assert age <= timedelta(hours=MAX_AGE_HOURS), (
        f"MCP last confirmed upstream {age} ago (> {MAX_AGE_HOURS} h); "
        f"_meta: {sides['meta']}"
    )

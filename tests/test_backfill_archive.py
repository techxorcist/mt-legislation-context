"""Tests for the archive-plane backfill job and its pager. Fully respx-mocked;
no network. Covers:

  * page-index paging semantics of ``fetch.archive.search_bills`` (offset is a
    page number, not a row offset),
  * a first run writes only ``bills/`` (no votes/hearings/committees/legislators)
    and a correct ``sessions.json`` (plane=archive),
  * unintroduced drafts are filtered,
  * an identical re-run produces zero byte changes.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from pipeline.fetch.archive import search_bills
from pipeline.fetch.client import LegmtClient, PRIMARY_BASE
from pipeline.jobs.backfill_archive import (
    _COVERAGE,
    _merge_coverage,
    _recorded_plane,
    main,
    run_backfill,
)


def test_merge_coverage_preserves_documents_and_text():
    # A re-backfill must not drop documents/text coverage recorded by sync_documents.
    prev = {"coverage": [*_COVERAGE, "documents", "text"]}
    merged = _merge_coverage(prev)
    assert merged[: len(_COVERAGE)] == list(_COVERAGE)
    assert "documents" in merged and "text" in merged


def test_merge_coverage_no_prior_entry():
    assert _merge_coverage(None) == list(_COVERAGE)

SESSION_ID = 20231
SEARCH_URL = f"{PRIMARY_BASE}/archive/v1/bills/search"
SESSIONS_URL = f"{PRIMARY_BASE}/archive/v1/sessions"


def _bill(draft: str, bill_type: str | None, number: int | None, chapter=None) -> dict:
    return {
        "id": {"billDraftNumber": draft, "sessionId": SESSION_ID},
        "billType": bill_type,
        "billNumber": number,
        "shortTitle": f"Title for {draft}",
        "sessionLawChapterNumber": chapter,
        "subjects": [{"subject": {"code": "X", "description": "Topic"}}],
        "primarySponsorBillRoles": [{"lawEntity": {"entityIdSequence": 555}}],
        "requesters": [],
        "billActions": [
            {
                "actionType": {
                    "code": 100,
                    "description": "(H) Introduced",
                    "progressCategory": {"code": "020", "description": "Introduced"},
                },
                "code": 100,
                "committee": None,
                "date": "2023-01-05T09:00:00",
                "voteSeq": None,
                "yesVotes": None,
                "noVotes": None,
            }
        ],
    }


def _page(content: list[dict], total: int, number: int, size: int) -> dict:
    return {
        "bills": {
            "content": content,
            "totalElements": total,
            "number": number,
            "size": size,
        },
        "counts": {"billTypes": {"HB": total - 1, "NoBillType": 1}},
    }


# --- Paging semantics ----------------------------------------------------


@respx.mock
@pytest.mark.asyncio
async def test_search_bills_pages_by_page_index():
    """Two pages of 2, total 3: the pager must request offset=0 then offset=1
    (page index), NOT offset=2 (row offset)."""
    all_bills = [
        _bill("LC0001", "HB", 1),
        _bill("LC0002", "HB", 2),
        _bill("LC0003", "HB", 3),
    ]

    seen_offsets: list[int] = []

    def _responder(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        seen_offsets.append(offset)
        start = offset * limit
        chunk = all_bills[start : start + limit]
        return httpx.Response(200, json=_page(chunk, len(all_bills), offset, limit))

    respx.post(SEARCH_URL).mock(side_effect=_responder)

    async with LegmtClient() as client:
        records, total, counts = await search_bills(client, SESSION_ID, page_size=2)

    assert total == 3
    assert [r["id"]["billDraftNumber"] for r in records] == ["LC0001", "LC0002", "LC0003"]
    assert seen_offsets == [0, 1]  # page index, not [0, 2]
    assert counts["billTypes"]["HB"] == 2


@respx.mock
@pytest.mark.asyncio
async def test_search_bills_raises_on_count_mismatch():
    # Envelope claims total=5 but only ever yields one bill (then an empty
    # page): the pager must notice the shortfall and raise.
    def _responder(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        chunk = [_bill("LC0001", "HB", 1)] if offset == 0 else []
        return httpx.Response(200, json=_page(chunk, total=5, number=offset, size=10))

    respx.post(SEARCH_URL).mock(side_effect=_responder)
    async with LegmtClient() as client:
        with pytest.raises(ValueError):
            await search_bills(client, SESSION_ID)


# --- Backfill job --------------------------------------------------------


def _install(records: list[dict]) -> None:
    respx.get(SESSIONS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"sessionId": SESSION_ID, "sessionName": "68th Regular Session"}],
        )
    )
    introduced = sum(
        1 for r in records if r["billType"] and r["billNumber"] is not None
    )
    respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "bills": {
                    "content": records,
                    "totalElements": len(records),
                    "number": 0,
                    "size": 1000,
                },
                "counts": {
                    "billTypes": {
                        "HB": introduced,
                        "NoBillType": len(records) - introduced,
                    }
                },
            },
        )
    )


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@respx.mock
@pytest.mark.asyncio
async def test_first_run_writes_bills_only(tmp_path):
    records = [
        _bill("LC0001", "HB", 1, chapter=42),
        _bill("LC0002", "HB", 2),
        _bill("LC0003", None, None),  # unintroduced draft — filtered
    ]
    _install(records)

    summary = await run_backfill(session_id=SESSION_ID, data_root=tmp_path)

    raw = tmp_path / "raw" / str(SESSION_ID)
    assert (raw / "bills" / "HB-1.json").exists()
    assert (raw / "bills" / "HB-2.json").exists()
    assert list((raw / "bills").glob("*.json")).__len__() == 2
    # archive plane writes only the synthesised drafter roster besides bills
    # (#71); _bill() carries no drafters, so it is empty.
    assert json.loads((raw / "staff.json").read_text()) == []
    assert not (raw / "votes").exists()
    assert not (raw / "hearings").exists()
    assert not (raw / "committees.json").exists()
    assert not (raw / "legislators.json").exists()

    # chapter mapped as string
    hb1 = json.loads((raw / "bills" / "HB-1.json").read_text())
    assert hb1["chapter_number"] == "42"
    assert hb1["api_bill_id"] == "LC0001"

    sessions = json.loads((tmp_path / "sessions.json").read_text())
    entry = sessions[str(SESSION_ID)]
    assert entry["plane"] == "archive"
    assert entry["coverage"] == ["bills", "actions", "staff"]
    assert entry["bill_count"] == 2
    assert entry["name"] == "68th Regular Session"

    assert summary["introduced"] == 2
    assert summary["changed"] == 2
    assert summary["skipped"] == 0
    assert summary["expected_from_counts"] == 2


# --- Live-plane clobber guard --------------------------------------------


def _write_sessions(tmp_path: Path, plane: str) -> None:
    (tmp_path / "sessions.json").write_text(
        json.dumps(
            {
                str(SESSION_ID): {
                    "name": "68th Regular Session",
                    "plane": plane,
                    "coverage": ["bills", "actions", "ballots", "hearings"],
                    "last_scraped": "2026-07-05T00:00:00+00:00",
                    "bill_count": 5,
                }
            }
        ),
        encoding="utf-8",
    )


def test_recorded_plane_reads_sessions(tmp_path):
    assert _recorded_plane(tmp_path, SESSION_ID) is None  # no file yet
    _write_sessions(tmp_path, "live")
    assert _recorded_plane(tmp_path, SESSION_ID) == "live"


def test_clobber_guard_refuses_live_without_force(tmp_path):
    """A session recorded as plane 'live' must not be silently downgraded."""
    _write_sessions(tmp_path, "live")
    before = (tmp_path / "sessions.json").read_bytes()
    rc = main(["--session", str(SESSION_ID)], data_root=tmp_path)
    assert rc == 2  # nonzero, distinct from the count-mismatch exit(1)
    # Nothing written, sessions.json untouched (no network hit either).
    assert not (tmp_path / "raw").exists()
    assert (tmp_path / "sessions.json").read_bytes() == before


def test_clobber_guard_allows_archive_plane(tmp_path):
    """An already-archive session is not guarded (re-backfill is legitimate)."""
    _write_sessions(tmp_path, "archive")
    with respx.mock:
        _install([_bill("LC0001", "HB", 1)])
        rc = main(["--session", str(SESSION_ID)], data_root=tmp_path)
    assert rc == 0
    assert (tmp_path / "raw" / str(SESSION_ID) / "bills" / "HB-1.json").exists()


def test_clobber_guard_force_bypasses_live(tmp_path):
    """--force overrides the guard (parity-verification path)."""
    _write_sessions(tmp_path, "live")
    with respx.mock:
        _install([_bill("LC0001", "HB", 1)])
        rc = main(["--session", str(SESSION_ID), "--force"], data_root=tmp_path)
    assert rc == 0
    assert (tmp_path / "raw" / str(SESSION_ID) / "bills" / "HB-1.json").exists()


def test_cli_data_root_parity_invocation(tmp_path):
    """The RUNBOOK §8 parity command shape (`--session N --data-root <scratch>
    --force`) must parse and write ONLY under the scratch tree, never the repo's
    data/."""
    from pipeline.jobs.backfill_archive import DEFAULT_DATA_ROOT

    scratch = tmp_path / "parity"
    repo_sessions = DEFAULT_DATA_ROOT / "sessions.json"
    repo_before = repo_sessions.read_bytes() if repo_sessions.exists() else None
    with respx.mock:
        _install([_bill("LC0001", "HB", 1)])
        rc = main(
            [
                "--session", str(SESSION_ID),
                "--data-root", str(scratch),
                "--force",
            ]
        )
    assert rc == 0
    # Everything landed under the scratch root...
    assert (scratch / "raw" / str(SESSION_ID) / "bills" / "HB-1.json").exists()
    assert (scratch / "sessions.json").exists()
    # ...and the repo's canonical tree was not touched.
    repo_after = repo_sessions.read_bytes() if repo_sessions.exists() else None
    assert repo_after == repo_before


@respx.mock
@pytest.mark.asyncio
async def test_rerun_is_byte_identical_noop(tmp_path):
    records = [_bill("LC0001", "HB", 1), _bill("LC0002", "HB", 2)]
    _install(records)

    await run_backfill(session_id=SESSION_ID, data_root=tmp_path)
    raw = tmp_path / "raw" / str(SESSION_ID)
    before = _snapshot(raw)

    summary = await run_backfill(session_id=SESSION_ID, data_root=tmp_path)
    after = _snapshot(raw)

    assert before == after
    assert summary["changed"] == 0
    assert summary["skipped"] == 2


@respx.mock
@pytest.mark.asyncio
async def test_full_run_writes_drafter_staff_roster(tmp_path):
    """#71: the drafters inlined on archive bills become staff.json so the DB
    staff join works the same as on the live plane."""
    b1 = _bill("LC0001", "HB", 1)
    b1["drafters"] = [
        {"lawEntity": {"entityIdSequence": 14261, "firstName": "Joe", "lastName": "Kolman"}}
    ]
    b2 = _bill("LC0002", "HB", 2)
    b2["drafters"] = []
    _install([b1, b2])

    await run_backfill(session_id=SESSION_ID, data_root=tmp_path)
    raw = tmp_path / "raw" / str(SESSION_ID)
    staff = json.loads((raw / "staff.json").read_text())
    assert [(s["id"], s["display_name"]) for s in staff] == [(14261, "Joe Kolman")]
    assert json.loads((raw / "bills" / "HB-1.json").read_text())["drafter_staff_id"] == 14261
    assert json.loads((raw / "bills" / "HB-2.json").read_text())["drafter_staff_id"] is None


@respx.mock
@pytest.mark.asyncio
async def test_limited_run_does_not_write_a_partial_staff_roster(tmp_path):
    _install([_bill("LC0001", "HB", 1), _bill("LC0002", "HB", 2)])
    await run_backfill(session_id=SESSION_ID, data_root=tmp_path, limit_bills=1)
    assert not (tmp_path / "raw" / str(SESSION_ID) / "staff.json").exists()

"""Offline tests for the parity check's undated-field lag rule
(tests/parity/confirm.py). The parity suite itself needs the network."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.parity.confirm import (
    UNDATED_FIELDS,
    Divergence,
    confirm,
    late_backfills,
    load_previous,
    split,
    status_reported,
    write_report,
)

SCRAPE = datetime(2026, 11, 16, 16, 45, tzinfo=timezone.utc)  # MCP's upstream check
RUN = SCRAPE + timedelta(minutes=12)  # the parity run that first sees a retitle


def _retitle() -> Divergence:
    return Divergence(
        "LC0098",
        "title",
        "Revise laws related to geolocation data and online marketplaces",
        "Generally revise online privacy laws",
        False,
    )


def _next_run(report_path, divergences, *, checked_at, now):
    """A later run: read the previous report, classify, write the new one."""
    confirm(divergences, previous=load_previous(report_path), checked_at=checked_at, now=now)
    write_report(report_path, divergences, checked_at=checked_at, now=now)
    return split(divergences, max_unconfirmed=5)


def test_a_retitle_first_seen_after_the_scrape_waits(tmp_path):
    report = tmp_path / "state" / "report.json"
    failing, waiting = _next_run(report, [_retitle()], checked_at=SCRAPE, now=RUN)
    assert failing == []
    assert [d.lc for d in waiting] == ["LC0098"]
    assert waiting[0].first_seen == RUN.isoformat()


def test_it_fails_once_the_mcp_has_checked_upstream_since(tmp_path):
    report = tmp_path / "report.json"
    _next_run(report, [_retitle()], checked_at=SCRAPE, now=RUN)
    next_scrape = SCRAPE + timedelta(days=1)
    failing, waiting = _next_run(
        report, [_retitle()], checked_at=next_scrape, now=next_scrape + timedelta(minutes=48)
    )
    assert waiting == []
    assert [d.lc for d in failing] == ["LC0098"]
    assert failing[0].first_seen == RUN.isoformat()  # the first sighting, kept


def test_a_second_run_before_any_new_scrape_confirms_nothing(tmp_path):
    report = tmp_path / "report.json"
    _next_run(report, [_retitle()], checked_at=SCRAPE, now=RUN)
    failing, waiting = _next_run(
        report, [_retitle()], checked_at=SCRAPE, now=RUN + timedelta(minutes=10)
    )
    assert failing == []
    assert waiting[0].first_seen == RUN.isoformat()


def test_a_further_upstream_edit_starts_its_own_clock(tmp_path):
    report = tmp_path / "report.json"
    _next_run(report, [_retitle()], checked_at=SCRAPE, now=RUN)
    again = _retitle()
    again.upstream = "Revise geolocation data laws"
    next_scrape = SCRAPE + timedelta(days=1)
    later = next_scrape + timedelta(minutes=48)
    failing, waiting = _next_run(report, [again], checked_at=next_scrape, now=later)
    assert failing == []
    assert waiting[0].first_seen == later.isoformat()


@pytest.mark.parametrize("field", ["status", "status_date", "missing", "extra"])
def test_dated_and_structural_divergences_never_wait(field):
    d = Divergence("LC0001", field, "a", "b", False)
    confirm([d], previous={}, checked_at=SCRAPE, now=RUN)
    assert not d.unconfirmed and d.first_seen is None
    assert split([d], max_unconfirmed=5) == ([d], [])


def test_a_divergence_already_excused_as_lag_is_left_alone():
    d = Divergence("LC0001", "title", "a", "b", True)
    confirm([d], previous={}, checked_at=SCRAPE, now=RUN)
    assert d.lag and not d.unconfirmed and d.first_seen is None
    assert split([d], max_unconfirmed=5) == ([], [])


def test_nothing_waits_when_the_mcp_reports_no_upstream_check():
    d = _retitle()
    confirm([d], previous={}, checked_at=None, now=RUN)
    assert not d.unconfirmed
    assert split([d], max_unconfirmed=5) == ([d], [])


def test_more_than_the_cap_fails_at_once():
    """93 missing requester names (2026-11-15) must not wait a day."""
    many = [
        Divergence(f"LC{i:04d}", "requester_name", "Revenue Interim Committee", None, False)
        for i in range(6)
    ]
    confirm(many, previous={}, checked_at=SCRAPE, now=RUN)
    failing, waiting = split(many, max_unconfirmed=5)
    assert len(failing) == 6 and waiting == []
    failing, waiting = split(many[:5], max_unconfirmed=5)
    assert failing == [] and len(waiting) == 5


def test_list_and_null_values_round_trip_through_the_report(tmp_path):
    report = tmp_path / "report.json"
    subjects = Divergence("LC0002", "subjects", ["Privacy", "Taxation"], [], False)
    requester = Divergence("LC0003", "requester_name", None, "Stale Name", False)
    _next_run(report, [subjects, requester], checked_at=SCRAPE, now=RUN)
    seen = load_previous(report)
    assert len(seen) == 2 and set(seen.values()) == {RUN.isoformat()}
    next_scrape = SCRAPE + timedelta(days=1)
    failing, _ = _next_run(
        report,
        [
            Divergence("LC0002", "subjects", ["Privacy", "Taxation"], [], False),
            Divergence("LC0003", "requester_name", None, "Stale Name", False),
        ],
        checked_at=next_scrape,
        now=next_scrape + timedelta(minutes=48),
    )
    assert len(failing) == 2


@pytest.mark.parametrize(
    "content",
    [
        None,  # no file
        "",  # empty file
        "{not json",  # truncated
        "null",
        json.dumps([{"lc": "LC0001", "field": "title", "upstream": "a", "mcp": "b", "lag": False}]),  # pre-confirm list report
        json.dumps({"divergences": None}),
        json.dumps({"divergences": [None, {"lc": "LC0001", "field": "title", "upstream": "a"}]}),  # no first_seen
    ],
)
def test_an_unusable_previous_report_means_first_sighting(tmp_path, content):
    path = tmp_path / "report.json"
    if content is not None:
        path.write_text(content)
    assert load_previous(path) == {}


def test_no_previous_path_means_first_sighting():
    assert load_previous(None) == {}
    assert load_previous("") == {}


def test_the_undated_fields_are_the_ones_the_parity_check_compares_without_a_time():
    assert UNDATED_FIELDS == {
        "title", "subjects", "drafter", "requester_type", "requester_id", "requester_name",
    }


# --- whats_new: an event for the status entry itself --------------------------

HOLD = "(LC) Draft On Hold"
SECOND_HOLD = "2026-11-16T11:48:28.358261"  # Montana local; 18:48 UTC


def _change(ts: str, **detail) -> dict:
    return {"bill_key": "LC0798", "ts": ts, "change_type": "draft_status_changed", "detail": detail}


def test_an_earlier_event_of_the_same_name_does_not_report_a_second_entry():
    """What hid the gap: the first "On Hold" matched by name for the second."""
    first = _change(
        "2026-10-21T14:18:31+00:00", new_draft_status=HOLD,
        status_date="2026-10-21T08:18:31.301249", seeded=True,
    )
    assert not status_reported("LC0798", HOLD, SECOND_HOLD, [first])
    second = _change(
        "2026-11-19T12:18:00+00:00", new_draft_status=HOLD,
        status_date=SECOND_HOLD, backfilled=True,
    )
    assert status_reported("LC0798", HOLD, SECOND_HOLD, [first, second])


def test_a_request_event_reports_the_status_it_carries():
    requested = {
        "bill_key": "LC0798", "ts": "2026-11-17T12:18:00+00:00", "change_type": "draft_requested",
        "detail": {"draft_status": HOLD, "status_date": SECOND_HOLD},
    }
    assert status_reported("LC0798", HOLD, SECOND_HOLD, [requested])
    assert not status_reported("LC0799", HOLD, SECOND_HOLD, [requested])  # another LC


def test_an_event_without_status_date_matches_by_name_only_after_the_status():
    """Entries from before diffs recorded status_date."""
    before = _change("2026-11-16T12:18:00+00:00", new_draft_status=HOLD)  # 6.5 h too early
    after = _change("2026-11-17T12:18:00+00:00", new_draft_status=HOLD)
    other = _change("2026-11-17T12:18:00+00:00", new_draft_status="(LC) Draft in Edit")
    assert not status_reported("LC0798", HOLD, SECOND_HOLD, [before, other])
    assert status_reported("LC0798", HOLD, SECOND_HOLD, [after])


def test_only_a_backfill_of_a_status_set_after_the_cutoff_is_a_diff_miss():
    cutoff = datetime(2026, 11, 17, 12, 18, 30, tzinfo=timezone.utc)
    backlog = _change("2026-11-19T12:18:00+00:00", new_draft_status=HOLD,
                      status_date=SECOND_HOLD, backfilled=True)
    diffed = _change("2026-11-20T12:18:00+00:00", new_draft_status=HOLD,
                     status_date="2026-11-19T09:00:00")
    undated = _change("2026-11-14T12:18:00+00:00", new_draft_status=HOLD)
    missed = _change("2026-11-20T12:18:00+00:00", new_draft_status=HOLD,
                     status_date="2026-11-19T09:00:00", backfilled=True)
    assert late_backfills([backlog, diffed, undated], cutoff) == []
    assert late_backfills([backlog, diffed, undated, missed], cutoff) == [missed]

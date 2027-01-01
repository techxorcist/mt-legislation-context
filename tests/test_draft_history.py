"""Draft changelog events: title/subject diffs, the history replay, and the
upstream-time conversion they rely on."""

from __future__ import annotations

from datetime import datetime

import pytest

from pipeline.derive.changelog import (
    diff_drafts,
    read_entries,
    reconcile_draft_statuses,
    seed_draft_history,
    upstream_to_utc,
)
from pipeline.normalize.schema import CanonicalAction, CanonicalDraft

TS = "2026-10-27T12:17:05+00:00"


def _draft(lc: str, title: str, statuses: list[tuple[str, str]], **kw) -> CanonicalDraft:
    actions = [
        CanonicalAction(id=i, date=date, description=desc, code=str(i))
        for i, (date, desc) in enumerate(statuses, 1)
    ]
    newest = max(actions, key=lambda a: a.date) if actions else None
    return CanonicalDraft(
        lc_identifier=lc,
        session_ordinal=20271,
        api_bill_id=int(lc[2:]),
        title=title,
        draft_status=newest.description if newest else None,
        draft_status_date=newest.date if newest else None,
        actions=actions,
        **kw,
    )


@pytest.mark.parametrize(
    "local,utc",
    [
        ("2026-10-26T06:32:11.490657", "2026-10-26T12:32:11.490657+00:00"),  # MDT, UTC-6
        ("2026-12-15T09:00:00", "2026-12-15T16:00:00+00:00"),  # MST, UTC-7
        ("2026-11-01T01:30:00", "2026-11-01T07:30:00+00:00"),  # ambiguous hour: first (MDT)
        (None, None),
    ],
)
def test_upstream_to_utc_handles_daylight_time(local, utc):
    assert upstream_to_utc(local) == utc


def test_upstream_to_utc_keeps_an_explicit_offset():
    assert upstream_to_utc("2026-10-26T12:00:00+00:00") == "2026-10-26T12:00:00+00:00"
    assert upstream_to_utc(datetime(2026, 10, 26, 6, 0)) == "2026-10-26T12:00:00+00:00"


def test_retitle_and_new_subjects_are_events():
    """LC0594's case: retitled without a status change."""
    before = _draft(
        "LC0594", "Add eagles to predator list",
        [("2026-09-30T07:10:22", "(LC) Drafter Assigned")], subjects=["Livestock"],
    )
    after = before.model_copy(update={
        "title": "Adding predators to list allowed for mitigation",
        "subjects": ["Livestock", "Agriculture"],
    })
    entries = diff_drafts(
        [before.to_json_dict()], [after], [], session_ordinal=20271, ts=TS
    )
    assert [(e.bill_key, e.change_type) for e in entries] == [
        ("LC0594", "draft_title_changed"),
        ("LC0594", "draft_subjects_changed"),
    ]
    assert entries[0].detail == {
        "old_title": "Add eagles to predator list",
        "new_title": "Adding predators to list allowed for mitigation",
    }
    assert entries[1].detail["new_subjects"] == ["Livestock", "Agriculture"]
    assert all(e.ts == TS for e in entries)


# --- draft_drafter_changed -------------------------------------------------

_STAFF = {24: "Julianne Burkhardt", 1295: "Julianne Burkhardt", 1263: "Abbie Cziok"}


def _drafter_events(old_id, new_id, staff_names=_STAFF):
    before = _draft(
        "LC0779", "Generally revise criminal justice laws",
        [("2026-11-18T17:20:11", "(LC) Draft Taken Off Hold")],
        drafter_staff_id=old_id,
    )
    after = before.model_copy(update={"drafter_staff_id": new_id})
    return diff_drafts(
        [before.to_json_dict()], [after], [],
        session_ordinal=20271, ts=TS, staff_names=staff_names,
    )


def test_reassigned_drafter_is_an_event():
    """LC0779's case (2026-12-20): moved to another drafter with no status
    entry, so nothing else in the feed would say so."""
    [entry] = _drafter_events(24, 1263)
    assert (entry.bill_key, entry.change_type, entry.ts) == (
        "LC0779", "draft_drafter_changed", TS,
    )
    assert entry.summary == "LC0779 drafter: Julianne Burkhardt → Abbie Cziok"
    assert entry.detail == {
        "old_drafter_staff_id": 24,
        "new_drafter_staff_id": 1263,
        "old_drafter": "Julianne Burkhardt",
        "new_drafter": "Abbie Cziok",
        "title": "Generally revise criminal justice laws",
    }


def test_drafter_removed_is_an_event():
    [entry] = _drafter_events(24, None)
    assert entry.summary == "LC0779 drafter: Julianne Burkhardt → none"
    assert entry.detail["new_drafter_staff_id"] is None


def test_first_drafter_assignment_is_left_to_the_status_event():
    assert _drafter_events(None, 1263) == []


def test_unchanged_drafter_is_not_an_event():
    assert _drafter_events(24, 24) == []


def test_same_person_under_a_new_staff_id_is_not_an_event():
    """Upstream re-registers staff under new ids (24 and 1295 are one
    attorney); that is not a reassignment."""
    assert _drafter_events(24, 1295) == []


def test_drafter_event_without_a_staff_table_carries_ids():
    [entry] = _drafter_events(24, 1263, staff_names=None)
    assert entry.summary == "LC0779 drafter: staff 24 → staff 1263"
    assert entry.detail["old_drafter"] is None and entry.detail["new_drafter"] is None
    # Without names a re-registered id cannot be told from a reassignment.
    assert len(_drafter_events(24, 1295, staff_names={})) == 1


def test_snapshot_from_before_drafters_were_kept_emits_nothing():
    before = _draft("LC0779", "t", [("2026-11-18T17:20:11", "(LC) Draft Taken Off Hold")])
    snapshot = before.to_json_dict()
    snapshot.pop("drafter_staff_id", None)
    after = before.model_copy(update={"drafter_staff_id": 1263})
    assert diff_drafts([snapshot], [after], [], session_ordinal=20271, ts=TS) == []


def test_status_change_carries_the_upstream_time_and_title():
    """LC0466's case: the event is stamped at scrape time (what a poller
    needs) and carries the upstream status time beside it."""
    before = _draft("LC0466", "Create grant program",
                    [("2026-10-24T08:27:21", "(LC) Draft in Final Drafter Review")])
    after = _draft("LC0466", "Create grant program", [
        ("2026-10-24T08:27:21", "(LC) Draft in Final Drafter Review"),
        ("2026-10-26T06:32:11", "(LC) Draft in Assembly"),
    ])
    [entry] = diff_drafts([before.to_json_dict()], [after], [], session_ordinal=20271, ts=TS)
    assert entry.change_type == "draft_status_changed"
    assert entry.ts == TS
    assert entry.detail == {
        "old_draft_status": "(LC) Draft in Final Drafter Review",
        "new_draft_status": "(LC) Draft in Assembly",
        "status_date": "2026-10-26T06:32:11",
        "title": "Create grant program",
    }


def _status_events(before: CanonicalDraft, after: CanonicalDraft) -> list[tuple]:
    entries = diff_drafts([before.to_json_dict()], [after], [], session_ordinal=20271, ts=TS)
    assert all(e.change_type == "draft_status_changed" and e.ts == TS for e in entries)
    return [
        (e.detail["old_draft_status"], e.detail["new_draft_status"], e.detail["status_date"])
        for e in entries
    ]


def test_a_status_entered_a_second_time_is_an_event():
    """LC0798's case: a second "Draft On Hold" entry, same name, later date."""
    held = [("2026-10-21T08:18:30", "(LC) Drafter Assigned"),
            ("2026-10-21T08:18:31", "(LC) Draft On Hold")]
    before = _draft("LC0798", "Generally revise healthcare laws", held)
    after = _draft("LC0798", "Generally revise healthcare laws",
                   held + [("2026-11-16T11:48:28", "(LC) Draft On Hold")])
    assert _status_events(before, after) == [
        ("(LC) Draft On Hold", "(LC) Draft On Hold", "2026-11-16T11:48:28"),
    ]


def test_every_status_passed_through_between_scrapes_is_an_event():
    """LC0657's case: out to legal review and back in one day."""
    first = [("2026-09-30T08:27:49", "(LC) Drafter Assigned")]
    before = _draft("LC0657", "Sunset the subsequent injury fund", first)
    after = _draft("LC0657", "Sunset the subsequent injury fund", first + [
        ("2026-11-16T10:39:04", "(LC) Draft in Legal Review"),
        ("2026-11-16T11:11:04", "(LC) Drafter Assigned"),
    ])
    assert _status_events(before, after) == [
        ("(LC) Drafter Assigned", "(LC) Draft in Legal Review", "2026-11-16T10:39:04"),
        ("(LC) Draft in Legal Review", "(LC) Drafter Assigned", "2026-11-16T11:11:04"),
    ]


def test_a_backdated_status_names_the_status_before_it_in_time():
    before = _draft("LC0002", "Backdated", [
        ("2026-10-01T08:00:00", "(LC) Drafter Assigned"),
        ("2026-10-10T08:00:00", "(LC) Draft in Edit"),
    ])
    after = before.model_copy(update={"actions": before.actions + [
        CanonicalAction(id=99, date="2026-10-05T08:00:00",
                        description="(LC) Draft in Legal Review", code="12"),
    ]})
    assert _status_events(before, after) == [
        ("(LC) Drafter Assigned", "(LC) Draft in Legal Review", "2026-10-05T08:00:00"),
    ]


def test_status_ids_compare_as_strings():
    # The committed snapshot is JSON; an id that is 7 there and "7" now is the same entry.
    d = _draft("LC0003", "Ids", [("2026-10-01T08:00:00", "(LC) Drafter Assigned")])
    snapshot = d.to_json_dict()
    snapshot["actions"][0]["id"] = str(snapshot["actions"][0]["id"])
    assert diff_drafts([snapshot], [d], [], session_ordinal=20271, ts=TS) == []


@pytest.mark.parametrize("old_actions", [None, [], "absent"])
def test_a_snapshot_without_a_status_list_falls_back_to_the_status_name(old_actions):
    after = _draft("LC0004", "Old snapshot", [
        ("2026-10-01T08:00:00", "(LC) Drafter Assigned"),
        ("2026-10-02T08:00:00", "(LC) Draft in Edit"),
    ])
    snapshot = after.to_json_dict()
    snapshot["draft_status"] = "(LC) Drafter Assigned"
    if old_actions == "absent":
        del snapshot["actions"]
    else:
        snapshot["actions"] = old_actions
    [entry] = diff_drafts([snapshot], [after], [], session_ordinal=20271, ts=TS)
    assert entry.detail["old_draft_status"] == "(LC) Drafter Assigned"
    assert entry.detail["new_draft_status"] == "(LC) Draft in Edit"
    assert entry.detail["status_date"] == "2026-10-02T08:00:00"

    # ...and says nothing when the name did not move either.
    snapshot["draft_status"] = "(LC) Draft in Edit"
    assert diff_drafts([snapshot], [after], [], session_ordinal=20271, ts=TS) == []


def test_a_draft_listed_before_its_first_status_reports_every_status_it_gains():
    """LC1992's case: requested with no status, then five statuses by the next look."""
    statuses = [
        ("2026-11-21T08:09:53", "(LC) Drafter Assigned"),
        ("2026-11-21T08:09:54", "(LC) Draft On Hold"),
        ("2026-11-23T16:44:48", "(LC) Draft Taken Off Hold"),
        ("2026-11-23T16:45:06", "(LC) Draft Taken Off Hold"),
        ("2026-11-23T16:45:13", "(LC) Draft Taken Off Hold"),
    ]
    before = _draft("LC1992", "Revise rural physician incentive program payments", [])
    assert before.to_json_dict()["actions"] == []
    after = _draft("LC1992", "Revise rural physician incentive program payments", statuses)
    assert _status_events(before, after) == [
        (None, "(LC) Drafter Assigned", "2026-11-21T08:09:53"),
        ("(LC) Drafter Assigned", "(LC) Draft On Hold", "2026-11-21T08:09:54"),
        ("(LC) Draft On Hold", "(LC) Draft Taken Off Hold", "2026-11-23T16:44:48"),
        ("(LC) Draft Taken Off Hold", "(LC) Draft Taken Off Hold", "2026-11-23T16:45:06"),
        ("(LC) Draft Taken Off Hold", "(LC) Draft Taken Off Hold", "2026-11-23T16:45:13"),
    ]


def test_a_status_deleted_upstream_is_still_reported():
    before = _draft("LC0005", "Reverted", [
        ("2026-10-01T08:00:00", "(LC) Drafter Assigned"),
        ("2026-10-02T08:00:00", "(LC) Draft On Hold"),
    ])
    after = _draft("LC0005", "Reverted", [("2026-10-01T08:00:00", "(LC) Drafter Assigned")])
    assert _status_events(before, after) == [
        ("(LC) Draft On Hold", "(LC) Drafter Assigned", "2026-10-01T08:00:00"),
    ]


def test_unchanged_draft_emits_nothing():
    d = _draft("LC0001", "Same", [("2026-09-01T08:00:00", "(LC) Drafter Assigned")],
               subjects=["Courts"])
    assert diff_drafts([d.to_json_dict()], [d], [], session_ordinal=20271, ts=TS) == []


def test_seed_replays_each_status_in_time_order_at_upstream_time():
    # Upstream array order is not chronological; the replay sorts.
    d = _draft("LC0810", "Repealing the right to compute act", [
        ("2026-10-24T09:00:00", "(LC) Draft in Legal Review"),
        ("2026-10-23T06:39:44", "(LC) Drafter Assigned"),
    ])
    other = _draft("LC0001", "Earlier", [("2026-09-01T08:00:00", "(LC) Drafter Assigned")])
    entries = seed_draft_history([d, other], session_ordinal=20271)
    assert [(e.ts, e.bill_key, e.change_type) for e in entries] == [
        ("2026-09-01T14:00:00+00:00", "LC0001", "draft_requested"),
        ("2026-10-23T12:39:44+00:00", "LC0810", "draft_requested"),
        ("2026-10-24T15:00:00+00:00", "LC0810", "draft_status_changed"),
    ]
    assert entries[1].detail == {
        "draft_status": "(LC) Drafter Assigned",
        "status_date": "2026-10-23T06:39:44",
        "title": "Repealing the right to compute act",
        "seeded": True,
    }
    assert entries[2].summary == "(LC) Drafter Assigned → (LC) Draft in Legal Review"
    assert entries[2].detail["old_draft_status"] == "(LC) Drafter Assigned"


def test_seed_skips_undated_statuses_and_empty_drafts():
    d = _draft("LC0002", "No history", [])
    assert seed_draft_history([d], session_ordinal=20271) == []


LC0466 = [
    ("2026-10-20T08:00:00", "(LC) Drafter Assigned"),
    ("2026-10-24T08:27:21", "(LC) Draft in Final Drafter Review"),
    ("2026-10-26T06:32:11", "(LC) Draft in Assembly"),
]


def _logged(change_type: str, **detail) -> dict:
    return {"ts": TS, "bill_key": "LC0466", "change_type": change_type, "detail": detail}


def _seeded_statuses(entries) -> list[str]:
    return [e.detail.get("new_draft_status") or e.detail["draft_status"] for e in entries]


def test_seed_stops_at_the_old_status_of_a_diff_without_status_date():
    """A diff written before seeding shipped (main's shape): cut at the status
    the scraper knew, so the logged move is not replayed."""
    d = _draft("LC0466", "Create grant program", LC0466)
    logged = [_logged(
        "draft_status_changed",
        old_draft_status="(LC) Draft in Final Drafter Review",
        new_draft_status="(LC) Draft in Assembly",
    )]
    entries = seed_draft_history([d], session_ordinal=20271, logged=logged)
    assert _seeded_statuses(entries) == [
        "(LC) Drafter Assigned",
        "(LC) Draft in Final Drafter Review",
    ]


def test_seed_cuts_by_status_date_when_the_diff_has_one():
    # Two moves between scrapes: the diff saw only the newest, so the
    # in-between status is still replayed.
    d = _draft("LC0466", "Create grant program", LC0466)
    logged = [_logged(
        "draft_status_changed",
        old_draft_status="(LC) Drafter Assigned",
        new_draft_status="(LC) Draft in Assembly",
        status_date="2026-10-26T06:32:11",
    )]
    entries = seed_draft_history([d], session_ordinal=20271, logged=logged)
    assert _seeded_statuses(entries) == [
        "(LC) Drafter Assigned",
        "(LC) Draft in Final Drafter Review",
    ]


def test_seed_uses_the_earliest_diff_and_its_first_matching_status():
    # The draft went back to legal review later; the earliest diff decides,
    # and the first "Legal Review" is the cut, so no logged move repeats.
    d = _draft("LC0466", "Create grant program", [
        ("2026-10-01T08:00:00", "(LC) Draft in Legal Review"),
        ("2026-10-05T08:00:00", "(LC) Draft in Edit"),
        ("2026-10-09T08:00:00", "(LC) Draft in Legal Review"),
    ])
    early = _logged("draft_status_changed", old_draft_status="(LC) Draft in Legal Review",
                    new_draft_status="(LC) Draft in Edit")
    late = {**_logged("draft_status_changed", old_draft_status="(LC) Draft in Edit",
                      new_draft_status="(LC) Draft in Legal Review"),
            "ts": "2026-10-28T12:17:05+00:00"}
    entries = seed_draft_history([d], session_ordinal=20271, logged=[late, early])
    assert _seeded_statuses(entries) == ["(LC) Draft in Legal Review"]


def test_seed_skips_an_lc_whose_request_was_diffed_or_whose_status_is_unknown():
    requested = _draft("LC0466", "Create grant program", LC0466)
    unknown = _draft("LC0467", "Other", LC0466)
    logged = [
        _logged("draft_requested", draft_status="(LC) Draft in Assembly"),
        {**_logged("draft_status_changed", old_draft_status="(LC) Not in history",
                   new_draft_status="(LC) Draft in Assembly"), "bill_key": "LC0467"},
    ]
    assert seed_draft_history([requested, unknown], session_ordinal=20271, logged=logged) == []


def test_seed_ignores_seeded_and_non_status_entries_in_the_log():
    d = _draft("LC0466", "Create grant program", LC0466)
    logged = [
        _logged("draft_status_changed", old_draft_status="(LC) Drafter Assigned",
                new_draft_status="(LC) Draft in Assembly", seeded=True),
        _logged("draft_title_changed", old_title="Old", new_title="Create grant program"),
        {"ts": TS, "bill_key": "LC0466", "change_type": "draft_removed"},  # no detail key
    ]
    entries = seed_draft_history([d], session_ordinal=20271, logged=logged)
    assert len(entries) == 3


# --- reconcile: every dated status has an event --------------------------------

SCRAPE_TS = "2026-11-19T12:18:00+00:00"
HELD = [("2026-10-21T08:18:30", "(LC) Drafter Assigned"),
        ("2026-10-21T08:18:31", "(LC) Draft On Hold"),
        ("2026-11-16T11:48:28", "(LC) Draft On Hold")]


def _event(lc: str, change_type: str, ts: str, **detail) -> dict:
    return {"bill_key": lc, "change_type": change_type, "ts": ts, "detail": detail}


def _reconciled(draft: CanonicalDraft, logged: list[dict]) -> list[tuple]:
    entries = reconcile_draft_statuses([draft], logged, session_ordinal=20271, ts=SCRAPE_TS)
    assert all(
        e.change_type == "draft_status_changed" and e.ts == SCRAPE_TS and e.detail["backfilled"]
        for e in entries
    )
    return [
        (e.detail["old_draft_status"], e.detail["new_draft_status"], e.detail["status_date"])
        for e in entries
    ]


def test_reconcile_reports_a_status_already_in_the_snapshot_once():
    """LC0798 as it stood on 2026-11-18: the second "On Hold" was in
    drafts.json but never logged, so no snapshot diff could report it."""
    draft = _draft("LC0798", "Generally revise healthcare laws", HELD)
    logged = [e.to_json_dict() for e in seed_draft_history([_draft("LC0798", "t", HELD[:2])],
                                                           session_ordinal=20271)]
    entries = reconcile_draft_statuses([draft], logged, session_ordinal=20271, ts=SCRAPE_TS)
    assert [(e.summary, e.detail) for e in entries] == [(
        "(LC) Draft On Hold → (LC) Draft On Hold",
        {
            "old_draft_status": "(LC) Draft On Hold",
            "new_draft_status": "(LC) Draft On Hold",
            "status_date": "2026-11-16T11:48:28",
            "title": "Generally revise healthcare laws",
            "backfilled": True,
        },
    )]
    # Its own output accounts for the status: a second run reports nothing.
    logged += [e.to_json_dict() for e in entries]
    assert _reconciled(draft, logged) == []


def test_reconcile_adds_nothing_to_what_a_diff_just_logged():
    before = _draft("LC0798", "t", HELD[:2])
    after = _draft("LC0798", "t", HELD)
    logged = [e.to_json_dict() for e in seed_draft_history([before], session_ordinal=20271)]
    logged += [
        e.to_json_dict()
        for e in diff_drafts([before.to_json_dict()], [after], [], session_ordinal=20271, ts=TS)
    ]
    assert _reconciled(after, logged) == []


def test_a_diffed_request_accounts_for_every_status_the_draft_then_had():
    """A draft first seen with two statuses is one draft_requested, not a
    request plus a backfilled move."""
    draft = _draft("LC0798", "t", HELD)
    dated = _event("LC0798", "draft_requested", "2026-10-22T12:18:00+00:00",
                   draft_status="(LC) Draft On Hold", status_date="2026-10-21T08:18:31")
    undated = _event("LC0798", "draft_requested", "2026-10-22T12:18:00+00:00",
                     draft_status="(LC) Draft On Hold")
    expected = [("(LC) Draft On Hold", "(LC) Draft On Hold", "2026-11-16T11:48:28")]
    assert _reconciled(draft, [dated]) == expected
    assert _reconciled(draft, [undated]) == expected


def test_an_event_without_status_date_accounts_for_the_newest_status_of_its_name():
    """LC0707: two "Drafter Assigned" entries three days apart; the diff of
    11-10 (no status_date then) reported the first of them."""
    draft = _draft("LC0707", "Revise electric vehicle fees", [
        ("2026-10-16T05:33:45", "(LC) Drafter Assigned"),
        ("2026-11-05T10:23:56", "(LC) Draft in Edit"),
        ("2026-11-09T10:12:31", "(LC) Drafter Assigned"),
        ("2026-11-12T13:57:10", "(LC) Drafter Assigned"),
    ])
    logged = [
        _event("LC0707", "draft_requested", "2026-10-16T11:33:45+00:00", seeded=True,
               draft_status="(LC) Drafter Assigned", status_date="2026-10-16T05:33:45"),
        _event("LC0707", "draft_status_changed", "2026-11-06T12:19:03+00:00",
               new_draft_status="(LC) Draft in Edit"),
        _event("LC0707", "draft_status_changed", "2026-11-10T12:18:33+00:00",
               new_draft_status="(LC) Drafter Assigned"),
    ]
    assert _reconciled(draft, logged) == [
        ("(LC) Drafter Assigned", "(LC) Drafter Assigned", "2026-11-12T13:57:10"),
    ]


def test_reconcile_fills_holes_not_the_history_before_the_first_logged_status():
    """A draft the scrape began tracking mid-life (a session first scraped
    after introductions, so never seeded): its first diffed move must not
    drag the untracked statuses before it into the feed."""
    draft = _draft("LC0798", "t", HELD + [("2026-11-17T09:00:00", "(LC) Draft Taken Off Hold"),
                                          ("2026-11-18T09:00:00", "(LC) Draft in Edit")])
    first_diffed = _event("LC0798", "draft_status_changed", "2026-11-17T12:18:00+00:00",
                          new_draft_status="(LC) Draft On Hold", status_date="2026-11-16T11:48:28")
    assert _reconciled(draft, [first_diffed]) == [
        ("(LC) Draft On Hold", "(LC) Draft Taken Off Hold", "2026-11-17T09:00:00"),
        ("(LC) Draft Taken Off Hold", "(LC) Draft in Edit", "2026-11-18T09:00:00"),
    ]


def test_reconcile_leaves_an_lc_with_no_logged_event_alone():
    """The no-flood rule: a first snapshot's drafts are the replay's job."""
    draft = _draft("LC0798", "t", HELD)
    other = _event("LC0001", "draft_requested", SCRAPE_TS, draft_status="x")
    retitle = _event("LC0798", "draft_title_changed", SCRAPE_TS, old_title="a", new_title="t")
    assert _reconciled(draft, [other, retitle]) == []


def test_read_entries_tolerates_a_missing_file_and_blank_lines(tmp_path):
    assert read_entries(tmp_path / "nope.jsonl") == []
    path = tmp_path / "c.jsonl"
    path.write_text('{"a": 1}\n\n{"a": 2}\n')
    assert read_entries(path) == [{"a": 1}, {"a": 2}]

"""Unit tests for pipeline.derive.changelog: one per change_type + append."""

from __future__ import annotations

import json

from pipeline.derive.changelog import ChangeEntry, append_entries, diff_bill
from pipeline.normalize.schema import (
    CanonicalAction,
    CanonicalBallot,
    CanonicalBill,
    CanonicalHearing,
    CanonicalVote,
)

TS = "2026-07-05T12:00:00+00:00"


def _bill(key="HB 1", actions=None, title="An act") -> CanonicalBill:
    return CanonicalBill(
        key=key,
        bill_type=key.split()[0],
        bill_number=int(key.split()[1]),
        session_ordinal=20251,
        api_bill_id=101,
        lc_identifier="LC0001",
        title=title,
        actions=actions or [],
    )


def _action(id_, desc="Introduced") -> CanonicalAction:
    return CanonicalAction(
        id=id_, date="2025-01-01T00:00:00", description=desc, code="1"
    )


def _vote(id_, source="floor", motion="Third Reading", ballots=None) -> CanonicalVote:
    return CanonicalVote(
        id=id_,
        bill_key="HB 1",
        session_ordinal=20251,
        motion=motion,
        date="2025-02-01T00:00:00",
        source=source,
        ballots=ballots or [],
    )


def _hearing(id_, name="Approps") -> CanonicalHearing:
    return CanonicalHearing(
        id=id_,
        bill_key="HB 1",
        session_ordinal=20251,
        committee_id=40,
        committee_name=name,
        date="2025-01-15T08:00:00",
    )


def test_bill_introduced_only_when_old_is_none():
    new = _bill(actions=[_action(1)])
    entries = diff_bill(None, new, [], [], [], [], None, None, ts=TS)
    types = [e.change_type for e in entries]
    assert "bill_introduced" in types
    intro = next(e for e in entries if e.change_type == "bill_introduced")
    assert intro.summary == "HB 1: An act"
    assert intro.ts == TS
    assert intro.session_ordinal == 20251


def test_no_bill_introduced_for_existing_bill():
    # old exists (already committed) -> NO bill_introduced, only genuine diffs.
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1), _action(2, "Second Reading Passed")])
    entries = diff_bill(old, new, [], [], [], [], None, None, ts=TS)
    types = [e.change_type for e in entries]
    assert "bill_introduced" not in types
    assert types == ["action_added"]
    assert entries[0].summary == "Second Reading Passed"
    assert entries[0].detail["action_id"] == "2"


def test_action_added_for_each_new_action():
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1), _action(2, "A"), _action(3, "B")])
    entries = diff_bill(old, new, [], [], [], [], None, None, ts=TS)
    added = [e for e in entries if e.change_type == "action_added"]
    assert [e.summary for e in added] == ["A", "B"]


def test_vote_recorded_with_tally():
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1)])
    ballots = [
        CanonicalBallot(legislator_id=1, vote="YES"),
        CanonicalBallot(legislator_id=2, vote="YES"),
        CanonicalBallot(legislator_id=3, vote="NO"),
    ]
    new_vote = _vote(5, motion="Third Reading", ballots=ballots)
    entries = diff_bill(old, new, [], [new_vote], [], [], None, None, ts=TS)
    votes = [e for e in entries if e.change_type == "vote_recorded"]
    assert len(votes) == 1
    assert votes[0].summary == "Third Reading: 2-1"
    assert votes[0].detail["source"] == "floor"


def test_vote_recorded_tally_counts_proxy_and_excused_variants():
    """Three 2025 Senate committee roll calls came back on 2026-10-14 with
    YES_BY_PROXY / NO_BY_PROXY ballots; the summary must count them with
    their side, as the derived vote does. Unknown and empty values count as
    neither."""
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1)])
    ballots = [
        CanonicalBallot(legislator_id=1, vote="YES"),
        CanonicalBallot(legislator_id=2, vote="YES_BY_PROXY"),
        CanonicalBallot(legislator_id=3, vote="yes_excused"),
        CanonicalBallot(legislator_id=4, vote="NO_BY_PROXY"),
        CanonicalBallot(legislator_id=5, vote="NO_VOTE"),
        CanonicalBallot(legislator_id=6, vote="ABSENT"),
        CanonicalBallot(legislator_id=7, vote=""),
        CanonicalBallot(legislator_id=8, vote="MAYBE"),
    ]
    new_vote = _vote(5, motion="do_pass", ballots=ballots)
    entries = diff_bill(old, new, [], [new_vote], [], [], None, None, ts=TS)
    (vote,) = [e for e in entries if e.change_type == "vote_recorded"]
    assert vote.summary == "do_pass: 3-2"


def test_vote_dedup_by_source_namespace():
    # Same numeric id but different source is a DIFFERENT vote.
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1)])
    old_votes = [{"id": 5, "source": "floor"}]
    new_votes = [_vote(5, source="floor"), _vote(5, source="committee")]
    entries = diff_bill(old, new, old_votes, new_votes, [], [], None, None, ts=TS)
    votes = [e for e in entries if e.change_type == "vote_recorded"]
    assert len(votes) == 1
    assert votes[0].detail["source"] == "committee"


def test_status_changed():
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1)])
    old_status = {"status_key": "k1", "label": "In committee"}
    new_status = {"status_key": "k2", "label": "Passed second reading vote"}
    entries = diff_bill(
        old, new, [], [], [], [], old_status, new_status, ts=TS
    )
    changed = [e for e in entries if e.change_type == "status_changed"]
    assert len(changed) == 1
    assert changed[0].summary == "In committee → Passed second reading vote"


def test_status_changed_summary_falls_back_to_key_when_label_empty():
    # MTFP leaves Probably Dead and Became Law without a short label; the
    # summary must still name the status rather than print "None".
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1)])
    old_status = {"status_key": "In First House Committee--Tabled", "label": "Tabled in committee"}
    new_status = {"status_key": "Probably Dead", "label": ""}
    entries = diff_bill(old, new, [], [], [], [], old_status, new_status, ts=TS)
    (changed,) = [e for e in entries if e.change_type == "status_changed"]
    assert changed.summary == "Tabled in committee → Probably Dead"
    assert changed.detail["new_label"] == ""
    assert changed.detail["new_status_key"] == "Probably Dead"


def test_status_changed_detects_key_change_under_same_label():
    # "In committee" labels both houses' nontabled keys; moving between them
    # is a real status change. Probably Dead and Became Law share the empty
    # label, so a label compare would miss that move too.
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1)])
    for old_status, new_status, summary in [
        (
            {"status_key": "In First House Committee--Nontabled", "label": "In committee"},
            {"status_key": "In Second House Committee--Nontabled", "label": "In committee"},
            "In committee → In committee",
        ),
        (
            {"status_key": "Probably Dead", "label": ""},
            {"status_key": "Became Law", "label": ""},
            "Probably Dead → Became Law",
        ),
    ]:
        entries = diff_bill(old, new, [], [], [], [], old_status, new_status, ts=TS)
        (changed,) = [e for e in entries if e.change_type == "status_changed"]
        assert changed.summary == summary
        assert changed.detail["old_status_key"] == old_status["status_key"]


def test_status_unchanged_emits_nothing():
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1)])
    status = {"status_key": "k1", "label": "In committee"}
    entries = diff_bill(old, new, [], [], [], [], status, status, ts=TS)
    assert [e for e in entries if e.change_type == "status_changed"] == []


def test_hearing_scheduled():
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(actions=[_action(1)])
    old_hearings = [{"id": 100}]
    new_hearings = [_hearing(100), _hearing(200, "Judiciary")]
    entries = diff_bill(
        old, new, [], [], old_hearings, new_hearings, None, None, ts=TS
    )
    hearings = [e for e in entries if e.change_type == "hearing_scheduled"]
    assert len(hearings) == 1
    assert hearings[0].detail["hearing_id"] == "200"


def test_append_entries_jsonl(tmp_path):
    path = tmp_path / "changelog" / "20251.jsonl"
    e1 = ChangeEntry(TS, 20251, "HB 1", "action_added", "A", {"x": 1})
    e2 = ChangeEntry(TS, 20251, "HB 2", "bill_introduced", "B", {})
    n = append_entries(path, [e1, e2])
    assert n == 2
    # append again -> file grows, previous lines intact
    append_entries(path, [e1])
    lines = path.read_text().splitlines()
    assert len(lines) == 3
    first = json.loads(lines[0])
    assert first["change_type"] == "action_added"
    assert set(first.keys()) == {
        "ts",
        "session_ordinal",
        "bill_key",
        "change_type",
        "summary",
        "detail",
    }


def test_append_entries_empty_is_noop(tmp_path):
    path = tmp_path / "changelog" / "20251.jsonl"
    assert append_entries(path, []) == 0
    assert not path.exists()


def test_number_moved_to_another_lc_is_introduced_again():
    """2027 HB 200 was LC0461 on Dec 17 and LC1235 on Dec 24. The LC's draft
    leaves drafts.json, so this entry is the only trace of where it went."""
    old = _bill(actions=[_action(1)]).to_json_dict()
    new = _bill(title="Another act", actions=[_action(9)]).model_copy(
        update={"api_bill_id": 202, "lc_identifier": "LC0002"}
    )
    entries = diff_bill(old, new, [], [], [], [], None, None, ts=TS)
    assert [e.change_type for e in entries] == ["bill_introduced", "action_added"]
    assert entries[0].summary == "HB 1: Another act (number reassigned from LC0001)"
    assert entries[0].detail["lc_identifier"] == "LC0002"
    assert entries[0].detail["previous_lc_identifier"] == "LC0001"

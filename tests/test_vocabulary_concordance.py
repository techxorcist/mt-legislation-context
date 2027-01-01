"""Phase 2 and 3 acceptance of docs/PLAN-vocabulary-migration.md, run over the
committed 2025 data.

1. July oracle: today's derivation of today's data equals today's derivation
   of the July snapshot (tests/fixtures/oracle/july_2025_derived.json), bill
   by bill, for status and progress.
2. Action-level concordance: where the Legislature's ``result`` says an
   outcome and our resolved key says the opposite, the set of such rows
   equals the accepted list (the two #44 corrections plus MTFP's own
   semantics), no more and no fewer.
3. Bill-level concordance: our status and the stage of the bill's last
   staged action agree through pipeline/config/status_stage_concordance.json,
   except the listed bills.
4. The corrections fire exactly as often as the inverted rows exist.

The expected lists live in tests/fixtures/oracle/expected_differences.json,
as data, so a change to them is visible in the diff of the PR that makes it.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

from pipeline.config import (
    load_actions,
    load_bill_statuses,
    load_bill_types,
    load_legacy_keys,
    load_session_config,
    load_vote_thresholds,
)
from pipeline.db.build import _load_bill, _load_committees, _load_legislators, _load_votes
from pipeline.derive.orchestrate import DerivedBill, derive_bill

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "data" / "raw" / "20251"
FIXTURES = REPO / "tests" / "fixtures" / "oracle"

NEGATIVE = {
    "BILL_NOT_CONCURRED", "BILL_NOT_CONCURRED_AS_AMENDED", "BILL_NOT_PASSED",
    "BILL_NOT_PASSED_AS_AMENDED", "REPORT_REJECTED", "RESOLUTION_FAILED",
    "RESOLUTION_FAILED_AS_AMENDED", "VETO_NOT_OVERRIDDEN",
}
POSITIVE = {
    "BILL_CONCURRED", "BILL_CONCURRED_AS_AMENDED", "BILL_PASSED", "BILL_PASSED_AS_AMENDED",
    "REPORT_ADOPTED", "RESOLUTION_ADOPTED", "RESOLUTION_ADOPTED_AS_AMENDED", "VETO_OVERRIDDEN",
}

pytestmark = pytest.mark.skipif(not ROOT.exists(), reason="committed data/raw/20251 not present")


@pytest.fixture(scope="module")
def derived() -> dict[str, DerivedBill]:
    config = {
        "actions": load_actions(),
        "bill_types": load_bill_types(),
        "bill_statuses": load_bill_statuses(),
        "vote_thresholds": load_vote_thresholds(),
        "legacy_keys": load_legacy_keys(),
    }
    session_cfg = load_session_config()
    roster = {leg.id: leg.party for leg in _load_legislators(ROOT / "legislators.json") if leg.party}
    committee_names = {c.id: c.name for c in _load_committees(ROOT / "committees.json")}
    out: dict[str, DerivedBill] = {}
    for bf in sorted((ROOT / "bills").glob("*.json")):
        bill = _load_bill(bf)
        out[bill.key] = derive_bill(
            bill, _load_votes(ROOT / "votes" / bf.name), roster, config, session_cfg,
            committee_names=committee_names or None, now=datetime(2026, 7, 6), plane="live",
        )
    return out


@pytest.fixture(scope="module")
def expected() -> dict:
    return json.loads((FIXTURES / "expected_differences.json").read_text(encoding="utf-8"))


def test_july_oracle_status_and_progress_match(derived, expected):
    oracle = json.loads((FIXTURES / "july_2025_derived.json").read_text(encoding="utf-8"))["bills"]
    assert set(oracle) == set(derived), "the set of 2025 bills changed since July"
    status_diffs = {
        k: (oracle[k]["status_key"], derived[k].status["status_key"])
        for k in oracle if oracle[k]["status_key"] != derived[k].status["status_key"]
    }
    progress_diffs = [
        k for k in oracle
        if oracle[k]["progress"] != [[p["step"], p["status"]] for p in derived[k].progress]
    ]
    assert status_diffs == {}, f"{len(status_diffs)} bills derive a different status than in July"
    accepted = set(expected["progress_since_july"]["bills"])
    assert set(progress_diffs) == accepted, (
        "progress differs from July for bills not on the accepted list: %s; "
        "accepted but no longer different: %s"
        % (sorted(set(progress_diffs) - accepted), sorted(accepted - set(progress_diffs)))
    )
    # Every accepted difference has the same shape: the first chamber now
    # reads passed, and exactly one later step is blocked.
    for key in accepted:
        steps = {p["step"]: p["status"] for p in derived[key].progress}
        assert steps["first chamber"] == "passed", key
        blocked = [s for s, status in steps.items() if status == "blocked"]
        assert len(blocked) == 1 and blocked[0] in ("second chamber", "reconciliation"), (key, blocked)


def test_corrections_fire_exactly_as_often_as_the_inverted_rows(derived, expected):
    seen: dict[str, Counter] = {}
    for d in derived.values():
        for ca in d.classified_actions:
            if ca.correction:
                c = seen.setdefault(ca.correction["id"], Counter())
                c["applied" if ca.correction["applied"] else "not_applied"] += 1
                c["review"] += 1 if ca.correction.get("review") else 0
    want = {k: {"applied": v["applied"], "not_applied": v["not_applied"], "review": v["review"]}
            for k, v in expected["action_level"]["corrections"].items()}
    got = {k: {"applied": c["applied"], "not_applied": c["not_applied"], "review": c["review"]} for k, c in seen.items()}
    assert got == want


def test_action_level_disagreements_equal_the_accepted_list(derived, expected):
    """A row disagrees when the record's result is negative and our key is not
    flagged failed, or the reverse. The set must equal the accepted list."""
    observed: Counter = Counter()
    for d in derived.values():
        for ca in d.classified_actions:
            r = ca.action.result
            if r in NEGATIVE or r in POSITIVE:
                if (r in NEGATIVE) != bool(ca.flags.get("failed")):
                    observed[f"{ca.key}|{r}"] += 1
    accepted = {k: v["count"] for k, v in expected["action_level"]["accepted"].items()}
    assert dict(observed) == accepted, (
        "new: %s; gone: %s; changed: %s" % (
            sorted(set(observed) - set(accepted)),
            sorted(set(accepted) - set(observed)),
            {k: (accepted[k], observed[k]) for k in accepted if k in observed and accepted[k] != observed[k]},
        )
    )


def test_bill_level_status_agrees_with_the_record_through_the_concordance(derived, expected):
    table = json.loads((REPO / "pipeline" / "config" / "status_stage_concordance.json").read_text(encoding="utf-8"))["statuses"]
    statuses = {s["key"] for s in load_bill_statuses()["statuses"]}
    assert set(table) == statuses, "the concordance must cover every derived status exactly"
    stages = {row["description"] for row in json.loads((REPO / "docs/openapi/tables/billProgressCategories.json").read_text(encoding="utf-8"))}
    assert all(set(v) <= stages for v in table.values()), "a concordance stage is not a record stage"

    disagreements: dict[str, dict] = {}
    for key, d in derived.items():
        last = next((ca for ca in reversed(d.classified_actions) if ca.action.stage), None)
        if last is None:
            continue
        status = d.status["status_key"]
        if status is None or last.action.stage not in table.get(status, []):
            disagreements[key] = {"status_key": status, "stage": last.action.stage}
    accepted = {k: {"status_key": v["status_key"], "stage": v["stage"]} for k, v in expected["bill_level"]["accepted"].items()}
    assert disagreements == accepted, (
        "new: %s; gone: %s" % (
            {k: v for k, v in disagreements.items() if k not in accepted},
            sorted(set(accepted) - set(disagreements)),
        )
    )


def test_every_live_action_resolves_and_each_translated_row_says_so(derived):
    unmatched = Counter()
    translated = 0
    for d in derived.values():
        for ca in d.classified_actions:
            if not ca.matched:
                unmatched[ca.key] += 1
            if ca.legacy_key:
                translated += 1
                assert ca.legacy_key == ca.key
                assert ca.progress_category is not None or ca.key not in load_legacy_keys()["categories"]
    assert not unmatched, dict(unmatched.most_common(10))
    assert translated > 10_000  # 13,656 rows in 2025: everything the August vocabulary renamed

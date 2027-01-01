"""Tests for pipeline.monitor.report — baseline diffing and gathering."""

from __future__ import annotations

import json
from pathlib import Path

from pipeline.monitor import report as mon

BASELINE = {"Revised Fiscal Note Received (Local Government Fiscal Impact)": 1}


def test_diff_baseline_all_known():
    unmatched = {"Revised Fiscal Note Received (Local Government Fiscal Impact)": 3}
    diff = mon.diff_baseline(unmatched, BASELINE)
    assert diff["new"] == {}
    assert diff["known"] == unmatched


def test_diff_baseline_detects_new():
    unmatched = {
        "Revised Fiscal Note Received (Local Government Fiscal Impact)": 1,
        "Totally New Action String": 2,
    }
    diff = mon.diff_baseline(unmatched, BASELINE)
    assert diff["new"] == {"Totally New Action String": 2}
    assert "Revised Fiscal Note Received (Local Government Fiscal Impact)" in diff["known"]


def test_inject_test_action_adds_string():
    unmatched = dict(BASELINE)
    injected = mon.apply_injection(unmatched, "FAKE ACTION Task10 Gate")
    assert injected["FAKE ACTION Task10 Gate"] == 1
    # Original dict is untouched.
    assert "FAKE ACTION Task10 Gate" not in unmatched


def test_inject_none_is_noop():
    unmatched = dict(BASELINE)
    assert mon.apply_injection(unmatched, None) == unmatched


def test_load_baseline(tmp_path: Path):
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps({"unmatched": BASELINE}))
    assert mon.load_baseline(path) == BASELINE


def _bill(key: str, number: int, actions: list[dict]) -> dict:
    return {
        "key": key,
        "bill_type": "HB",
        "bill_number": number,
        "session_ordinal": 20991,
        "api_bill_id": number,
        "lc_identifier": f"LC{number:04d}",
        "title": f"Test bill {number}",
        "actions": [
            {"id": f"{i}", "code": a.get("code", "9"), "date": a["date"], "description": a["description"]}
            for i, a in enumerate(actions)
        ],
    }


def test_gather_unmatched_over_tmp_corpus(tmp_path: Path):
    # Two bills: one with a matched draft action, one with a novel description.
    data_dir = tmp_path / "raw"
    (data_dir / "20991" / "bills").mkdir(parents=True)
    bill_a = _bill("HB 1", 1, [
        {"code": "1", "date": "2099-01-01T00:00:00", "description": "(C) Draft Request Received"},
    ])
    bill_b = _bill("HB 2", 2, [
        {"code": "9", "date": "2099-01-02T00:00:00", "description": "Totally Novel Unmatched Action"},
    ])
    (data_dir / "20991" / "bills" / "HB-1.json").write_text(json.dumps(bill_a))
    (data_dir / "20991" / "bills" / "HB-2.json").write_text(json.dumps(bill_b))

    unmatched, total = mon.gather_unmatched(["20991"], data_dir)
    assert total == 2
    assert unmatched == {"Totally Novel Unmatched Action": 1}


def test_build_report_new_triggers_exit(tmp_path: Path):
    data_dir = tmp_path / "raw"
    (data_dir / "20991" / "bills").mkdir(parents=True)
    bill = _bill("HB 1", 1, [
        {"code": "9", "date": "2099-01-02T00:00:00", "description": "Novel Thing"},
    ])
    (data_dir / "20991" / "bills" / "HB-1.json").write_text(json.dumps(bill))

    result = mon.build_report(["20991"], data_dir, baseline={})
    assert result["new"] == [{"description": "Novel Thing", "count": 1}]
    assert result["total_actions"] == 1
    assert mon.exit_code(result) == mon.EXIT_NEW_UNMATCHED

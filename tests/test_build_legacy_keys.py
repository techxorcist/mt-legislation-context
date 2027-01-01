"""Tests for pipeline.jobs.build_legacy_keys and the committed table it
generates. The join itself is exercised on small synthetic inputs; the
committed table is linted against actions.json, bill_statuses.json and the
corrections, and (when the oracle tag is reachable) regenerated and compared."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from pipeline.config import load_actions, load_bill_statuses, load_legacy_keys
from pipeline.jobs import build_legacy_keys as blk

REPO = Path(__file__).resolve().parents[1]


def _bills_dir(tmp_path: Path, name: str, bills: list[dict]) -> Path:
    d = tmp_path / name
    d.mkdir()
    for b in bills:
        (d / f"{b['key'].replace(' ', '-')}.json").write_text(json.dumps(b))
    return d


def test_read_actions_keys_house_and_category(tmp_path):
    d = _bills_dir(tmp_path, "old", [{
        "key": "SB 7",
        "actions": [
            {"id": 1, "description": "(S) First Reading", "chamber": "SENATE", "progress_category": "In First House--Introduced"},
            {"id": 2, "description": "(H) First Reading", "chamber": "HOUSE", "progress_category": "Transmitted to Second House"},
            {"id": 3, "description": "(H) Whatever", "chamber": None, "result": "BILL_PASSED"},
        ],
    }])
    rows = blk.read_actions(d)
    assert rows[1] == {"key": "First Reading", "result": None, "house": "first", "category": "In First House--Introduced"}
    assert rows[2]["house"] == "second"
    assert rows[3] == {"key": "Whatever", "result": "BILL_PASSED", "house": "first", "category": None}


def test_join_and_build_table_take_unique_pairs_and_majority_categories():
    old = {
        1: {"key": "First Reading", "result": None, "house": "first", "category": "In First House--Introduced"},
        2: {"key": "First Reading", "result": None, "house": "second", "category": "Transmitted to Second House"},
        3: {"key": "First Reading", "result": None, "house": "second", "category": "In First House--Introduced"},
        4: {"key": "First Reading", "result": None, "house": "second", "category": "Transmitted to Second House"},
    }
    new = {i: {"key": "1st Reading", "result": None, "house": "first", "category": None} for i in (1, 2, 3, 4)}
    new[9] = {"key": "Orphan", "result": None, "house": "first", "category": None}
    joined = blk.join(old, new)
    assert joined["unjoined"] == 1
    table = blk.build_table(joined, load_actions())
    assert table["pairs"] == {"1st Reading|": {"name": "1st Reading", "result": None, "count": 4, "legacy_key": "First Reading"}}
    assert table["categories"] == {"First Reading": {"first": "In First House--Introduced", "second": "Transmitted to Second House"}}
    assert table["category_minorities"] == {
        "First Reading|second": {"taken": "Transmitted to Second House", "counts": {"Transmitted to Second House": 2, "In First House--Introduced": 1}}
    }


def test_build_table_refuses_unresolved_ambiguity_and_unknown_keys():
    pairs = {("2nd Reading", "BILL_NOT_PASSED"): Counter({"2nd Reading Not Passed": 2, "2nd Reading Pass Motion Failed": 1})}
    table = blk.build_table({"pairs": pairs, "categories": {}}, load_actions())
    entry = table["pairs"]["2nd Reading|BILL_NOT_PASSED"]
    assert entry["legacy_key"] == "2nd Reading Not Passed" and "superset" in entry["resolution"]
    assert entry["alternatives"] == {"2nd Reading Not Passed": 2, "2nd Reading Pass Motion Failed": 1}

    with pytest.raises(SystemExit, match="unresolved"):
        blk.build_table({"pairs": {("Brand New", "X"): Counter({"A": 1, "B": 1})}, "categories": {}}, load_actions())
    with pytest.raises(SystemExit, match="not in actions.json"):
        blk.build_table({"pairs": {("Brand New", None): Counter({"No Such Key": 3})}, "categories": {}}, load_actions())
    assert blk.build_table({"pairs": {}, "categories": {}}, load_actions()) == {"pairs": {}, "categories": {}, "category_minorities": {}}


def test_manual_pairs_are_added_marked_and_checked(monkeypatch):
    monkeypatch.setattr(blk, "MANUAL_PAIRS", {("Brand New Step", "BILL_PASSED"): ("3rd Reading Passed", "2027 renamed it")})
    table = blk.build_table({"pairs": {}, "categories": {}}, load_actions())
    assert table["pairs"] == {"Brand New Step|BILL_PASSED": {
        "name": "Brand New Step", "result": "BILL_PASSED", "count": 0, "legacy_key": "3rd Reading Passed",
        "manual": True, "resolution": "2027 renamed it"}}
    monkeypatch.setattr(blk, "MANUAL_PAIRS", {("1st Reading", None): ("First Reading", "dup")})
    with pytest.raises(SystemExit, match="conflicts"):
        blk.build_table({"pairs": {("1st Reading", None): Counter({"First Reading": 1})}, "categories": {}}, load_actions())
    monkeypatch.setattr(blk, "MANUAL_PAIRS", {("X", None): ("No Such Key", "r")})
    with pytest.raises(SystemExit, match="not in actions.json"):
        blk.build_table({"pairs": {}, "categories": {}}, load_actions())


# --- the committed table ------------------------------------------------------


def test_committed_table_is_consistent_with_the_other_configs():
    table = load_legacy_keys()
    keys = {e["key"] for e in load_actions()["actions"]}
    statuses = {s["key"] for s in load_bill_statuses()["statuses"]}
    assert table["provenance"]["oracle"] == blk.ORACLE_TAG
    assert table["provenance"]["unjoined_new_actions"] == 0
    for pid, p in table["pairs"].items():
        assert pid == blk.pair_id(p["name"], p["result"])
        assert p["legacy_key"] in keys, pid
        if "alternatives" in p:
            assert p["legacy_key"] in p["alternatives"] and p["resolution"]
    ids = {c["id"] for c in table["corrections"]}
    assert {p["correction"] for p in table["pairs"].values() if "correction" in p} == ids
    for c in table["corrections"]:
        assert c["corrected_key"] in keys and c["fallback_key"] in keys and c["issue"] == "#44"
    for key, by_house in table["categories"].items():
        assert key in keys, key
        assert set(by_house) <= {"first", "second"}
        assert set(by_house.values()) <= statuses, key


def _tag_reachable() -> bool:
    return subprocess.run(["git", "-C", str(REPO), "rev-parse", "--verify", "-q", blk.ORACLE_TAG + "^{commit}"],
                          capture_output=True).returncode == 0


@pytest.mark.skipif(not _tag_reachable(), reason="oracle tag not fetched (shallow CI checkout)")
def test_committed_table_regenerates_unchanged():
    """If this fails, run `uv run python -m pipeline.jobs.build_legacy_keys --oracle`."""
    assert blk.main(["--check"]) == 0


@pytest.mark.parametrize("abbrev", ["auto", "7", "12"])
def test_git_rev_length_does_not_follow_core_abbrev(monkeypatch, abbrev):
    """oracle_commit is compared by --check, so its length must not grow with
    the repo's object count (bare --short does: 8 chars became 9 in 2026-11)."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", abbrev)
    rev = blk._git_rev("HEAD")
    assert len(rev) == 8 and all(c in "0123456789abcdef" for c in rev)

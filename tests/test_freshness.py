"""Upstream-check store behind ``_meta.upstream_checked_at``."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from mcp_server.freshness import CheckError, CheckStore, freshness

TREE = "a" * 40
NOW = datetime(2026, 10, 27, 12, 30, tzinfo=timezone.utc)


def test_record_persists_and_keeps_the_newest(tmp_path):
    path = tmp_path / "checks.json"
    store = CheckStore(path)
    store.record(TREE, "2026-10-27T12:17:05Z", now=NOW)
    store.record(TREE, "2026-10-26T12:17:05+00:00", now=NOW)  # older: ignored
    assert store.checked_at(TREE) == "2026-10-27T12:17:05+00:00"
    assert CheckStore(path).checked_at(TREE) == "2026-10-27T12:17:05+00:00"
    assert store.checked_at("b" * 40) is None
    assert store.checked_at(None) is None


@pytest.mark.parametrize(
    "tree,when,match",
    [
        ("not-a-sha", "2026-10-27T12:17:05Z", "data_tree"),
        (None, "2026-10-27T12:17:05Z", "data_tree"),
        (TREE, "yesterday", "ISO"),
        (TREE, "2026-10-27T12:17:05", "offset"),
        (TREE, "2026-10-28T12:17:05Z", "future"),
    ],
)
def test_record_refuses_bad_reports(tmp_path, tree, when, match):
    with pytest.raises(CheckError, match=match):
        CheckStore(tmp_path / "c.json").record(tree, when, now=NOW)


def test_store_is_capped_to_the_newest_trees(tmp_path):
    store = CheckStore(tmp_path / "c.json")
    for i in range(60):
        store.record(f"{i:040x}", f"2026-10-{1 + i // 24:02d}T{i % 24:02d}:00:00Z", now=NOW)
    assert store.checked_at(f"{0:040x}") is None
    assert store.checked_at(f"{59:040x}") is not None


def test_corrupt_file_starts_empty(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{not json")
    assert CheckStore(path).checked_at(TREE) is None


def test_freshness_flags_stale_and_unknown(tmp_path):
    store = CheckStore(tmp_path / "c.json")
    assert freshness(None, TREE, now=NOW)["stale"] is None
    assert freshness(store, TREE, now=NOW) == {
        "upstream_checked_at": None, "stale": None,
        "stale_after_hours": freshness(None, None)["stale_after_hours"],
    }
    store.record(TREE, "2026-10-27T12:17:05Z", now=NOW)
    assert freshness(store, TREE, now=NOW)["stale"] is False
    later = datetime(2026, 10, 29, 12, 30, tzinfo=timezone.utc)
    assert freshness(store, TREE, now=later)["stale"] is True

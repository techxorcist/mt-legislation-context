"""Unit tests for the junction-tag decision and message plumbing. No git."""

from __future__ import annotations

import pytest

from pipeline.jobs import junction_tag as jt


# --- data_tag_decision ----------------------------------------------------


@pytest.mark.parametrize(
    "existing,bills,changelog,expected",
    [
        # nothing placed yet: a big rewrite is not 02-data until 01-code exists
        (set(), 1759, 0, None),
        ({"00-pre", "oracle-july-2025"}, 1759, 0, None),
        # the predicted Phase 1 rewrite
        ({"01-code"}, 1759, 0, "02-data"),
        ({"01-code"}, 1000, 0, "02-data"),
        ({"01-code"}, 999, 0, None),
        # an ordinary interim scrape after 01-code is not the junction
        ({"01-code"}, 3, 2, None),
        # placed once only
        ({"01-code", "02-data"}, 1759, 0, None),
        # Phase 2's changelog burst
        ({"01-code", "02-data", "03-classifier"}, 0, 808, "04-data"),
        ({"01-code", "02-data", "03-classifier"}, 0, 100, "04-data"),
        ({"01-code", "02-data", "03-classifier"}, 0, 99, None),
        ({"01-code", "02-data", "03-classifier", "04-data"}, 0, 808, None),
        # 04-data needs 03-classifier, not just a burst
        ({"01-code", "02-data"}, 0, 808, None),
        # both qualify at once: phases are ordered, 02 first
        ({"01-code", "03-classifier"}, 1759, 808, "02-data"),
        # zero everything
        ({"01-code", "03-classifier"}, 0, 0, None),
    ],
)
def test_data_tag_decision(existing, bills, changelog, expected):
    assert jt.data_tag_decision(existing, bills, changelog) == expected


def test_thresholds_are_overridable():
    assert jt.data_tag_decision({"01-code"}, 5, 0, bill_threshold=5) == "02-data"
    assert jt.data_tag_decision({"03-classifier"}, 0, 1, changelog_threshold=1) == "04-data"


# --- parse_numstat --------------------------------------------------------


def test_parse_numstat_counts_bill_files_and_changelog_lines():
    numstat = "\n".join(
        [
            "12\t3\tdata/raw/20251/bills/HB-1.json",
            "5\t5\tdata/raw/20251/bills/SB-163.json",
            "808\t0\tdata/changelog/20251.jsonl",
            "1\t1\tdata/raw/20251/votes/HB-1.json",  # not a bill file
            "2\t0\tdata/changelog/20231.jsonl",  # another session's changelog
            "-\t-\tdata/raw/20251/bills/binary.bin",  # binary row still counts as a file
            "",
            "malformed line",
        ]
    )
    assert jt.parse_numstat(numstat) == (3, 808)


def test_parse_numstat_empty_and_null_safe():
    assert jt.parse_numstat("") == (0, 0)
    assert jt.parse_numstat("-\t-\tdata/changelog/20251.jsonl") == (0, 0)


# --- compose_message / names ---------------------------------------------


def test_compose_message_appends_fact_trailer():
    out = jt.compose_message("Junction: Phase 1 code\n\nBody.\n", {"Placed": "2026-10-20", "Pull request": "#50"})
    assert out == "Junction: Phase 1 code\n\nBody.\n\nPlaced: 2026-10-20\nPull request: #50\n"


def test_tag_name_round_trip():
    assert jt.tag_name("01-code") == "vocab-migration/01-code"
    assert jt.tag_name("vocab-migration/01-code") == "vocab-migration/01-code"
    assert jt.short_name("vocab-migration/01-code") == "01-code"
    assert jt.short_name("01-code") == "01-code"


# --- the committed message files ----------------------------------------


def test_data_junction_messages_are_committed_ahead_of_time():
    """02-data and 04-data fire from the scrape, which cannot add files to the
    tree it is tagging, so their messages must already be on main."""
    for name in ("02-data", "04-data"):
        path = jt.JUNCTIONS_DIR / f"{name}.md"
        assert path.exists(), f"{path} must exist before the scrape can place the tag"
        assert path.read_text(encoding="utf-8").startswith("Junction:")

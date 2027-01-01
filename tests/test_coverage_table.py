"""Tests for the coverage-matrix renderer and the README table it maintains."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline.monitor import coverage_table as ct
from pipeline.monitor.coverage_table import (
    END_MARKER,
    START_MARKER,
    MarkersNotFound,
    render_table,
    replace_table,
    write_readme,
)

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def sessions() -> dict:
    return {
        "20231": {
            "name": "68th Regular Session", "plane": "archive",
            "coverage": ["bills", "actions"], "bill_count": 1698,
            "last_scraped": "2026-07-05T04:28:46+00:00",
        },
        "20251": {
            "name": "2025 Regular Session", "plane": "live",
            "coverage": ["bills", "actions", "votes"], "bill_count": 1759,
            "last_scraped": "2026-07-06T00:35:19+00:00",
        },
    }


@pytest.fixture
def readme(tmp_path) -> Path:
    path = tmp_path / "README.md"
    path.write_text(f"# Title\n\nintro\n\n{START_MARKER}\nold table\n{END_MARKER}\n\nafter\n")
    return path


def test_readme_form_orders_newest_first_and_leaves_out_what_changes_every_scrape(sessions):
    table = render_table(sessions)
    lines = table.strip().splitlines()
    assert lines[0] == "| Ordinal | Session | Source API | Coverage |"
    assert lines[2].split("|")[1].strip() == "20251"
    assert lines[3].split("|")[1].strip() == "20231"
    assert "bills, actions, votes" in table
    assert "1,759" not in table and "2026-07-06" not in table


def test_full_form_adds_bill_count_and_last_scrape_date(sessions):
    table = render_table(sessions, full=True)
    assert table.splitlines()[0].startswith("| Ordinal | Session | Source API | Bills | Coverage | Last scraped |")
    assert "1,759" in table and "2026-07-06" in table


def test_render_table_tolerates_missing_and_null_fields():
    table = render_table({"19991": {"name": "56th Regular Session", "coverage": None}}, full=True)
    row = table.strip().splitlines()[-1]
    assert row == "| 19991 | 56th Regular Session | — | — | — | — |"


def test_a_pipe_in_a_session_name_does_not_break_the_row():
    table = render_table({"20251": {"name": "A | B", "plane": "live", "coverage": ["bills"]}})
    assert "A \\| B" in table


def test_write_readme_replaces_only_the_text_between_the_markers(readme, sessions):
    assert write_readme(readme, sessions) is True
    text = readme.read_text()
    assert text.startswith("# Title\n\nintro\n\n" + START_MARKER + "\n| Ordinal ")
    assert text.endswith(END_MARKER + "\n\nafter\n")
    assert "old table" not in text
    assert render_table(sessions) in text


def test_write_readme_is_idempotent_and_does_not_touch_a_current_file(readme, sessions):
    write_readme(readme, sessions)
    before = readme.stat().st_mtime_ns
    assert write_readme(readme, sessions) is False
    assert readme.stat().st_mtime_ns == before


def test_a_change_in_bill_count_or_scrape_date_does_not_change_the_readme(readme, sessions):
    write_readme(readme, sessions)
    sessions["20251"]["bill_count"] += 40
    sessions["20251"]["last_scraped"] = "2027-01-04T12:00:00+00:00"
    assert write_readme(readme, sessions) is False


def test_a_change_in_coverage_does(readme, sessions):
    write_readme(readme, sessions)
    sessions["20251"]["coverage"].append("text")
    assert write_readme(readme, sessions) is True
    assert "bills, actions, votes, text" in readme.read_text()


@pytest.mark.parametrize(
    "text",
    [
        "no markers at all\n",
        f"{START_MARKER}\nonly a start\n",
        f"only an end\n{END_MARKER}\n",
        f"{END_MARKER}\nwrong order\n{START_MARKER}\n",
        f"{START_MARKER}\n{END_MARKER}\n{START_MARKER}\n{END_MARKER}\n",
    ],
)
def test_missing_or_malformed_markers_are_an_error_not_a_silent_skip(text):
    with pytest.raises(MarkersNotFound):
        replace_table(text, "| t |\n")


def test_cli_reports_missing_markers_with_exit_2_and_leaves_the_file_alone(tmp_path, sessions, capsys):
    readme = tmp_path / "README.md"
    readme.write_text("no markers\n")
    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(json.dumps(sessions))
    rc = ct.main(["--sessions-file", str(sessions_file), "--write-readme", str(readme)])
    assert rc == 2
    assert "marker" in capsys.readouterr().err
    assert readme.read_text() == "no markers\n"


def test_cli_writes_the_readme(readme, sessions, tmp_path, capsys):
    sessions_file = tmp_path / "sessions.json"
    sessions_file.write_text(json.dumps(sessions))
    assert ct.main(["--sessions-file", str(sessions_file), "--write-readme", str(readme)]) == 0
    assert "updated" in capsys.readouterr().out
    assert render_table(sessions) in readme.read_text()


def test_the_committed_readme_table_matches_the_committed_sessions_file():
    """The README must say what data/sessions.json says.

    The scrape and backfill workflows rewrite the table in the same commit as
    the data, so a failure here means it was edited by hand, or a job changed
    a session's coverage without going through one of them. Fix with:
    ``uv run python -m pipeline.monitor.coverage_table --write-readme``.
    """
    sessions = json.loads((REPO / "data" / "sessions.json").read_text(encoding="utf-8"))
    text = (REPO / "README.md").read_text(encoding="utf-8")
    assert replace_table(text, render_table(sessions)) == text

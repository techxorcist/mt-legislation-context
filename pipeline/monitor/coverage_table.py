"""Render the per-session coverage matrix as a Markdown table.

Reads ``data/sessions.json`` (the honest per-session record written by the
scrape/backfill jobs) and renders one row per session, newest first.

Two forms:

* The **README form** (the default): ordinal, session, source API (the
  session's ``plane``) and coverage.
  These change a few times a year, when a session is provisioned, backfilled
  or moved to the archive plane, so a table of them stays true between edits.
  ``--write-readme`` rewrites the table in ``README.md`` between the two marker
  comments; the scrape and backfill workflows run it before their data commit,
  so the commit that changes a session's coverage also updates the README.
  ``tests/test_coverage_table.py`` fails if the two ever disagree.
* The **full form** (``--full``): adds the bill count and the last scrape
  date. Those change on every scrape, which is why they are not in the README.
  It is an operator's at-a-glance check; the live figures are in
  ``data/sessions.json`` and the server's ``list_sessions``.

CLI::

    uv run python -m pipeline.monitor.coverage_table [--full]
    uv run python -m pipeline.monitor.coverage_table --write-readme
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SESSIONS_FILE = _REPO_ROOT / "data" / "sessions.json"
DEFAULT_README = _REPO_ROOT / "README.md"

README_COLUMNS = ("Ordinal", "Session", "Source API", "Coverage")
FULL_COLUMNS = ("Ordinal", "Session", "Source API", "Bills", "Coverage", "Last scraped")

START_MARKER = "<!-- coverage-table:start (generated; see pipeline/monitor/coverage_table.py) -->"
END_MARKER = "<!-- coverage-table:end -->"


class MarkersNotFound(ValueError):
    """The README does not hold exactly one start marker followed by one end marker."""


def _date_only(ts: str | None) -> str:
    """Trim an ISO timestamp to its date; passthrough on anything odd."""
    if not ts:
        return "—"
    return ts[:10]


def _cell(value: object) -> str:
    """A table cell: a missing value is a dash, and a pipe cannot end the cell."""
    if value is None or value == "":
        return "—"
    return str(value).replace("|", "\\|")


def render_table(sessions: dict, *, full: bool = False) -> str:
    """Return a GitHub-flavoured Markdown table for the sessions map."""
    columns = FULL_COLUMNS if full else README_COLUMNS
    rows = []
    for ordinal in sorted(sessions, key=lambda o: int(o), reverse=True):
        meta = sessions[ordinal]
        bills = meta.get("bill_count")
        cells = {
            "Ordinal": str(ordinal),
            "Session": _cell(meta.get("name")),
            # The session's `plane`: which API serves it, not whether it is sitting.
            "Source API": _cell(meta.get("plane")),
            "Bills": f"{bills:,}" if isinstance(bills, int) else "—",
            "Coverage": _cell(", ".join(meta.get("coverage") or [])),
            "Last scraped": _date_only(meta.get("last_scraped")),
        }
        rows.append([cells[c] for c in columns])

    lines = [
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines) + "\n"


def replace_table(readme_text: str, table: str) -> str:
    """Return ``readme_text`` with the text between the markers replaced by ``table``.

    Raises :class:`MarkersNotFound` unless there is exactly one start marker
    with exactly one end marker after it, so a README whose markers were
    edited away is reported and not silently left stale or half-overwritten.
    """
    if readme_text.count(START_MARKER) != 1 or readme_text.count(END_MARKER) != 1:
        raise MarkersNotFound("README must hold each coverage-table marker exactly once")
    head, rest = readme_text.split(START_MARKER)
    if END_MARKER not in rest:
        raise MarkersNotFound("the coverage-table end marker comes before the start marker")
    _, tail = rest.split(END_MARKER)
    return f"{head}{START_MARKER}\n{table}{END_MARKER}{tail}"


def write_readme(readme: Path, sessions: dict) -> bool:
    """Bring the README's table up to date; True if the file changed."""
    current = readme.read_text(encoding="utf-8")
    updated = replace_table(current, render_table(sessions))
    if updated == current:
        return False
    tmp = readme.parent / f".{readme.name}.tmp-{os.getpid()}"
    tmp.write_text(updated, encoding="utf-8")
    os.replace(tmp, readme)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render the coverage matrix.")
    parser.add_argument("--sessions-file", type=Path, default=DEFAULT_SESSIONS_FILE)
    parser.add_argument(
        "--full", action="store_true",
        help="add the bill count and last scrape date (not the README form)",
    )
    parser.add_argument(
        "--write-readme", nargs="?", type=Path, const=DEFAULT_README, default=None,
        metavar="PATH", help="rewrite the table between the markers in README.md",
    )
    args = parser.parse_args(argv)
    if args.full and args.write_readme:
        parser.error("--full is not the README form; use one or the other")

    sessions = json.loads(args.sessions_file.read_text(encoding="utf-8"))
    if args.write_readme is None:
        print(render_table(sessions, full=args.full), end="")
        return 0
    try:
        changed = write_readme(args.write_readme, sessions)
    except MarkersNotFound as exc:
        print(f"error: {args.write_readme}: {exc}", file=sys.stderr)
        return 2
    print(f"{args.write_readme}: coverage table {'updated' if changed else 'already current'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

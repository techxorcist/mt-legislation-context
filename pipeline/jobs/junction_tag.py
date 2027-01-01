"""Place the annotated junction tags that mark the vocabulary migration.

``docs/PLAN-vocabulary-migration.md`` ("Junction tags") names seven tags under
``vocab-migration/`` that mark the points where the migration changed code or
data. Two were placed by hand. This module places the rest from two triggers,
so the decision is mechanical and reviewable rather than remembered:

* **Merged PRs** (``.github/workflows/junction-tags.yml``): a PR carrying a
  ``junction/<name>`` label, when merged, tags its merge commit as
  ``vocab-migration/<name>``. The tag message is the file
  ``docs/junctions/<name>.md`` from the merged tree, so the words are reviewed
  in the same PR that earns the tag.
* **Scrape data commits** (a step in ``scrape.yml``): after the scrape pushes a
  data commit, :func:`data_tag_decision` looks at what the commit changed and
  which tags already exist, and places ``02-data`` (the first rewrite of the
  2025 bill files after ``01-code``) or ``04-data`` (the first changelog burst
  after ``03-classifier``) when the conditions hold.

Pure functions (``data_tag_decision``, ``parse_numstat``, ``compose_message``)
are unit-tested; git runs only in :func:`existing_tags`, :func:`commit_stats`
and :func:`create_tag`.

Usage::

    uv run python -m pipeline.jobs.junction_tag pr --name 01-code --commit <sha> --pr 50
    uv run python -m pipeline.jobs.junction_tag data --commit <sha> [--dry-run]

Exit codes: 0 placed (or nothing to do), 2 refused (tag exists, message file
missing, or the commit is not on main's history).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JUNCTIONS_DIR = ROOT / "docs" / "junctions"
TAG_PREFIX = "vocab-migration/"

BILL_FILES_DIR = "data/raw/20251/bills/"
CHANGELOG_FILE = "data/changelog/20251.jsonl"
# 02-data: the Phase 1 normalizer change rewrites every 2025 bill file (1,759
# on 2026-10-12). An ordinary interim scrape touches a handful. 1,000 separates
# the two with room for bills that happen not to change shape.
BILL_FILES_THRESHOLD = 1000
# 04-data: Phase 2 moves 808 bills' derived status back to the July oracle's,
# each a changelog line. An ordinary interim day adds a few.
CHANGELOG_LINES_THRESHOLD = 100


# --- pure -----------------------------------------------------------------


def data_tag_decision(
    existing: set[str],
    bill_files_changed: int,
    changelog_lines_added: int,
    *,
    bill_threshold: int = BILL_FILES_THRESHOLD,
    changelog_threshold: int = CHANGELOG_LINES_THRESHOLD,
) -> str | None:
    """Which data junction (``"02-data"`` or ``"04-data"``) a scrape commit earns.

    ``existing`` holds short tag names (``"01-code"``), not full refs. A data
    tag is placed only once, only after the code tag that precedes it, and
    only when the commit is large enough to be the rewrite the plan predicts.
    ``02-data`` wins when both would qualify, since the phases are ordered.
    """
    if (
        "01-code" in existing
        and "02-data" not in existing
        and bill_files_changed >= bill_threshold
    ):
        return "02-data"
    if (
        "03-classifier" in existing
        and "04-data" not in existing
        and changelog_lines_added >= changelog_threshold
    ):
        return "04-data"
    return None


def parse_numstat(numstat: str) -> tuple[int, int]:
    """``(bill files changed, changelog lines added)`` from ``git diff-tree --numstat``.

    Each line is ``added<TAB>deleted<TAB>path``; binary files show ``-``.
    Tolerates blank lines and malformed rows.
    """
    bill_files = 0
    changelog_added = 0
    for line in numstat.splitlines():
        parts = line.rstrip("\n").split("\t")
        if len(parts) != 3:
            continue
        added, _deleted, path = parts
        if path.startswith(BILL_FILES_DIR):
            bill_files += 1
        elif path == CHANGELOG_FILE:
            try:
                changelog_added += int(added)
            except ValueError:
                pass
    return bill_files, changelog_added


def compose_message(base: str, facts: dict[str, str]) -> str:
    """The reviewed message text plus a trailer of facts known only at tag time."""
    lines = [base.rstrip(), ""]
    lines += [f"{k}: {v}" for k, v in facts.items()]
    return "\n".join(lines) + "\n"


def tag_name(short: str) -> str:
    return short if short.startswith(TAG_PREFIX) else TAG_PREFIX + short


def short_name(tag: str) -> str:
    return tag[len(TAG_PREFIX) :] if tag.startswith(TAG_PREFIX) else tag


# --- git ------------------------------------------------------------------


def _git(*args: str, check: bool = True) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=check
    ).stdout


def existing_tags() -> set[str]:
    out = _git("tag", "-l", f"{TAG_PREFIX}*")
    return {short_name(t) for t in out.split() if t}


def commit_stats(sha: str) -> tuple[int, int]:
    numstat = _git("diff-tree", "--no-commit-id", "--numstat", "-r", sha)
    return parse_numstat(numstat)


def create_tag(name: str, sha: str, message: str, *, push: bool, dry_run: bool) -> None:
    full = tag_name(name)
    if dry_run:
        print(f"[dry-run] would tag {full} at {sha}:\n{message}")
        return
    _git("tag", "-a", full, sha, "-m", message)
    print(f"tagged {full} at {sha}")
    if push:
        _git("push", "origin", full)
        print(f"pushed {full}")


def _message_base(name: str) -> str:
    path = JUNCTIONS_DIR / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(
            f"{path.relative_to(ROOT)} is missing; the tag message must be "
            "committed before the tag can be placed"
        )
    return path.read_text(encoding="utf-8")


def _refuse(msg: str) -> int:
    print(f"refused: {msg}", file=sys.stderr)
    return 2


# --- CLI ------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="mode", required=True)

    p_pr = sub.add_parser("pr", help="tag a merged PR's merge commit from its junction label")
    p_pr.add_argument("--name", required=True, help="short tag name, e.g. 01-code")
    p_pr.add_argument("--commit", required=True)
    p_pr.add_argument("--pr", required=True, type=int)
    p_pr.add_argument("--no-push", action="store_true")
    p_pr.add_argument("--dry-run", action="store_true")

    p_data = sub.add_parser("data", help="tag a scrape data commit if it is a predicted junction")
    p_data.add_argument("--commit", required=True)
    p_data.add_argument("--no-push", action="store_true")
    p_data.add_argument("--dry-run", action="store_true")

    args = ap.parse_args(argv)
    existing = existing_tags()
    today = date.today().isoformat()

    if args.mode == "pr":
        if args.name in existing:
            return _refuse(f"{tag_name(args.name)} already exists")
        try:
            base = _message_base(args.name)
        except FileNotFoundError as e:
            return _refuse(str(e))
        message = compose_message(
            base, {"Placed": today, "Merge commit": args.commit, "Pull request": f"#{args.pr}"}
        )
        create_tag(args.name, args.commit, message, push=not args.no_push, dry_run=args.dry_run)
        return 0

    bill_files, changelog_added = commit_stats(args.commit)
    name = data_tag_decision(existing, bill_files, changelog_added)
    print(
        f"commit {args.commit[:8]}: {bill_files} bill files changed, "
        f"{changelog_added} changelog lines added; existing tags {sorted(existing)}; "
        f"decision {name or 'none'}"
    )
    if name is None:
        return 0
    try:
        base = _message_base(name)
    except FileNotFoundError as e:
        return _refuse(str(e))
    message = compose_message(
        base,
        {
            "Placed": today,
            "Data commit": args.commit,
            "2025 bill files changed": str(bill_files),
            "Changelog lines added": str(changelog_added),
        },
    )
    create_tag(name, args.commit, message, push=not args.no_push, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

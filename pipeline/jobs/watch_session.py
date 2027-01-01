"""Watch for a new legislative session being provisioned (the 2027 signal).

Two independent signals, checked against what the repo currently tracks:

1. **Live active session changed** — ``GET /bills/v1/activeSessions/getActiveSession``
   returns a ``sessionId`` different from ``pipeline/config/session.json``
   ``active.sessionId``. When the 2027 session is stood up in the live system,
   this flips (today it is ``2``).
2. **New archive session** — ``GET /archive/v1/sessions`` gains a session whose
   ``sessionId`` is newer (numerically greater) than every ordinal the repo
   already tracks in ``data/sessions.json`` (today ``{20231, 20251}``). Older
   sessions that we simply don't backfill are NOT "new" and never fire.

Output modes::

    uv run python -m pipeline.jobs.watch_session [--format text|json]

``text`` (default): print findings; exit 0 = no change, exit 10 = CHANGE
DETECTED. ``json``: emit raw payloads + verdict for the workflow to build an
issue body. This NEVER edits config — provisioning is a human/agent-reviewed
commit (per the plan).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from pipeline.config import load_session_config
from pipeline.fetch.archive import get_sessions
from pipeline.fetch.client import LegmtClient

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SESSIONS_FILE = _REPO_ROOT / "data" / "sessions.json"

EXIT_CHANGE = 10

_ACTIVE_SESSION_PATH = "/bills/v1/activeSessions/getActiveSession"


@dataclass
class Verdict:
    change: bool
    findings: list[str]
    active_session: dict
    config_active_session_id: int
    new_archive_sessions: list[dict]

    def as_dict(self) -> dict:
        return {
            "change": self.change,
            "findings": list(self.findings),
            "active_session": self.active_session,
            "config_active_session_id": self.config_active_session_id,
            "new_archive_sessions": list(self.new_archive_sessions),
        }


def known_ordinals(sessions_file: Path = DEFAULT_SESSIONS_FILE) -> set[int]:
    """Read the session ordinals the repo already tracks (data/sessions.json keys)."""
    if not sessions_file.exists():
        return set()
    data = json.loads(sessions_file.read_text(encoding="utf-8"))
    ordinals: set[int] = set()
    for key in data:
        try:
            ordinals.add(int(key))
        except (TypeError, ValueError):
            continue
    return ordinals


def compare_sessions(
    active_session: dict,
    archive_sessions: list[dict],
    config_active_session_id: int,
    known_ordinals: set[int],
) -> Verdict:
    """Pure comparison: derive a change verdict from the two API payloads."""
    findings: list[str] = []
    change = False

    live_id = active_session.get("sessionId")
    if live_id != config_active_session_id:
        change = True
        findings.append(
            f"Active live sessionId changed: config has {config_active_session_id}, "
            f"API reports {live_id}."
        )
    else:
        findings.append(f"Active live sessionId unchanged ({live_id}).")

    max_known = max(known_ordinals) if known_ordinals else 0
    new_archive = [
        s
        for s in archive_sessions
        if isinstance(s.get("sessionId"), int) and s["sessionId"] > max_known
    ]
    new_archive.sort(key=lambda s: s["sessionId"])
    if new_archive:
        change = True
        for s in new_archive:
            findings.append(
                f"New archive session newer than known ordinals (max {max_known}): "
                f"sessionId={s['sessionId']} ordinal={s.get('ordinal')} "
                f"name={s.get('sessionName')!r}."
            )
    else:
        findings.append(
            f"No archive session newer than max known ordinal ({max_known})."
        )

    return Verdict(
        change=change,
        findings=findings,
        active_session=active_session,
        config_active_session_id=config_active_session_id,
        new_archive_sessions=new_archive,
    )


def exit_code(verdict: Verdict) -> int:
    return EXIT_CHANGE if verdict.change else 0


async def fetch_sessions(client: LegmtClient) -> tuple[dict, list[dict]]:
    """Fetch the live active session and the archive sessions list."""
    active = await client.get_json(_ACTIVE_SESSION_PATH)
    archive = await get_sessions(client)
    return active, archive


async def run_watch(
    sessions_file: Path = DEFAULT_SESSIONS_FILE,
    client: LegmtClient | None = None,
) -> Verdict:
    config = load_session_config()
    config_active_id = config["active"]["sessionId"]
    ordinals = known_ordinals(sessions_file)

    async def _with(c: LegmtClient) -> Verdict:
        active, archive = await fetch_sessions(c)
        return compare_sessions(active, archive, config_active_id, ordinals)

    if client is not None:
        return await _with(client)
    async with LegmtClient() as owned:
        return await _with(owned)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watch for a new session (2027).")
    parser.add_argument("--format", choices=["text", "json"], default="text")
    parser.add_argument("--sessions-file", type=Path, default=DEFAULT_SESSIONS_FILE)
    args = parser.parse_args(argv)

    verdict = asyncio.run(run_watch(args.sessions_file))

    if args.format == "json":
        print(json.dumps(verdict.as_dict(), indent=2))
    else:
        header = "CHANGE DETECTED" if verdict.change else "no session change"
        print(f"watch_session: {header}")
        for finding in verdict.findings:
            print(f"  - {finding}")

    return exit_code(verdict)


if __name__ == "__main__":
    raise SystemExit(main())

"""Shared fixture helpers for the remote-server tests.

Builds a minimal-but-real data tree (one live session, one bill) inside a git
repo so ``pipeline.db.build`` records a real ``meta.git_commit`` and
``git pull`` / ``git rev-parse HEAD`` work against it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from pipeline.normalize.schema import (
    CanonicalAction,
    CanonicalBill,
    CanonicalStaffMember,
)
from pipeline.normalize.serialize import serialize_model, serialize_models


def run_git(cwd: Path, *args: str) -> str:
    """Run git in ``cwd`` with identity/signing pinned; return stdout."""
    out = subprocess.run(
        [
            "git",
            "-c", "user.email=test@example.com",
            "-c", "user.name=Test",
            "-c", "commit.gpgsign=false",
            *args,
        ],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def write_data_tree(root: Path, *, title: str = "Marijuana study") -> None:
    """Write a one-session, one-bill data tree under ``root`` (a data dir)."""
    bill = CanonicalBill(
        key="HB 1",
        bill_type="HB",
        bill_number=1,
        session_ordinal=20251,
        api_bill_id=701,
        lc_identifier="LC0001",
        title=title,
        sponsor_id=1,
        drafter_staff_id=58,
        actions=[
            CanonicalAction(
                id=11,
                date="2025-01-05T00:00:00",
                description="(H) Introduced",
                code="1",
                chamber="HOUSE",
                progress_category="In First House--Introduced",
            )
        ],
    )
    bills_path = root / "raw" / "20251" / "bills" / "HB-1.json"
    bills_path.parent.mkdir(parents=True, exist_ok=True)
    bills_path.write_text(serialize_model(bill), encoding="utf-8")
    # Staff roster (#71) so the artifact / refresh suites carry a schema-2
    # staff table and a resolvable drafter.
    staff = [
        CanonicalStaffMember(
            id=58,
            display_name="Julie Johnson",
            first_name="Julie",
            last_name="Johnson",
            title="Legislative Attorney",
        )
    ]
    (root / "raw" / "20251" / "staff.json").write_text(
        serialize_models(staff), encoding="utf-8"
    )

    sessions = {
        "20251": {
            "name": "2025 Regular Session",
            "plane": "live",
            "coverage": ["bills", "actions"],
            "last_scraped": "2026-07-05T00:00:00+00:00",
            "bill_count": 1,
        }
    }
    (root / "sessions.json").write_text(
        json.dumps(sessions, indent=2) + "\n", encoding="utf-8"
    )

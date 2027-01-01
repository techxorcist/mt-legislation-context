"""Test-only conveniences: load derive fixtures and run the real orchestrator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pipeline.derive.orchestrate import DerivedBill, derive_bill
from pipeline.normalize.schema import CanonicalBill, CanonicalVote

FIXTURES = Path(__file__).parent / "fixtures" / "derive"


def load_bill(session: str, key: str) -> CanonicalBill:
    path = FIXTURES / f"bills_{session}" / f"{key.replace(' ', '-')}.json"
    return CanonicalBill.model_validate(json.loads(path.read_text()))


def load_votes(session: str, key: str) -> list[CanonicalVote]:
    path = FIXTURES / f"votes_{session}" / f"{key.replace(' ', '-')}.json"
    if not path.exists():
        return []
    return [CanonicalVote.model_validate(v) for v in json.loads(path.read_text())]


def load_roster(session: str) -> dict[int, str]:
    path = FIXTURES / f"legislators_{session}.json"
    if not path.exists():
        return {}
    return {leg["id"]: leg.get("party") for leg in json.loads(path.read_text())}


def load_committee_names(session: str) -> dict[int, str]:
    path = FIXTURES / f"committees_{session}.json"
    if not path.exists():
        return {}
    return {c["id"]: c.get("name") for c in json.loads(path.read_text())}


def run_fixture_bill(
    session: str,
    key: str,
    config: dict[str, dict[str, Any]],
    session_cfg: dict[str, Any],
    now=None,
) -> DerivedBill:
    """Load one pinned fixture bill and run the production orchestrator on it."""
    return derive_bill(
        load_bill(session, key),
        load_votes(session, key),
        load_roster(session),
        config,
        session_cfg,
        committee_names=load_committee_names(session),
        now=now,
    )


def step(progress: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for s in progress:
        if s["step"] == name:
            return s
    raise KeyError(name)

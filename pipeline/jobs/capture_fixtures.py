"""Capture REAL API responses into tests/fixtures/live/ for offline tests.

Run ONCE, politely (~8 requests to the live API), then commit the fixtures::

    uv run python -m pipeline.jobs.capture_fixtures

Session identifiers are read from config (never hardcoded in pipeline modules;
this is a script, so config-derived literals are fine here).
"""

from __future__ import annotations

import json
from pathlib import Path

from pipeline.config import load_session_config
from pipeline.fetch.client import LegmtClient, run
from pipeline.fetch.live import (
    get_executive_actions,
    get_hearings,
    get_legislators,
    get_non_standing_committees,
    get_standing_committees,
    get_votes,
)

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "live"


def _save(name: str, payload: object) -> None:
    path = FIXTURE_DIR / name
    path.write_text(json.dumps(payload, indent=2, sort_keys=False), encoding="utf-8")
    size = path.stat().st_size
    n = len(payload) if isinstance(payload, (list, dict)) else "?"
    print(f"  wrote {name}: {size:,} bytes ({n} items)")


def _pick_rich_bill(bills: list[dict]) -> dict:
    """Prefer HB 2 (big budget bill, rich history); else the bill with the
    longest action history."""
    for bill in bills:
        btype = (bill.get("billType") or {}).get("code")
        if btype == "HB" and bill.get("billNumber") == 2:
            return bill

    def history_len(bill: dict) -> int:
        return len(((bill.get("draft") or {}).get("billStatuses")) or [])

    return max(bills, key=history_len)


async def _capture() -> None:
    config = load_session_config()
    active = config["active"]
    session_id = active["sessionId"]
    # MTFP passes the same value as sessionId for the legislatureId param.
    legislature_id = active["sessionId"]

    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)

    async with LegmtClient() as client:
        # 1. One bills-search page, limit=5.
        envelope = await client.post_json(
            "/bills/v1/bills/search",
            json={"sessionIds": [session_id]},
            params={"includeCounts": "true", "limit": 5, "offset": 0},
        )
        _save("bills_search.json", envelope)

        # 2. Legislators.
        _save("legislators.json", await get_legislators(client))

        # 3. Standing committees.
        _save(
            "standing_committees.json",
            await get_standing_committees(client, session_id),
        )

        # 4. Non-standing committees (live.py already unwraps the envelope).
        _save(
            "non_standing_committees.json",
            await get_non_standing_committees(client, legislature_id),
        )

        # 5-8. One rich bill's votes / hearings / executive actions.
        bill = _pick_rich_bill(envelope.get("content", []))
        bill_id = bill["id"]
        btype = (bill.get("billType") or {}).get("code")
        print(f"  rich bill: {btype} {bill.get('billNumber')} (id={bill_id})")
        _save("bill_detail.json", bill)
        _save("votes.json", await get_votes(client, bill_id))
        _save("hearings.json", await get_hearings(client, bill_id))
        _save("executive_actions.json", await get_executive_actions(client, bill_id))


def main() -> None:
    print(f"Capturing fixtures into {FIXTURE_DIR}")
    run(_capture())
    print("Done.")


if __name__ == "__main__":
    main()

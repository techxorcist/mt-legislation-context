# Live-plane API fixtures

Real responses from `api.legmt.gov`, captured once by
`pipeline/jobs/capture_fixtures.py` against the 2025 Regular Session
(sessionId=2, legislatureId=2). Used by offline tests in
`tests/test_from_live.py` — no network access at test time.

To refresh: `uv run python -m pipeline.jobs.capture_fixtures` (makes ~8 polite
real requests), then re-apply the slicing below and commit.

## Files

| File | Source endpoint | Notes |
|------|-----------------|-------|
| `bills_search.json` | `POST /bills/v1/bills/search` (limit=5) | Full envelope, 5 bills kept (as captured). |
| `bill_detail.json` | (one bill from the search page) | HB 324 — a bill with a rich action history + votes. |
| `votes.json` | `GET /bills/v1/votes/findByBillId` (billId=3) | Floor votes for HB 324. |
| `hearings.json` | `GET .../standingCommitteeMeetingBillHearings/findByBillId` | HB 324 hearings. |
| `executive_actions.json` | `GET .../executiveActions/findByBillId` | HB 324 committee exec actions (all carry legislatorVotes). |
| `legislators.json` | `GET /legislators/v1/legislators` | **Sliced**: first 4 HOUSE + first 4 SENATE (of 211). |
| `standing_committees.json` | `GET .../standingCommittees/findBySessionId` | **Sliced**: first 3 HOUSE + first 3 SENATE (of 67). |
| `non_standing_committees.json` | `POST .../nonStandingCommittees/search` | **Sliced**: `content[:5]` (of 35). Envelope unwrapped to a bare list (matches `get_non_standing_committees` return). |

Slicing keeps the repo small while preserving both chambers/parties for the
tests that assert district and chamber formatting. The un-sliced files were
~330–380 KB each.

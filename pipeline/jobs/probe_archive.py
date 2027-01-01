"""ARCHIVE-PLANE PROBE (run manually, exploratory — NOT part of the pipeline).

Historical sessions (2023 and earlier) live in a separate service on the same
host: ``/archive/v1/...``. Its response shapes are NOT known ahead of time, so
this script captured them empirically before any normalizer was written. It
makes ~15 polite requests through :class:`LegmtClient` and:

  * saves the sessions list and a small bills-search page verbatim as fixtures,
  * confirms the accepted search body for the 2023 regular session,
  * determines paging semantics (page-index vs row-offset) empirically,
  * probes for per-bill sub-resources (votes/actions/legislators/committees),
  * checks whether 2023 bill-version PDFs are reachable via the docs service,
  * (re)writes ``tests/fixtures/archive/PROBE-NOTES.md`` (the M2 gate artifact).

Run::

    uv run python -m pipeline.jobs.probe_archive

Re-running overwrites the fixtures and notes. This is exploratory tooling; it
is deliberately defensive (every probe wrapped, status recorded) rather than
strict, because the archive's shapes were unknown when it was written.

KEY FINDINGS (see PROBE-NOTES.md for the full field-mapping table):
  * Envelope is ``{"bills": <Spring Page>, "counts": {...}}`` — the bill list is
    NESTED under ``bills.content`` (unlike the live plane, whose search returns
    the Page at top level).
  * The 2023 regular session is ``sessionId=20231`` (``ordinal=68``). The search
    body is the SINGULAR ``{"sessionId": 20231}``; the live plane's plural
    ``{"sessionIds": [...]}`` returns 500 on the archive.
  * Paging ``offset`` is a PAGE INDEX (same as the live plane); ``bills.number``
    echoes it back.
  * Each bill EMBEDS its full ``billActions`` history (with aggregate vote
    tallies) plus ``subjects`` and sponsor roles. There are NO per-bill
    sub-resource endpoints (votes/legislators/committees findBy* all 500) and NO
    per-legislator roll-call ballots anywhere in the archive plane.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from pipeline.fetch.client import LegmtClient

_REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = _REPO_ROOT / "tests" / "fixtures" / "archive"

SESSIONS_PATH = "/archive/v1/sessions"
SEARCH_PATH = "/archive/v1/bills/search"
DOCS_PATH = "/docs/v1/documents/getBillVersions"

# Probe log: one row per endpoint attempt.
_LOG: list[dict[str, Any]] = []


def _record(label: str, method: str, path: str, detail: str, status: str) -> None:
    _LOG.append(
        {"label": label, "method": method, "path": path, "detail": detail, "status": status}
    )
    print(f"[{status:>6}] {label}: {method} {path} {detail}")


def _write_json(name: str, obj: Any) -> None:
    path = FIXTURES / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"  -> wrote {path.relative_to(_REPO_ROOT)}")


def _failure_status(exc: Exception) -> str:
    """Best-effort real HTTP status for a failed probe.

    ``LegmtClient`` wraps 429/5xx in internal retryable exceptions that carry
    the last ``httpx.Response`` as ``.response`` — surface its status code
    (suffixed to note retries were exhausted) instead of the exception class.
    """
    response = getattr(exc, "response", None)
    if isinstance(response, httpx.Response):
        return f"{response.status_code} (after retries)"
    return f"ERR:{type(exc).__name__}"


async def _get(client: LegmtClient, label: str, path: str, params: dict | None = None):
    detail = f"params={params}" if params else ""
    try:
        data = await client.get_json(path, params=params)
        _record(label, "GET", path, detail, "200")
        return data
    except httpx.HTTPStatusError as exc:
        _record(label, "GET", path, detail, str(exc.response.status_code))
    except Exception as exc:  # noqa: BLE001 — probe records failures, never aborts.
        _record(label, "GET", path, detail, _failure_status(exc))
    return None


async def _post(client: LegmtClient, label: str, path: str, body: Any, params: dict):
    detail = f"body={json.dumps(body)} params={params}"
    try:
        data = await client.post_json(path, json=body, params=params)
        _record(label, "POST", path, detail, "200")
        return data
    except httpx.HTTPStatusError as exc:
        _record(label, "POST", path, detail, str(exc.response.status_code))
    except Exception as exc:  # noqa: BLE001
        _record(label, "POST", path, detail, _failure_status(exc))
    return None


def _draft_numbers(envelope: Any) -> list[str]:
    content = ((envelope or {}).get("bills") or {}).get("content") or []
    return [((b.get("id") or {}).get("billDraftNumber")) for b in content]


async def _run(client: LegmtClient) -> None:
    # --- 1. Sessions list ------------------------------------------------
    sessions = await _get(client, "sessions", SESSIONS_PATH)
    if sessions is not None:
        _write_json("sessions.json", sessions)

    # Identify the 2023 regular session.
    chosen = None
    for s in sessions or []:
        if str(s.get("sessionYear")) == "2023" and s.get("sessionTypeCode") == "R":
            chosen = s
            break
    print(f"  2023 regular session: {json.dumps(chosen, sort_keys=True)}")
    session_id = chosen.get("sessionId") if chosen else 20231

    # --- 2. Search body: singular vs plural ------------------------------
    ok = await _post(
        client, "search[sessionId singular]", SEARCH_PATH,
        {"sessionId": session_id}, {"limit": 8, "offset": 0},
    )
    await _post(
        client, "search[sessionIds plural]", SEARCH_PATH,
        {"sessionIds": [session_id]}, {"limit": 5, "offset": 0},
    )
    if ok is not None:
        _write_json("bills-search-page.json", ok)
        page = ok.get("bills") or {}
        print(f"  page: totalElements={page.get('totalElements')} "
              f"content={len(page.get('content') or [])} number={page.get('number')}")
        counts = ok.get("counts") or {}
        print(f"  counts.billTypes={json.dumps(counts.get('billTypes'))}")

    # --- 3. Paging semantics --------------------------------------------
    p10 = await _post(client, "paging[limit=10 offset=0]", SEARCH_PATH,
                      {"sessionId": session_id}, {"limit": 10, "offset": 0})
    p5o1 = await _post(client, "paging[limit=5 offset=1]", SEARCH_PATH,
                       {"sessionId": session_id}, {"limit": 5, "offset": 1})
    dn10 = _draft_numbers(p10)
    dn5o1 = _draft_numbers(p5o1)
    if len(dn10) >= 6 and dn5o1:
        if dn5o1[0] == dn10[5]:
            paging = "PAGE_INDEX (offset is a page number; bills.number echoes it — same as live plane)"
        elif dn5o1[0] == dn10[1]:
            paging = "ROW_OFFSET (offset is a row index)"
        else:
            paging = f"AMBIGUOUS (off1[0]={dn5o1[0]} idx5={dn10[5]} idx1={dn10[1]})"
    else:
        paging = "UNKNOWN (insufficient content)"
    print(f"  PAGING: {paging}")

    # --- 4. Per-bill sub-resource probes (do they exist separately?) -----
    # We already have full billActions/subjects/sponsors embedded in search
    # content. These confirm there are NO separate roll-call / legislator /
    # committee resources on the archive plane.
    for label, path, params in [
        ("archive votes findBy", "/archive/v1/votes/findByBillDraftNumber",
         {"billDraftNumber": "LC0209", "sessionId": session_id}),
        ("archive legislators", "/archive/v1/legislators/findBySessionId",
         {"sessionId": session_id}),
        ("archive committees", "/archive/v1/committees/findBySessionId",
         {"sessionId": session_id}),
    ]:
        await _get(client, label, path, params)

    # --- 5. 2023 docs (bill versions) existence -------------------------
    ordinal = chosen.get("ordinal") if chosen else 68
    docs = await _get(client, "docs getBillVersions 2023 HB2", DOCS_PATH, {
        "legislatureOrdinal": ordinal,
        "sessionOrdinal": session_id,
        "billType": "HB",
        "billNumber": 2,
    })
    if isinstance(docs, list):
        print(f"  2023 HB2 doc versions: {len(docs)}")
        _write_json("docs-bill-versions.json", docs)

    _write_notes(chosen, paging, docs)


def _write_notes(chosen: Any, paging: str, docs: Any) -> None:
    """Write PROBE-NOTES.md — the M2 gate artifact (endpoint log + the verified
    archive->canonical field-mapping table)."""
    docs_line = (
        f"{len(docs)} version(s) returned — 2023 bill-version PDFs ARE reachable "
        "via the live docs service (relevant to Task 8 text extraction)."
        if isinstance(docs, list) else "NOT reachable / non-list response."
    )
    lines = f"""# Archive-plane probe notes (M2 gate artifact)

Generated by `pipeline/jobs/probe_archive.py` against `api.legmt.gov`.

## Session identifier

The 2023 regular session:

```json
{json.dumps(chosen, indent=2, sort_keys=True)}
```

- `sessionId = 20231` is the value the search body wants AND the ordinal we
  store data under (`data/raw/20231/`), matching the live-plane convention
  where the directory name is the `sessionOrdinal`.
- `ordinal = 68` is the legislature ordinal (68th Legislature).

## Endpoints tried

| Label | Method | Path | Status |
|-------|--------|------|--------|
""" + "\n".join(
        f"| {e['label']} | {e['method']} | `{e['path']}` | {e['status']} |"
        for e in _LOG
    ) + f"""

## Search envelope (IMPORTANT — differs from live plane)

`POST /archive/v1/bills/search?limit=N&offset=P` with body
`{{"sessionId": 20231}}` returns:

```
{{ "bills": <Spring Data Page>, "counts": {{...}} }}
```

The bill list is nested at `bills.content` (the live plane returns the Page at
the top level). Page metadata: `bills.totalElements`, `bills.totalPages`,
`bills.number` (echoes the requested offset).

- Body key is SINGULAR `sessionId`. The live plane's plural `sessionIds` list
  returns **500** on the archive.
- **Paging:** {paging}
- `counts.billTypes` gives per-type totals, e.g. 2023:
  `HB 968, SB 566, SR 74, HJ 41, SJ 39, HR 10, NoBillType 2945` →
  **1698 introduced bills** of 4643 total records. The 2945 `NoBillType`
  records are unintroduced LC drafts (no `billType`/`billNumber`), filtered out
  exactly as on the live plane.

## Bill item shape

Each `bills.content[i]` embeds everything; there are **no** per-bill detail or
sub-resource endpoints (the `findBy*` probes above 500). Relevant fields:

- `id` = `{{"billDraftNumber": "LC0209", "sessionId": 20231}}` (composite key;
  there is NO integer bill id anywhere).
- `billType` (plain string "SB"), `billNumber` (int), `billSortNumber`
  ("SB0305"), `shortTitle`, `sessionLawChapterNumber`.
- `billActions[]`: `{{actionType: {{code, description, progressCategory:
  {{code, description}}}}, code, date, committee, voteSeq, yesVotes, noVotes,
  amendmentFileName}}`. **No action id.** `yesVotes`/`noVotes` are aggregate
  tally strings ("10"/"2") on some actions — there are NO per-legislator
  ballots anywhere.
- `subjects[]`: `{{code, subject: {{code, description}}}}`.
- `primarySponsorBillRoles[]`, `requesters[]`, `drafters[]`: each carries a
  `lawEntity` (`entityIdSequence`, `firstName`, `lastName`) and an optional
  `legislator` (with `districtNumber`, `politicalParty`).

## Field mapping: archive -> canonical

### CanonicalBill

| Canonical field | Archive source | Present? |
|-----------------|----------------|----------|
| `key` | `f"{{billType}} {{billNumber}}"` | yes |
| `bill_type` | `billType` (string) | yes |
| `bill_number` | `billNumber` (int) | yes |
| `session_ordinal` | passed in (= `id.sessionId`, 20231) | yes |
| `api_bill_id` | `id.billDraftNumber` ("LC0209") — **string** | yes (string; schema widened to `int \\| str`) |
| `lc_identifier` | `id.billDraftNumber` | yes (same field as api_bill_id) |
| `title` | `shortTitle` | yes |
| `sponsor_id` | `primarySponsorBillRoles[0].lawEntity.entityIdSequence` | usually (None if no sponsor) |
| `requester_type` | — (no equivalent string) | **ABSENT → None** |
| `requester_id` | `requesters[0].lawEntity.entityIdSequence` | sometimes |
| `subjects` | `[s.subject.description]` | yes |
| `chapter_number` | `str(sessionLawChapterNumber)` | passed bills only |
| `actions` | `billActions[]` (see below) | yes |

### CanonicalAction

| Canonical field | Archive source | Present? |
|-----------------|----------------|----------|
| `id` | **synthetic** `f"{{code}}@{{date}}#{{occurrence}}"` | archive has NO action id; deterministic composite + per-bill occurrence counter guarantees uniqueness |
| `date` | `date` | yes |
| `description` | `actionType.description` | yes |
| `code` | `str(code)` | yes (int upstream → stringified) |
| `chamber` | derived from `(H)`/`(S)` prefix in description → HOUSE/SENATE | derived (None for `(C)` council/drafting rows) |
| `progress_category` | `actionType.progressCategory.description` | usually (None on some rows) |
| `action_weight` | — | **ABSENT → None** |
| `committee_id` | — (archive committee id is a code string, not the int this field wants) | **ABSENT → None** |
| `vote_yes` | `int(yesVotes)` | some rows (aggregate tally string; malformed/absent → None) |
| `vote_no` | `int(noVotes)` | some rows (aggregate tally string; malformed/absent → None) |

## Coverage vs the live plane

| Canonical resource | Archive 2023 | Note |
|--------------------|--------------|------|
| bills | YES | embedded search content |
| actions | YES | embedded `billActions` |
| subjects (on bills) | YES | |
| sponsor_id (on bills) | YES | `entityIdSequence` (own namespace, not live legislator ids) |
| votes (roll call) | **NO** | no `CanonicalVote` records; the aggregate yes/no tallies that DO exist are mapped onto actions as `vote_yes`/`vote_no` |
| ballots | **NO** | no per-legislator votes anywhere in the archive |
| hearings (as a resource) | **NO** | hearings appear only as `(S) Hearing` action rows |
| committees.json | **NO** | no committee list endpoint; committees appear inline by code |
| legislators.json | **NO** | no legislator list endpoint; people appear inline as `lawEntity` |

So the 2023 backfill writes `bills/` only (no `votes/`, `hearings/`,
`committees.json`, or `legislators.json`), and `data/sessions.json` records
`plane: "archive"` with `coverage: ["bills", "actions"]`.

## 2023 documents (Task 8 input)

`GET /docs/v1/documents/getBillVersions?legislatureOrdinal=68&sessionOrdinal=20231&billType=HB&billNumber=2`
→ {docs_line}
"""
    (FIXTURES / "PROBE-NOTES.md").write_text(lines, encoding="utf-8")
    print(f"  -> wrote {(FIXTURES / 'PROBE-NOTES.md').relative_to(_REPO_ROOT)}")


async def main() -> None:
    async with LegmtClient() as client:
        await _run(client)
    print(f"\nProbe complete: {len(_LOG)} requests logged.")


if __name__ == "__main__":
    asyncio.run(main())

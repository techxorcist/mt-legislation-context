# montana-legislation

Agent-facing context for the Montana Legislature: a historical bill catalog
(every regular and special session **1999–2025**), live tracking of the current
session, and an MCP server that exposes it all to LLM agents.

This repository is a **git-scraped source of truth**. The Montana Legislature's
public API (`https://api.legmt.gov`) is fetched into committed JSON + extracted
markdown under `data/`; a derived SQLite database is built deterministically from
that committed data; an MCP server serves both to agents. Nothing derived is
authoritative — you can always rebuild the database from `data/`.

## For AI-agent consumers

If you are an agent, the fastest path is the **MCP server** (read-only tools:
bill and draft search, counts by subject, status, drafter or requester, actions, votes, bill text, legislators, committees, a live
changelog). `get_bill` names each bill's sponsor, carrier, drafter and fiscal
analyst, and `search_bills` can filter by sponsor or drafter name. See **[`mcp_server/README.md`](./mcp_server/README.md)** for
registration and a tool cheat sheet. Everything the tools return also carries a
`_meta` freshness block (`data_built_at`, `data_git_commit`, per-session
`last_scraped`).

You can also read the committed files directly — they are stable and
documented below.

A hosted copy of the MCP server runs at `https://mt-legislation-mcp.fly.dev/mcp`
(bearer token required). **[`docs/CONNECTING.md`](./docs/CONNECTING.md)** is the
non-technical walkthrough for adding it to a Claude account as a custom
connector; `mcp_server/README.md` covers the same server for technical clients.

## Data layout

All paths are under `data/`. `<ordinal>` is the session ordinal (e.g. `20251`
for the 2025 regular session; `20172` for the November 2017 special).

| Path | Shape | What it is |
| --- | --- | --- |
| `raw/<ordinal>/bills/<KEY>.json` | one `CanonicalBill` per file | Normalized bill + embedded action history. `<KEY>` is `HB-2` etc. |
| `raw/<ordinal>/votes/<KEY>.json` | list of `CanonicalVote` | Roll-call votes with per-legislator ballots (live plane only). |
| `raw/<ordinal>/hearings/<KEY>.json` | list of `CanonicalHearing` | Committee hearings (live plane only). |
| `raw/<ordinal>/legislators.json` | list of `CanonicalLegislator` | Session roster (live plane only). |
| `raw/<ordinal>/committees.json` | list of `CanonicalCommittee` | Committees + members (live plane only). |
| `raw/<ordinal>/staff.json` | list of `CanonicalStaffMember` | Legislative staff that bills' `drafter_staff_id` / `fiscal_analyst_staff_id` resolve against. Live plane: the whole upstream staff table, one row per id (people re-registered under new ids appear twice). Archive plane: synthesised from the drafters inlined on bills, no titles. No email addresses. |
| `raw/<ordinal>/documents-index.json` | flat list of doc records | Inventory of every bill document (PDF metadata + extracted-text pointer). `extraction` is `ok`, `suspect` (image scan, no text layer), or `failed` (upstream serves a 0-byte file; retried on every sync). suspect/failed docs are **known unknowns**: the MCP server explains their absence and returns a fresh PDF link on request. |
| `text/<ordinal>/<KEY>/<doc_type>/<name>.md` | markdown | Extracted document text (image-only scans are indexed but text-less). Committed for 20231/20251; **pre-2023 sessions are gitignored here and distributed as text packs** (below). |
| `text-packs.json` | map `ordinal -> {asset, sha256, bytes, files}` + `release_tag` | Manifest of historical **text packs**: per-session `tar.xz` archives of `text/<ordinal>/`, published as GitHub Release assets. Fetch + verify + unpack with `uv run python -m pipeline.jobs.fetch_text_packs`. |
| `changelog/<ordinal>.jsonl` | one JSON object per line | Append-only typed change events from live scrapes (`bill_introduced`, `action_added`, `vote_recorded`, `status_changed`, `text_version_added`, `hearing_scheduled`). |
| `sessions.json` | map `ordinal -> {plane, coverage, bill_count, last_scraped, name}` | The per-session catalog + honest coverage record. |
| `annotations/*.yml` | optional YAML | Human-authored curation overlay (see [`data/annotations/README.md`](./data/annotations/README.md)). |
| `db/mt_legislation.db` | SQLite (gitignored) | Derived database; rebuild with `uv run python -m pipeline.db.build`. |

PDFs are **never** committed — they are downloaded to a temp dir, extracted, and
deleted. `api_bill_id` is an int on the live plane and a draft string on the
archive plane; treat it as text.

The database also carries one table read out of the bill text itself:
`bill_statute_refs`, the Montana Code Annotated sections each bill text
version says it amends or repeals (sessions from 2023 on). It is not served by
an MCP tool yet; query the database directly. What a row means, how it was
checked against the 2025 session, and the query for "bills that touch the same
section" are in
**[`docs/VALIDATION-statute-refs.md`](./docs/VALIDATION-statute-refs.md)**.

## Coverage matrix

The Legislature serves its records from two APIs, and a session's **plane**
says which one it comes from. It does not say whether the session is sitting.

- **Live API** (`plane: live`): full detail. Bills, actions, roll-call votes
  with each member's ballot, hearings, committees, legislators, staff,
  documents and extracted text. A session stays here after it adjourns, until
  the Legislature moves it to the archive; the 2025 session is still here. It
  keeps its full detail and is still scraped on the same schedule as the
  current session, because the record goes on receiving corrections.
- **Archive API** (`plane: archive`): bills and their full action history
  only. It exposes no roll-call ballots, hearings, committees or legislators.
  For these sessions, `documents` and `text` in the table did not come from
  the archive API: they were added by a one-time backfill from the
  Legislature's document service, which holds bill documents back to the 2001
  session. The 1999 session has none there, so it carries bills and actions
  alone.

The table lists what each session carries. It is generated from
`data/sessions.json` and rewritten by the scrape whenever a session's coverage
changes, so do not edit it by hand. Bill counts and the time of the last scrape
change with every run and are not shown here: read them from
`data/sessions.json`, from the server's `list_sessions` tool, or with
`uv run python -m pipeline.monitor.coverage_table --full`.

<!-- coverage-table:start (generated; see pipeline/monitor/coverage_table.py) -->
| Ordinal | Session | Source API | Coverage |
| --- | --- | --- | --- |
| 20271 | 2027 Regular Session (70th Legislature) | live | bills, actions, votes, ballots, hearings, committees, legislators, staff, documents, text |
| 20251 | 2025 Regular Session (69th Legislature) | live | bills, actions, votes, ballots, hearings, committees, legislators, staff, documents, text |
| 20231 | 68th Regular Session | archive | bills, actions, documents, text |
| 20211 | 67th Regular Session | archive | bills, actions, documents, text |
| 20191 | 66th Regular Session | archive | bills, actions, documents, text |
| 20172 | November Special Session | archive | bills, actions, documents, text |
| 20171 | 65th Regular Session | archive | bills, actions, documents, text |
| 20151 | 64th Regular Session | archive | bills, actions, documents, text |
| 20131 | 63rd Regular Session | archive | bills, actions, documents, text |
| 20111 | 62nd Regular Session | archive | bills, actions, documents, text |
| 20091 | 61st Regular Session | archive | bills, actions, documents, text |
| 20072 | May Special Session | archive | bills, actions, documents, text |
| 20071 | 60th Regular Session | archive | bills, actions, documents, text |
| 20052 | December Special Session | archive | bills, actions, documents, text |
| 20051 | 59th Regular Session | archive | bills, actions, documents, text |
| 20031 | 58th Regular Session | archive | bills, actions, documents, text |
| 20011 | 57th Regular Session | archive | bills, actions, documents, text |
| 19991 | 56th Regular Session | archive | bills, actions |
<!-- coverage-table:end -->

The backfill is **complete** for every session the document service holds,
20011 through 20231, and is an operator action per session (see "Historical
text backfill" in `docs/RUNBOOK-2027.md`). Some of those documents are image
scans with no text layer, so a session that lists `text` can still hold
individual documents without it; `get_bill_text` says so for each one.

To keep the repo clonable, the text for sessions before 2023 is **not
committed**: each of those sessions ships as a checksummed `text-<ordinal>.tar.xz` GitHub Release asset
("text pack"), pinned by `data/text-packs.json` and fetched automatically by
the deploy entrypoint (or manually with
`uv run python -m pipeline.jobs.fetch_text_packs`). Once unpacked, the DB
build indexes it exactly like committed text — search and `get_bill_text`
work identically. The rest of the git-scraped record for those sessions
(`documents-index.json`, changelog entries, `sessions.json` coverage) stays
committed as usual.

## Freshness semantics

- **`last_scraped`** (per session, in `sessions.json` and each tool's `_meta`)
  is when the scrape last ran — not when the legislature last acted.
- **`data_built_at` / `data_git_commit`** describe the derived database: it is
  built once per commit of `main` (in CI, published as a release asset) and the
  MCP server installs the build matching its checkout — or rebuilds locally if
  it is missing — so a tool response's `_meta` always matches the current
  checkout.
- **The changelog is not retroactive.** `whats_new` reports only changes
  recorded by scrapes run after changelog integration (2026-07-05); it is not a
  full history of a session.
- Archive sessions are closed: their derived output is byte-stable across
  rebuilds.

## Rebuilding

```sh
uv sync
uv run python -m pipeline.db.build          # data/ -> data/db/mt_legislation.db
uv run pytest -q                            # full test suite
```

## Provenance & license

- **Code** — BSD 3-Clause: [`LICENSE`](./LICENSE).
- **Underlying data** — bill, action, vote, and document records are public
  record from the Montana Legislature's API (`api.legmt.gov`). Redistributed
  as-is with per-session provenance in `data/sessions.json`. No licence is
  claimed over them.
- **Derived data** — what this project computes from those records (statuses,
  progress, changelog, statute references, extracted text) is dedicated to
  the public domain under CC0 1.0: [`LICENSE-DATA.md`](./LICENSE-DATA.md).
- **Procedure derivation** — the classification/progress/vote logic and its
  config (`pipeline/config/*.json`, `pipeline/derive/`) are a faithful port of
  Montana Free Press's [capitol-tracker-2025](https://github.com/mtfreepress/capitol-tracker-2025),
  used under its **BSD 3-Clause** license (© 2022–2025 Jacob Olness & Eric
  Dietrich / Montana Free Press). Full notice: [`NOTICE`](./NOTICE); each ported
  config file also records its `source`.

## Reporting a data error / Corrections

If something here does not match the Legislature's record, open a
[**Data accuracy report**](https://github.com/techxorcist/mt-legislation-context/issues/new?template=data-accuracy.yml).
Corrections are made by a code fix or a fresh scrape. Where neither can remove a
wrong record, the maintainer removes it in a commit of its own that says so. The
git history records what changed and when.
[`CONTRIBUTING.md`](./CONTRIBUTING.md) says what else is welcome. Report
security problems privately, as [`SECURITY.md`](./SECURITY.md) describes.

## Operators

Running the live scrape into the 2027 session, toggling crons, monitoring
vocabulary drift, and the full-corpus OCR run are all covered in
**[`docs/RUNBOOK-2027.md`](./docs/RUNBOOK-2027.md)**.

**Issue and pull request numbers.** This repository was published in January
2027 from a private predecessor, without its history. Numbers cited in the
docs and code comments (`#28`, `PR #121`) refer to that earlier tracker, not to
this repository's issues and pull requests. The text around each citation
says what was decided.

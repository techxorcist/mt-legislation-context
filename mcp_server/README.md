# mt-legislation MCP server

A local, network-free [MCP](https://modelcontextprotocol.io) server over the
derived Montana legislation database. Its read-only tools let an
AI agent (Claude Code, Claude Desktop, or any MCP client) query bills, actions,
votes, bill text, legislators, committees, and a live-session changelog.

- **Data source:** the [bills.legmt.gov](https://bills.legmt.gov) API, ingested
  and derived by this repo's pipeline into `data/db/mt_legislation.db`.
- **Transport:** stdio. Tool results are answered from the local SQLite DB
  (opened read-only). The one exception is a **PDF link**: for documents whose
  text could not be extracted, the server reads the document's download URL
  from the docs service's listing for that bill at request time (the
  `DocumentLink` attribute; nothing is stored). It is best-effort — any failure
  degrades to returning the document id with no link — and
  `MT_LEG_DISABLE_PDF_LINKS` suppresses the call entirely for air-gapped use.
- **Freshness:** the DB must match the checkout's git commit. The stdio server
  rebuilds it on startup if it is missing or stale (~30 s locally for the full
  corpus) and blocks on that. The remote server never blocks and, by default,
  never rebuilds: it serves the existing DB (even a stale one) immediately and
  in the background downloads the prebuilt artifact that `build-db.yml`
  publishes for every commit of `main` (`pipeline/jobs/db_artifact.py`),
  verifies it and swaps it in — about a minute of I/O. A local rebuild on the
  server happens only as a guarded fallback (`MT_LEG_DB_SOURCE`, see
  `mcp_server/refresh.py`). `/healthz` answers `{"status": "building"}` and
  MCP requests 503 + Retry-After only when no *servable* DB exists. Every tool
  response carries a `_meta` block: `{data_built_at, data_git_commit, sessions:
  {ordinal: last_scraped}, upstream_checked_at, stale, stale_after_hours}`.
  `last_scraped` only moves when a scrape changes something; every successful
  scrape (changes or not) reports the data tree it left on `main` to the
  authed `POST /checked`, and `upstream_checked_at` is the newest such report
  for the data being served (`mcp_server/freshness.py`). `stale` is true when
  that is older than `MT_LEG_STALE_AFTER_HOURS` (default 26; lower it in
  session). Null on the stdio server, or until the first report for a tree.
- **Schema guard:** a stale DB is served, a *differently-shaped* one is not. The
  build stamps `meta.schema_version`; if it doesn't match the running code's
  `SCHEMA_VERSION`, the DB is refused rather than queried against a schema it
  doesn't have. An artifact built for another schema is reported, not
  installed, and the fix is `fly deploy` — see "Deploying a schema change" in
  `docs/RUNBOOK-2027.md` §9. Bump `SCHEMA_VERSION` in the same commit as any
  `schema.sql` change.

## Registration

### Claude Code (CLI)

```sh
claude mcp add mt-legislation -- \
  uv --directory /path/to/montana_legislation run python -m mcp_server.server
```

Replace `/path/to/montana_legislation` with the absolute path to this checkout.

### Claude Desktop (JSON)

Add to `claude_desktop_config.json` (macOS:
`~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "mt-legislation": {
      "command": "uv",
      "args": [
        "--directory", "/path/to/montana_legislation",
        "run", "python", "-m", "mcp_server.server"
      ]
    }
  }
}
```

### Options

- `MT_LEG_DB_PATH` (env) — override the DB path. Defaults to
  `data/db/mt_legislation.db`.
- `--no-rebuild` (arg) — skip the startup freshness check. The DB must already
  exist. Used by the integration tests.

## Tool cheat sheet

| Tool | Purpose | Key args |
| --- | --- | --- |
| `list_sessions` | Sessions + coverage + bill counts | — |
| `search_bills` | FTS / filtered bill search; each hit carries sponsor, carrier, drafter, fiscal analyst | `query`, `session`, `status`, `sponsor`, `drafter`, `bill_type`, `limit`, `offset` |
| `search_drafts` | Unintroduced LC drafts, paged: keyword (title + subjects), subject, requester, drafter, status and changed-since filters; `compact` rows; each with requester name and bills.legmt.gov `url` | `query`, `match`, `subject`, `requester`, `requester_type`, `drafter`, `status`, `changed_since`, `compact`, `session`, `limit`, `offset` |
| `facet_counts` | Counts of a session's drafts and/or bills grouped by one property, with the `search_drafts` filters; the distribution without paging | `group_by` (`subject`, `status`, `drafter`, `requester`, `requester_type`, `party`), `scope` (`drafts`, `bills`, `both`), `query`, `match`, `subject`, `requester`, `requester_type`, `drafter`, `status`, `changed_since`, `session`, `limit` |
| `get_bill` | One bill: metadata, people (sponsor, carrier, drafter, fiscal analyst, requester), hearings, documents, counts | `bill_key`, `session` |
| `get_bill_actions` | Chronological action history (+linked votes) | `bill_key`, `session`, `major_only` |
| `get_vote` | Votes on a bill; full ballot roll with `vote_id` (+`source` to disambiguate) | `bill_key`, `session`, `vote_id`, `source` |
| `get_bill_text` | Character slice of an extracted document | `bill_key`, `doc_type`, `version`, `offset`, `limit` |
| `search_bill_text` | FTS over extracted document text (snippets) | `query`, `session`, `limit` |
| `get_legislator` | Profile, committees, sponsored and carried bills, vote stats | `name_or_district`, `session` |
| `get_committee` | Roster, hearings, bills acted on | `name`, `session` |
| `whats_new` | Changelog since a timestamp (primary live tool) | `since`, `session`, `bill_key`, `change_types`, `limit`, `offset` (pages with `total` / `next_offset`) |

### Conventions

- **Session default:** when `session` is omitted, tools use the newest session
  that has bills (no ordinals are hardcoded). Sessions are addressed by
  **ordinal** (`20251`, `20271`), never by the upstream `session_id` (`2`,
  `3`); an explicit `session` that is not an ordinal in `list_sessions`
  returns `error` naming the valid ordinals, and points out the `session_id`
  trap when the value matches one.
- **Bill keys are tolerant:** `"HB 2"`, `"hb2"`, and `"HB-2"` all resolve.
- **Names are whitespace-tolerant:** `get_legislator("Gayle Lammers")` finds a
  roster entry recorded upstream as `"Gayle  Lammers"`.
- **Pagination:** `get_bill_text` returns at most `limit` characters; page
  through a long document with `offset`. `total_chars` is the full length.
- **Keyword matching:** `query` on `search_drafts` and `facet_counts` is a
  case-insensitive substring of the title or of any subject by default, so a
  short term matches inside longer words ("AI" finds "paid"). `match="word"`
  matches whole words instead, against the same title and subjects: runs of
  whitespace are equivalent, a trailing `*` is a word prefix (`data center*`
  finds "data centers"), and every other character is literal. Any other
  `match` value returns `error`. The `subject` filter is a substring either
  way. `search_bills` has no `match`: its `query` is a full-text search,
  which is already word-based.
- **Search paging:** `search_bills` and `search_drafts` return at most
  `limit` rows plus `total`, the full match count, and `next_offset`, the
  `offset` for the next page (`null` on the last one). `search_bills` caps
  `limit` at 200; `search_drafts` caps it at 100 full rows or 200 `compact`
  ones (~55-66 KB). Order is stable (bill number then key; LC number), so
  walking pages enumerates a whole session without gaps or repeats.
- **Timestamps:** upstream status times (`draft_status_date`, action dates,
  `detail.status_date`) are naive Montana local time, as the Legislature
  records them. Changelog `ts` is UTC.
- **People on a bill:** `sponsor` and `carrier` (the member who carries the
  bill in the second chamber) are `{id, name, party, district}`; `drafter` and
  `fiscal_analyst` (Legislative Services staff) are `{id, name, title}`;
  `requester` is `{type, id, name, party, district}`, where `type`
  (`LEGISLATOR`, `AGENCY`, `NON_STANDING_COMMITTEE`, `STANDING_COMMITTEE`)
  says which table the id belongs to (legislators, `/legislators/v1/organizations`,
  committees -- an interim committee of the previous legislature requests the
  next session's bills); party and district are for legislators. The scrape
  resolves names into `raw/<ordinal>/requesters.json`. Each is `null` when not
  recorded; an id that does not resolve keeps `name: null`. `get_legislator`
  also takes a legislator id ("135"). `drafter="..."` on `search_bills`
  matches the drafter's name, not an id (the staff table re-registers people
  under new ids). Archive sessions carry the drafter (no title) but no
  carrier or fiscal analyst. Staff email addresses are never stored.
- **Errors** are returned as `{"error": "..."}` (plus `_meta`), never
  exceptions — e.g. an unknown bill key, session, or committee. Every bill
  tool (`get_bill`, `get_bill_actions`, `get_vote`, `get_bill_text`) returns
  the same `bill 'HB 2' not found in session 20271` error for a bill the
  session does not have, so an empty `actions`/`votes` list always means the
  bill exists and has none yet.
- **LC numbers and the draft state:** all four bill tools accept an LC number
  ("LC 111", "lc0111"), and with `session` omitted resolve it in the newest
  session holding that LC. An introduced LC is its bill, on every tool. An LC
  in neither table is the not-found error above, spelled `LC0111`. An LC
  that is still a draft is a third state, never "not found": `get_bill`
  returns the draft, and `get_bill_actions`, `get_vote` and `get_bill_text`
  return `error` saying it is an unintroduced draft, with `is_draft: true`,
  `lc_identifier` and `url` (its bills.legmt.gov page).
- **Text search states how it ordered its hits:** `search_bill_text` returns
  `ranked: true` with hits best-first (bm25). Ranking has to score every
  matching document, so its cost grows with how common the words are; when
  an estimate from the index's term frequencies exceeds
  `MT_LEG_FTS_RANK_BUDGET` (default 300000 term occurrences; in practice
  searches made only of words like "the" or "of"), the first `limit` matches
  come back in document order with `ranked: false` and a `ranking_note`.
  Adding one specific word brings ranking back. Searches are also confined
  to the requested session's rows, using the rowid range the DB build
  records per session (`meta` `text_rowids_<ordinal>`); a DB built before
  that was recorded is searched without the bound.
- **Empty searches explain themselves:** when `search_bills` or
  `search_bill_text` finds nothing in a session that has no bills (or no
  extracted documents) at all, the response carries a `note` saying so, to
  separate "no match" from "nothing to search yet".

## Server instructions

The server sends cross-tool guidance to every client in the MCP `initialize`
result (`instructions`): how the `session` default works, when to check
drafts as well as bills, which tools take an LC number, substring versus
whole-word search, paging, time zones and citations. The text is the
`SERVER_INSTRUCTIONS` constant in [`server.py`](./server.py), the one source
for the stdio and the remote server. It states rules, never session-specific
facts (ordinals, counts, dates), and names every tool;
`tests/test_server_instructions.py` enforces both.

Clients read it when they connect and keep it. After a change is deployed,
each connector has to be refreshed or reconnected to pick it up.

## Remote (HTTP) server

For hosted use (Fly.io), `python -m mcp_server.remote` wraps the same tools
over MCP **streamable HTTP** with bearer-token auth, so any client that
supports HTTP transport + custom headers can connect without a local
checkout. Data still lives entirely in a SQLite DB; the difference is the
DB is refreshed on a shared, always-on server instead of at each local
startup.

### Endpoints

| Endpoint | Method | Auth | Purpose |
| --- | --- | --- | --- |
| `/mcp` | POST | bearer | MCP streamable-HTTP session (the actual tool calls) |
| `/healthz` | GET | none | Liveness + freshness (`status` `ok`/`building`, `git_commit`, `built_at`, `rebuilding`) and provenance (`db_source`, `last_refresh`, `last_local_build`) — 200 even while the first DB is installed |
| `/refresh` | POST | bearer | Fire-and-forget: git pull, then install the commit's prebuilt DB artifact (202); pinged by `build-db.yml` after it publishes |
| `/.well-known/*` | any | none | **Deliberately 404.** OAuth discovery (RFC 9728) — see below |
| `/register` | any | none | **Deliberately 404.** OAuth dynamic client registration (RFC 7591) |

### Presenting a token

Two vehicles, both checked in constant time against every configured token:

1. **`Authorization: Bearer <token>` header** — preferred, and what every
   example here uses.
2. **Path-embedded: `/t/<token>/mcp`** — for clients that cannot send custom
   headers. The `/t/<token>` prefix is stripped before routing, so `/t/<tok>/mcp`
   and `/mcp` reach the same handler. A token in a URL leaks far more easily
   than one in a header (history, referrers, intermediary logs), so treat this
   as a fallback and issue such clients a dedicated, separately revocable
   token. Path tokens are scrubbed from application logs *and* the uvicorn
   access log; see `redact_path` and `AccessLogTokenScrubber`.

If both are present, the header wins.

### Why OAuth discovery must 404, not 401

Claude.ai (and other MCP clients) run an OAuth discovery cascade **before**
falling back to configured credentials: they probe
`/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`,
then `POST /register`. RFC 9728 requires those to be reachable *without*
credentials.

This server has no OAuth, so it must answer **404** ("no OAuth here — use the
credentials I was given"). Answering **401** instead reads as "OAuth is required
but its metadata is unreadable", and the client never reaches the bearer token —
connector setup fails with an auth error even though the token is perfectly
valid. `BearerAuthMiddleware` therefore exempts these paths unconditionally
(`DISCOVERY_PREFIXES` / `DISCOVERY_PATHS` in `auth.py`).

**Do not add these paths back under auth.** Existing connectors would keep
working (they run off stored config), so the breakage shows up only for *new*
connector setups — which is exactly what makes it hard to spot.

### Client registration

```sh
claude mcp add --transport http mt-legislation \
  https://mt-legislation-mcp.fly.dev/mcp \
  --header "Authorization: Bearer <token>"
```

Claude Desktop or any other MCP client that supports streamable HTTP with
custom headers: point it at the same URL with an
`Authorization: Bearer <token>` header — the JSON config shape varies by
client, but the URL + header are all that's needed.

### Environment variables

| Var | Meaning |
| --- | --- |
| `MCP_AUTH_TOKENS` | Required. `token:name,token:name` pairs (tokens must not contain `:` or `,`). Mint with `openssl rand -hex 32`. The server refuses to boot if unset. |
| `MT_LEG_REPO_ROOT` | Root of the data repo checkout (default `/data/repo` in the container). |
| `MT_LEG_DB_PATH` | Override the DB path (default `<repo_root>/data/db/mt_legislation.db`). |
| `MT_LEG_POLL_INTERVAL` | Seconds between background refresh polls (default 3600; `0` disables). |
| `MT_LEG_AUTH_STATS_CLIENTS` | Comma-separated token *names* allowed to read `GET /auth-stats` (rejected-request counts, with client addresses). Unset: nobody, every token gets 403. |
| `PORT` | Listen port (default 8080). |
| `MT_LEG_REPO_URL` | Entrypoint-only: data repo to clone/pull (default `https://github.com/techxorcist/mt-legislation-context.git`). |
| `MT_LEG_DISABLE_PDF_LINKS` | Set to any value to skip the outbound PDF-link resolution (tests, air-gapped use). Documents then return an id with no link. |
| `MT_LEG_TEXT_PACK_BASE_URL` | Override the text-pack download base (mirrors, `file://` in tests). |
| `GIT_TOKEN` | Only for a private copy of the repository; leave unset otherwise. A fine-grained PAT so the boot-time clone/pull in the entrypoint can authenticate, also used to download release assets (text packs and the DB artifact). |
| `GITHUB_TOKEN` | Alternative to `GIT_TOKEN` for authenticated text-pack fetches (locally: `GITHUB_TOKEN=$(gh auth token)`). |

### Token issuance / rotation

Edit the `token:name` mapping and set it with
`fly secrets set MCP_AUTH_TOKENS="tok1:jason,tok2:github-actions"` (this
restarts the machine). Removing an entry revokes that token immediately on
restart. Never reuse a revoked token string — mint a fresh one. For the
step-by-step when onboarding someone, see the "Adding a user checklist" in
[`docs/RUNBOOK-2027.md` §9](../docs/RUNBOOK-2027.md#9-remote-mcp-server-flyio).

Rotation is not transparent to clients. A connector still holding the old
token does not fail quietly: it retries the full discovery + auth cascade
indefinitely. Rejected requests are rate-limited per client address, or per
/64 for IPv6 (10 at once, then 10 a minute): past that the answer is 429 with
`Retry-After`. The log carries a `429 started` line, a `429 ongoing` count
every hour, and a `429 ended` count after a minute without a 429, not a line
per request. Requests with a valid token are never limited,
and neither are `/healthz` or the OAuth discovery paths. Tell the holder to
update the connector, and confirm the noise stops. Boot logs list every
configured token as `name(sha256:<fp>)`, and each logged rejection carries the
presented token's fingerprint, so `fly logs` will tell you *which* token a
failing client is sending without ever printing its value.

### Local smoke test

```sh
MT_LEG_POLL_INTERVAL=0 MCP_AUTH_TOKENS="$(openssl rand -hex 32):me" \
  uv run python -m mcp_server.remote --host 127.0.0.1 --port 8899
```

```sh
H='%{http_code}\n'
curl -s http://127.0.0.1:8899/healthz                      # 200, no auth needed
curl -s -o /dev/null -w "$H" http://127.0.0.1:8899/mcp     # 401, no bearer token
# Must be 404, never 401 — a 401 here breaks new connector setup (see above):
curl -s -o /dev/null -w "$H" \
  http://127.0.0.1:8899/.well-known/oauth-protected-resource
```

## Coverage caveats

- **Archive-plane sessions** (everything except the current live session) carry
  bills + actions, and — for 20011 through 20231 — documents and extracted
  text. They have no ballots, hearings, committee rosters, or legislator
  roster: the archive API does not expose them. 19991 is bills + actions only
  (its documents are absent upstream).
- **Draft text is not carried.** The pipeline ingests no text for
  unintroduced LC drafts, including those whose text the Legislature has
  posted. `get_bill_text` on such an LC says so and returns the draft's `url`;
  text appears here once the draft is introduced as a bill.
- **Fiscal notes** are indexed but usually text-less: their source PDFs are
  image scans. `get_bill_text(..., doc_type="fiscal_note")` returns empty text
  and an explanatory `note`.
- **`whats_new`** only reports changes recorded by scrapes run after changelog
  integration (2026-07-05). It is not a retroactive history of the full session,
  with one exception: a session that has not convened gets its drafting
  history replayed once from the drafts' own status lists (`detail.seeded`,
  `ts` = upstream time in UTC). Every scrape also checks each draft's status
  list against the changelog and reports any dated status with no entry
  (`detail.backfilled`, `ts` = that scrape, `detail.status_date` = when it
  happened), so a status one scrape misses arrives with the next; the first
  scrape with this check (2026-11) backfills about 220 such entries at once.
  Upstream keeps no title history, so a draft
  retitled before its session's drafts were first scraped has no
  `draft_title_changed` entry. A draft moved to a different drafter emits
  `draft_drafter_changed` (`detail.old_drafter` / `detail.new_drafter`); a
  first assignment does not, because its "(LC) Drafter Assigned" status
  already reports it. `ts` of a diffed entry is the scrape's start
  time, and entries reach the server only after commit, DB build and
  install, so `since=<time of last poll>` can skip a whole scrape. Poll with
  `since=<previous response's _meta.upstream_checked_at>` instead (keep the
  old cursor while it is null) and drop repeats by
  `(ts, bill_key, change_type, summary)`: the newest batch comes back once,
  and row `id`s change across DB rebuilds. Before the session the scrape runs
  daily.
- **Parity:** `tests/parity` compares every LC draft upstream with what the
  server answers (`parity.yml`, dispatched daily at 13:05 UTC; run it after
  every deploy). Opt-in locally: `MT_LEG_PARITY=1 uv run pytest tests/parity`.
  An upstream retitle (or subject, drafter or requester change) the server
  has not scraped yet is a warning, and fails only if the next scrape does
  not pick it up.

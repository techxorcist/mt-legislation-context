# Operator runbook — the 2027 session

Everything an operator needs to carry this repo through the provisioning,
running, and closing of the **2027 regular session (70th Legislature)**, plus
recovery playbooks. Commands assume you are at the repo root with `uv` installed
and `gh` authenticated.

Key facts that don't change:

- **Sessions are identified two ways.** A storage **ordinal** (e.g. `20271` for
  the 2027 regular session — `YYYY` + `1` for regular, `2`/`3`… for specials)
  and, on the live plane, an API **`sessionId`** (a small integer the API
  assigns; 2025 was `2`). The archive plane's `sessionId` *equals* the ordinal.
- **`legislatureOrdinal`** is the legislature number (2025 = 69, 2027 = **70**).
- Config lives in [`pipeline/config/session.json`](../pipeline/config/session.json);
  the honest per-session data record lives in `data/sessions.json`.
- Two API hosts: primary `https://api.legmt.gov`, fallback
  `https://bearbeta.legmt.gov` (see [recovery](#6-recovery-playbook)).

This runbook describes the system **as it is**. Pre-session work that would
change it is planned separately, and each of those documents says what it costs
and when its maintenance window has to fall:

- [`PLAN-incremental-rebuild.md`](./PLAN-incremental-rebuild.md) — rebuild only
  the bills that changed, instead of all 17 sessions every scrape. Needs a
  schema bump, so it needs a window **before January 2027** ([§9](#9-remote-mcp-server-flyio)).
- [`PLAN-document-recovery.md`](./PLAN-document-recovery.md) — the 4,226 OCR
  candidates and the 11 failed downloads ([§5](#5-fiscal-note-ocr--full-corpus-run),
  [§10](#10-historical-text-backfill-text-packs)).
- [`legmt-docs-service-report.md`](./legmt-docs-service-report.md) — the
  upstream-facing bug report for legislative IT.
- [`SRE-scaling.md`](./SRE-scaling.md) — what breaks and what it costs as the
  audience grows.

---

## 1. Provisioning watch — detecting and wiring the 2027 session

**The signal.** `watch-session.yml` runs daily and opens a GitHub issue titled
*"2027 session provisioning detected?"* when the live active `sessionId` flips or
a newer session appears. Provisioning stays a **reviewed human/agent commit** —
the watcher only raises the flag. You can also run it locally:

```sh
uv run python -m pipeline.jobs.watch_session --format json
```

**Verify against raw payloads before editing config.** Two verified endpoints:

```sh
# The API's current active live sessionId (this is the number that flips when
# 2027 is provisioned). Returns e.g. {"id": 1, "sessionId": 2} — note sessionId:
curl -s https://api.legmt.gov/bills/v1/activeSessions/getActiveSession | jq

# The archive session list — confirms the ordinal (== legislature number)
# convention. Each entry is {sessionId, ordinal, sessionName, sessionYear}:
curl -s https://api.legmt.gov/archive/v1/sessions | jq 'sort_by(.sessionId) | .[] | {sessionId, ordinal, sessionName, sessionYear}'
```

Confirm and record: the API `sessionId` for 2027 (from the active endpoint), the
storage ordinal `20271` (2027 regular), and `legislatureOrdinal` `70` (the 70th
Legislature — the archive list shows the ordinal→legislature pattern, +1 per
regular session). If unsure of the live session's exact numbers, sanity-check a
known bill via `pipeline.fetch` before committing config.

**Edit `pipeline/config/session.json`.** Point `active` at the new session and
add its per-session entry:

```jsonc
"active": {"sessionId": <NEW_ID>, "sessionOrdinal": 20271, "legislatureOrdinal": 70},
...
"20271": {
  "name": "2027 Regular Session (70th Legislature)",
  "endDate": "2027-04-30",          // provisional; set the real sine die when known (see below)
  "legislatureOrdinal": 70,
  "sessionOrdinal": 20271,
  "sessionId": <NEW_ID>,            // the live API's id; what --all-live scrapes by
  "houseBlastThreshold": 55,        // verify the House rule hasn't changed (below)
  "budgetBills": ["HB 1","HB 2","HB 3","HB 4","HB 5","HB 6","HB 7","HB 8","HB 9","HB 10","HB 11","HB 12","HB 13","HB 14","HB 15"],
  "plane": "live"
}
```

`active` is what the `scrape_live` and `sync_documents` CLIs default to. The
scheduled scrape does not use it: it runs `--all-live`, which is **every
`sessions` entry with `"plane": "live"` and a `sessionId`**, one after another
into one data commit. So after this edit the scheduled run covers 2027 *and* keeps
scraping 2025, which still receives upstream corrections (the August 2026
vocabulary migration rewrote its statuses more than a year after sine die).
Leave 2025's `sessionId` in place; it stops being scraped the day its plane
flips to `archive`, and not before.

Also flip the **previous** live session (`20251`) from `"plane": "live"` to
`"plane": "archive"` **only after** it has migrated to the archive API (see
[§8](#8-session-end-procedure)) — not before.

Per-session constants:

- **`endDate`** — set provisionally to the expected late-April sine die. Update
  to the actual adjournment date once the session ends. `endDate` only gates
  post-session retroactive-blocking logic (`progress.py` compares it to the
  build clock), so during the live session any near-future date is fine; get it
  right at session end.
- **`houseBlastThreshold`** — `55` is the standing rule (votes needed to blast a
  bill out of committee in the 100-member House). Verify it hasn't changed:
  check the adopted House Rules for the 70th Legislature (the "silver bullet" /
  blast-motion rule). If it changed, update the value; the effect is bounded to
  the blast-motion progress hint.
- **`budgetBills`** — HB 1–15 by convention; confirm against the session's
  actual appropriations bills. (Note: budget-bill *classification* is driven by
  `pipeline/config/bill_types.json`'s `key_in` list, which also lists HB 1–15;
  update both if the convention changes.)

Then seed data and rebuild:

```sh
uv run python -m pipeline.jobs.scrape_live --session-ordinal 20271      # first full live scrape of 20271
uv run python -m pipeline.jobs.sync_documents --session-ordinal 20271   # bill text / fiscal notes
uv run python -m pipeline.db.build
uv run pytest -q
```

(`--all-live` does the same for every live session at once; `--session-ordinal`
is repeatable. Both jobs refuse an ordinal whose entry has no `sessionId`.)

Commit config + first data snapshot together with a reviewed message.

**What the first scrapes look like.** Provisioning upstream runs months ahead
of the session: 2027 (`sessionId 3`) appeared in September 2026 with its LC
drafts, but the bills-search records all have `billType`/`billNumber` null
until introduction, no standing committees exist, and only holdover members
carry a `20271` membership (31 on 2026-10-18) until the newly elected body is
seated (the API's `firstCountDate` is 2026-12-05). The scrape handles that
state as the truth,
not as drift: drafts are not bills (`is_introduced_bill`), so `bills/` stays
empty and `sessions.json` records `bill_count: 0`. The drafts themselves are
kept in `raw/<ordinal>/drafts.json` (`draft_count` in `sessions.json`, the
`drafts` table, `search_drafts` and LC keys on `get_bill`), and the changelog
reports them as `draft_requested` / `draft_status_changed` /
`draft_title_changed` / `draft_subjects_changed` / `draft_drafter_changed` /
`draft_removed`.
On introduction a draft leaves `drafts.json` and its bill's `bill_introduced`
entry carries the LC (`detail.lc_identifier`). The first scrape that writes
a session's `drafts.json` emits no diff events (nothing to diff against),
but while the session has no introduced bills the scrape replays the
drafting history once from each draft's upstream status list
(`detail.seeded`, `ts` = upstream time) and records `draft_history_seeded`
in that session's `sessions.json` entry. For 2027 the replay runs on the
first scrape after the change that added it (the existing `drafts.json` of
2026-10-24 is replayed, then diffed as usual). After the diff, every scrape
compares each draft's status list with the changelog itself and appends a
`draft_status_changed` for any dated status no entry accounts for
(`detail.backfilled`, `ts` = scrape time; the scrape summary counts them in
`draft_statuses_backfilled`). A steady non-zero count means the diff is
missing something, and the parity check fails on it: a backfilled entry
for a status set after `MT_LEG_PARITY_BACKFILL_CUTOFF` (default: the last
scrape before the diff compared status ids, so the one-time backlog of
about 220 entries passes). Only holes are filled: statuses older than the
first one the log accounts for, and drafts with no logged event, are left
to the replay. The parity check matches the same way, by status time.
Upstream times are naive
Montana local; the changelog converts to UTC. Requester names come from
`raw/<ordinal>/requesters.json`, written every scrape from the legislator,
organizations, and this and the previous legislature's committee lists.
A draft record that fails validation is skipped with a warning
(`drafts_skipped` in the scrape summary) rather than aborting the run, and a
duplicated LC keeps its newest record. The `drafts` table stays empty after a
deploy until the next scrape writes `drafts.json`, so run
`gh workflow run scrape.yml` once the v3 DB artifact is live; that first
scrape also writes the 2025 session's never-introduced LCs. Deploy promptly
after merging: an older image that rebuilds the DB from pulled data has the
v2 changelog CHECK and will reject the first `draft_*` event.
And `check_roster_sanity`
**waives its 140-legislator floor while the session has zero introduced
bills**, logging a warning instead of exiting 3. The floor is a hard gate again
from the first introduced bill — introduced bills with a missing roster means
ballots would orphan, and the run goes red as it should. The drop-fraction
check (a roster that exists but is mostly filtered out) is never waived. So
`active` can point at 2027 as soon as it is provisioned; expect the scheduled
scrape to log the warning until the roster lands, then go quiet.

---

## 2. Scrape cadence in `dispatch_schedule.json`

The scrape's clock is the Fly dispatcher
([§12](#12-workflow-dispatcher--the-clock-for-scheduled-workflows));
`scrape.yml` itself carries no cron.
[`pipeline/config/dispatch_schedule.json`](../pipeline/config/dispatch_schedule.json)
holds three `scrape.yml` entries, and exactly one is `enabled` at a time
(`tests/test_dispatch_workflows.py` enforces it):

- **Daily canary** `17 12 * * *` — the interim cadence. A red run is your alarm
  that the scrape/doc-sync path broke. If the red step is "Fail the run if
  anything was left out", the run was **partial**: whatever succeeded was
  committed and served, and the next run retries the rest, so act only if it
  keeps happening. Red at any earlier step means nothing from that run was
  committed (unless the commit step itself is green).
- **In-session** `*/30 * * * *` — every 30 min, around the clock, seven days.
  **Enable when the 2027 session opens** (early Jan 2027) and disable the
  canary. There is no hour or day window on purpose: cron fields are UTC, so a
  window written for the Montana working week skips Saturday evening and runs
  on Sunday evening.
- **Post-session** `0 * * * *` — hourly. Enable when the session **adjourns
  sine die** (and disable in-session) to catch the trickle of veto/interim
  actions; back to the canary once the session is archived.

Each toggle is a reviewed commit **followed by a dispatcher redeploy**
([§12.2](#122-deploy)): the Machine runs the copy baked into its image, so
the commit alone changes nothing. The server's `MT_LEG_STALE_AFTER_HOURS`
follows the cadence ([§12.3](#123-changing-the-cadence-session-open-and-close)).

---

## 3. The repository is public

This repository is public, and the in-session cadence depends on it. GitHub
Actions minutes are **free and unmetered on public repositories** but
**metered on private ones**: a 30-minute scrape, with the build and uptime
runs that follow it, uses more than a private repository's monthly allowance.

What follows from being public:

- **Issues, pull requests and Actions run logs are readable by anyone.** The
  alert workflows write counts and statuses to them, never client addresses
  or tokens. Keep it that way when editing one.
- **The server needs no GitHub credential.** The clone, the pull and the
  release-asset downloads are all anonymous.
- **A private copy is different on both counts.** It pays for minutes, so
  lengthen the cadence in [§2](#2-scrape-cadence-in-dispatch_schedulejson), and its server needs `GIT_TOKEN`
  (see "Running from a private copy" in
  [§9](#9-remote-mcp-server-flyio)).

---

## 4. Action-vocabulary drift monitoring

Each scheduled scrape runs the unmatched-action monitor
([`pipeline/monitor/report.py`](../pipeline/monitor/report.py)). Any action
description not in
[`pipeline/monitor/unmatched-baseline.json`](../pipeline/monitor/unmatched-baseline.json)
is **new** and opens/updates the pinned issue *"Unmatched action strings"*.

**Vetting a flagged string** — is it a real, meaningful legislative action the
ported classifier should recognize, or drafting/procedural noise?

```sh
# Reproduce locally and see the new strings + counts:
uv run python -m pipeline.monitor.report --format json | jq '.new'
```

Two sanctioned outcomes, both a reviewed commit:

1. **It's a real action the classifier should match.** This is the **one**
   sanctioned reason to edit
   [`pipeline/config/actions.json`](../pipeline/config/actions.json) — add an
   entry mirroring MTFP's shape, **with a `source` comment** noting it was added
   here (the rest of the file is a verbatim MTFP port; never invent flags).
   Re-run the derivation/tests.
2. **It's benign noise** (drafting bookkeeping, a voice-vote variant, etc.) that
   carries no flag we derive from. **Add it to `unmatched-baseline.json`**
   (regenerate with `pipeline.monitor.report` / the gather helper) so the
   monitor treats it as known. Do **not** touch `actions.json`.

The gate test (`tests/test_unmatched_gate.py`) enforces per-plane rates: **live
< 2%** (strict), **archive < 5%** (historical drafting vocabulary is legitimately
unmatched; see that file's docstring). If a live-session string pushes the live
rate up, prefer outcome 1. The same file holds the live plane to **zero**
unresolved rows (`test_live_plane_has_no_unmatched_pair`); its failure message
names each `(name|result)` pair and the bills that carry it. A live-plane row
is therefore cleared by outcome 1 or outcome 3 below, not by the baseline.

**The August 2026 vocabulary.** Since August 2026 the live API serves a short
name plus a `result` enum ("3rd Reading" + `BILL_PASSED`) where it used to
serve the outcome in the description ("3rd Reading Passed"), the vocabulary
`actions.json` is keyed by. The classifier translates: cleaned description as
a key first, then the `(cleaned name, result)` pair through
[`pipeline/config/legacy_keys.json`](../pipeline/config/legacy_keys.json),
generated by `pipeline.jobs.build_legacy_keys` from the 2025 session in both
vocabularies (`docs/PLAN-vocabulary-migration.md`). So a 2027 monitor hit can
be a third thing:

3. **A new `(name, result)` pair.** Find the `actions.json` key it stands
   for, add it to `MANUAL_PAIRS` in `pipeline/jobs/build_legacy_keys.py`
   with the reason, regenerate (`uv run python -m pipeline.jobs.build_legacy_keys`;
   the table marks the row `"manual": true`), run the tests, commit. Never
   hand-edit the table. If the pair stands for a key that does not exist,
   that is outcome 1 first. (The generator reads the July 2025 tree from a
   git tag this repository does not hold. Until it can run without it, make
   the `MANUAL_PAIRS` edit and add the identical entry to the table by hand
   in the same commit, at the end of `pairs` with `"count": 0` and
   `"manual": true`; `tests/test_build_legacy_keys.py` fails if the two
   disagree.)

> **Do not baseline a name that carries a result.** The monitor's baseline
> is keyed by the cleaned name alone. Closing an unmatched-strings issue for
> a new pair such as `3rd Reading|BILL_NOT_CONCURRED` (the 2027-01-01 case,
> this repository's issue #11) by adding `3rd Reading` to `unmatched-baseline.json` would mute
> every future unseen `3rd Reading` result, while the rows stay unclassified
> and the bills' statuses stop moving. Add the pair (outcome 3).

The table also carries four corrections. Two are for the inverted rows of
the August table (issue #44 of the earlier tracker). Two are for negative
third readings (`3rd Reading` + `BILL_NOT_CONCURRED` or `BILL_NOT_PASSED`,
this repository's issue #11): on
2027-01-01 upstream rewrote 17 third-reading results of 2025 to the negative
form, and six of those votes had carried and the bill had gone on. The guard
(`floor-vote-carried-and-bill-proceeded`) overrides upstream only when the
attached floor vote carried **and** a transmittal, return or enrolling row
follows before any later third reading or reconsideration; otherwise the row
keeps upstream's meaning (`3rd Reading Failed`). Each correction decides per
row on evidence and records the decision on the row (`actions.correction` in
the database, `correction` in `get_bill_actions`); the upstream `result`
stays on the row unchanged. A row the guard could not decide is marked
`review: true`. For a third reading that means one of: the vote carried on a
simple-majority bill but nothing has followed yet (in session this is the
window between the vote and the transmittal, during which the bill reads
'Probably Dead'; in 2025 the next row was dated the same day for four of
the six bills, the next day for HB 575 and two days later for SB 20), or a
transmittal follows a vote that failed or has no roll call attached. Nothing opens an issue for review rows yet, so during
the session check for them after a scrape:

```sh
sqlite3 data/db/mt_legislation.db "select bill_key, action_id, date, description, result, correction from actions where json_extract(correction,'$.review') = 1"
```

If Legislative Services fix the rows upstream, the corrections stop
applying and `tests/test_vocabulary_concordance.py` fails on its counts;
update the expected-differences entry in the same change, and retire a
correction only when its pair can no longer be wrong (the negative
third-reading pairs stay: they are also the plain mapping for every genuine
failed third reading).

> **Plane caveat when vetting a hit.** The baseline is plane-blind: a string
> baselined from *archive* vocabulary will silently mask that same string when it
> appears **new** in the 2027 *live* session — so a genuinely novel live action
> can go unflagged. When vetting a monitor hit (or an unexpectedly quiet
> monitor), check *which plane* produced the string before deciding it's known.

---

## 5. Fiscal-note OCR — full-corpus run

Most fiscal notes (and some other docs) are image-only scans: the default scrape
indexes them but commits no text (`extraction: "suspect"`). The
[`ocr_suspect`](../pipeline/jobs/ocr_suspect.py) job recovers them with
Tesseract, **single-threaded and sequential**.

Requires Tesseract (`brew install tesseract`, or `apt-get install tesseract-ocr`;
`TESSDATA_PREFIX` is auto-detected). Always **validate on a sample first**:

```sh
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20251 \
    --doc-types fiscal_note --limit 20 --report-only
```

The validated 2025 sample recovered 20/20 fiscal notes at ~1,800 chars/page
(median), well above the 200 chars/page suspect threshold.

**Full run (operator action — long).** At ~3 s/doc sequential, the 2025 corpus
of ~1,076 suspect fiscal notes takes **~55–60 minutes**; expect similar per
session. Do it per session, off the hot path:

```sh
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20251 \
    --doc-types fiscal_note,fiscal_rebuttal
uv run python -m pipeline.db.build     # index the recovered text into the DB
git add data/ && git commit -m "OCR: recover suspect fiscal notes for 20251"
```

The job is idempotent (already-OCR'd entries are skipped), commits recovered
markdown + a `text_version_added` changelog entry per doc, and never runs OCR on
already-good text. **Do not** enable OCR in the scrape hot path — the Leptonica
library crashes under concurrent use, which is exactly why this job is separate
and sequential.

---

## 6. Recovery playbook

**Scrape run is red.** Open the failed Actions run. Common causes:

- *Transient API error / timeout* — re-run the job; the client already retries
  with backoff. If persistent, check the API is up (see 403s below).
- *Monitor crash* (exit ≠ 0/20) or *watcher crash* (exit ≠ 0/10) — the workflow
  intentionally fails so the alert channel can't go dark silently. Reproduce
  locally (`uv run python -m pipeline.monitor.report`) and fix.

**`git pull --rebase` conflict in the data-commit step.** The bot commits before
rebasing. If two runs raced, the push loses the rebase:

```sh
git fetch origin main
git rebase origin/main            # data files rarely conflict; if they do, prefer the newer scrape
# resolve, then:
git rebase --continue && git push origin HEAD:main
```

Data is regenerable — when in doubt, discard the local scrape and let the next
tick re-fetch.

**Primary host down.** The client
([`pipeline/fetch/client.py`](../pipeline/fetch/client.py)) **auto-falls back**
from `api.legmt.gov` to `bearbeta.legmt.gov` when the primary cannot be
reached (connection errors after retries), per request — no action needed for
transient cases. If the primary is down for an extended period, confirm the
fallback is serving:

```sh
curl -s -o /dev/null -w "%{http_code}\n" https://bearbeta.legmt.gov/session/v1/sessions
```

**A 403 from the API.** The client does not retry it and does not try the
other host: the run fails on that request. A 403 means the Legislature's
service has refused this client, so stop the scrape cadence and find out why
(contact in the `User-Agent`) before running again.

**Rate-limit backoff.** The client caps concurrency (global semaphore) and backs
off on retryable errors. If you see sustained throttling, reduce cadence (switch
`dispatch_schedule.json` from the in-session entry back to the daily canary and
redeploy the dispatcher, [§2](#2-scrape-cadence-in-dispatch_schedulejson); set
the server's stale threshold back too,
[§12.3](#123-changing-the-cadence-session-open-and-close)) until it clears; do
not raise concurrency.

---

## 7. MCP database rebuild

The database (`data/db/mt_legislation.db`) is **gitignored and derived**. Rebuild
it deterministically from committed data any time:

```sh
uv run python -m pipeline.db.build          # ~30 s for the full 1999-2025 corpus
```

That ~30 s is a *local* figure (35 s on a GitHub runner). The same rebuild
took **~13 minutes on the `shared-cpu-1x` Fly machine** and, worse, drained
its CPU burst budget so that queries timed out for minutes afterwards
(issue #12, 2026-10-08). That is why **the remote server does not rebuild**:
`build-db.yml` builds the DB on a GitHub runner after every push to `main`
and publishes it as a release asset, and the server downloads and verifies
that artifact instead (issue #4; "The artifact path" in
[§9](#9-remote-mcp-server-flyio)). A local rebuild on the machine happens
only as a guarded fallback, or when `MT_LEG_DB_SOURCE=build` says so.

The stdio server (`python -m mcp_server.server`) still rebuilds locally on
startup if the DB is missing or was built from a different git commit than
the current checkout, and blocks until it finishes. Force-skip with
`--no-rebuild` (the DB must already exist). Override the path with
`MT_LEG_DB_PATH`. Rebuilds of closed sessions are byte-stable; a live
in-progress session is not (its `now`-dependent derivations move as the
session progresses — expected).

---

## 8. Session-end procedure

When the 2027 session adjourns **sine die**:

1. **Final live scrape.** Let the post-session hourly cron run for a few weeks to
   capture veto actions, veto-override sessions, and chapter-number assignments.
   Set the real `endDate` in `session.json` to the actual adjournment date.
2. **Switch cron to post-session.** In `dispatch_schedule.json`, disable the
   in-session entry, enable the hourly post-session entry, and redeploy the
   dispatcher (see [§2](#2-scrape-cadence-in-dispatch_schedulejson)).
3. **Migrate to the archive plane — keep the live snapshot as canonical.** Some
   time after sine die the session moves from the live API to `/archive/v1`. Watch
   for it:

   ```sh
   curl -s https://api.legmt.gov/archive/v1/sessions | jq '.[] | select(.sessionId==20271)'
   ```

   Once it appears there, **do not re-backfill over the live data.** The live
   snapshot you scraped all session is the *richer, canonical* record — it carries
   ballots, hearings, committees and the legislator roster; the archive plane
   carries **bills + actions only**. Migration is a metadata flip, not a re-fetch:
   set `"plane": "archive"` for `20271` in **both** `data/sessions.json` (keep
   the fuller `coverage` list) and `pipeline/config/session.json` — the config
   flip is what removes the session from the scheduled scrape's `--all-live`
   set — and point `active` at the *next* upcoming session (or leave it until
   2029 provisioning). The live-plane extras remain in `data/` and the DB — the
   plane flip does not delete them.

   The `backfill_archive` job **refuses to run against a session recorded as plane
   `live`** (it would silently downgrade coverage and rewrite bill files); it exits
   nonzero with a clear message. Run an archive backfill for `20271` **only** to:

   - **verify parity** — point it at a throwaway tree and diff against the live
     `bills/` to confirm the archive matches what we already have:

     ```sh
     uv run python -m pipeline.jobs.backfill_archive --session 20271 \
         --data-root /tmp/parity-20271 --force   # --force is required past the guard
     ```

   - **recover genuinely absent data** — a session we never captured live (should
     not happen for 2027, but this is the honest path if `data/raw/20271/` is
     empty). Here no guard fires because no `live` entry exists.
4. **Cron back to daily.** Once the session is fully closed and archived, disable
   the post-session entry and enable the daily canary in `dispatch_schedule.json`,
   then redeploy the dispatcher — back to the interim steady state. Remove
   `MT_LEG_STALE_AFTER_HOURS` from `fly.toml` (the default, 26, suits a daily
   scrape), set `test.yml` back to weekly, and redeploy the server
   ([§12.3](#123-changing-the-cadence-session-open-and-close)).
5. Rebuild the DB and commit.

---

## 9. Remote MCP server (Fly.io)

A hosted copy of the MCP server (`python -m mcp_server.remote`, packaged by
the repo-root `Dockerfile` + `deploy/entrypoint.sh` + `fly.toml`) lets remote
clients (Claude Desktop, other machines) query the corpus over streamable
HTTP without a local checkout. See [`mcp_server/README.md`](../mcp_server/README.md#remote-http-server)
for the client-facing endpoint/env-var reference; this section covers
operating it.

**After every deploy, run `gh workflow run parity.yml`.** It compares every
LC draft of the active session upstream with what the deployed server
answers (`tests/parity/test_mcp_parity.py`), and opens the "MCP parity
divergence" issue on any difference that is not explained by scrape lag. The
dispatcher also runs it daily at 13:05 UTC. A difference in a field upstream
does not timestamp (title, subjects, drafter, requester) shows as a warning
on the run, not a failure, until a scrape has run since the difference was
first seen and the server still disagrees; drafters retitle LCs during the
working day, so a run minutes after a scrape can meet one. More than five
such differences in one run fail at once
(`tests/parity/confirm.py`, `MT_LEG_PARITY_MAX_UNCONFIRMED`). Freshness for clients:
`_meta.upstream_checked_at` is the last time a scrape confirmed upstream still
matched the data being served, reported by scrape.yml to `POST /checked`
(stored beside the DB as `upstream_checks.json`; `MT_LEG_CHECKS_PATH`
overrides).

**Freshness flow.** Every push to `main` — a scrape's data commit, a
backfill, a merge — is followed by a run of `build-db.yml`, which builds the
DB on a GitHub runner (~5 minutes with the text packs), publishes it on the
rolling release `db` as `mt_legislation-<sha12>.db.zst` plus a descriptor
`mt_legislation-<sha12>.json`, and only then POSTs to `/refresh` with a
bearer token. The server pulls the data repo and, if `HEAD` moved, downloads
that commit's artifact, verifies it (asset sha256, then the DB's own
`meta.git_commit` and `meta.schema_version`), and swaps the connection —
about a minute, mostly I/O; the server keeps serving the old DB throughout.
If the ping fails or is skipped, the server's own background poll loop
(`MT_LEG_POLL_INTERVAL`, 900 s in `fly.toml` — a poll is a `git pull` and
one small GET now, so there is no reason to wait an hour; every two minutes
while it is waiting on an artifact) catches up. `scrape.yml` and `backfill.yml` have
**no** ping of their own and must not get one: a ping before the artifact
exists is answered with "not published yet".

**Verify freshness:**

```sh
curl -s https://mt-legislation-mcp.fly.dev/healthz | jq '{git_commit, last_refresh, last_local_build}'
git ls-remote https://github.com/techxorcist/mt-legislation-context.git main
```

The two commits should match once the build run for the tip has finished
(≈ 5 min after the push); `last_refresh.status` should be `installed` or
`unchanged`.

**The artifact path** (`mcp_server/refresh.py`, `pipeline/jobs/db_artifact.py`).

`MT_LEG_DB_SOURCE` picks the route; the default is what runs in production:

| Value | Behaviour |
| --- | --- |
| `auto` (default) | Install the artifact for `HEAD`. If none is published and the commit is older than `MT_LEG_ARTIFACT_GRACE` (default 7200 s), build locally — the pre-#4 behaviour — and record it in `last_local_build`. |
| `artifact` | Never build on the machine. Keep serving the old DB and retrying. |
| `build` | Never look for an artifact. The test suite runs this way. |

`/healthz` carries the provenance: `db_source`, `last_refresh` (the last
cycle's status dict plus `finished_at`) and `last_local_build`
(`{at, commit, reason}` of the most recent fallback build since boot, or
`null`). The statuses:

| `last_refresh.status` | Meaning | What to do |
| --- | --- | --- |
| `unchanged` | `HEAD` already matches the DB | nothing |
| `installed` | artifact downloaded and swapped in (`bytes`, `seconds`) | nothing |
| `artifact_pending` | no descriptor for `HEAD` yet; retrying every 2 min | nothing unless it persists past the grace — then look at the [build runs](https://github.com/techxorcist/mt-legislation-context/actions/workflows/build-db.yml) |
| `artifact_failed` | download or verification failed (`error` says why); retrying | a red build run, GitHub unreachable, or a token problem (see the public-flip addendum) |
| `artifact_schema_mismatch` | the artifact was built by code with another `SCHEMA_VERSION` than this image | **`fly deploy`** — a schema change merged and the image is behind. No rebuild will be attempted. |
| `rebuilt` with `reason` | a fallback build happened (`artifact_overdue` or `artifact_failed`) | the artifact path was broken for over the grace; find out why before the next scrape |
| `pull_failed` / `head_unknown` | git could not pull / read the checkout | network or volume; same as before |

**You do not have to watch for these.** `uptime.yml` reads them every 30
minutes and opens the issue **"DB artifact path fell back to a local
rebuild"** when it sees a fallback build in the last six hours, a server
stuck `artifact_pending`/`artifact_failed` past the grace, or a schema
mismatch; it comments on every probe while the condition holds and closes the
issue once an artifact installs and the window passes. The build workflow's
own red runs are *not* an alert: they are triggered by the bot's pushes, and
GitHub notifies nobody about those.

Manual override — install a specific commit's artifact by hand (useful if a
run was deleted and re-created, or to prove the download path from the box,
as on 2026-10-20: 357 MB installed in 92 s):

```sh
fly ssh console -a mt-legislation-mcp -C \
  "sh -c 'cd /app && /app/.venv/bin/python -m pipeline.jobs.db_artifact fetch --db-path /data/repo/data/db/mt_legislation.db --commit \$(git -C /data/repo rev-parse HEAD)'"
fly machine restart -a mt-legislation-mcp
```

Two details that cost time the first run: the venv is not on `fly ssh
console`'s PATH (hence `/app/.venv/bin/python`), and the shell has no `time`.
And it is a **restart, not `POST /refresh`**, afterwards: the fetch replaces
the file under the running server, but the server keeps serving the old
(now unlinked) inode until something swaps its connection — and a refresh
for a commit whose `meta` already matches HEAD reports `unchanged` and swaps
nothing, so the old 1.5 GB stays charged to the volume. The restart is ~15 s
(`DB is fresh`, no rebuild) and reopens the installed file.

To take the artifact path out of service without a deploy (every `fly
secrets set` restarts the machine): `fly secrets set MT_LEG_DB_SOURCE=build
-a mt-legislation-mcp`, and `fly secrets unset MT_LEG_DB_SOURCE` to go back.

**CODE/DATA SKEW RULE:** the Fly **volume** (data repo checkout + DB)
advances on every push via the refresh ping / poll loop, but the Fly
**image** (`pipeline/` + `mcp_server/` code) only advances on `fly deploy`.
**Any change to `pipeline/` or `mcp_server/` requires a `fly deploy`** to
reach the remote server. Two habits:

- **`git pull` before `fly deploy`.** The image is built from your local
  checkout, not from `origin/main`. On 2026-10-18 a deploy made right after a
  merge shipped the commit *before* it, because the checkout had not been
  pulled; `git status -sb` should say `main...origin/main` with nothing
  behind.
- A code-only change still moves `HEAD`, so the server treats it like any
  other commit: the build run publishes an artifact for it and the server
  installs that — a minute of download, no rebuild. There is no longer a
  "pre-stamp the DB" shortcut, and none is needed; the old one edited
  `meta.git_commit` by hand and could hide a stale DB behind a fresh commit.

**Deploying a schema change.** The build stamps `meta.schema_version`
(`pipeline/db/build.py`); `mcp_server` compares it before serving. When it
differs, the DB is **refused, not served** — the running code's queries were
written against a shape that DB does not have, so serving it would mean a
`sqlite3.OperationalError` per call rather than a slightly-stale answer. Stale
*data* is a fine trade for availability; a stale *schema* is not.

With the artifact path this is no longer a maintenance window:

1. **Bump `SCHEMA_VERSION`** in `pipeline/db/build.py` in the same commit as
   the `schema.sql` change. They must move together — an unbumped version is
   what lets an old-shaped DB be served to new code, which is the failure
   this guard exists to prevent.
2. **Merge.** The build run publishes an artifact with the new schema. The
   running image sees it, reports `artifact_schema_mismatch`, keeps serving
   the old DB, and does **not** try to rebuild (building with the old code
   would produce the old shape anyway). Within 30 minutes the uptime probe
   opens the fallback issue to say a deploy is overdue.
3. **`git pull && fly deploy --ha=false`.** The new image boots, refuses the
   old-schema DB on the volume (`/healthz` `building`, MCP 503), and its boot
   refresh downloads the already-built new-schema artifact: the 503 lasts
   for the download, not for a rebuild. Watch it land:

   ```sh
   fly logs -a mt-legislation-mcp | grep -E 'refusing to serve|installed and connection swapped'
   curl -s https://mt-legislation-mcp.fly.dev/healthz | jq '.status, .last_refresh.status'   # building -> ok / installed
   ```

**Reference case: v1 → v2 (issue #71, October 2026).** The first live bump
added the bill drafter, fiscal analyst and carrier columns and the `staff`
table. It followed steps 1–3 as written, plus one data step a pure schema
change does not need: the new columns are filled from raw files the scrape
writes, so until the next scrape runs, live bills report `drafter`,
`fiscal_analyst` and `carrier` as null and no `staff.json` exists. Run `gh workflow run scrape.yml`
right after the deploy. No force flag is needed: the incremental skip compares
each freshly normalised bill to its committed file byte for byte, and every
pre-#71 file lacks the new keys, so that one run re-processes every bill (and
re-fetches its votes and hearings, so it runs longer than a normal day). Archive
sessions get drafters only when each is re-backfilled
(`gh workflow run backfill.yml -f session_ordinal=<ordinal>`); until then their
`drafter` is null.

Recognizing a schema mismatch in `fly logs` outside a planned change:

```
DB at /data/repo/data/db/mt_legislation.db has schema_version='1' but this
build expects '2'; refusing to serve it. ...
```

That line means `MT_LEG_DB_PATH` is pointed at the wrong file — check before
waiting on anything.

**Volume space.** Check usage with:

```sh
fly ssh console -C "df -h /data"
```

The volume is **8 GB** (extended from 3 GB on 2026-07-19 after a 3 GB volume
filled mid-rebuild and crash-looped the machine). Steady-state usage is ~3.6 GB
(2026-10-18); peak is higher because an artifact install — like a rebuild —
writes a second copy of the ~1.5 GB DB before swapping atomically (the
download is decompressed straight into that temp file; no compressed copy
touches the volume). Temp files left by an interrupted build or install
(`.mt_legislation.db.building-<pid>.tmp*`) are removed before the next one
starts. See [§10](#10-historical-text-backfill-text-packs) for the full
sizing math. Data only grows during the 2027 session — check monthly during
the session.

**Corrupt or partial checkout on the volume.** If `/data/repo` is left in a
broken state (interrupted first clone, non-git directory), boot pulls fail
forever ("WARN: boot pull failed") or the machine crash-loops on clone.
Recovery: `fly ssh console -C "rm -rf /data/repo"` then `fly machine restart`
— the entrypoint re-clones from scratch.

**Auth invariant: OAuth discovery must 404, never 401.** Claude.ai probes
`/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`
and `POST /register` *before* it will use a configured bearer token. RFC 9728
requires those to answer without credentials. A 401 there reads as "OAuth
required but unreadable" and setup dies with an auth error even though the
token is valid — which is exactly the 2026-07-30 incident (fixed in #8).

The trap is that this **only breaks new connector setups**. Existing connectors
run off stored config and keep working, so the server looks healthy while
nobody new can onboard. Verify after any auth or routing change:

```sh
# Both must be 404. A 401 means new users cannot add the connector.
for p in oauth-protected-resource oauth-authorization-server; do
  curl -s -o /dev/null -w "$p %{http_code}\n" \
    "https://mt-legislation-mcp.fly.dev/.well-known/$p"
done
```

`tests/test_remote_auth.py` and `tests/test_remote_app.py` cover this; don't
"tidy" those exemptions out of `mcp_server/auth.py`.

**Token rotation.** `fly secrets set MCP_AUTH_TOKENS=...` restarts the machine
(which also triggers a boot pull — see the code-only-deploy note above if HEAD
has moved). Rotation is **not** transparent to clients: a connector holding the
revoked token retries the discovery + auth cascade indefinitely. Rejected
requests are rate-limited per client address, or per /64 for IPv6 (10 at once,
then 10 a minute; `FailureLimiter` in `mcp_server/auth.py`): past that the
client gets 429 with `Retry-After`. `fly logs` shows one `429 started` line, a
`429 ongoing` count every hour, and a `429 ended` count once the client has
gone a minute without a 429; individual rejections in between are not logged.
Expect that pattern until every holder updates their connector. A valid token is
never limited.

Boot logs list configured tokens as `name(sha256:<fingerprint>)` and every
logged rejection carries the *presented* token's fingerprint, so you can match
a failing client to a specific token without either side printing a credential:

```sh
fly logs -a mt-legislation-mcp | grep -E 'Auth tokens loaded|401 |429 '
```

**Who is being rejected.** `GET /auth-stats` counts rejections since the last
restart (`since`) by status and reason, and lists the busiest clients with
their last token fingerprint and the clients being throttled now. It shows
client addresses, so only the token names in `MT_LEG_AUTH_STATS_CLIENTS`
(`fly.toml`) may read it; any other valid token gets 403.

```sh
read -rs TOKEN   # paste your token; it stays out of shell history
curl -s -H "Authorization: Bearer $TOKEN" \
  https://mt-legislation-mcp.fly.dev/auth-stats | jq
```

`uptime.yml` reads it on every probe and opens **"A client is stuck sending
rejected requests to the MCP server"** when one has been throttled for over an
hour, closing it when that stops. The issue holds counts only: issues and run
logs are public, so do not paste addresses into it. A client
that retries slowly enough never to be throttled raises no issue but does show
in `top_clients`. If the `github-actions` token is ever renamed, update
`MT_LEG_AUTH_STATS_CLIENTS` too, or the probe fails with 403.

Path-embedded tokens (`/t/<token>/...`) are redacted to `/t/<redacted>/` in both
the application and uvicorn access logs. If you ever see a raw token in `fly
logs`, treat it as leaked and rotate it — that was the second half of #8, where
a discovery probe put the token mid-path and the anchored redaction regex missed
it.

**Adding a user checklist.** Access is one `token:name` entry per person in
`MCP_AUTH_TOKENS`. There is no per-user command: you re-set the whole secret
with one more entry in it.

1. **Start from the complete current mapping.** `fly secrets set` replaces the
   value wholesale, and Fly will not show it back (`fly secrets list` prints
   digests only). If you do not have the current list to hand, read it off the
   running machine — this prints live tokens to your terminal, so mind
   screen shares and scrollback:

   ```sh
   fly ssh console -a mt-legislation-mcp -C "printenv MCP_AUTH_TOKENS"
   ```

2. **Mint one token for this person** — never share an existing one. A token
   per person is what makes revocation and log attribution individual.

   ```sh
   NEW=$(openssl rand -hex 32)
   printf %s "$NEW" | shasum -a 256 | cut -c1-8   # fingerprint, for step 5
   ```

   Pick a name you will recognise in logs (it appears next to every boot
   line and is how you tell holders apart). If they will have to use the
   URL-embedded form (`/t/<token>/mcp`, see `docs/CONNECTING.md`), give that
   connector its own token used for nothing else, so it can be revoked alone.

3. **Append `token:name` to the existing list and set the whole thing:**

   ```sh
   fly secrets set -a mt-legislation-mcp \
     MCP_AUTH_TOKENS="<every existing pair>,$NEW:<name>"
   ```

   Two ways this goes wrong, both silent at the prompt:
   - **A pair left out is a revocation.** That holder's connector starts
     the indefinite retry described under Token rotation above: 401s, then
     429s once the limiter engages.
   - **A malformed entry stops the server booting.** A missing `:`, an empty
     name, or the same token twice raises in `parse_tokens` and the machine
     does not come back up. Entries are separated by `,` with no trailing
     comma.

4. **Expect a restart.** Setting the secret restarts the single machine, so
   everyone connected sees a brief interruption, and the restart does a boot
   pull (see the code-only-deploy note above if `HEAD` has moved). Avoid
   doing this mid-hearing during the session.

5. **Verify before telling anyone.** The boot line must show the new name
   with the fingerprint from step 2 **and every name that was there before**:

   ```sh
   fly logs -a mt-legislation-mcp | grep 'Auth tokens loaded'
   curl -s -o /dev/null -w '%{http_code}\n' https://mt-legislation-mcp.fly.dev/healthz
   ```

   No `Auth tokens loaded` line after the restart means the value was
   malformed — re-set it with the corrected list.

6. **Send the person three things:** the server address, their token, and
   `docs/CONNECTING.md`. Send the token over a private channel, and not in the
   same message as anything they are likely to forward.

7. **Record the new mapping** wherever the canonical list lives, then watch
   for their first connection. A fresh run of `401`s right after you send it is
   almost always a mis-paste (a missing `Bearer `, a truncated token); the
   logged fingerprint will match none of the configured ones, step 2's
   included, so go by timing and have them re-paste.

   A connector left retrying the bad token uses up its allowance of 10
   rejections and is then answered 429, so the person may report "too many
   requests" when the cause is still the token. Nothing needs to clear first:
   a valid token is never limited, so the corrected one works at once. `GET
   /auth-stats` (above) shows whether this is happening: a new entry in
   `top_clients` with an unfamiliar fingerprint is the mis-paste. Its
   counters restart with the machine, so after step 4 they cover only this
   change. If the bad connector is left retrying for over an hour,
   `uptime.yml` opens the stuck-client issue.

To remove someone, run steps 1, 3, 4 and 5 with their pair left out. Never
reissue a revoked token string.

**In-session load note.** At the 30-min scrape cadence, each scrape that
commits is followed ~5 minutes later by a build run and a refresh ping; a
ping where `HEAD` didn't move is a cheap no-op ("unchanged"), and one where
it did is a ~300 MB download and a swap — about a minute of I/O, no
sustained CPU. Data lands at scrape cadence plus the build run, roughly
**35–40 minutes behind the Legislature**, and the machine's burst budget is
left for queries. (Before #4 each moved `HEAD` cost a ~13-minute rebuild on
the box, after which queries timed out for minutes — issue #12.)

The details that still matter:

- **It is not an outage.** `Refresher.refresh()` runs the install (or a
  fallback build) in a worker thread and only swaps the read-only connection
  when it finishes, so the server keeps answering from the previous DB
  throughout. Boot works the same way — the one exception is a schema
  change, above.
- **Overlapping pings coalesce, they don't stack.** `trigger()` returns
  `already_running` while a refresh is queued *or* running, so a ping
  arriving mid-install is dropped rather than queued. The "or queued" half
  matters: gating on the lock alone let two pings in the same tick both pass
  the check and schedule back-to-back refreshes of the same commit.
- **A fallback build is the thing to watch for.** If the build workflow
  breaks in session, `auto` mode starts rebuilding on the box again after the
  two-hour grace — every 30 minutes, with the throttling that implies. The
  uptime probe's fallback issue is the alarm; fix the build run, and the next
  refresh installs its artifact.
- **`df` can report space that `ls` cannot find, briefly, after a swap.**
  Tool calls read through a connection per worker thread, and a thread only
  notices the swap on its *next* call — so a worker that sat idle across the
  swap holds the replaced (already unlinked) DB file open, and its blocks
  stay charged to the volume until it is next used. anyio reuses idle workers
  most-recent-first and prunes the rest on the next offload, so in practice
  this is one DB-sized ghost at most, and the next tool call clears it.
  `lsof +L1 /data` names the culprit if you need to confirm. Do not restart
  the machine for this alone; do treat it as real if the volume is near full
  during an install, which needs 2× the DB.

**One-time setup checklist** (do these once, before the first `fly deploy`):

1. Nothing to mint for GitHub: the repository is public, so the server
   clones and downloads anonymously. (For a private copy, see "Running from a
   private copy" below.)
2. `fly launch --no-deploy` (creates the app from `fly.toml` without
   deploying yet).
3. `fly volumes create mt_leg_data --size 8 --region sjc` (8 GB, not 3 — an
   install or rebuild needs two copies of the DB alongside the checkout; see
   [§10](#10-historical-text-backfill-text-packs)).
4. Mint client tokens (`openssl rand -hex 32` per client) and set:
   `fly secrets set MCP_AUTH_TOKENS="tok1:jason,tok2:github-actions"`.
5. `fly deploy --ha=false` (the `--ha=false` matters: flyctl otherwise
   defaults new apps to two machines and auto-provisions a second volume —
   doubling cost, with the non-pinged machine serving up to a poll interval
   stale). If a second machine ever appears, `fly scale count 1`.
6. In the GitHub repo's Actions secrets, set `MCP_REFRESH_URL=https://mt-legislation-mcp.fly.dev/refresh`
   and `MCP_REFRESH_TOKEN=<the github-actions token minted above>`; they are
   used by `build-db.yml`. The `db` release is created by the first build
   run; nothing to create by hand.
7. Register the client (see `mcp_server/README.md`) and verify
   (`/healthz`, a tool call over `/mcp`).

**Running from a private copy.** A server pointed at a private repository
(`MT_LEG_REPO_URL`) cannot clone or download anonymously. Mint a fine-grained
PAT on that repository with **Contents: Read-only** access and
`fly secrets set GIT_TOKEN="<the PAT>"`. `deploy/entrypoint.sh` uses it for the
clone and pull, and the release-asset client
(`pipeline/jobs/release_assets.py`, used for both text packs and the DB
artifact) uses it for downloads; nothing else to set.

Leave `GIT_TOKEN` unset against a public repository, and unset it if a copy
later becomes public. A revoked or expired token that is still set makes every
artifact download fail with 401 (`artifact_failed`), and after the grace the
server falls back to building.

---

## 10. Historical text backfill (text packs)

Pre-2023 sessions' document text is served by the docs service back to **2001**
(1999 is absent upstream: its listings 404 for every bill). Backfilling a
session is a one-time operator action; the text is **never committed** —
it ships as a checksummed release asset ("text pack") pinned by
`data/text-packs.json`, while the committed record stays honest via
`documents-index.json`, the session changelog, and `sessions.json` coverage.

Per session (safe to re-run; every step is idempotent):

```sh
uv run python -m pipeline.jobs.sync_documents --session-ordinal 20051   # hours for a regular session
uv run python -m pipeline.jobs.pack_text --session-ordinal 20051        # dist/text-packs/text-20051.tar.xz + manifest
gh release upload text-packs dist/text-packs/text-20051.tar.xz          # gh release create text-packs ... first time only
uv run python -m pipeline.db.build && uv run pytest -q
git add data/text-packs.json data/raw/20051/documents-index.json \
        data/changelog/20051.jsonl data/sessions.json
git commit   # the text itself is gitignored -- never git add data/text/<ordinal>/
```

`sync_documents` records the coverage itself: when it finishes, the session's
`coverage` in `data/sessions.json` lists `"documents"` if the index holds any
document and `"text"` if any has extracted text. There is no hand edit; commit
the file as it was left.

Order matters: **upload the asset before pushing the manifest commit**, or a
rebooting server fetches a manifest that names an asset that isn't there yet
(it warns and serves without that session's text — self-heals once uploaded,
but avoid the window). Packs are immutable once published: to re-cut one
(e.g. after an OCR pass upgrades suspect docs), bump nothing — delete the
session's `data/text/<ordinal>/`, re-run sync + pack, `gh release upload
--clobber`, and commit the manifest's new sha256. **A re-cut pack reaches an
already-unpacked machine on the next restart, by itself** (issue #18): the
install check is sha-based, not presence-based. Each successful install writes
`data/text/.pack-<ordinal>.json` (gitignored, machine-local) holding the sha256
it unpacked, and every `fetch_text_packs` run compares it to the manifest — so
a changed sha re-downloads and swaps the tree atomically. The old workaround
(`fly ssh console -C "rm -rf /data/repo/data/text/<ordinal>"` before the
restart) is no longer required; it still works and remains the way to force a
refetch by hand.

The decision is logged either way, so `fly logs` distinguishes a real check
from a silent no-op:

```
20191: up to date (sha 4e8fd8d9e5f4...), skipped
20191: pack changed, reinstalling (installed 4e8fd8d9e5f4..., manifest a1b2c3d4e5f6...)
20191: reinstalled 4030 files (sha a1b2c3d4e5f6..., 3,592,036 archive bytes)
```

One-time note for the first restart after this shipped: a session already
unpacked but with no marker is **adopted** — the marker is written from the
manifest without re-downloading, logged as `present without marker, adopted as
sha …`. That avoids pulling the whole ~0.9 GB corpus down again to confirm what
is already true. If a pack was re-cut *before* this code shipped and the volume
never got the `rm -rf`, adoption blesses the stale tree; delete
`/data/repo/data/text/<ordinal>` once and restart.

**Reading a nonzero exit at 3am.** `fetch_text_packs` exits nonzero if *any*
pack failed, but a failure does **not** imply that session has no text. Read
the per-pack line, not the exit code:

| Line | Text on disk | Do |
| --- | --- | --- |
| `unpacked, but could not record marker: …` | correct and complete | nothing; the next run just re-downloads it. Usually a full volume |
| `reinstall swap failed …; restored the previously installed text (sha …)` | the **previous** pack's, intact | fix the volume, restart; the retry converges |
| `download failed …` / `sha256 mismatch …` / `release-asset lookup failed …` | whatever was already there (untouched) | check the asset was uploaded before the manifest commit |
| `reinstall swap failed … AND the previous text could not be put back …` | **may be missing** | the one line that needs hands: check the volume, then restart to refetch |

Only the last row is data-on-disk trouble, and even then the text is
re-fetchable from the release asset — the reason it is loud is that the machine
will otherwise serve that session without extracted text until someone notices.

**Volume sizing.** The Fly volume must hold the repo checkout (~1.4 GB with
all packs unpacked: 0.89 GB text, 0.32 GB raw, 0.11 GB .git) plus **twice**
the derived DB — the rebuild writes a `.tmp` beside the live DB and swaps
atomically, so both copies coexist during every rebuild. The full-corpus DB
is ~1.5 GB (2026-07), so the floor is ~4.5 GB; the volume was extended to
8 GB (2026-07-19) after a 3 GB volume filled mid-rebuild and crash-looped
the machine. `fly volume extend <vol-id> -s <gb>` grows it online (no
restart; volumes can never shrink). Budget more before adding sessions or
re-extraction sweeps — each regular session's text adds ~60–90 MB unpacked
plus roughly double that in DB/FTS. The server does not build the DB: it
installs the ~300 MB artifact `build-db.yml` publishes per commit, which it
decompresses straight into the same temp file a build would write (the
"two copies" rule holds either way; a fallback rebuild on the box took
~13 min). A booting server serves the previous DB throughout (the install
runs in the background and swaps atomically), so `fly deploy` passes health
checks immediately; `/healthz` shows `"rebuilding": true` while the swap is
pending. Two cases have no DB safe to serve — a first boot on an empty
volume, and a **schema change** (see "Deploying a schema change" in
[§9](#9-remote-mcp-server-flyio)). In both, `/healthz` answers
`{"status": "building"}` and MCP requests get 503 until the install lands —
the download, not a rebuild. While in that state the poll loop drops to a
60 s cadence and stops pulling (`UNREADY_POLL_INTERVAL`) — a transient git
failure at boot costs a minute, not a full `MT_LEG_POLL_INTERVAL`, and the
recovery install is never gated on reaching the origin.

Historical note: before this became non-blocking, a boot rebuild meant the
server was not listening for the whole hour, so `fly deploy` reported a
health-check timeout and marked the release `failed` (v7, v8, v11, v12 are
all this) even though the machine finished booting on its own. Releases from
that era are not evidence of a broken deploy.

Consumers: `deploy/entrypoint.sh` runs `fetch_text_packs` at boot
(best-effort). A pack published between boots is picked up at the **next**
machine restart (`fly machine restart`) — the git poll installs the DB
artifact but does not fetch packs, so a freshly pulled manifest with an
unfetched pack just means that session's docs are indexed without extracted
text until then.
Downloads are anonymous. **Against a private copy**, anonymous asset
downloads 404, and the job switches to the authenticated GitHub API path when
`GIT_TOKEN`/`GITHUB_TOKEN` is set (on Fly, the same `GIT_TOKEN` as the clone;
locally use `GITHUB_TOKEN=$(gh auth token) uv run ...`).
Local checkouts: `uv run python -m pipeline.jobs.fetch_text_packs` any time;
`MT_LEG_TEXT_PACK_BASE_URL` overrides the download base (mirrors, file:// in
tests).

Naming eras the version parser understands (`pipeline/fetch/documents.py`):
2023+ `SB0045_1`/`_X`; 2003–2021 dot style `HB0002.01`/`.en`/`.ap`; 2001
underscore letters (`HB0002_x`, `Hb0002_ap`); un-versioned special-session
names (`HB0002.pdf`) fall back to the stem. `"EN"` ranks as enrolled alongside
`"X"` in `get_bill_text`'s default-version selection, and `"AP"`
(approved-by-governor) ranks just below enrolled but above numbered drafts.

---

## 11. Fly cost guard

Fly.io has **no billing alerts, no spend cap, and no billing API**. It bills
almost entirely on *provisioned* resources, so the thing to watch is what is
provisioned: one Machine and one volume for the server, one Machine for the
dispatcher. `fly deploy` without `--ha=false` quietly adds a second Machine
and a second volume; `fly scale count 1 -a <app>` removes the Machine, and
the orphaned volume (`fly volumes list -a <app>`, no attached VM) keeps
billing until it is destroyed.

The operator's daily check of Fly inventory, cost and volume usage is kept
outside this repository, because it covers the whole Fly organisation and
not this project alone. Nothing in this repository runs it or depends on it.

---

## 12. Workflow dispatcher — the clock for scheduled workflows

**Why it exists.** GitHub's `schedule:` trigger is best-effort, and on this
repository it is unusable for anything time-sensitive: measured 2026-10-06 to
2026-10-14, every scheduled workflow fired five to nine hours after its cron,
and the `*/30` uptime check fired every 3.5 to 8 hours. The run records show
`created_at == run_started_at`, so the event itself arrives late. The
in-session scrape (every 30 minutes) and the uptime alert cannot run on that
clock.

**What it is.** A separate Fly app, `mt-legislation-dispatch`, running
`pipeline.jobs.dispatch_workflows serve`: a stdlib-only Python process that
wakes once a minute and calls GitHub's `workflow_dispatch` endpoint for each
job due in that minute. The schedule is
[`pipeline/config/dispatch_schedule.json`](../pipeline/config/dispatch_schedule.json);
the workflow files carry **no `schedule:` block at all**. GitHub's trigger was
kept as a late fallback for the first three days and removed on 2026-10-17
once every dispatch had landed on the minute; it had been producing a second,
hours-late run of each daily job (and a second comment on every drift issue).
`tests/test_dispatch_workflows.py` fails if a `schedule:` block comes back or
a listed workflow loses its `workflow_dispatch` trigger. GitHub Actions stays
the executor: workflows, permissions and concurrency groups are unchanged.

It is a separate app on purpose. Fly secrets are app-wide, and the token that
can start workflows must never sit on the public MCP server's Machine.

**Files.** `pipeline/jobs/dispatch_workflows.py`,
`pipeline/config/dispatch_schedule.json`, `deploy/dispatch/Dockerfile`,
`deploy/dispatch/fly.toml`. The app is one started `shared-cpu-1x:256MB`
Machine in `sjc`, with no volume. Its liveness alert is
[`dispatcher-heartbeat.yml`](../.github/workflows/dispatcher-heartbeat.yml),
the one workflow that stays on GitHub's own `schedule:` — a clock this process
does not control. It is asked for every two hours and runs when GitHub gets to
it, which is late but still several times a day — see
[§12.4](#124-failure-modes).

### 12.1 Token

A **fine-grained personal access token**, scoped as narrowly as GitHub allows:

- Resource owner: `techxorcist`. Repository access: *Only select
  repositories* → `mt-legislation-context`.
- Repository permissions: **Actions: Read and write**. Nothing else
  (Metadata read is added automatically).
- Expiration: the last row of the table below, a month past the expected
  sine die so it outlives the session. The same date is in
  [`pipeline/config/dispatch_token.json`](../pipeline/config/dispatch_token.json),
  which is what the heartbeat reads: from 14 days before it, the issue
  **"Dispatcher token expires soon"** is open. A calendar reminder a week
  before is still worth setting; the issue depends on GitHub running the
  heartbeat.

Set it from a terminal, never from a file, and never paste it into a shell
history you keep:

```sh
fly secrets set GH_DISPATCH_TOKEN=<token> -a mt-legislation-dispatch
```

Rotating: create the new token, run the same command, then revoke the old
one. The process restarts on the secret change. Then record it, in one
commit: add a row to the table below and put the new expiry in
`pipeline/config/dispatch_token.json` (`tests/test_workflows.py` fails while
the two disagree). No redeploy is needed for that file; nothing on the
Machine reads it. The first heartbeat run after the commit reaches `main`
closes the expiry issue. Choose an expiry that clears the veto period after
sine die, not only the session.

| Token created | Expires | Set on Fly |
| --- | --- | --- |
| 2026-10-14 | 2027-05-31 | 2026-10-14 |

### 12.2 Deploy

From the repository root (the Dockerfile copies `pipeline/` files, so the
build context is the root, not `deploy/dispatch/`):

```sh
fly apps create mt-legislation-dispatch --org personal          # first time only
fly secrets set GH_DISPATCH_TOKEN=<token> -a mt-legislation-dispatch
fly deploy --config deploy/dispatch/fly.toml --ha=false
```

`--ha=false` matters: without it Fly provisions two Machines, which doubles
the dispatches and the cost.

Verify:

```sh
fly logs -a mt-legislation-dispatch                 # "dispatcher up: 6 jobs ..." then one line per dispatch
gh run list --event workflow_dispatch --limit 10    # runs appear within a minute of each cron
uv run python -m pipeline.jobs.dispatch_workflows once --at 2027-01-04T03:00:00Z --dry-run
```

Redeploy whenever `dispatch_workflows.py` or `dispatch_schedule.json`
changes; the Machine runs the copy baked into its image, not the repository.

### 12.3 Changing the cadence (session open and close)

A cadence change touches two apps. The clock is `dispatch_schedule.json` (the
workflow files carry no cron), in the dispatcher's image. The threshold behind
`_meta.stale` is `MT_LEG_STALE_AFTER_HOURS` in the root `fly.toml`, on the MCP
server. All three scrape cadences are in the table and exactly one is enabled
at a time (the test fails otherwise).

- **Session opens:** enable the in-session entry (`*/30 * * * *`), disable the
  daily canary, run `test.yml` daily, and set the threshold to 3 for the first
  week (2 once a week of runs is clean). Consider moving `parity.yml` to
  several runs a day.
- **Sine die:** disable in-session, enable post-session (hourly; 3 still fits).
- **Archive move:** back to the daily canary, `test.yml` back to weekly, and
  remove the threshold from `fly.toml` (the default is 26).

[§2](#2-scrape-cadence-in-dispatch_schedulejson) has the table.

After the change merges, deploy from the `main` checkout, **dispatcher first**:

```sh
git checkout main && git pull --ff-only
fly deploy --config deploy/dispatch/fly.toml --ha=false
fly logs -a mt-legislation-dispatch       # "dispatcher up: 6 jobs ..." must list "scrape.yml @ */30 * * * *"
gh run list --workflow scrape.yml --limit 3   # wait for a run on the new cadence to finish green
```

Do not leave the merge undeployed. The heartbeat
([§12.4](#124-failure-modes)) reads the enabled scrape cadence from `main`
and expects a dispatched scrape inside a window sized for it, so after a
merge to a faster cadence the last dispatched scrape is measured against the
new, shorter window (two hours for `*/30`) at once. **"Fly dispatcher is not
firing workflows"** can therefore appear on the first heartbeat run after the
merge, even with the deploy minutes behind it; it clears on the first run
after the redeployed dispatcher has fired a scrape, and stays open for as long
as the Machine runs the previous table. Deploy straight after merging. A slower cadence merged and not deployed is not
caught: the old image dispatches more often than `main` asks.

Then the server, and only once that scrape has reported to `/checked` (its
"Report the upstream check" step). Deployed first, the lower threshold is
compared with the last daily check and `_meta.stale` reads true.

```sh
fly secrets list                          # a MT_LEG_STALE_AFTER_HOURS secret would override fly.toml
fly deploy --ha=false
curl -s https://mt-legislation-mcp.fly.dev/healthz | jq '{status, git_commit, last_refresh}'
```

Any tool call's `_meta` then shows `stale_after_hours` and `stale`.

### 12.4 Failure modes

- **Token expired, revoked, or wrong scope.** GitHub answers 401/403; the
  process logs `configuration error, exiting` and exits 78. Fly restarts it
  up to ten times (`[[restart]]` in `fly.toml`) and then leaves the Machine
  stopped. **A dead dispatcher is silent**: no workflow in the table runs
  until the Machine is back.
  **The alert is the heartbeat.** `dispatcher-heartbeat.yml` is on GitHub's
  own `schedule:`, every two hours by its cron. GitHub runs that clock late
  here (five to nine hours when measured, and a `*/30` cron every 3.5 to 8
  hours), so count on a run every few hours. Each run asks the Actions API
  two things, measured back from the moment it actually starts, so a late
  run cannot raise a false alarm:
  - a `workflow_dispatch` run of `uptime.yml` in the last two hours (four
    are due): none means the dispatcher is down;
  - a `workflow_dispatch` run of `scrape.yml` within twice the longest gap
    of the scrape cadence enabled on `main`, plus an hour (two hours at
    `*/30`, three when hourly, 49 for the daily canary): none, while
    `uptime.yml` is being dispatched, means the Machine is running an older
    table than `main` ([§12.3](#123-changing-the-cadence-session-open-and-close))
    or GitHub is refusing that one dispatch.

  When either fails it opens the issue **"Fly dispatcher is not firing
  workflows"** and goes red, adding a comment only when what is failing
  changes, not on every run; it comments and closes the issue once both are
  seen again. Expect the issue roughly 6 to 11 hours after the dispatcher
  stops (it was a day or more while the heartbeat ran daily). Both checks
  count any `workflow_dispatch` run, so one started by hand from the Actions
  tab vouches for the dispatcher for the length of a window. To confirm by
  hand: `gh run list --workflow uptime.yml --event workflow_dispatch --limit 1`
  showing nothing newer than 40 minutes means the dispatcher is down. Check
  `fly status -a mt-legislation-dispatch` and
  `fly logs -a mt-legislation-dispatch`; a config exit names the cause.
  Rotate the token before its expiry date ([§12.1](#121-token)), since that
  is the one scheduled way to arrive here. The same workflow opens
  **"Dispatcher token expires soon"** 14 days ahead, without going red.
- **A workflow renamed or its `workflow_dispatch` trigger removed.** GitHub
  answers 404 or 422; same path as above. The schedule test catches this at
  PR time, so it should only happen if a deploy was skipped.
- **Network trouble or a GitHub 5xx.** Logged, not retried that minute; the
  next matching minute tries again. For the 30-minute jobs this is one
  missed run; a daily job waits for its next day.
- **The process stalls.** On resume it fires minutes it missed within the
  last five and skips older ones with a log line, so a long pause does not
  release a burst of stale dispatches.
- **History.** The `schedule:` blocks stayed in the workflows as a fallback
  from 2026-10-14 to 2026-10-17. In those three days every dispatch landed on
  the minute while GitHub's copies fired three to four hours late, so each
  daily job ran twice. The blocks were removed on 2026-10-17, and the heartbeat above was
  added the next day so the silent-failure mode has a watcher that does not
  depend on the thing it watches.

### 12.5 Cost

One `shared-cpu-1x:256MB` Machine in `sjc`, about $2.60 a month at
October 2026 prices.

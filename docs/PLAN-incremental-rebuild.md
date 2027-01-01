# Plan — incremental rebuild for the live session

**Status:** design, not implemented. Written 2026-07-30 against `fa3104b5`.
**Deadline:** the schema-changing part must land **before January 2027** (see
[Scheduling](#7-scheduling-why-this-cannot-slip-into-january)).

## 1. The problem, in numbers

Today every commit to the data repo triggers a **full rebuild of all 17
sessions** — `pipeline/db/build.py` starts from an empty temp file, loads every
session, and atomically renames over the target. During the 2027 session that
happens on a ~30-minute scrape cadence, and each rebuild takes **~1 h on the
`shared-cpu-1x` Fly machine** (RUNBOOK §9). The consequences the runbook already
documents:

- in-session data lands at **rebuild speed (~1 h), not scrape speed (30 min)**;
- the machine runs a near-continuous CPU burn for most of the session;
- two copies of a ~1.5 GB DB coexist on the volume during every rebuild.

None of that work is *needed*. Sessions 19991–20231 are closed. Their inputs do
not change, and their derived output is byte-stable across rebuilds (the module
docstring says so explicitly). Every scrape tick re-derives ~17,300 archive bills
to produce identical rows.

Measured locally (this worktree, full corpus minus unfetched pre-2023 text packs
— so these are *lower* bounds on production):

| Stage | Wall time |
| --- | --- |
| Full build, all 17 sessions | **68.0 s** |
| — of which 16 archive sessions | 39.2 s |
| — of which live session (20251, 1,759 bills) | 17.2 s |
| Peak RSS during build | 730 MB |

## 2. Why per-bill incremental is safe here

Three properties of the existing code make this a bounded change rather than a
rewrite. All three were verified, not assumed:

1. **The schema is already session-partitioned.** Every table in
   `pipeline/db/schema.sql` carries `session_ordinal` (`sessions` calls it
   `ordinal`), and it is the leading column of every primary key. There is no
   cross-session aggregate anywhere in the DB.

2. **`derive_bill` is pure and per-bill.** Its inputs are one `CanonicalBill`,
   that bill's votes, the session roster, the loaded config dicts, the committee
   name map, and `now`. Nothing about bill A's derivation reads bill B. So
   re-deriving a single changed bill produces exactly the rows a full rebuild
   would produce for it.

3. **`now` does not move derived output *during* a session.** The only uses of
   `now` in `pipeline/derive/progress.py` are two `if now > session_end:` gates
   (lines 386, 414) for post-session retroactive blocking. While the session is
   running, `now < endDate`, so an untouched bill's rows are time-invariant.
   The clock flips derivations exactly once, at `endDate` — which is a scheduled
   full rebuild, not a surprise (§5).

## 3. Where the time actually goes — the FTS5 finding

The naive design ("rebuild just the live session") is disappointing. Measured on
a copy of the built DB:

| Operation | Time |
| --- | --- |
| `DELETE` from 12 base tables `WHERE session_ordinal = 20251` | 4.18 s |
| `DELETE FROM bills_fts WHERE session_ordinal = 20251` | 0.03 s |
| `DELETE FROM bill_texts_fts WHERE session_ordinal = 20251` | **6.52 s** |
| Reload session 20251 | 20.93 s |
| **Total** | **~32 s** vs 68 s full |

Only ~2×. The per-bill dirty-set version is where the win is — but only after
one specific obstacle is removed:

| Operation (50-bill dirty set) | Time |
| --- | --- |
| `DELETE FROM bill_texts_fts WHERE session_ordinal=? AND bill_key=?` — **one bill** | **4.91 s** |
| Scan to find the 269 matching `rowid`s for all 50 bills | 4.72 s |
| `DELETE FROM bill_texts_fts WHERE rowid=?` × 269 | **0.06 s** |
| Delete base-table rows for 50 bills | 0.13 s |
| Re-derive + reinsert 50 bills | 0.31 s |
| Commit | 0.24 s |

**An FTS5 table has no ordinary indexes.** Any `DELETE ... WHERE <column> = ?`
is a full scan of the FTS content — ~4.9 s whether it matches one row or ten
thousand. Deleting by `rowid` is O(1).

So the whole design hinges on knowing the rowid of each FTS row without
scanning for it. With that, a 50-bill update is **~0.75 s** against **68 s**
for a full rebuild — a ~90× reduction, and it is dominated by fixed costs, so a
5-bill tick is not much cheaper than a 50-bill one.

## 4. Design

### 4.1 Dirty-set derivation

The server already knows both endpoints: `meta.git_commit` (what the DB was
built from) and `HEAD` (what the checkout is now). `git diff --name-only
<db_commit>..<HEAD>` is the dirty set, with no new state to maintain and no
trust placed in the scraper's own accounting.

Classify each changed path:

| Path pattern | Effect |
| --- | --- |
| `data/raw/<ord>/bills/<KEY>.json` | dirty bill `(ord, KEY)` |
| `data/raw/<ord>/votes/<KEY>.json` | dirty bill `(ord, KEY)` |
| `data/raw/<ord>/hearings/<KEY>.json` | dirty bill `(ord, KEY)` |
| `data/text/<ord>/<KEY>/**` | dirty bill `(ord, KEY)`, **text-dirty** |
| `data/raw/<ord>/documents-index.json` | dirty bills = keys whose entries changed, **text-dirty** |
| `data/changelog/<ord>.jsonl` | append-only tail (§4.4) |
| `data/raw/<ord>/legislators.json`, `committees.json` | **whole session dirty** (roster feeds every party tally) |
| `data/sessions.json`, `data/annotations/**`, `data/text-packs.json` | **full rebuild** |
| `pipeline/**`, schema version change | **full rebuild** |
| anything unrecognized | **full rebuild** (fail safe, and log it) |

The unrecognized-path default is the load-bearing rule: an unclassified path
must escalate to a full rebuild, never be ignored. Every new data file added in
future is then correct by default and merely slow.

### 4.2 The FTS rowid map (schema change)

Add one table:

```sql
CREATE TABLE fts_rowids (
    fts_table       TEXT,    -- 'bills_fts' | 'bill_texts_fts'
    session_ordinal INTEGER,
    bill_key        TEXT,
    doc_type        TEXT,    -- NULL for bills_fts
    version_label   TEXT,    -- NULL for bills_fts
    rowid_          INTEGER,
    PRIMARY KEY (fts_table, session_ordinal, bill_key, doc_type, version_label)
);
CREATE INDEX idx_fts_rowids_bill ON fts_rowids(session_ordinal, bill_key);
```

`build.py` populates it from `cursor.lastrowid` as it inserts FTS rows. The
incremental path looks up rowids here (indexed, O(log n)) and deletes by rowid.

This is the only schema change, and it bumps `SCHEMA_VERSION` to `"2"`.

*(Alternative considered and rejected for now: converting `bill_texts_fts` to an
external-content FTS5 table over a real `bill_texts` table, with triggers. That
is the more idiomatic SQLite answer and would also make the text directly
queryable, but it is a larger change to `build.py` and to `get_bill_text`, and
it does not buy anything the rowid map does not. Revisit after the session.)*

### 4.3 Text is re-indexed only when text changed

Most in-session ticks add actions, not documents. Splitting the dirty set into
"dirty" and "text-dirty" means the common tick never touches `bill_texts_fts`
at all — no rowid lookups, no FTS writes. That is the difference between ~0.3 s
and ~0.75 s per tick, and it grows in importance as the corpus does.

### 4.4 Changelog

`data/changelog/<ordinal>.jsonl` is append-only. Instead of reloading the file,
record the line count consumed in `meta` (`changelog_lines_<ordinal>`) and
insert only the tail. If the file ever shrinks or its prefix changes, escalate
to a full rebuild for that session — cheap to detect, and it keeps the
append-only assumption honest rather than merely asserted.

### 4.5 `unmatched_actions`

Currently `collect_unmatched` runs over *all* bills of a session, so it cannot
be updated per bill. Two options, in preference order:

1. **Store per-bill contributions** — a `(session_ordinal, bill_key,
   description, count)` table, with `unmatched_actions` becoming a view that
   `SUM`s it. Then a dirty bill's contribution is deleted and reinserted like
   any other row. Costs a second table in the same schema bump.
2. **Defer it** — leave `unmatched_actions` stale between full rebuilds. The
   monitor that actually gates on this (`pipeline/monitor/report.py`) reads
   `data/`, not the DB, so the alerting path is unaffected. But the DB would be
   quietly wrong, which this project does not do elsewhere.

Take option 1. It is a few lines while the schema is already open.

### 4.6 Concurrency — where the downtime actually goes

Today readers are insulated by file replacement: `build()` writes a temp file
and `os.replace`s it, and `Refresher` swaps the module-global connection. An
in-place update cannot use that trick, and under SQLite's default rollback
journal a writer takes an EXCLUSIVE lock — **readers block for the duration of
the write**. At ~0.75 s that is a stall, not an outage, but it is avoidable.

Switch the DB to **WAL** (`PRAGMA journal_mode=WAL`, persistent once set) so
writers never block readers. One wrinkle to handle deliberately: a connection
opened `file:...?mode=ro` cannot always attach to a WAL database, because WAL
needs a writable `-shm` sidecar. Open the reader connection normally and set
`PRAGMA query_only = 1` instead of relying on `mode=ro`. That preserves the
read-only guarantee at the SQL level without fighting WAL's shared-memory
requirement.

With WAL in place the incremental path needs **no connection swap at all** —
readers on the existing connection see the committed rows on their next
statement.

### 4.7 Keeping the full path

`build()` stays exactly as it is and remains:

- the boot path on an empty volume,
- the escalation target for every case in §4.1,
- a **nightly reconciliation** during session (a full rebuild at, say, 09:00
  UTC — outside the Mon–Sat 12:00–06:00 UTC scrape window), which bounds any
  incremental drift to 24 h.

## 5. What must force a full rebuild

Encode these as explicit checks, not comments:

- any path classified as full-rebuild in §4.1;
- `SCHEMA_VERSION` mismatch (already handled by `prepare_connection`);
- `meta.git_commit` not present in the local history — **this is the shallow-clone
  interaction**: if the Fly volume is switched to a shallow clone (a
  recommendation in `SRE-scaling.md` §4), `git diff <old>..<HEAD>` fails when the
  old commit was truncated. Detect the failure and escalate; do not guess;
- the session's `endDate` has passed but the DB was built before it — the one
  clock-driven derivation flip (§2.3);
- a session's `plane` changing in `sessions.json` (already covered by the
  `sessions.json` rule, but worth its own assertion);
- more than N dirty bills (suggest N = 400): past that, a full session reload is
  competitive and simpler to reason about.

## 6. Test plan

The safety net is a single **equivalence test**, and it is more important than
any of the code above:

> For a range of real commit pairs, `incremental(db_at_commit_A, B)` must
> produce a DB whose every table dumps byte-identically to `full_build(B)`,
> excluding only `meta.built_at`.

Concretely, in `tests/test_db_incremental.py`:

1. Build at commit A from a fixture data tree.
2. Apply a synthetic change (add an action; add a vote; add a document with
   text; introduce a new bill; change the roster).
3. Run the incremental path.
4. Run a full build of the same tree.
5. `SELECT * FROM <table> ORDER BY <pk>` for all 15 tables and compare.

Include at least one case per dirty-path class in §4.1, and one case that
*should* escalate to full rebuild, asserting that it did.

This test is what makes the optimization defensible. Without it, incremental
rebuild is a silent-corruption machine pointed at a public record.

## 7. Scheduling: why this cannot slip into January

RUNBOOK §9 is explicit that a schema change is the one deploy needing a
maintenance window: the schema guard refuses to serve a mismatched DB, so the
deploy costs **~1 h of 503** while the new-shape DB builds. In the interim that
is a quiet hour nobody notices. On a session day it is a real outage during
floor votes.

Suggested sequence:

| When | Step |
| --- | --- |
| Aug–Sep 2026 | Implement §4.2/§4.5 schema + rowid map + `unmatched_actions_by_bill`; land the equivalence test; bump `SCHEMA_VERSION` to `2`. |
| Sep 2026 | Deploy the schema change (accepting the ~1 h 503 window, announced). Server still uses the full-rebuild path — schema first, behavior second. |
| Oct 2026 | Implement the incremental path behind an env flag (`MT_LEG_INCREMENTAL=1`), default off. Deploy. |
| Oct–Nov 2026 | Run it in shadow: incremental on, nightly full reconciliation on, and a daily job that diffs the two and alerts on any difference. |
| Dec 2026 | Flip the default on. Freeze schema changes until sine die. |
| Jan 2027 | Session opens on a code path that has been running unattended for two months. |

The shadow period is the point of the schedule. Two months of "incremental and
full agree every night" is the evidence that lets you leave it running during a
session.

## 8. Expected outcome

| | Today | After |
| --- | --- | --- |
| Work per scrape tick | all 17 sessions | changed bills only |
| Local wall time | 68 s | ~0.3–0.8 s |
| Fly wall time (extrapolated) | ~1 h | seconds |
| In-session freshness | ~1 h | scrape cadence (~30 min) |
| Reader impact | none (file swap) | none (WAL) |
| Disk during update | 2 × 1.5 GB | 1 × 1.5 GB + WAL |

The Fly figure is an extrapolation from the ~50× gap between the measured local
build (68 s) and the runbook's observed ~1 h. It should be measured directly on
the machine before anyone relies on it.

Note this largely subsumes **issue #4** (ship a prebuilt DB artifact): #4 removes
the rebuild from the server, this removes the rebuild's cost. #4 remains the
better answer for the *schema-change* window specifically, since a new-shape DB
would arrive built rather than costing an hour of 503. The two are complementary;
this one is far less infrastructure.

> **Superseded, 2026-10-20.** Issue #4 landed first (PRs #68/#69): the DB is
> built in CI per commit and the server installs it; nothing rebuilds on the
> Fly machine except as a guarded fallback. The motivation above — a full
> rebuild on the server after every in-session scrape — no longer exists.
> This plan would still cut the *CI* build (~1 min) and matters again only
> if that becomes a problem; the server-side details (WAL for readers,
> `fts_rowids`, shallow-clone interaction) should be re-read with the CI
> runner as the builder, not the server.

## 9. Tracking

Filed 2026-07-30, split so the schema deploy and the behavior change are
separate events (§7's whole argument).

| Section | Issue | Milestone |
| --- | --- | --- |
| §4.2, §4.5 — `fts_rowids`, per-bill unmatched actions, `SCHEMA_VERSION` 2 | #20 | M3 (Sep 2026) |
| §4.6 — WAL + `PRAGMA query_only` | #21 | M3 (Sep 2026) |
| §4.1, §4.3, §4.4, §5 — dirty-set incremental path behind a flag | #22 | M4 (Oct–Dec) |
| §6 — the equivalence test | #23 | M4 (Oct–Dec) |
| §4.7, §7 — nightly reconciliation and the shadow diff | #24 | M4 (Oct–Dec) |
| §5 — shallow-clone interaction | #25 | M5 |

**§7's schedule rests on a number that is now in dispute.** It argues the schema
deploy needs a maintenance window because a full rebuild costs ~1 h of 503.
Issue #12 observed a rebuild at **3 m 37 s**. If that is representative, the
window is an ordinary deploy and the sequencing here has far more slack than it
claims — so #12 is a prerequisite for scheduling #20, not a curiosity. The rest
of the plan is unaffected either way: the equivalence test and the shadow period
are justified by correctness, not by rebuild cost.

## 10. Related

- `docs/RUNBOOK-2027.md` §7, §9, §10 — current rebuild behavior and its costs
- `docs/SRE-scaling.md` — the shallow-clone and WAL interactions
- Issue #4 — prebuilt DB artifact

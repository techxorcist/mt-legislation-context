# Plan: migrate 2025 to the new API vocabulary and prepare for 2027

Written 2026-10-12. Facts below are from the analysis recorded in
`API-REFERENCE.md` §2–§3 and issues #44 and #46.

## Where we are

The live API changed shape between 2026-07-06 and 2026-08-10. Status names
lost their outcome clause; the outcome moved into a new `result` enum; the
progress category we read was marked deprecated in favour of a record-level
one; and two rows of the Legislature's own migration table are inverted. Our
committed 2025 record has been rebuilt from the new names since August 10 with
a classifier keyed on the old ones, so today:

| Measure | July | Now |
| --- | --- | --- |
| Unmatched actions, 2025 (gate is 2%) | 0% | 23.8% |
| 2025 bills whose derived status changed | | 808 of 1,759 |
| 2025 bills whose progress steps changed | | 1,340 |
| `tests/test_unmatched_gate.py` on main | green | red |

Two facts shape the fix:

1. **The committed "raw" files are canonical, not raw.** `data/raw/20251/bills/*.json`
   are `CanonicalBill` dumps. `CanonicalAction` has no field for `result` or
   the record-level category, so neither survives into the repo or the
   database. The information we need to re-port is being discarded at
   normalization.
2. **The change was a one-to-one table migration, and we hold both sides.**
   Joining the July snapshot (commit `fa3104b5`) to the August data by status
   id gives 120 distinct `(new name, result)` pairs for 2025. 110 map to
   exactly one old key. The other 10 are listed in §4; four collapse to old
   keys with identical classifier flags, and the rest are resolved by one more
   signal we already carry.

## The decision: synthesize the legacy key, do not redesign the classifier

Two ways to make the classifier read the new feed:

- **A. Legacy-key synthesis.** Map `(cleaned new name, result)` to the old
  cleaned key through a committed table, then run the unchanged MTFP
  `actions.json` classifier on that key. The 23 `bill_statuses.json` keys
  stay; the flags stay; the progress logic stays. The two inverted migration
  rows become two explicit, flagged corrections in the same table.
- **B. Redesign on `result` + record-level category.** New flag table keyed on
  the enum, new status taxonomy from the 13-step record-level category plus
  session end.

**Recommendation: A now, B never as a separate project.** A is verifiable in a
way B is not: the July snapshot is the oracle. After A, the 2025 derived
statuses and progress steps should match July for every bill except those the
two corrections change, and we can prove it with a diff. B has no oracle, its
taxonomy has no "dead" terminal state, and it would ship into the 2027
session untested against a finished one. A also keeps the MTFP provenance
intact, which is what our `source` fields and the methodology note promise.
The record-level category is still worth carrying (it is what the API now
says a status *is*), but as data, not as the thing our status derivation hangs
off.

The cost of A is one more table to maintain. The spec watcher (#48) and the
unmatched-action gate both fire when the API adds a pair the table lacks,
which is the same failure mode the old exact-string table had, now with a
morning-after alert instead of a 2% surprise.

## Phases

Each phase is one PR, reviewable alone, in this order. Weeks are rough.

### Phase 1: carry what the API now says (week 1)

`CanonicalAction` gains `result: str | None` and `stage: str | None` (the
record-level `billProgressCategory.description`). `from_live.py` fills them;
`from_archive.py` leaves them `None`. The `actions` table gains both columns
and `get_bill_actions` returns them. Fold in the independent #46 fixes:
`chapter_number` from `sessionLawChapter.number` (identical to the deprecated
field on all 778 chaptered 2025 bills, never present on only one side), and
the floor-vote link from `billStatuses[].vote.id` with the deprecated
back-reference kept as a counted fallback. In 2025, 5,070 of 5,077 floor
reading statuses carry the forward link; the 7 that do not are why the
fallback stays until a full scrape reports it unused.

Fixtures: capture one post-August bill payload (SB 163, bill id 8) under
`tests/fixtures/live/` so the normalizer tests exercise `result`, `stage`,
and the vote link against real data. Keep the July fixtures; they are the
pre-change shape and still have to parse.

Consequence: the next scrape rewrites all 1,759 2025 bill files once. Let the
daily `scrape.yml` do it rather than committing data from a laptop; the diff
is additive and the changelog sees no status changes because the classifier
has not moved yet.

Acceptance: `result` and `stage` present on every 2025 action in the
database; 598 tests still green; fallback count logged.

### Phase 2: the legacy-key table and the two corrections (week 1–2)

New `pipeline/config/legacy_keys.json`, generated from the July/August join by
a committed script (`pipeline/jobs/build_legacy_keys.py`) so the table has
provenance and can be regenerated. Shape per row: new cleaned name, `result`
(or null), old key, and for the two corrections a `correction` object naming
the upstream value, the rule, and `#44`.

`classify_actions.classify_action` resolves the key as: if the cleaned
description is already an `actions.json` key, use it (56 of 120 pairs; the
archive plane and the July data pass straight through); else look up
`(cleaned name, result)` in the legacy table; else unmatched, as today.
`ClassifiedAction` records `legacy_key` and `correction` so the database and
the MCP response can show a reader that a row was translated or overridden.

The two corrections:

- `Committee Report` + `BILL_NOT_CONCURRED_AS_AMENDED` → `Committee
  Report--Bill Concurred as Amended`. In 2025 every one of the 273 instances
  is the inverted row; a genuine not-concurred-as-amended committee report
  did not occur. For 2027, guard the correction: apply it only when the
  bill's most recent earlier executive action in the same chamber carries an
  affirmative result, otherwise keep the upstream meaning (`Committee
  Report--Bill Not Concurred`) and flag the row for review. This keeps the
  correction from hiding a real failure once staff fix the table or a real
  case appears. (The plan first proposed guarding on a later floor action
  that concurs; measured on the 273 rows, 19 bills never reached that floor
  action, while every one of the 273 follows an affirmative executive action.
  The report is the committee's own record of that action, so it is the
  stronger evidence. The row's evidence also records what the floor did
  next as a second witness: a 2nd Reading in the same chamber corroborates
  a concurrence unless a blast motion put the bill there, and a rereferral
  to committee before the floor took the bill up ends the search, since a
  later 2nd Reading then answers to the second report. Of the 273, 263 are
  corroborated, 9 were rereferred first, and 1 (SB 379) saw no floor action
  at all.)
- `3rd Reading` + `BILL_CONCURRED` on a bill from the other chamber → use the
  attached floor vote: if it failed, `3rd Reading Failed`; else `3rd Reading
  Concurred`. All 14 inverted rows in 2025 have a failed vote attached.

Acceptance, run as tests against the committed 2025 data:

1. Unmatched rate on the live plane back under 2%; the gate test goes green
   on main.
2. **July oracle.** Derived `status_key` and `progress` equal to the July
   snapshot for every 2025 bill except a listed, explained set. The
   corrections restore July's reading, so the expected set is empty or near
   it.
3. **Concordance with the Legislature's own record.** The principle: a client
   must be able to quote what the Legislature's record says beside what we
   derive, and the two must agree except where we have chosen to disagree and
   said so. Two checks, both over every 2025 bill:
   - *Action level.* For each action, the outcome our flags assert (`failed`,
     `advanced`, `tabled`, `finalPassage`, ...) against the upstream `result`
     (negated or not, concur or pass, tabled or not). **Expected difference:
     exactly the 287 rows under the two #44 corrections**, and no others. The
     test asserts the disagreement set *equals* the correction set, so a
     correction that stops firing (staff fixed the table) and a new
     disagreement (a new pair, a new inversion) both fail it.
   - *Bill level.* Our derived `status_key` against the record-level `stage`
     of the bill's last action that has one (walk back over null-stage rows
     such as fiscal-note and transmittal actions), through a committed
     concordance table from our 23 statuses to the 13 stages ("Became Law" ↔
     "Became Law"; the `failed`/dead statuses ↔ "Progress Stopped" or "Bill or
     Draft Died"; each live status ↔ its chamber-and-step stage). **Expected
     difference:** bills whose last staged action is one of the 287 corrected
     rows, where the record says "Progress Stopped" and we say the bill
     advanced. Any other disagreement fails the test until it is either fixed
     or added to the expected list with a one-line reason.
   The expected lists live beside the test as data, not as tolerances, so the
   count of accepted disagreements is visible in the diff of every PR that
   changes it.

Outcome (2026-10-14, the Phase 2 and 3 PR): unmatched 0 of 57,399 on the live
plane; all 1,759 bills derive the July status and progress; 273 and 14
corrections apply, none for review. The action-level check found 24 more
rows where a negative `result` meets a key MTFP never flagged `failed`
(not concurring in the other chamber's amendments, a rejected conference
report, two resolutions not adopted in committee): MTFP semantics, listed in
`tests/fixtures/oracle/expected_differences.json` with reasons. At the bill
level no corrected row is ever a bill's last staged action, so the expected
set from the corrections is empty. The one listed exception, HJ 4 (a joint
resolution whose filing with the Secretary of State carried no stage), was
retired when the Legislature corrected that row on 2026-11-10. The
concordance table is `pipeline/config/status_stage_concordance.json`.

### Phase 3: stop reading the deprecated category (week 2)

`derive_status` takes the bill's status from the last action whose
`progress_category` is a `bill_statuses.json` key. That field is the
deprecated code-level category, and 84 of its 178 codes now say "Progress
Stopped". Replace it: carry the old category as a column of the legacy-key
table (each old key had exactly one category in the MTFP data), and have the
classifier set `progress_category` from the resolved legacy key. The archive
plane keeps its own field. Remove the `BillStatusCode.billProgressCategory`
read and its `KNOWN_DEPRECATED` entry; the spec guard then enforces that it
stays gone.

Acceptance: same July-snapshot diff as Phase 2, now with the category read
removed; `KNOWN_DEPRECATED` down to one entry (the vote fallback) or zero.

Done in the same PR as Phase 2, to avoid two full rewrites of the 2025 data.
The category is keyed by (old key, house), not by old key alone: ten keys
("Referred to Committee", "Tabled in Committee", "First Reading", ...) carry
a first-house or second-house category depending on where the action
happened. The July code-level category followed the status *code*, whose
chamber was wrong on about 60 rows (a Senate tabling entered under the House
code); the table takes the majority per (key, house) and records the
minorities. Measured on the July data, no bill's status changes between the
two readings.

### Phase 4: provision 2027 (week 2–3, after Phase 2 is green)

RUNBOOK §1 as written: `session.json` active → `sessionId 3`, ordinal
`20271`, legislature 70; first scrape of the drafts already filed (678 on
2026-10-05); `sync_documents`; build; tests. The new vocabulary applies from
the first action, so the legacy table is exercised on day one, and any new
pair shows up in the unmatched monitor and the spec watcher's table diff
before it reaches 2%.

Do not flip 20251 to the archive plane until it actually moves there (RUNBOOK
§8), and record in which vocabulary it arrives; that answers expert question
6 and decides whether the legacy table is needed for archived 2025.

### Phase 5: close the loop with Legislative Services (parallel)

Send the docs-service report (#47, merged) with §5. If they correct the two
rows upstream, the corrections in `legacy_keys.json` become no-ops and a test
should notice (a correction that never fires is retired). If they document
`result`, fold the semantics into `API-REFERENCE.md` §2 and reconsider B.

## Ambiguous pairs and how each resolves

| `(new name, result)` | Old keys it stood for | Resolution |
| --- | --- | --- |
| `3rd Reading`, `BILL_CONCURRED` | 3rd Reading Concurred (888), 3rd Reading Failed (14) | attached vote; this is correction 2 |
| `2nd Reading`, `BILL_NOT_PASSED` | Pass Motion Failed (51), Not Passed (62) | both `failed`; take Not Passed (superset flags) |
| `2nd Reading`, `BILL_NOT_CONCURRED` | Concur Motion Failed (21), Not Concurred (29) | both `failed`; take Not Concurred |
| `2nd Reading Senate Amendments`, `BILL_CONCURRED_AS_AMENDED` | Concurred (148), Not Concur Motion Failed (1) | same outcome; take Concurred (`reconciliationAction`) |
| `2nd Reading House Amendments`, `BILL_NOT_CONCURRED_AS_AMENDED` | Not Concurred (8), Concur Motion Failed (2) | identical flags |
| `Reconsidered Previous Action`, `REVOTE_ON_PREVIOUS_ACTION` | Placed on 2nd Reading (36), Remains in 3rd Reading (7) | identical flags |
| `Transmitted to Senate`, null | plain (675), for Governor's amendments (1) | identical flags |
| `Returned to Senate`, null | plain (14), Concurred in Governor's amendments (1) | identical flags |
| `Bill Withdrawn`, null | per House Rule (24), plain (13) | identical flags |
| `Veto Override Vote in Progress`, null | Mail Poll in Progress (26), Letter Being Prepared (1) | take Mail Poll in Progress; the other was unmatched in July too |

Where two old keys differed only in whether the motion or the bill is named,
the flags that drive progress (`failed`, `secondChamberAction`,
`floorDebate`) agree, so the collapse is lossless for derivation. The lost
detail is the wording, and the wording is gone upstream regardless.

## Risks

- **A genuine case behind a correction.** Covered by the guard in Phase 2;
  the flagged row surfaces in the unmatched-style monitor.
- **Archived 2025 arrives in a third vocabulary.** Unknown until it moves;
  the spec watcher's `archive-actionTypes` table diff is the tripwire.
- **Fixture staleness.** Phase 1 adds a post-change fixture; `capture_fixtures`
  can refresh the rest when the 2027 session has data.
- **Data commit size.** Phase 1's one-time rewrite of 1,759 files is large
  but mechanical. It is the same shape as the August rewrite that got us
  here, now carrying the fields we need.

## Quoting the record beside the derivation

Everything above serves one rule for the MCP server's responses: a client must
be able to quote what the Legislature's record says beside what we derive. In
practice that means every response that carries a derived field also carries
the upstream field it was derived from, verbatim, and every correction we
apply is visible on the row it touched with its reason. Phase 1 puts `result`
and `stage` on every action; Phase 2 puts the legacy key and any correction in
the action's flags. Whether the server's tools present this clearly enough
for a client to do the quoting is a separate verification, tracked in its
own issue, and may lead to a bill-level record status beside `status_key`
and to documentation for clients on reading the two.

## What this does not do

It does not change what the MCP server asserts about a bill beyond returning
it to the July derivation plus two documented corrections. It does not adopt
the record-level taxonomy as our status model. It does not touch the archive
plane.

## Junction tags

The migration changes the API we read, the fields we keep, and every 2025
bill file. To make this point in the project's history easy to find later,
each step is marked with an annotated tag on `main`. Code and data live in
the same repository, so one tag marks both. Tag messages say what the state
is, how to reproduce it, and which issues it relates to; read them with
`git tag -n30 -l 'vocab-migration/*'` or `git show <tag>`.

| Tag | Points at | Placed |
| --- | --- | --- |
| `vocab-migration/oracle-july-2025` | `fa3104b5`, the last main with 2025 data in the pre-August vocabulary | 2026-10-13 |
| `vocab-migration/00-pre` | `0c04875e`, main before any of the migration applied (plan merged, nothing else) | 2026-10-13 |
| `vocab-migration/01-code` | `cb53a88b`, the merge commit of #50 (Phase 1) | 2026-10-13, by the manual fallback: the workflow run failed at startup because `spec-watch.yml` did not parse (fixed in the PR after #50) |
| `vocab-migration/02-data` | `85221e5b`, the scrape of 2026-10-14 17:18 UTC: 1,759 bill files gained `result` and `stage`; 862 vote files changed only in order (fixed after); SB 212 and SB 265 gained a committee roll call served for the first time | 2026-10-14, by the scrape workflow |
| `vocab-migration/03-classifier` | `99b8e6a2`, the merge commit of #60 (Phases 2 and 3: legacy-key table, corrections, 2nd Reading corroboration) | 2026-10-15, by the merge workflow |
| `vocab-migration/04-data` | `d5017497`, the scrape of 2026-10-15 12:17 UTC: 1,759 bill files dropped `progress_category`; 808 bills' derived status returned to the oracle's. The changelog in that commit recorded 1,759 false `None → None` status events instead, because the scrape's status helper classified without the legacy table; the PR after it replaced those lines with the 808 real transitions at the same timestamp and fixed the helper | 2026-10-15, by the scrape workflow |
| `vocab-migration/05-2027-provisioned` | the merge commit of the Phase 4 PR: `session.json` `active` → live `sessionId 3`, ordinal `20271`, legislature 70, with a `20271` entry carrying `sessionId 3` beside 2025's; the first `20271` snapshot is the honest pre-session state — 730 LC drafts upstream, none introduced, no standing committees, 31 holdover legislators carrying a 20271 membership — so `bills/` is empty, `committees.json` is `[]`, the roster holds the 31, and `sessions.json` records `bill_count: 0`; the DB build reads each live session's API id from its own entry and the MCP default session becomes the newest session *with bills* | by the merge workflow, on merge |

The remaining tags are placed automatically, so the decision is mechanical
and the words are reviewed before they become permanent:

- **Merge-triggered tags** (`01-code`, `03-classifier`,
  `05-2027-provisioned`): label the PR `junction/<name>` and commit its tag
  message as `docs/junctions/<name>.md` in the same PR. On merge,
  `.github/workflows/junction-tags.yml` tags the merge commit from that file
  and appends the date, merge SHA and PR number. It refuses if the file is
  missing or the tag exists.
- **Data tags** (`02-data`, `04-data`): a step at the end of `scrape.yml`
  runs `pipeline.jobs.junction_tag data` on each data commit it pushes. It
  places `02-data` when `01-code` exists and the commit changed at least
  1,000 2025 bill files, and `04-data` when `03-classifier` exists and the
  commit added at least 100 changelog lines. Their messages are committed
  ahead of time under `docs/junctions/`. On an ordinary day it does nothing.

Manual fallback, should either path fail:

1. Confirm the commit: `git log -1 --format='%h %ad %s' --date=short origin/main`
   (for `02-data` and `04-data`, the commit is the scrape's `Data: scrape ...`
   commit, and the tag message should quote the number of files it changed:
   `git show --stat <sha> | tail -1`).
2. Write the message as a short paragraph: what the state is, one command to
   reproduce it, which tags come before and after, which issues it refers to.
3. `git tag -a vocab-migration/<name> <sha> -F message.txt`
4. `git push origin vocab-migration/<name>` (the pre-push hook guards only
   `main`; tag pushes pass).
5. Add the row's "Placed" date to this table in the same PR that follows, or
   in a one-line docs PR.

To compare any two junctions:

```sh
git diff vocab-migration/00-pre vocab-migration/02-data --stat -- data/raw/20251
git diff vocab-migration/00-pre vocab-migration/03-classifier -- pipeline
```

To stand the server up as it was at a junction: check the tag out, run
`uv run python -m pipeline.db.build`, and start the server against that
database.

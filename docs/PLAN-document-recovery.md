# Plan — recovering the unretrieved document backlog

**Status:** plan, not executed. Written 2026-07-30 against `fa3104b5`.

What is still missing text across all 17 sessions, and how to get it. Two
independent causes, one operational sweep, because both end in the same place: a
re-cut text pack per session.

## 1. Inventory

62,588 documents are indexed across `data/raw/*/documents-index.json`:

| `extraction` | Count | Meaning |
| --- | --- | --- |
| `ok` | 58,351 | text extracted and committed/packed |
| `suspect` | 4,226 | image-only scan, no text layer — **OCR candidates** |
| `failed` | 11 | upstream serves a 0-byte file — **broken downloads** |

### 1.1 OCR candidates by document type

| `doc_type` | Suspect docs |
| --- | --- |
| `fiscal_note` | 3,749 |
| `fiscal_rebuttal` | 251 |
| `veto_letter` | 145 |
| `amendment` | 40 |
| `other` | 34 |
| `bill_text` | 7 |
| **Total** | **4,226** |

Fiscal notes are 89% of the backlog, which matches the runbook's framing — the
Legislative Fiscal Division's notes are scanned, not born-digital.

### 1.2 OCR candidates by session, with runtime estimates

Page counts are from the index (`pages`), so these are exact, not guesses.
Runtime is calibrated against the runbook's validated 2025 run — 1,076 fiscal
notes / 2,911 pages in 55–60 min, i.e. **1.13–1.24 s/page**.

| Ordinal | Suspect docs | Pages | Pages/doc | Estimated OCR time |
| --- | --- | --- | --- | --- |
| 20251 | 1,155 | 3,095 | 2.7 | ~58–64 min |
| 20231 | 1,097 | 2,711 | 2.5 | ~51–56 min |
| 20191 | 891 | 2,130 | 2.4 | ~40–44 min |
| 20211 | 754 | 1,890 | 2.5 | ~36–39 min |
| 20151 | 186 | 350 | 1.9 | ~7–8 min |
| 20171 | 84 | 187 | 2.2 | ~4 min |
| 20111 | 29 | 45 | 1.6 | ~1 min |
| 20131 | 23 | 38 | 1.7 | ~1 min |
| 20172 | 5 | 12 | 2.4 | <1 min |
| 20051 | 1 | 4 | 4.0 | <1 min |
| 20091 | 1 | 1 | 1.0 | <1 min |
| **Total** | **4,226** | **10,463** | **2.5** | **~3.3–3.6 h** |

Four sessions are 92% of the work. Sessions 20011, 20031, 20052, 20071, 20072,
19991 have **zero** suspect documents (19991 has no documents at all — see
`legmt-docs-service-report.md` §3).

## 2. The 11 "failed" documents are mostly not upstream's fault

This was the surprise of the investigation, and it changes what to do.

All 11 were re-probed live on 2026-07-30. Every one still behaves identically:
`shortPdfUrl` resolves, the download ticket returns **HTTP 200** with
`Content-Type: application/pdf`, and **zero bytes**.

But listing every regeneration of the affected bills' documents shows that **10
of the 11 have an intact sibling**:

```
20011 HB 248  id=101232  0 bytes      HB0248_1(1).pdf   <-- what we index
              id=101231  89,726 bytes HB0248_1.pdf      <-- intact
20191 HB 684  id=48726   0 bytes      HB0684_1(1).pdf
              id=48725   2,436,378 b  HB0684_1.pdf      <-- intact
```

`dedup_latest` in `pipeline/fetch/documents.py` collapses regenerations with
"newest `date` wins, `id` breaks ties". For these documents the empty `(1)`
upload carries an **identical timestamp** and a **higher id** than the intact
original — so the tie-break selects the corrupt object every time.

**This is a bug on our side, not only upstream's.** The empty `(1)` files are an
artifact of the state's 2024 archive migration (all the affected timestamps are
2024); upstream never deleted them, and our tie-break happens to prefer them.

Only **one** of the 11 is genuine, unrecoverable upstream data loss:

> **20111 HB 335, `HB0335_1.pdf` (document 80144)** — the only bill text for that
> bill, 0 bytes, no sibling regeneration.

### 2.1 The fix

Do **not** change `dedup_latest`'s ordering. 4,333 documents across the corpus
have a `(n)` regeneration as their deduped winner and 4,333 minus these 10 are
fine — regeneration-wins is correct in the general case (4,132 of them are in
the 2025 live session, where regeneration is the normal publishing pattern).

Instead, add a **fallback-on-empty** in `pipeline/jobs/sync_documents.py`: when a
resolved download returns 0 bytes, retry the other documents sharing that
`logical_key`, newest-first, before recording `extraction: "failed"`. Record
which `api_document_id` actually supplied the bytes so the index stays honest
about provenance.

Expected result: 10 of 11 recovered, `failed` drops to 1, and the class of bug is
closed for the 2027 session rather than re-litigated when it recurs.

A test belongs with it: a fixture with an empty newest regeneration and an intact
older one, asserting the older one is used and its id is recorded. (`tests/`
already has `test_sync_documents.py` and `test_documents.py` to extend.)

## 3. Execution plan

### Phase 0 — prerequisites (one-time)

```sh
sudo apt-get install -y tesseract-ocr        # not currently installed on this box
uv run python -m pipeline.jobs.ocr_suspect --help   # confirms tessdata autodetect
```

Fetch the historical text packs first, or the re-cut in Phase 3 will pack a
partial tree:

```sh
GITHUB_TOKEN=$(gh auth token) uv run python -m pipeline.jobs.fetch_text_packs
```

### Phase 1 — validate quality on the *untested* dimensions

The runbook's validation covered exactly one cell of the matrix: 2025 fiscal
notes (20/20 recovered, ~1,800 chars/page median). Everything else is unvalidated,
and the two things most likely to differ are **older scans** (1990s–2000s
microfilm-era quality) and **non-fiscal-note document types**.

Run report-only samples across the gaps before committing to 3.5 hours:

```sh
# Older sessions, fiscal notes — is scan quality worse pre-2019?
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20111 --doc-types fiscal_note --limit 20 --report-only
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20151 --doc-types fiscal_note --limit 20 --report-only

# Document types never validated at all
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20171 --doc-types veto_letter --limit 20 --report-only
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20211 --doc-types fiscal_rebuttal --limit 20 --report-only
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20231 --doc-types amendment,other --limit 20 --report-only
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20231 --doc-types bill_text --limit 7 --report-only
```

Decision rule: a cell passes if ≥80% of the sample clears the suspect threshold
(`SUSPECT_CHARS_PER_PAGE`, `pipeline/text/extract.py`) and the median chars/page
is comfortably above it. A cell that fails is not a failure of the plan — it is
the honest finding that those scans have no recoverable text, and it should be
recorded here rather than retried.

Note `veto_letter` and `other` are the ones to actually read by eye. Veto letters
are often signed correspondence on letterhead; OCR may return text that clears a
character-count threshold while being useless. Character counts do not measure
usefulness. Spot-read five.

### Phase 2 — the runs

Sequential, single-threaded, off the hot path (Leptonica crashes under concurrent
use — this is why the job is built the way it is). Biggest-value first:

```sh
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20251 --doc-types fiscal_note,fiscal_rebuttal
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20231 --doc-types fiscal_note,fiscal_rebuttal
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20191 --doc-types fiscal_note,fiscal_rebuttal
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20211 --doc-types fiscal_note,fiscal_rebuttal
# then the tail, and only the doc types that passed Phase 1:
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20151 --doc-types fiscal_note,fiscal_rebuttal
uv run python -m pipeline.jobs.ocr_suspect --session-ordinal 20171 --doc-types veto_letter,amendment,other
...
```

The job is idempotent (an entry already at `extraction: "ocr"` is skipped), so an
interrupted run resumes for free. Commit after each session, not at the end.

### Phase 3 — re-cut the text packs

An OCR pass changes `data/text/<ordinal>/`, which for pre-2023 sessions ships as
a release asset. Packs are immutable once published, so re-cutting is a specific
dance (RUNBOOK §10):

```sh
rm -rf data/text/20191
uv run python -m pipeline.jobs.sync_documents --session-ordinal 20191   # re-materialize
uv run python -m pipeline.jobs.pack_text --session-ordinal 20191
gh release upload text-packs dist/text-packs/text-20191.tar.xz --clobber   # asset BEFORE manifest
git add data/text-packs.json data/raw/20191/documents-index.json data/changelog/20191.jsonl
git commit
```

**The trap, spelled out because it bites silently:** `fetch_text_packs` skips any
session whose `data/text/<ordinal>/` already exists — presence-based, not
sha-based. A re-cut pack therefore never reaches the Fly volume on its own. You
must also:

```sh
fly ssh console -a mt-legislation-mcp -C "rm -rf /data/repo/data/text/20191"
fly machine restart
```

Otherwise the manifest advertises a new sha256 and the server keeps serving the
old text indefinitely, with nothing in the logs to say so.

Sessions 20231 and 20251 commit their text directly and need no pack step — just
commit and let the refresh ping rebuild.

### Phase 4 — verify

```sh
uv run python -m pipeline.db.build && uv run pytest -q
uv run python -m pipeline.monitor.coverage_table --write-readme   # rewrite the README table
```

Then re-run the §1 inventory and confirm `suspect` has dropped by the expected
amount and `failed` is 1 (or 11, if §2.1 was deferred).

## 4. Sequencing against everything else

Two hard constraints:

1. **Do this before January 2027.** Not because it competes for the machine — the
   OCR runs locally — but because Phase 3 restarts the Fly machine once per
   re-cut session, and each restart during session costs a boot pull plus a
   rebuild.

2. **Do it before, or well clear of, the schema change** in
   `PLAN-incremental-rebuild.md` §7. Both want a maintenance window; stacking a
   pack re-cut restart on top of a schema-change 503 turns two short events into
   one confusing one.

Suggested order: document recovery (Aug 2026) → schema change (Sep 2026) →
incremental rebuild shadow period (Oct–Nov) → session (Jan).

**Volume-space check before Phase 3.** OCR *adds* text where there was none —
roughly 1,800 chars/page × 10,463 pages ≈ 19 MB of new markdown, plus its FTS
index. That is small against the 8 GB volume, but RUNBOOK §10 asks for a
`df -h /data` check before any re-extraction sweep, and the sweep also means one
more full rebuild. Do the check.

## 5. What stays missing afterward

Worth stating plainly, since the project's stance is that known unknowns are
recorded rather than hidden:

- **19991 (56th Legislature)** — no documents at all, upstream. Not fixable here.
- **20111 HB 335 bill text** — genuine upstream data loss (§2).
- Any Phase-1 cell that fails validation — genuinely text-less scans.

All three surface correctly to agents today: `documents` rows exist with
`extraction` recorded, and `unsearchable_docs` explains the absence and offers a
fresh PDF link. That behavior should not change; the point of this plan is to
shrink the set, not to hide what remains.

## 6. Tracking

Filed 2026-07-30 under milestone **M2 — Document recovery**.

| Section | Issue |
| --- | --- |
| §2.1 — fallback-on-empty in `sync_documents` | #17 (PR #31) |
| §3 Phase 3 — the presence-vs-sha text-pack trap | #18 (PR #29) |
| §1, §3 Phases 0–4 — the OCR sweep itself | #19 |
| `legmt-docs-service-report.md` — send it upstream | #28 |
| §6 — page markers, to decide **before** Phase 2 | #3 |

#18 is a prerequisite for Phase 3: without it every re-cut session needs the
manual `fly ssh` volume wipe plus a restart. Once PR #29 merges, the Phase 3
recipe above loses its `rm -rf` step.

## 7. Related

- `docs/RUNBOOK-2027.md` §5 (OCR), §10 (text packs)
- `docs/legmt-docs-service-report.md` — the upstream-facing half of §2
- `docs/PLAN-incremental-rebuild.md` §7 — window scheduling
- Issue #3 — page-anchored citations, explicitly "bundle with next re-extraction
  sweep". **This is that sweep.** Decide before Phase 2 whether to add page
  markers to `pipeline/text/extract.py` first; doing it after means OCRing 10,463
  pages twice.

Junction: derived statuses return to the July oracle's

The first scrape after vocab-migration/03-classifier (Phase 2 of
docs/PLAN-vocabulary-migration.md). The legacy-key table and the two #44
corrections are in effect, so the derived status of the 2025 bills that the
August vocabulary had moved (808 on 2026-10-05) returns to what the July
oracle derives, and data/changelog/20251.jsonl records each return as a
status_changed event in this commit.

From here the committed 2025 record reads as it did in July, with two
documented exceptions where we disagree with the Legislature's own `result`
field and say so on the row. The concordance tests in Phase 2 hold the
disagreement set to exactly those rows.

Reproduce: git checkout vocab-migration/04-data && uv run python -m pipeline.db.build
Compare the derived record with the oracle:
  git diff vocab-migration/oracle-july-2025 vocab-migration/04-data --stat -- data/changelog/20251.jsonl
Refs #44 #49.

Correction (after the tag was placed): the tagged commit d5017497 does not
record the 808 returns. Its changelog carries 1,759 `status_changed` lines
reading `None → None`, because `pipeline.jobs.scrape_live` classified
without the legacy-key table and so derived no status for any bill. The
derived record itself (what `pipeline.db.build` serves) was correct. The
next PR replaced those 1,759 lines with the 808 real transitions at the
scrape's timestamp and made the scrape classify as the build does. Compare
against that PR's merge commit, not the tag, when reading the changelog.

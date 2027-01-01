Junction: the 2025 bill files rewritten with result and stage

The first scrape after vocab-migration/01-code (Phase 1 of
docs/PLAN-vocabulary-migration.md). Every 2025 bill file under
data/raw/20251/bills/ now carries, on each action, the API's own outcome enum
(`result`) and the record-level progress stage (`stage`) beside the served
description. Nothing else moved: the classifier is unchanged, so no derived
status changed and the changelog records no status events from this commit.

This is the last point at which the committed 2025 record is in the August
vocabulary *and* classified by the pre-August table. The next junction,
03-classifier, changes what the data means; this one only adds what it says.

Reproduce: git checkout vocab-migration/02-data && uv run python -m pipeline.db.build
Compare with the previous junction:
  git diff vocab-migration/01-code vocab-migration/02-data --stat -- data/raw/20251/bills
Refs #44 #46 #49 #50.

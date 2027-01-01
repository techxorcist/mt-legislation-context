Junction: Phase 1 code merged; result and stage carried, two deprecated reads gone

Merge of the Phase 1 pull request of docs/PLAN-vocabulary-migration.md.
CanonicalAction now carries `result` (the API's outcome enum) and `stage` (the
record-level progress category); the actions table and get_bill_actions
expose both; chapter_number reads sessionLawChapter.number; floor votes link
to statuses through BillStatus.vote with the deprecated back-reference as a
logged fallback. The classifier is unchanged, so no derived status moves.

At this commit the committed 2025 data does not yet carry the new fields; the
next scrape rewrites every 2025 bill file to add them, and that commit is
vocab-migration/02-data. The code before this change is vocab-migration/00-pre.

Reproduce: git checkout vocab-migration/01-code && uv run python -m pipeline.db.build
Compare: git diff vocab-migration/00-pre vocab-migration/01-code -- pipeline mcp_server
Refs #44 #46 #49 #50.

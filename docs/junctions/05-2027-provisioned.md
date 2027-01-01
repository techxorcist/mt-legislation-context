Junction: Phase 4 merged; the 2027 session is provisioned

Merge of the Phase 4 pull request of docs/PLAN-vocabulary-migration.md.
pipeline/config/session.json points active at the 70th Legislature's regular
session: live API sessionId 3, storage ordinal 20271, legislatureOrdinal 70,
convening 2027-01-04 (the API's own session record; its sineDieDate is null,
so endDate is the provisional 2027-04-30). The 20271 entry carries its
sessionId beside 2025's, so the scheduled scrape's --all-live covers both
sessions until 2025 moves to the archive plane.

The first 20271 snapshot in this commit is the honest pre-session state, not
a failure: the bills-search for session 3 returned 730 Legislative Council
drafts and no introduced bill (every record has billType and billNumber
null), the standing-committee list was empty, and 31 legislators carried a
20271 membership (holdover members; the elected body is seated after the
2026-12-05 first count). So data/raw/20271/bills is empty, committees.json is
[], legislators.json holds the 31, and data/sessions.json records
bill_count 0. The roster gate logged its pre-session warning instead of
exiting 3, as the PR before this one arranged; it is a hard gate again from
the first introduced bill.

Two consumers were adjusted so provisioning degrades nothing: the DB build
reads each live session's API id from its own config entry (2025 keeps
session_id 2 instead of going NULL), and the MCP server's default session is
the newest session with bills rather than the bare highest ordinal, so an
unqualified question keeps answering from 2025 until 2027 has bills, then
follows on its own.

The new vocabulary applies to 2027 from its first action; the legacy table of
vocab-migration/03-classifier is exercised on day one, and any new pair shows
in the unmatched monitor before it reaches the gate.

Reproduce: git checkout vocab-migration/05-2027-provisioned && uv run python -m pipeline.jobs.scrape_live --session-ordinal 20271 && uv run python -m pipeline.db.build && uv run pytest -q tests/test_config.py tests/test_mcp_queries.py
Compare: git diff vocab-migration/04-data vocab-migration/05-2027-provisioned -- pipeline/config/session.json data/sessions.json mcp_server/queries.py pipeline/db/build.py
Refs #37 #49.

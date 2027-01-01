"""Incremental, resumable sync of bill documents -> markdown + an index.

CLI::

    uv run python -m pipeline.jobs.sync_documents [--session-ordinal 20251 ...] \
        [--all-live] [--limit-bills N] [--doc-types bill_text,fiscal_note,...]

``--session-ordinal`` is repeatable and ``--all-live`` means every live-plane
session with a ``sessionId`` in ``session.json`` (the scheduled run); the
default is the active session. Sessions sync one after another.

For every bill in ``data/raw/<ordinal>/bills/``, this lists the docs service's five
document categories, collapses regenerations to one document per logical version
(newest wins; see ``pipeline.fetch.documents.dedup_latest``), and -- for any winner
not already in the index -- downloads its PDF to a TEMP dir, extracts markdown, and
records it.

Outputs (all committed EXCEPT the temp PDFs, which are deleted immediately):
  * ``data/text/<ordinal>/<KEY>/<safe-name>.md`` -- extracted markdown (ok docs only)
  * ``data/raw/<ordinal>/documents-index.json`` -- a flat JSON list satisfying
    ``pipeline.db.build`` (bill_key, doc_type, version_label, api_document_id,
    file_name, md5, text_path [relative to data/], chars, extracted_at, extraction)
    plus, only on the rare document that needed the 0-byte fallback below,
    ``empty_document_ids``: the listed id(s) that served no bytes and were
    passed over. ``api_document_id`` is always the id the recorded bytes came
    from, so a citation built on it re-resolves to a real PDF.
  * ``data/changelog/<ordinal>.jsonl`` -- a ``text_version_added`` entry per newly
    committed document.
  * ``data/sessions.json`` -- the session's ``coverage`` gains ``"documents"``
    once its index holds any document and ``"text"`` once one has extracted
    text (see ``record_coverage``). Rewritten only when that changes it.

Resumability: the index is atomically rewritten after each bill that produced new
documents, so an interrupted run resumes without re-downloading finished bills. A
doc id already in the index is skipped (only the cheap listing GETs run) unless the
listing says it was modified after we extracted it: the Legislature replaces PDFs
under the same id. So a completed session re-runs as a near no-op with zero data diff.

Exit codes: 0, every document is in sync; ``EXIT_PARTIAL`` (40), some failed and
will be retried, but what is on disk is consistent and worth committing;
anything else, commit nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from pipeline.config import live_sessions, load_session_config
from pipeline.derive.changelog import ChangeEntry, append_entries
from pipeline.fetch.client import LegmtClient
from pipeline.fetch.documents import (
    ALL_DOC_TYPES,
    document_link,
    download_pdf,
    list_documents,
    logical_key,
    modified_since,
    parse_version_label,
    regenerations_newest_first,
)
from pipeline.jobs.scrape_live import EXIT_PARTIAL
from pipeline.text.extract import extract_markdown

logger = logging.getLogger("pipeline.jobs.sync_documents")

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_ROOT = _REPO_ROOT / "data"

# How many bills to have in flight at once. The LegmtClient semaphore caps total
# HTTP at 5 globally; this keeps that pipe busy without exceeding the cap.
_BATCH_SIZE = 20
# Courtesy pause between batches (be polite to a public state API).
_BATCH_SLEEP = 0.1

# PyMuPDF is not thread-safe: all extraction runs on ONE worker thread (downloads
# stay concurrent on the event loop; extraction overlaps with network I/O).
_EXTRACT_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="extract")


def key_to_dirname(key: str) -> str:
    """`"HB 2"` -> `"HB-2"` (matches the bills/ file naming without extension)."""
    return key.replace(" ", "-")


def safe_name(file_name: str) -> str:
    """Filesystem-safe stem for a markdown filename derived from a PDF name."""
    stem = Path(file_name).stem
    return re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or "document"


@dataclass
class SyncSummary:
    total_bills: int = 0
    listed: int = 0
    downloaded: int = 0
    extracted_ok: int = 0
    suspect: int = 0
    skipped: int = 0
    # Documents whose bytes came from an older regeneration because the newest
    # one was served as a 0-byte file (see _process_doc).
    recovered: int = 0
    changelog_entries: int = 0
    failures: list[str] = field(default_factory=list)
    elapsed: float = 0.0

    def as_dict(self) -> dict:
        return {
            "total_bills": self.total_bills,
            "listed": self.listed,
            "downloaded": self.downloaded,
            "extracted_ok": self.extracted_ok,
            "suspect": self.suspect,
            "skipped": self.skipped,
            "recovered": self.recovered,
            "changelog_entries": self.changelog_entries,
            "failures": list(self.failures),
            "elapsed": self.elapsed,
        }


_ENTRY_SORT = ("bill_key", "doc_type", "version_label", "api_document_id")

# Index key holding the ids that were listed for this logical document but
# served zero bytes, so the entry accounts for them too (see _process_doc).
_EMPTY_IDS_KEY = "empty_document_ids"


def _entry_ids(entry: dict) -> set[str]:
    """Every docs-service id an index entry accounts for.

    Normally just ``api_document_id``. When a 0-byte regeneration was passed
    over, the entry also owns the id(s) it skipped -- otherwise the next run
    would see an unindexed id in the listing and re-download the whole chain.
    """
    ids = {str(entry["api_document_id"])}
    ids.update(str(i) for i in entry.get(_EMPTY_IDS_KEY) or ())
    return ids


class DocumentIndex:
    """In-memory index (bill_key -> entries) with atomic flat-list persistence."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.by_bill: dict[str, list[dict]] = {}
        self.ids: set[str] = set()
        self.failed_ids: set[str] = set()
        self._owners: dict[str, dict] = {}
        if path.exists():
            for entry in json.loads(path.read_text(encoding="utf-8")):
                self.by_bill.setdefault(entry["bill_key"], []).append(entry)
                entry_ids = _entry_ids(entry)
                self.ids |= entry_ids
                self._owners.update(dict.fromkeys(entry_ids, entry))
                if entry.get("extraction") == "failed":
                    self.failed_ids |= entry_ids

    def has(self, doc_id: object) -> bool:
        return str(doc_id) in self.ids

    def is_failed(self, doc_id: object) -> bool:
        """True for docs recorded as extraction:"failed" -- retried every run."""
        return str(doc_id) in self.failed_ids

    def owner(self, doc_id: object) -> dict | None:
        """The entry accounting for a listed id, including one it passed over."""
        return self._owners.get(str(doc_id))

    def entry_for(self, doc_id: object) -> dict | None:
        """Return the (mutable) index entry for a document id, or None.

        Entries are shared dict references, so a caller may mutate the returned
        dict in place and then call :meth:`write` to persist (used by the OCR
        reprocessing job to upgrade a suspect entry).
        """
        sid = str(doc_id)
        for entries in self.by_bill.values():
            for e in entries:
                if str(e.get("api_document_id")) == sid:
                    return e
        return None

    def add(self, entry: dict) -> None:
        """Add an entry, replacing any prior entry for the document ids it owns.

        Replacement is how a "failed" record upgrades in place when a retry
        succeeds. (One that fails the same way again is not re-added; see
        _same_failure.) Matching
        on the full id set (not just ``api_document_id``) is what lets a
        previously-failed 0-byte id be superseded by an entry recorded under the
        sibling id that actually supplied the bytes -- otherwise the stale
        "failed" row would linger beside the recovered one.
        """
        sids = _entry_ids(entry)
        entries = self.by_bill.setdefault(entry["bill_key"], [])
        if sids & self.ids:
            entries[:] = [e for e in entries if not (_entry_ids(e) & sids)]
        entries.append(entry)
        self.ids |= sids
        self._owners.update(dict.fromkeys(sids, entry))
        if entry.get("extraction") == "failed":
            self.failed_ids |= sids
        else:
            self.failed_ids -= sids

    def flatten(self) -> list[dict]:
        entries = [e for lst in self.by_bill.values() for e in lst]
        return sorted(
            entries, key=lambda e: tuple(str(e.get(k, "")) for k in _ENTRY_SORT)
        )

    def write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.flatten(), indent=2, sort_keys=True) + "\n"
        tmp = self.path.parent / f".{self.path.name}.tmp-{os.getpid()}"
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)


def record_coverage(data_root: Path, session_ordinal: int) -> list[str]:
    """Make the session's ``coverage`` in ``sessions.json`` say what the index holds.

    Clients are told document text exists only where ``coverage`` lists it, so
    this job, which is what puts documents there, has to say so itself: nothing
    else does, and a session whose list was never edited by hand would read as
    having no text. ``"documents"`` is added when the index has any entry,
    ``"text"`` when at least one entry has a ``text_path`` (extracted or OCR'd;
    a "suspect" or "failed" document has none).

    Additive and idempotent: existing entries keep their order, new ones are
    appended, nothing is removed, and the file is left untouched when there is
    nothing to add. A session with no entry in ``sessions.json`` is left alone;
    the scrape or archive backfill creates that entry, not this job. Returns
    the entries added.
    """
    data_root = Path(data_root)
    index_path = data_root / "raw" / str(session_ordinal) / "documents-index.json"
    sessions_file = data_root / "sessions.json"
    if not index_path.exists() or not sessions_file.exists():
        return []
    index = json.loads(index_path.read_text(encoding="utf-8"))
    held = []
    if index:
        held.append("documents")
    if any(entry.get("text_path") for entry in index):
        held.append("text")
    if not held:
        return []

    sessions = json.loads(sessions_file.read_text(encoding="utf-8"))
    entry = sessions.get(str(session_ordinal))
    if entry is None:
        logger.warning(
            "session %s has documents but no sessions.json entry; coverage not recorded",
            session_ordinal,
        )
        return []
    coverage = list(entry.get("coverage", []))
    added = [item for item in held if item not in coverage]
    if not added:
        return []
    entry["coverage"] = coverage + added
    payload = json.dumps(sessions, indent=2, sort_keys=True) + "\n"
    tmp = sessions_file.parent / f".{sessions_file.name}.tmp-{os.getpid()}"
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, sessions_file)
    logger.info("session %s coverage now lists %s", session_ordinal, ", ".join(added))
    return added


@dataclass
class _JobCtx:
    client: LegmtClient
    session_ordinal: int
    legislature_ordinal: int
    data_root: Path
    text_root: Path  # data_root/text/<ordinal>
    doc_types: tuple[str, ...]
    index: DocumentIndex
    changelog_path: Path
    tmp_dir: Path
    summary: SyncSummary
    ts: str
    lock: asyncio.Lock


def _bill_type_number(bill_json: dict) -> tuple[str, int]:
    return bill_json["bill_type"], int(bill_json["bill_number"])


def _doc_file_name(doc: dict) -> str:
    return doc.get("fileName") or f"{doc['id']}.pdf"


def _failed_entry(
    ctx: _JobCtx,
    bill_key: str,
    doc_type: str,
    doc_id: str,
    file_name: str,
    empty_ids: list[str],
) -> dict:
    """A first-class index entry for a document we could not extract.

    Recorded as a "known unknown": the doc surfaces in the DB/MCP tools as
    extraction:"failed" instead of silently missing, and is retried on every
    future run (see DocumentIndex.is_failed). Recorded against the deduped
    winner, whatever candidate actually failed, so the retry re-walks the whole
    chain next run.
    """
    entry = {
        "bill_key": bill_key,
        "doc_type": doc_type,
        "version_label": parse_version_label(file_name, doc_type),
        "api_document_id": doc_id,
        "file_name": file_name,
        "md5": None,
        "text_path": None,
        "chars": 0,
        "pages": None,
        "extracted_at": ctx.ts,
        "extraction": "failed",
    }
    others = [i for i in empty_ids if i != doc_id]
    if others:
        entry[_EMPTY_IDS_KEY] = others
    return entry


def _same_failure(old: dict | None, new: dict) -> bool:
    """True if ``new`` only repeats a failure already on record.

    Rewriting it would change nothing but ``extracted_at``, and that alone
    would make a data commit and a DB build of every run (every 30 minutes in
    session) for as long as one document stays broken upstream.
    """
    if old is None or new["extraction"] != "failed":
        return False
    return {**old, "extracted_at": None} == {**new, "extracted_at": None}


def _read_text(ctx: _JobCtx, entry: dict | None) -> str | None:
    path = (entry or {}).get("text_path")
    if not path or not (ctx.data_root / path).exists():
        return None
    return (ctx.data_root / path).read_text(encoding="utf-8")


def _settle_replacement(
    ctx: _JobCtx,
    old: dict,
    old_text: str | None,
    entry: dict,
    changelog: ChangeEntry | None,
) -> tuple[dict | None, ChangeEntry | None]:
    """What to record after re-fetching a document modified under the same id."""
    if entry["extraction"] == "failed":
        # Already counted as a failure. Keep the text we have; its extracted_at
        # still predates the listing's date, so the next run tries again.
        return None, None
    if entry["md5"] == old.get("md5"):
        # Touched, not changed. Move extracted_at forward so it is not fetched
        # again, and keep the OCR text of a scan that would read as suspect.
        if entry["extraction"] == "suspect":
            entry = {**old, "extracted_at": entry["extracted_at"]}
        return entry, None
    if old.get("text_path") and entry["text_path"] is None:
        # The new PDF is a scan; the old text is no longer this document's.
        (ctx.data_root / old["text_path"]).unlink(missing_ok=True)
    if old_text is not None and _read_text(ctx, entry) == old_text:
        # Re-rendered PDF, same words: true of most replacements. Record the
        # new md5, but do not tell anyone the text changed.
        return entry, None
    if changelog is not None:
        changelog = replace(
            changelog,
            summary=f"{changelog.summary} (replaced)",
            detail={**changelog.detail, "replaced": True, "previous_md5": old.get("md5")},
        )
    return entry, changelog


async def _process_doc(
    ctx: _JobCtx, bill_key: str, doc_type: str, candidates: list[dict]
) -> tuple[dict | None, ChangeEntry | None]:
    """Download + extract one logical document. Returns (index_entry, changelog).

    ``candidates`` is every regeneration of one logical document, newest first;
    ``candidates[0]`` is the deduped winner and is what we try first.

    Fallback-on-empty: the docs service serves a handful of documents as HTTP
    200, ``Content-Type: application/pdf``, and **zero bytes** -- and for ten of
    the eleven known cases the empty object is a ``(1)`` re-upload carrying an
    identical timestamp and the next sequential id, so the dedup tie-break picks
    it over an intact original (``docs/legmt-docs-service-report.md``). Rather
    than reorder dedup -- regeneration-wins is right for the 4,333 documents
    corpus-wide whose deduped winner is a ``(n)`` re-upload -- an empty download
    falls through to the next-newest regeneration here, and the entry is
    recorded under the id that actually supplied the bytes so citations and
    ``pdf_url`` re-resolve to something real.

    Only a 0-byte body triggers the fallback. A download error or an extraction
    error is (as before) recorded as a failure for the winner and retried on the
    next run: those are usually transient, and silently indexing an older
    regeneration in their place would make stale text look current.

    On failure, records it and returns a "failed" entry so the bill (and run)
    continues.
    """
    winner = candidates[0]
    winner_id = str(winner["id"])
    winner_name = _doc_file_name(winner)
    empty_ids: list[str] = []

    for doc in candidates:
        doc_id = doc["id"]
        file_name = _doc_file_name(doc)
        tmp_pdf = ctx.tmp_dir / f"{doc_id}.pdf"
        try:
            await download_pdf(ctx.client, doc_id, tmp_pdf, link=document_link(doc))
            pdf_bytes = tmp_pdf.read_bytes()
            if not pdf_bytes:
                logger.warning(
                    "doc %s (%s) served 0 bytes; trying older regenerations",
                    doc_id,
                    file_name,
                )
                empty_ids.append(str(doc_id))
                continue
            md5 = hashlib.md5(pdf_bytes).hexdigest()
            result = await asyncio.get_running_loop().run_in_executor(
                _EXTRACT_POOL, extract_markdown, tmp_pdf
            )
        except Exception as exc:  # noqa: BLE001 -- record + continue; never kill the run.
            logger.warning("doc %s (%s) failed: %s", doc_id, file_name, exc)
            ctx.summary.failures.append(f"{bill_key}:{doc_type}:{doc_id}")
            return (
                _failed_entry(
                    ctx, bill_key, doc_type, winner_id, winner_name, empty_ids
                ),
                None,
            )
        finally:
            tmp_pdf.unlink(missing_ok=True)
        break
    else:
        # Every regeneration was empty: genuine upstream data loss (the 20111
        # HB 335 case -- 0 bytes and nothing to fall back to).
        logger.warning(
            "doc %s (%s): all %d regeneration(s) served 0 bytes",
            winner_id,
            winner_name,
            len(candidates),
        )
        ctx.summary.failures.append(f"{bill_key}:{doc_type}:{winner_id}")
        return (
            _failed_entry(
                ctx, bill_key, doc_type, winner_id, winner_name, empty_ids
            ),
            None,
        )

    ctx.summary.downloaded += 1
    version_label = parse_version_label(file_name, doc_type)
    entry = {
        "bill_key": bill_key,
        "doc_type": doc_type,
        "version_label": version_label,
        "api_document_id": str(doc_id),
        "file_name": file_name,
        "md5": md5,
        "text_path": None,
        "chars": result.chars,
        "pages": result.pages,
        "extracted_at": ctx.ts,
        "extraction": "suspect" if result.suspect else "ok",
    }
    if empty_ids:
        # Provenance: the listed id(s) we passed over as 0-byte, newest first.
        # api_document_id above is the one the bytes/md5/file_name came from.
        entry[_EMPTY_IDS_KEY] = empty_ids
        ctx.summary.recovered += 1

    if result.suspect:
        ctx.summary.suspect += 1
        return entry, None

    # Commit the markdown (text_path is relative to data_root, per build.py).
    # doc_type is a path segment because different doc_types share fileNames
    # (2023 fiscal notes are named exactly like bill versions, e.g. HB0144_2.pdf).
    rel = (
        Path("text")
        / str(ctx.session_ordinal)
        / key_to_dirname(bill_key)
        / doc_type
        / (safe_name(logical_key(file_name)) + ".md")
    )
    abs_path = ctx.data_root / rel
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(result.markdown, encoding="utf-8")
    entry["text_path"] = str(rel)
    ctx.summary.extracted_ok += 1

    changelog = ChangeEntry(
        ts=ctx.ts,
        session_ordinal=ctx.session_ordinal,
        bill_key=bill_key,
        change_type="text_version_added",
        summary=f"{doc_type} {version_label}",
        detail={
            "doc_type": doc_type,
            "file_name": file_name,
            "text_path": str(rel),
        },
    )
    return entry, changelog


async def _process_bill(ctx: _JobCtx, bill_path: Path) -> bool:
    """Sync one bill's documents. False only if they could not be listed."""
    bill_json = json.loads(bill_path.read_text(encoding="utf-8"))
    bill_key = bill_json["key"]
    bill_type, bill_number = _bill_type_number(bill_json)

    try:
        listing = await list_documents(
            ctx.client,
            bill_type,
            bill_number,
            ctx.legislature_ordinal,
            ctx.session_ordinal,
        )
    except Exception as exc:  # noqa: BLE001 -- fail the bill, not the run.
        logger.warning("listing failed for %s: %s", bill_key, exc)
        ctx.summary.failures.append(f"{bill_key}:listing")
        return False

    new_entries: list[dict] = []
    new_changelog: list[ChangeEntry] = []
    for doc_type in ctx.doc_types:
        # Grouped rather than deduped: the winner is candidates[0] (identical
        # selection to dedup_latest), and the rest are the fallback chain
        # _process_doc walks if the winner is served as a 0-byte file.
        for candidates in regenerations_newest_first(listing.get(doc_type, [])).values():
            winner_id = candidates[0]["id"]
            ctx.summary.listed += 1
            old = None if ctx.index.is_failed(winner_id) else ctx.index.owner(winner_id)
            if old is not None and not modified_since(candidates[0], old["extracted_at"]):
                ctx.summary.skipped += 1
                continue
            old_text = _read_text(ctx, old)  # _process_doc overwrites the file
            entry, changelog = await _process_doc(ctx, bill_key, doc_type, candidates)
            if old is not None and entry is not None:
                entry, changelog = _settle_replacement(ctx, old, old_text, entry, changelog)
            if entry is not None and _same_failure(ctx.index.entry_for(winner_id), entry):
                continue
            if entry is not None:
                new_entries.append(entry)
            if changelog is not None:
                new_changelog.append(changelog)

    if not new_entries:
        return True

    # Serialize all shared-state mutation + persistence for this bill.
    #
    # Ordering invariant (T8 carried finding): append the changelog FIRST, then
    # write the index. If a crash lands between the two, the doc's id is not yet
    # in the index, so the next run re-processes it and re-emits its changelog
    # line -- a DUPLICATE entry, which is acceptable for an append-only log. The
    # reverse order (index first) could leave a doc indexed-but-unlogged forever,
    # because a re-run would skip the already-indexed id and never log it. So:
    # never index a committed doc whose changelog entry is not already persisted.
    async with ctx.lock:
        if new_changelog:
            ctx.summary.changelog_entries += append_entries(
                ctx.changelog_path, new_changelog
            )
        for entry in new_entries:
            ctx.index.add(entry)
        ctx.index.write()
    return True


async def _run(ctx: _JobCtx, bill_paths: list[Path]) -> None:
    processed = 0
    for start in range(0, len(bill_paths), _BATCH_SIZE):
        batch = bill_paths[start : start + _BATCH_SIZE]
        # return_exceptions=True: an unexpected error in ONE bill (beyond the
        # per-doc/per-listing handling inside _process_bill) must fail only that
        # bill, not cancel its siblings or abort the whole run (T8 finding).
        results = await asyncio.gather(
            *(_process_bill(ctx, bp) for bp in batch), return_exceptions=True
        )
        for bp, res in zip(batch, results):
            if isinstance(res, Exception):
                logger.warning("bill %s crashed: %s", bp.stem, res)
                ctx.summary.failures.append(f"{bp.stem}:crashed")
        processed += len(batch)
        left = len(bill_paths) - processed
        if (
            left
            and len(batch) == _BATCH_SIZE
            and all(res is False for res in results)
        ):
            # Each listing has already used up the client's retries, so going
            # on through an outage would take over an hour for nothing.
            logger.error(
                "every listing in a batch of %d failed; docs service looks down, "
                "leaving %d bill(s) for the next run",
                len(batch),
                left,
            )
            ctx.summary.failures.append(f"outage:{left} bills not checked")
            break
        if processed % 50 == 0 or processed == len(bill_paths):
            logger.info(
                "progress: %d/%d bills (%d downloaded, %d ok, %d suspect, "
                "%d skipped, %d failed)",
                processed,
                len(bill_paths),
                ctx.summary.downloaded,
                ctx.summary.extracted_ok,
                ctx.summary.suspect,
                ctx.summary.skipped,
                len(ctx.summary.failures),
            )
        await asyncio.sleep(_BATCH_SLEEP)


async def run_sync(
    *,
    session_ordinal: int,
    legislature_ordinal: int,
    data_root: Path,
    doc_types: tuple[str, ...] = ALL_DOC_TYPES,
    limit_bills: int | None = None,
    client: LegmtClient | None = None,
    ts: str | None = None,
) -> dict:
    """Run one documents-sync cycle for a session. Returns a summary dict."""
    data_root = Path(data_root)
    session_root = data_root / "raw" / str(session_ordinal)
    bills_dir = session_root / "bills"
    bill_paths = sorted(bills_dir.glob("*.json")) if bills_dir.exists() else []
    if limit_bills is not None:
        bill_paths = bill_paths[:limit_bills]

    summary = SyncSummary(total_bills=len(bill_paths))
    start = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="mt-docs-") as tmp:
        ctx_kwargs = dict(
            session_ordinal=session_ordinal,
            legislature_ordinal=legislature_ordinal,
            data_root=data_root,
            text_root=data_root / "text" / str(session_ordinal),
            doc_types=doc_types,
            index=DocumentIndex(session_root / "documents-index.json"),
            changelog_path=data_root / "changelog" / f"{session_ordinal}.jsonl",
            tmp_dir=Path(tmp),
            summary=summary,
            ts=ts or datetime.now(timezone.utc).isoformat(),
            lock=asyncio.Lock(),
        )

        async def _go(c: LegmtClient) -> None:
            ctx = _JobCtx(client=c, **ctx_kwargs)
            await _run(ctx, bill_paths)

        if client is not None:
            await _go(client)
        else:
            async with LegmtClient() as owned:
                await _go(owned)

    # From the index as it now stands on disk, so a run that found nothing new
    # still corrects a session whose documents were synced before this existed.
    record_coverage(data_root, session_ordinal)

    summary.elapsed = time.monotonic() - start
    return summary.as_dict()


def _print_summary(summary: dict, session_ordinal: int) -> None:
    print("=" * 60)
    print(f"sync_documents summary (session {session_ordinal})")
    print(f"  bills:              {summary['total_bills']}")
    print(f"  docs listed:        {summary['listed']}")
    print(f"  downloaded:         {summary['downloaded']}")
    print(f"  extracted ok:       {summary['extracted_ok']}")
    print(f"  suspect:            {summary['suspect']}")
    print(f"  recovered (0-byte): {summary['recovered']}")
    print(f"  skipped (indexed):  {summary['skipped']}")
    print(f"  changelog entries:  {summary['changelog_entries']}")
    print(f"  failures:           {len(summary['failures'])}")
    if summary["failures"]:
        print(f"    {', '.join(summary['failures'][:20])}"
              f"{' ...' if len(summary['failures']) > 20 else ''}")
    print(f"  elapsed:            {summary['elapsed']:.1f}s")
    print("=" * 60)


def _resolve_ordinals(session_ordinal: int) -> int:
    """Look up legislatureOrdinal for a session from config (no hardcoding)."""
    cfg = load_session_config()
    sessions = cfg.get("sessions", {})
    entry = sessions.get(str(session_ordinal), {})
    if "legislatureOrdinal" in entry:
        return int(entry["legislatureOrdinal"])
    active = cfg.get("active", {})
    if active.get("sessionOrdinal") == session_ordinal:
        return int(active["legislatureOrdinal"])
    raise SystemExit(
        f"session {session_ordinal} has no legislatureOrdinal in config/session.json"
    )


def main(argv: list[str] | None = None, data_root: Path | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    cfg = load_session_config()
    default_ordinal = cfg.get("active", {}).get("sessionOrdinal")

    parser = argparse.ArgumentParser(description="Sync bill documents -> markdown.")
    parser.add_argument(
        "--session-ordinal",
        type=int,
        action="append",
        dest="session_ordinals",
        help="session to sync; repeatable. Default: the active session.",
    )
    parser.add_argument(
        "--all-live",
        action="store_true",
        help="sync every live-plane session in session.json that has a sessionId",
    )
    parser.add_argument("--limit-bills", type=int, default=None)
    parser.add_argument(
        "--doc-types",
        type=str,
        default=None,
        help=f"comma-separated subset of: {', '.join(ALL_DOC_TYPES)}",
    )
    args = parser.parse_args(argv)

    if args.doc_types:
        doc_types = tuple(t.strip() for t in args.doc_types.split(",") if t.strip())
        unknown = set(doc_types) - set(ALL_DOC_TYPES)
        if unknown:
            parser.error(f"unknown doc-types: {', '.join(sorted(unknown))}")
    else:
        doc_types = ALL_DOC_TYPES

    if args.all_live and args.session_ordinals:
        parser.error("--all-live and --session-ordinal are mutually exclusive")
    if args.all_live:
        ordinals = [int(s["sessionOrdinal"]) for s in live_sessions(cfg)]
        if not ordinals:
            parser.error("no live-plane session with a sessionId in session.json")
    else:
        ordinals = args.session_ordinals or [default_ordinal]
    root = data_root if data_root is not None else DEFAULT_DATA_ROOT

    # One session after another, like scrape_live: the scheduled run commits
    # every session's documents together, and one session's failures do not
    # stop the others from syncing.
    exit_code = 0
    for session_ordinal in ordinals:
        legislature_ordinal = _resolve_ordinals(session_ordinal)
        summary = asyncio.run(
            run_sync(
                session_ordinal=session_ordinal,
                legislature_ordinal=legislature_ordinal,
                data_root=root,
                doc_types=doc_types,
                limit_bills=args.limit_bills,
            )
        )
        _print_summary(summary, session_ordinal)
        if summary["failures"]:
            logger.error(
                "%d document(s) failed for %s", len(summary["failures"]), session_ordinal
            )
            # The index and text on disk are consistent: a failed document is
            # recorded as such and retried by the next run.
            exit_code = EXIT_PARTIAL
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

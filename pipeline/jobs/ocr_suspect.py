"""Bounded OCR reprocessing of SUSPECT documents (image-only scans).

CLI::

    uv run python -m pipeline.jobs.ocr_suspect [--session-ordinal 20251] \
        [--doc-types fiscal_note,fiscal_rebuttal] [--limit N] [--report-only]

The default scrape indexes image-only PDFs (scanned fiscal notes especially) as
``extraction == "suspect"`` and commits NO text for them (see
``pipeline.text.extract``). This job re-fetches those suspect documents and
re-extracts them with Tesseract OCR **single-threaded and sequential** -- which
sidesteps the Leptonica concurrent-use crash that keeps OCR off the hot path.

For each suspect doc whose OCR now yields real text (above the suspect
threshold), it commits the markdown to ``data/text/...``, upgrades the index
entry in place (``text_path``, ``chars``, ``pages``, ``extraction="ocr"``,
``extracted_at``), and appends a ``text_version_added`` changelog entry. Docs
that are still near-empty after OCR (genuinely blank pages) are left suspect.

Idempotent: an entry already at ``extraction == "ocr"`` (or otherwise no longer
suspect) is skipped, so a re-run is a near no-op.

``--report-only`` OCRs the sample and prints per-doc chars/page stats WITHOUT
writing anything -- used to validate quality before an operator commits to the
(long) full-corpus run. See ``docs/RUNBOOK-2027.md`` for full-run guidance.

Requires a Tesseract install. ``TESSDATA_PREFIX`` is auto-detected from common
locations if unset.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pipeline.config import load_session_config
from pipeline.derive.changelog import ChangeEntry, append_entries
from pipeline.fetch.client import LegmtClient
from pipeline.fetch.documents import download_pdf, find_document_link, logical_key
from pipeline.jobs.sync_documents import (
    DocumentIndex,
    _resolve_ordinals,
    key_to_dirname,
    safe_name,
)
from pipeline.text.extract import SUSPECT_CHARS_PER_PAGE, extract_markdown

logger = logging.getLogger("pipeline.jobs.ocr_suspect")

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_ROOT = _REPO_ROOT / "data"

# Where Tesseract's traineddata lives, by platform install convention.
_TESSDATA_CANDIDATES = (
    "/opt/homebrew/share/tessdata",  # Homebrew (Apple Silicon)
    "/usr/local/share/tessdata",  # Homebrew (Intel) / source installs
    "/usr/share/tessdata",  # Debian/Ubuntu apt
    "/usr/share/tesseract-ocr/4.00/tessdata",  # older apt layout
    "/usr/share/tesseract-ocr/5/tessdata",
)


def ensure_tessdata() -> str | None:
    """Ensure ``TESSDATA_PREFIX`` is set so pymupdf's OCR can find traineddata.

    Returns the resolved prefix (or None if none could be located). Respects an
    already-set env var.
    """
    existing = os.environ.get("TESSDATA_PREFIX")
    if existing and (Path(existing) / "eng.traineddata").exists():
        return existing
    for cand in _TESSDATA_CANDIDATES:
        if (Path(cand) / "eng.traineddata").exists():
            os.environ["TESSDATA_PREFIX"] = cand
            return cand
    return None


def have_tesseract() -> bool:
    """True if the ``tesseract`` binary is on PATH."""
    return shutil.which("tesseract") is not None


@dataclass
class OcrSummary:
    candidates: int = 0
    reprocessed_ok: int = 0
    still_suspect: int = 0
    changelog_entries: int = 0
    per_doc: list[dict] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    elapsed: float = 0.0

    def as_dict(self) -> dict:
        return {
            "candidates": self.candidates,
            "reprocessed_ok": self.reprocessed_ok,
            "still_suspect": self.still_suspect,
            "changelog_entries": self.changelog_entries,
            "per_doc": list(self.per_doc),
            "failures": list(self.failures),
            "elapsed": self.elapsed,
        }


def _suspect_candidates(index: DocumentIndex, doc_types: tuple[str, ...]) -> list[dict]:
    out = []
    for entries in index.by_bill.values():
        for e in entries:
            if e.get("extraction") == "suspect" and e.get("doc_type") in doc_types:
                out.append(e)
    out.sort(key=lambda e: (e.get("bill_key", ""), str(e.get("api_document_id"))))
    return out


async def run_ocr_suspect(
    *,
    session_ordinal: int,
    legislature_ordinal: int,
    data_root: Path,
    doc_types: tuple[str, ...] = ("fiscal_note",),
    limit: int | None = None,
    report_only: bool = False,
    client: LegmtClient | None = None,
    ts: str | None = None,
) -> dict:
    """Re-OCR suspect documents of the given types for one session."""
    data_root = Path(data_root)
    session_root = data_root / "raw" / str(session_ordinal)
    index = DocumentIndex(session_root / "documents-index.json")
    changelog_path = data_root / "changelog" / f"{session_ordinal}.jsonl"
    ts = ts or datetime.now(timezone.utc).isoformat()

    candidates = _suspect_candidates(index, doc_types)
    if limit is not None:
        candidates = candidates[:limit]

    summary = OcrSummary(candidates=len(candidates))
    start = time.monotonic()

    async def _go(c: LegmtClient) -> None:
        with tempfile.TemporaryDirectory(prefix="mt-ocr-") as tmp:
            tmp_dir = Path(tmp)
            for e in candidates:
                await _process_one(
                    c, e, tmp_dir, index, changelog_path, data_root,
                    session_ordinal, legislature_ordinal, ts, report_only, summary,
                )

    if client is not None:
        await _go(client)
    else:
        async with LegmtClient() as owned:
            await _go(owned)

    summary.elapsed = time.monotonic() - start
    return summary.as_dict()


async def _process_one(
    client: LegmtClient,
    entry: dict,
    tmp_dir: Path,
    index: DocumentIndex,
    changelog_path: Path,
    data_root: Path,
    session_ordinal: int,
    legislature_ordinal: int,
    ts: str,
    report_only: bool,
    summary: OcrSummary,
) -> None:
    doc_id = entry["api_document_id"]
    bill_key = entry["bill_key"]
    doc_type = entry["doc_type"]
    file_name = entry.get("file_name") or f"{doc_id}.pdf"
    tmp_pdf = tmp_dir / f"{doc_id}.pdf"
    try:
        bill_type, _, bill_number = bill_key.partition(" ")
        link = await find_document_link(
            client,
            doc_id,
            doc_type=doc_type,
            bill_type=bill_type,
            bill_number=int(bill_number),
            legislature_ordinal=legislature_ordinal,
            session_ordinal=session_ordinal,
        )
        await download_pdf(client, doc_id, tmp_pdf, link=link)
        # SEQUENTIAL, single-threaded OCR (no executor pool): safe for Leptonica.
        result = extract_markdown(tmp_pdf, ocr=True)
    except Exception as exc:  # noqa: BLE001 -- record + continue.
        logger.warning("OCR failed for %s (%s): %s", doc_id, file_name, exc)
        summary.failures.append(f"{bill_key}:{doc_type}:{doc_id}")
        return
    finally:
        tmp_pdf.unlink(missing_ok=True)

    per_page = (result.chars / result.pages) if result.pages else 0
    summary.per_doc.append(
        {
            "bill_key": bill_key,
            "doc_type": doc_type,
            "doc_id": str(doc_id),
            "pages": result.pages,
            "chars": result.chars,
            "chars_per_page": round(per_page, 1),
            "recovered": not result.suspect,
        }
    )

    if result.suspect:
        summary.still_suspect += 1
        logger.info(
            "%s %s still suspect after OCR (%d chars / %d pages)",
            bill_key, doc_type, result.chars, result.pages,
        )
        return

    summary.reprocessed_ok += 1
    if report_only:
        return

    rel = (
        Path("text")
        / str(session_ordinal)
        / key_to_dirname(bill_key)
        / doc_type
        / (safe_name(logical_key(file_name)) + ".md")
    )
    abs_path = data_root / rel
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(result.markdown, encoding="utf-8")

    # Upgrade the index entry in place, then persist. md5 stays the source-PDF
    # hash (same doc, re-downloaded) -- it identifies the PDF, not the markdown.
    entry["text_path"] = str(rel)
    entry["chars"] = result.chars
    entry["pages"] = result.pages
    entry["extraction"] = "ocr"
    entry["extracted_at"] = ts

    # Changelog FIRST, then index write (same crash-safety invariant as the sync
    # job: a crash between them re-OCRs the doc next run, at worst a dup line).
    summary.changelog_entries += append_entries(
        changelog_path,
        [
            ChangeEntry(
                ts=ts,
                session_ordinal=session_ordinal,
                bill_key=bill_key,
                change_type="text_version_added",
                summary=f"{doc_type} {entry.get('version_label')} (OCR)",
                detail={
                    "doc_type": doc_type,
                    "file_name": file_name,
                    "text_path": str(rel),
                    "extraction": "ocr",
                },
            )
        ],
    )
    index.write()


def _print_summary(summary: dict, session_ordinal: int, report_only: bool) -> None:
    print("=" * 60)
    mode = "REPORT-ONLY" if report_only else "COMMIT"
    print(f"ocr_suspect summary (session {session_ordinal}, {mode})")
    print(f"  candidates:         {summary['candidates']}")
    print(f"  recovered (ok):     {summary['reprocessed_ok']}")
    print(f"  still suspect:      {summary['still_suspect']}")
    print(f"  changelog entries:  {summary['changelog_entries']}")
    print(f"  failures:           {len(summary['failures'])}")
    print(f"  elapsed:            {summary['elapsed']:.1f}s")
    pd = summary["per_doc"]
    if pd:
        cpp = sorted(d["chars_per_page"] for d in pd)
        n = len(cpp)
        print(f"  chars/page: min={cpp[0]} median={cpp[n // 2]} max={cpp[-1]}")
        print(f"  threshold (suspect < {SUSPECT_CHARS_PER_PAGE} chars/page)")
    print("=" * 60)


def main(argv: list[str] | None = None, data_root: Path | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    cfg = load_session_config()
    default_ordinal = cfg.get("active", {}).get("sessionOrdinal")

    parser = argparse.ArgumentParser(description="Re-OCR suspect documents.")
    parser.add_argument("--session-ordinal", type=int, default=default_ordinal)
    parser.add_argument("--doc-types", type=str, default="fiscal_note")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args(argv)

    if not have_tesseract():
        logger.error(
            "tesseract not found on PATH. Install it (macOS: `brew install "
            "tesseract`) before running OCR."
        )
        return 2
    prefix = ensure_tessdata()
    if prefix is None:
        logger.warning(
            "could not locate tessdata; set TESSDATA_PREFIX if OCR yields no text"
        )

    doc_types = tuple(t.strip() for t in args.doc_types.split(",") if t.strip())
    session_ordinal = args.session_ordinal
    legislature_ordinal = _resolve_ordinals(session_ordinal)
    root = data_root if data_root is not None else DEFAULT_DATA_ROOT

    summary = asyncio.run(
        run_ocr_suspect(
            session_ordinal=session_ordinal,
            legislature_ordinal=legislature_ordinal,
            data_root=root,
            doc_types=doc_types,
            limit=args.limit,
            report_only=args.report_only,
        )
    )
    _print_summary(summary, session_ordinal, args.report_only)
    if summary["failures"]:
        logger.error("%d document(s) failed OCR", len(summary["failures"]))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

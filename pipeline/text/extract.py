"""PDF -> markdown extraction via ``pymupdf4llm``.

``extract_markdown`` turns one PDF into an :class:`ExtractionResult`. The markdown
is normalized (per-line trailing whitespace stripped, single trailing newline) so
the committed text is byte-stable across re-runs of the same PDF.

A result is ``suspect`` when it yields fewer than ``SUSPECT_CHARS_PER_PAGE``
characters per page -- the tell-tale of a scanned/image-only PDF that pymupdf
cannot read as text. Suspect documents are still *indexed* (we record that the
document exists) but their near-empty text is NOT committed to the corpus.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# Below this many extracted characters per page, the PDF is almost certainly a
# scan / image-only document rather than real selectable text.
SUSPECT_CHARS_PER_PAGE = 200


@dataclass
class ExtractionResult:
    """Outcome of extracting one PDF."""

    markdown: str
    chars: int
    pages: int
    suspect: bool


def _normalize(markdown: str) -> str:
    """Strip trailing whitespace per line; guarantee a single trailing newline."""
    lines = [line.rstrip() for line in markdown.splitlines()]
    body = "\n".join(lines).rstrip("\n")
    return body + "\n"


def extract_markdown(pdf_path: str | Path, *, ocr: bool = False) -> ExtractionResult:
    """Extract normalized markdown + page/char metadata from a PDF.

    Raises whatever pymupdf raises on a corrupt/unreadable file -- callers in the
    sync job catch per-document and record a failure rather than aborting.

    ``ocr=False`` (the default scrape path): OCR is deliberately OFF. On this
    corpus pymupdf4llm's Tesseract path fired on a large fraction of documents
    (scanned signature/letterhead pages), multiplying run time, and
    Tesseract/Leptonica crashes under concurrent use ("Attempt to use Leptonica
    from 2 threads at once"). Scanned/image-only documents are exactly what the
    suspect gate exists for: they get indexed, their unreliable text is not
    committed.

    ``ocr=True`` (the bounded ``ocr_suspect`` reprocessing job): Tesseract OCR is
    enabled to recover text from image-only scans (fiscal notes especially). That
    job runs SINGLE-THREADED and SEQUENTIAL, which sidesteps the Leptonica
    threading crash. Requires a Tesseract install + ``TESSDATA_PREFIX``.
    """
    import pymupdf  # PyMuPDF (a.k.a. fitz)
    import pymupdf4llm

    pdf_path = Path(pdf_path)

    with pymupdf.open(pdf_path) as doc:
        pages = doc.page_count

    raw = pymupdf4llm.to_markdown(str(pdf_path), show_progress=False, use_ocr=ocr)
    markdown = _normalize(raw)
    chars = len(markdown)
    per_page = (chars / pages) if pages else 0
    suspect = per_page < SUSPECT_CHARS_PER_PAGE
    return ExtractionResult(
        markdown=markdown, chars=chars, pages=pages, suspect=suspect
    )

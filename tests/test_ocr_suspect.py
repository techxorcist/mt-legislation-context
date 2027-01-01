"""Tests for pipeline.jobs.ocr_suspect — respx-mocked download, stubbed OCR.

Real Tesseract OCR is validated out-of-band on a live sample (see the task
report / runbook). These tests exercise the *plumbing*: candidate selection,
the text/index/changelog write path, report-only mode, the still-suspect case,
and idempotent re-runs -- with ``extract_markdown`` stubbed so no OCR runs.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import respx

import pipeline.jobs.ocr_suspect as ocr
from pipeline.fetch.client import PRIMARY_BASE
from pipeline.text.extract import ExtractionResult

DOCS = f"{PRIMARY_BASE}/docs/v1/documents"


def _index_with_suspect(data_root: Path, ordinal: int = 20251) -> Path:
    docs = [
        {
            "bill_key": "HB 1", "doc_type": "fiscal_note", "version_label": "1",
            "api_document_id": "200", "file_name": "HB0001_1.pdf", "md5": "x",
            "text_path": None, "chars": 1, "pages": 2,
            "extracted_at": "2026-07-05T00:00:00+00:00", "extraction": "suspect",
        },
        {
            "bill_key": "HB 1", "doc_type": "bill_text", "version_label": "1",
            "api_document_id": "100", "file_name": "HB0001_1.pdf", "md5": "y",
            "text_path": "text/20251/HB-1/bill_text/HB0001_1.md", "chars": 5000,
            "pages": 4, "extracted_at": "2026-07-05T00:00:00+00:00",
            "extraction": "ok",
        },
    ]
    p = data_root / "raw" / str(ordinal) / "documents-index.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(docs, indent=2), encoding="utf-8")
    return p


def _mock_download() -> None:
    def _short_url(request: httpx.Request) -> httpx.Response:
        doc_id = request.url.params["documentId"]
        return httpx.Response(200, text=f"https://docs.example/dl?doc={doc_id}")

    # The listing carries no link here, so the download goes the old way.
    respx.get(f"{DOCS}/getBillFiscalNotes").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.post(f"{DOCS}/shortPdfUrl").mock(side_effect=_short_url)
    respx.get(host="docs.example").mock(
        return_value=httpx.Response(200, content=b"%PDF-1.4 fake")
    )


def _stub_extract(monkeypatch, *, chars: int, pages: int, suspect: bool) -> None:
    def fake(pdf_path, *, ocr: bool = False) -> ExtractionResult:
        assert ocr is True  # the OCR job must request OCR
        md = "# Fiscal Note\n\nGeneral Fund impact $1,234.\n" if not suspect else "\n"
        return ExtractionResult(
            markdown=md, chars=chars, pages=pages, suspect=suspect
        )

    monkeypatch.setattr(ocr, "extract_markdown", fake)


@respx.mock
async def test_ocr_recovers_suspect_and_commits(tmp_path: Path, monkeypatch) -> None:
    data_root = tmp_path / "data"
    idx_path = _index_with_suspect(data_root)
    _mock_download()
    _stub_extract(monkeypatch, chars=2000, pages=2, suspect=False)

    summary = await ocr.run_ocr_suspect(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        doc_types=("fiscal_note",),
        ts="2026-07-05T12:00:00+00:00",
    )

    assert summary["candidates"] == 1
    assert summary["reprocessed_ok"] == 1
    assert summary["still_suspect"] == 0
    assert summary["changelog_entries"] == 1

    # Index entry upgraded in place.
    idx = {e["api_document_id"]: e for e in json.loads(idx_path.read_text())}
    fn = idx["200"]
    assert fn["extraction"] == "ocr"
    assert fn["text_path"] == "text/20251/HB-1/fiscal_note/HB0001_1.md"
    assert fn["chars"] == 2000

    # Markdown committed.
    md = (data_root / fn["text_path"]).read_text()
    assert "Fiscal Note" in md

    # Changelog entry appended.
    changelog = (data_root / "changelog" / "20251.jsonl").read_text().splitlines()
    entry = json.loads(changelog[-1])
    assert entry["change_type"] == "text_version_added"
    assert entry["detail"]["extraction"] == "ocr"
    assert "(OCR)" in entry["summary"]


@respx.mock
async def test_report_only_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    data_root = tmp_path / "data"
    idx_path = _index_with_suspect(data_root)
    before = idx_path.read_text()
    _mock_download()
    _stub_extract(monkeypatch, chars=2000, pages=2, suspect=False)

    summary = await ocr.run_ocr_suspect(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        doc_types=("fiscal_note",),
        report_only=True,
        ts="2026-07-05T12:00:00+00:00",
    )

    assert summary["reprocessed_ok"] == 1  # counted as recoverable
    assert summary["per_doc"][0]["chars_per_page"] == 1000.0
    # Nothing written: index unchanged, no changelog, no text file.
    assert idx_path.read_text() == before
    assert not (data_root / "changelog").exists()
    assert not (data_root / "text").exists()


@respx.mock
async def test_still_suspect_left_untouched(tmp_path: Path, monkeypatch) -> None:
    data_root = tmp_path / "data"
    idx_path = _index_with_suspect(data_root)
    _mock_download()
    _stub_extract(monkeypatch, chars=10, pages=2, suspect=True)

    summary = await ocr.run_ocr_suspect(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        doc_types=("fiscal_note",),
        ts="2026-07-05T12:00:00+00:00",
    )

    assert summary["still_suspect"] == 1
    assert summary["reprocessed_ok"] == 0
    fn = {e["api_document_id"]: e for e in json.loads(idx_path.read_text())}["200"]
    assert fn["extraction"] == "suspect"
    assert fn["text_path"] is None


@respx.mock
async def test_rerun_after_ocr_is_noop(tmp_path: Path, monkeypatch) -> None:
    data_root = tmp_path / "data"
    idx_path = _index_with_suspect(data_root)
    _mock_download()
    _stub_extract(monkeypatch, chars=2000, pages=2, suspect=False)

    await ocr.run_ocr_suspect(
        session_ordinal=20251, legislature_ordinal=69, data_root=data_root,
        doc_types=("fiscal_note",), ts="2026-07-05T12:00:00+00:00",
    )
    # Second run: the upgraded entry is no longer a suspect candidate.
    summary2 = await ocr.run_ocr_suspect(
        session_ordinal=20251, legislature_ordinal=69, data_root=data_root,
        doc_types=("fiscal_note",), ts="2026-07-06T12:00:00+00:00",
    )
    assert summary2["candidates"] == 0
    assert summary2["reprocessed_ok"] == 0


def test_ensure_tessdata_respects_existing(monkeypatch, tmp_path) -> None:
    td = tmp_path / "tess"
    td.mkdir()
    (td / "eng.traineddata").write_text("x")
    monkeypatch.setenv("TESSDATA_PREFIX", str(td))
    assert ocr.ensure_tessdata() == str(td)


@respx.mock
async def test_ocr_downloads_by_the_listing_link(tmp_path: Path, monkeypatch) -> None:
    """shortPdfUrl answers 401 (2026-12-16); the fiscal-note listing's
    DocumentLink is what gets downloaded."""
    data_root = tmp_path / "data"
    _index_with_suspect(data_root)
    listing = respx.get(f"{DOCS}/getBillFiscalNotes").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 200,
                    "fileName": "HB0001_1.pdf",
                    "attributes": [
                        {
                            "name": "DocumentLink",
                            "stringValue": "https://docs.example/ticket?doc=200",
                        }
                    ],
                }
            ],
        )
    )
    short = respx.post(f"{DOCS}/shortPdfUrl").mock(return_value=httpx.Response(401))
    respx.get(host="docs.example").mock(
        return_value=httpx.Response(200, content=b"%PDF-1.4 fake")
    )
    _stub_extract(monkeypatch, chars=2000, pages=2, suspect=False)

    summary = await ocr.run_ocr_suspect(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        doc_types=("fiscal_note",),
        ts="2026-07-05T12:00:00+00:00",
    )

    assert summary["reprocessed_ok"] == 1
    assert summary["failures"] == []
    assert not short.called
    params = dict(listing.calls[0].request.url.params)
    assert params == {
        "legislatureOrdinal": "69", "sessionOrdinal": "20251",
        "billType": "HB", "billNumber": "1",
    }

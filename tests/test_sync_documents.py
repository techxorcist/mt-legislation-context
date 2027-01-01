"""Tests for pipeline.jobs.sync_documents — fully respx-mocked, no network.

Covers: dedup + download of new docs, skip-already-indexed on re-run (via call
counts), the suspect-extraction gate (text NOT committed), index atomic rewrite,
changelog emission, and the 0-byte fallback to an older regeneration.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pymupdf
import pytest
import respx

from pipeline.fetch.client import PRIMARY_BASE
from pipeline.jobs import sync_documents
from pipeline.jobs.scrape_live import EXIT_PARTIAL
from pipeline.jobs.sync_documents import run_sync

DOCS = f"{PRIMARY_BASE}/docs/v1/documents"


def _pdf_bytes(text: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    if text:
        page.insert_textbox(pymupdf.Rect(36, 36, 560, 760), text, fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


NORMAL = _pdf_bytes("An act appropriating money to the state. " * 40)
NEAR_EMPTY = _pdf_bytes("")

# doc id -> pdf bytes returned by the (mocked) download.
_PDF_FOR = {
    "101": NORMAL,   # bill_text version 1 (newest regeneration)
    "102": NORMAL,   # bill_text version 2
    "200": NEAR_EMPTY,  # fiscal note -> suspect
}

# getBillVersions listing: two regenerations of version 1 (100 older, 101 newer)
# plus version 2 (102). dedup keeps 101 + 102.
_VERSIONS = [
    {"id": 100, "fileName": "HB0001_1.pdf", "date": "2025-01-01 00:00:00 -0700"},
    {"id": 101, "fileName": "HB0001_1(1).pdf", "date": "2025-02-01 00:00:00 -0700"},
    {"id": 102, "fileName": "HB0001_2.pdf", "date": "2025-03-01 00:00:00 -0700"},
]
_FISCAL = [{"id": 200, "fileName": "HB0001_1.pdf", "date": "2025-02-01 00:00:00 -0700"}]


def _write_bill(data_root: Path, ordinal: int, number: int = 1) -> None:
    bill = {
        "key": f"HB {number}",
        "bill_type": "HB",
        "bill_number": number,
        "session_ordinal": ordinal,
    }
    p = data_root / "raw" / str(ordinal) / "bills" / f"HB-{number}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(bill), encoding="utf-8")


def _setup_routes(
    versions: list[dict] | None = None,
    fiscal: list[dict] | None = None,
    pdf_for: dict[str, bytes] | None = None,
) -> dict[str, respx.Route]:
    versions = _VERSIONS if versions is None else versions
    fiscal = _FISCAL if fiscal is None else fiscal
    pdf_for = _PDF_FOR if pdf_for is None else pdf_for
    routes = {}
    routes["versions"] = respx.get(f"{DOCS}/getBillVersions").mock(
        return_value=httpx.Response(200, json=versions)
    )
    respx.get(f"{DOCS}/getBillAmendments").mock(return_value=httpx.Response(200, json=[]))
    routes["fiscal"] = respx.get(f"{DOCS}/getBillFiscalNotes").mock(
        return_value=httpx.Response(200, json=fiscal)
    )
    respx.get(f"{DOCS}/getBillFiscalNotesRebuttals").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"{DOCS}/getBillOther").mock(return_value=httpx.Response(200, json=[]))

    def _short_url(request: httpx.Request) -> httpx.Response:
        doc_id = request.url.params["documentId"]
        return httpx.Response(200, text=f"https://docs.example/dl?doc={doc_id}")

    routes["short"] = respx.post(f"{DOCS}/shortPdfUrl").mock(side_effect=_short_url)

    def _download(request: httpx.Request) -> httpx.Response:
        doc_id = request.url.params["doc"]
        # The docs service answers 200 + application/pdf even for empty objects.
        return httpx.Response(200, content=pdf_for[doc_id])

    routes["download"] = respx.get(host="docs.example").mock(side_effect=_download)
    return routes


def _with_links(docs: list[dict]) -> list[dict]:
    return [
        {
            **d,
            "attributes": [
                {
                    "name": "DocumentLink",
                    "stringValue": f"https://docs.example/ticket?doc={d['id']}",
                }
            ],
        }
        for d in docs
    ]


@respx.mock
async def test_listing_links_are_downloaded_when_short_pdf_url_is_401(
    tmp_path: Path,
) -> None:
    """The 2026-12-16 upstream change: shortPdfUrl wants a bearer token, the
    listing's own DocumentLink does not. Nothing may depend on shortPdfUrl."""
    data_root = tmp_path / "data"
    _write_bill(data_root, 20251)
    routes = _setup_routes(
        versions=_with_links(_VERSIONS), fiscal=_with_links(_FISCAL)
    )
    routes["short"].mock(return_value=httpx.Response(401))

    summary = await run_sync(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        ts="2026-07-05T00:00:00+00:00",
    )

    assert summary["failures"] == []
    assert summary["downloaded"] == 3
    assert not routes["short"].called
    assert routes["download"].call_count == 3


@respx.mock
async def test_first_run_downloads_extracts_and_indexes(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _write_bill(data_root, 20251)
    routes = _setup_routes()

    summary = await run_sync(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        ts="2026-07-05T00:00:00+00:00",
    )

    # 3 new docs downloaded (101, 102, 200); 200 is suspect.
    assert summary["downloaded"] == 3
    assert summary["extracted_ok"] == 2
    assert summary["suspect"] == 1
    assert summary["failures"] == []

    # Index is a flat list with all three docs; suspect has no text_path.
    index = json.loads(
        (data_root / "raw" / "20251" / "documents-index.json").read_text()
    )
    assert len(index) == 3
    by_id = {e["api_document_id"]: e for e in index}
    assert by_id["101"]["version_label"] == "1"
    assert by_id["101"]["doc_type"] == "bill_text"
    # doc_type subdir: same fileName across doc_types can never collide
    # (2023 has fiscal notes named exactly like bill versions, e.g. HB0144_2.pdf).
    assert by_id["101"]["text_path"] == "text/20251/HB-1/bill_text/HB0001_1.md"
    assert by_id["102"]["version_label"] == "2"
    assert by_id["200"]["extraction"] == "suspect"
    assert by_id["200"]["text_path"] is None
    # md5 present and PDF magic never leaks into the index
    assert all(len(e["md5"]) == 32 for e in index)

    # Committed markdown for the two ok docs; NONE for the suspect one.
    text_dir = data_root / "text" / "20251" / "HB-1" / "bill_text"
    md_files = sorted(p.name for p in text_dir.glob("*.md"))
    assert md_files == ["HB0001_1.md", "HB0001_2.md"]
    assert "appropriating" in (text_dir / "HB0001_1.md").read_text()
    assert not list((data_root / "text" / "20251" / "HB-1").glob("fiscal_note/*"))

    # Changelog: one text_version_added per committed (ok) doc.
    changelog = (data_root / "changelog" / "20251.jsonl").read_text().splitlines()
    assert len(changelog) == 2
    entry = json.loads(changelog[0])
    assert entry["change_type"] == "text_version_added"
    assert entry["detail"]["doc_type"] == "bill_text"


@respx.mock
async def test_rerun_is_noop_and_skips_downloads(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _write_bill(data_root, 20251)
    routes = _setup_routes()

    await run_sync(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        ts="2026-07-05T00:00:00+00:00",
    )
    index_after_first = (
        data_root / "raw" / "20251" / "documents-index.json"
    ).read_text()
    short_after_first = routes["short"].call_count
    download_after_first = routes["download"].call_count
    versions_after_first = routes["versions"].call_count

    summary = await run_sync(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        ts="2026-09-09T00:00:00+00:00",  # different ts must NOT dirty anything
    )

    # Listing still runs (change detector); no resolve/download happens.
    assert routes["versions"].call_count == versions_after_first + 1
    assert routes["short"].call_count == short_after_first  # no new resolves
    assert routes["download"].call_count == download_after_first  # no new downloads
    assert summary["downloaded"] == 0
    assert summary["skipped"] == 3

    # Byte-identical index; no new changelog lines.
    assert (
        data_root / "raw" / "20251" / "documents-index.json"
    ).read_text() == index_after_first
    changelog = (data_root / "changelog" / "20251.jsonl").read_text().splitlines()
    assert len(changelog) == 2


@respx.mock
async def test_listing_failure_recorded_and_run_continues(tmp_path: Path) -> None:
    """A hard listing error (400) fails that bill but not the run."""
    data_root = tmp_path / "data"
    _write_bill(data_root, 20251)
    # Second bill whose listing hard-fails.
    bill2 = {"key": "HB 2", "bill_type": "HB", "bill_number": 2, "session_ordinal": 20251}
    p = data_root / "raw" / "20251" / "bills" / "HB-2.json"
    p.write_text(json.dumps(bill2), encoding="utf-8")

    routes = _setup_routes()

    def _versions(request: httpx.Request) -> httpx.Response:
        if request.url.params["billNumber"] == "2":
            return httpx.Response(400)
        return httpx.Response(200, json=_VERSIONS)

    routes["versions"].mock(side_effect=_versions)

    summary = await run_sync(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        ts="2026-07-05T00:00:00+00:00",
    )

    assert "HB 2:listing" in summary["failures"]
    # HB 1 still processed fully.
    assert summary["extracted_ok"] == 2
    index = json.loads(
        (data_root / "raw" / "20251" / "documents-index.json").read_text()
    )
    assert {e["bill_key"] for e in index} == {"HB 1"}


@respx.mock
async def test_doc_types_filter_limits_endpoints(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    _write_bill(data_root, 20251)
    _setup_routes()

    summary = await run_sync(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        doc_types=("bill_text",),
        ts="2026-07-05T00:00:00+00:00",
    )
    # Only the two bill_text versions; fiscal note ignored.
    assert summary["extracted_ok"] == 2
    assert summary["suspect"] == 0
    index = json.loads(
        (data_root / "raw" / "20251" / "documents-index.json").read_text()
    )
    assert {e["doc_type"] for e in index} == {"bill_text"}


@respx.mock
async def test_unexpected_bill_crash_isolated_to_that_bill(
    tmp_path: Path, monkeypatch
) -> None:
    """An unexpected exception in one bill fails only that bill, not the run."""
    import pipeline.jobs.sync_documents as sd

    data_root = tmp_path / "data"
    _write_bill(data_root, 20251)  # HB 1 (processes normally)
    bill2 = {"key": "HB 2", "bill_type": "HB", "bill_number": 2,
             "session_ordinal": 20251}
    (data_root / "raw" / "20251" / "bills" / "HB-2.json").write_text(
        json.dumps(bill2), encoding="utf-8"
    )
    _setup_routes()

    real_process_bill = sd._process_bill

    async def flaky(ctx, bill_path):
        if bill_path.stem == "HB-2":
            raise RuntimeError("simulated unexpected failure")
        return await real_process_bill(ctx, bill_path)

    monkeypatch.setattr(sd, "_process_bill", flaky)

    summary = await run_sync(
        session_ordinal=20251,
        legislature_ordinal=69,
        data_root=data_root,
        ts="2026-07-05T00:00:00+00:00",
    )

    # HB 2 recorded as crashed; HB 1 fully processed; run did not abort.
    assert "HB-2:crashed" in summary["failures"]
    assert summary["extracted_ok"] == 2
    index = json.loads(
        (data_root / "raw" / "20251" / "documents-index.json").read_text()
    )
    assert {e["bill_key"] for e in index} == {"HB 1"}


@respx.mock
async def test_changelog_appended_before_index_write(tmp_path: Path) -> None:
    """Changelog is persisted before the index (crash-safety ordering)."""
    import pipeline.jobs.sync_documents as sd

    data_root = tmp_path / "data"
    _write_bill(data_root, 20251)
    _setup_routes()

    seq: list[str] = []
    real_append = sd.append_entries
    real_write = sd.DocumentIndex.write

    def traced_append(path, entries):
        seq.append("changelog")
        return real_append(path, entries)

    def traced_write(self):
        seq.append("index")
        return real_write(self)

    sd.append_entries = traced_append  # module-level ref used in _process_bill
    sd.DocumentIndex.write = traced_write
    try:
        await run_sync(
            session_ordinal=20251,
            legislature_ordinal=69,
            data_root=data_root,
            ts="2026-07-05T00:00:00+00:00",
        )
    finally:
        sd.append_entries = real_append
        sd.DocumentIndex.write = real_write

    assert seq and seq[0] == "changelog"
    assert seq.index("changelog") < seq.index("index")


# --- 0-byte downloads: fall back to an intact regeneration ---------------
#
# Shapes taken from docs/legmt-docs-service-report.md: the empty (1) re-upload
# carries an IDENTICAL timestamp and the next sequential id, so dedup's
# "newest date wins, id breaks ties" picks it over the intact original.

_HB248_VERSIONS = [
    {"id": 101231, "fileName": "HB0248_1.pdf", "date": "2024-05-01 09:00:00 -0600"},
    {"id": 101232, "fileName": "HB0248_1(1).pdf", "date": "2024-05-01 09:00:00 -0600"},
]
_HB248_PDFS = {"101232": b"", "101231": NORMAL}  # winner empty, sibling intact

# 20111 HB 335: the one genuine upstream loss — 0 bytes, nothing to fall back to.
_HB335_VERSIONS = [
    {"id": 80144, "fileName": "HB0335_1.pdf", "date": "2011-02-01 09:00:00 -0700"},
]
_HB335_PDFS = {"80144": b""}


@respx.mock
async def test_empty_newest_regeneration_falls_back_to_intact_sibling(
    tmp_path: Path,
) -> None:
    data_root = tmp_path / "data"
    _write_bill(data_root, 20011, number=248)
    _setup_routes(versions=_HB248_VERSIONS, fiscal=[], pdf_for=_HB248_PDFS)

    summary = await run_sync(
        session_ordinal=20011,
        legislature_ordinal=57,
        data_root=data_root,
        ts="2026-07-30T00:00:00+00:00",
    )

    assert summary["failures"] == []
    assert summary["downloaded"] == 1
    assert summary["extracted_ok"] == 1
    assert summary["recovered"] == 1

    index = json.loads(
        (data_root / "raw" / "20011" / "documents-index.json").read_text()
    )
    assert len(index) == 1
    entry = index[0]
    # The bytes came from the older sibling, and the index says so: the id, the
    # fileName and the md5 all describe the object that was actually read.
    assert entry["api_document_id"] == "101231"
    assert entry["file_name"] == "HB0248_1.pdf"
    assert entry["md5"] == hashlib.md5(NORMAL).hexdigest()
    assert entry["extraction"] == "ok"
    assert entry["empty_document_ids"] == ["101232"]  # passed over, 0 bytes
    # Regenerations share a logical key, so the text path is unchanged.
    assert entry["text_path"] == "text/20011/HB-248/bill_text/HB0248_1.md"
    assert entry["version_label"] == "1"

    md = data_root / "text" / "20011" / "HB-248" / "bill_text" / "HB0248_1.md"
    assert "appropriating" in md.read_text()

    changelog = (data_root / "changelog" / "20011.jsonl").read_text().splitlines()
    assert len(changelog) == 1


@respx.mock
async def test_rerun_after_fallback_skips_the_empty_id(tmp_path: Path) -> None:
    """The passed-over 0-byte id is accounted for, so a re-run stays a no-op."""
    data_root = tmp_path / "data"
    _write_bill(data_root, 20011, number=248)
    routes = _setup_routes(versions=_HB248_VERSIONS, fiscal=[], pdf_for=_HB248_PDFS)

    kwargs = dict(session_ordinal=20011, legislature_ordinal=57, data_root=data_root)
    await run_sync(ts="2026-07-30T00:00:00+00:00", **kwargs)
    idx_path = data_root / "raw" / "20011" / "documents-index.json"
    first_index = idx_path.read_text()
    downloads_after_first = routes["download"].call_count
    assert downloads_after_first == 2  # empty winner, then the intact sibling

    summary = await run_sync(ts="2026-09-09T00:00:00+00:00", **kwargs)

    assert routes["download"].call_count == downloads_after_first  # nothing re-fetched
    assert summary["downloaded"] == 0
    assert summary["recovered"] == 0
    assert summary["skipped"] == 1
    assert idx_path.read_text() == first_index  # byte-identical


@respx.mock
async def test_every_regeneration_empty_records_failed(tmp_path: Path) -> None:
    """Both siblings 0 bytes: nothing to recover, so "failed" stands."""
    data_root = tmp_path / "data"
    _write_bill(data_root, 20011, number=248)
    _setup_routes(
        versions=_HB248_VERSIONS,
        fiscal=[],
        pdf_for={"101232": b"", "101231": b""},
    )

    summary = await run_sync(
        session_ordinal=20011,
        legislature_ordinal=57,
        data_root=data_root,
        ts="2026-07-30T00:00:00+00:00",
    )

    assert summary["failures"] == ["HB 248:bill_text:101232"]  # the deduped winner
    assert summary["downloaded"] == 0
    assert summary["recovered"] == 0
    assert summary["extracted_ok"] == 0

    index = json.loads(
        (data_root / "raw" / "20011" / "documents-index.json").read_text()
    )
    assert len(index) == 1
    entry = index[0]
    assert entry["extraction"] == "failed"
    assert entry["api_document_id"] == "101232"  # recorded against the winner
    assert entry["empty_document_ids"] == ["101231"]  # the other empty sibling
    assert entry["text_path"] is None
    assert entry["md5"] is None
    assert entry["chars"] == 0
    assert not (data_root / "text").exists()
    assert not (data_root / "changelog" / "20011.jsonl").exists()


@respx.mock
async def test_lone_empty_document_records_failed_and_retries(tmp_path: Path) -> None:
    """20111 HB 335: 0 bytes, no sibling — genuine upstream loss, retried."""
    data_root = tmp_path / "data"
    _write_bill(data_root, 20111, number=335)
    routes = _setup_routes(versions=_HB335_VERSIONS, fiscal=[], pdf_for=_HB335_PDFS)

    kwargs = dict(session_ordinal=20111, legislature_ordinal=62, data_root=data_root)
    summary = await run_sync(ts="2026-07-30T00:00:00+00:00", **kwargs)

    assert summary["failures"] == ["HB 335:bill_text:80144"]
    index = json.loads(
        (data_root / "raw" / "20111" / "documents-index.json").read_text()
    )
    assert len(index) == 1
    entry = index[0]
    assert entry["extraction"] == "failed"
    assert entry["api_document_id"] == "80144"
    assert entry["version_label"] == "1"
    assert entry["file_name"] == "HB0335_1.pdf"
    assert "empty_document_ids" not in entry  # nothing was passed over

    # A "failed" entry is retried on every run (it may be fixed upstream), and
    # a retry that fails the same way leaves the index byte-identical: a new
    # extracted_at alone would mean a data commit every run, all session.
    downloads_after_first = routes["download"].call_count
    summary = await run_sync(ts="2026-09-09T00:00:00+00:00", **kwargs)
    assert routes["download"].call_count == downloads_after_first + 1
    assert summary["failures"] == ["HB 335:bill_text:80144"]
    index = json.loads(
        (data_root / "raw" / "20111" / "documents-index.json").read_text()
    )
    assert len(index) == 1
    assert index[0]["extracted_at"] == "2026-07-30T00:00:00+00:00"


@respx.mock
async def test_unnamed_documents_never_supply_each_others_bytes(
    tmp_path: Path,
) -> None:
    """Two docs with no fileName share an empty logical key but are NOT siblings.

    A mislabeled document is worse than a missing one, so an empty key is not
    fallbackable: the 0-byte head is recorded failed and doc 500's bytes are
    never substituted into it.
    """
    data_root = tmp_path / "data"
    _write_bill(data_root, 20191, number=684)
    routes = _setup_routes(
        versions=[
            {"id": 500, "date": "2019-01-01 00:00:00 -0700"},  # different document
            {"id": 501, "date": "2019-01-01 00:00:00 -0700"},  # winner, 0 bytes
        ],
        fiscal=[],
        pdf_for={"501": b"", "500": NORMAL},
    )

    summary = await run_sync(
        session_ordinal=20191,
        legislature_ordinal=66,
        data_root=data_root,
        ts="2026-07-30T00:00:00+00:00",
    )

    assert summary["failures"] == ["HB 684:bill_text:501"]
    assert summary["recovered"] == 0
    assert summary["extracted_ok"] == 0
    assert routes["download"].call_count == 1  # doc 500 was never even fetched

    index = json.loads(
        (data_root / "raw" / "20191" / "documents-index.json").read_text()
    )
    assert len(index) == 1
    entry = index[0]
    assert entry["extraction"] == "failed"
    assert entry["api_document_id"] == "501"
    assert entry["md5"] is None
    assert entry["chars"] == 0
    assert entry["text_path"] is None
    assert "empty_document_ids" not in entry
    # Nothing about the other document leaked into this entry.
    assert "500" not in json.dumps(entry)
    assert not (data_root / "text").exists()


@respx.mock
async def test_docs_outage_stops_after_one_batch(tmp_path: Path) -> None:
    """Every listing in a full batch failing means the service is down; working
    through ~2,100 bills at the client's full retry span would take over an hour."""
    data_root = tmp_path / "data"
    for number in range(1, 46):
        _write_bill(data_root, 20251, number=number)
    routes = _setup_routes()
    routes["versions"].mock(return_value=httpx.Response(400))

    summary = await run_sync(
        session_ordinal=20251, legislature_ordinal=69, data_root=data_root
    )
    assert routes["versions"].call_count == 20
    assert len(summary["failures"]) == 21
    assert summary["failures"][-1] == "outage:25 bills not checked"


@respx.mock
async def test_one_listed_bill_in_a_batch_keeps_the_sync_going(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    for number in range(1, 46):
        _write_bill(data_root, 20251, number=number)
    routes = _setup_routes(fiscal=[])
    routes["versions"].mock(
        side_effect=lambda request: httpx.Response(200, json=[])
        if request.url.params["billNumber"] == "1"
        else httpx.Response(400)
    )
    # HB-1 sorts into the first batch; the second batch fails whole and stops.
    await run_sync(session_ordinal=20251, legislature_ordinal=69, data_root=data_root)
    assert routes["versions"].call_count == 40


@pytest.mark.parametrize("failures, code", [([], 0), (["HB 1:bill_text:9"], EXIT_PARTIAL)])
def test_cli_exit_code_says_partial_not_crashed(monkeypatch, tmp_path, failures, code):
    async def _run(**kwargs):
        return {**sync_documents.SyncSummary().as_dict(), "failures": failures}

    monkeypatch.setattr(sync_documents, "run_sync", _run)
    assert sync_documents.main(["--session-ordinal", "20251"], data_root=tmp_path) == code


# --- a PDF replaced under the same document id (2027 HB 200) ------------------

_ONE = [{"id": 101, "fileName": "HB0001_1.pdf", "date": "2026-12-16 13:47:22 -0700"}]
_ONE_LATER = [{**_ONE[0], "date": "2026-12-23 10:47:20 -0700"}]
OTHER_BILL = _pdf_bytes("An act revising homestead property taxes to include trusts. " * 30)
_RUN1, _RUN2, _RUN3 = (f"2026-12-{d}T12:18:00+00:00" for d in (17, 24, 25))


async def _sync_one(data_root: Path, ts: str, listing: list[dict], pdf: bytes):
    respx.reset()
    routes = _setup_routes(versions=listing, fiscal=[], pdf_for={"101": pdf})
    summary = await run_sync(
        session_ordinal=20271, legislature_ordinal=70, data_root=data_root, ts=ts
    )
    index = json.loads((data_root / "raw/20271/documents-index.json").read_text())
    log = (data_root / "changelog/20271.jsonl").read_text().splitlines()
    return routes, summary, index, [json.loads(line) for line in log]


@respx.mock
async def test_pdf_replaced_under_the_same_id_is_fetched_again(tmp_path: Path) -> None:
    _write_bill(tmp_path, 20271)
    _, _, before, _ = await _sync_one(tmp_path, _RUN1, _ONE, NORMAL)
    _, _, after, log = await _sync_one(tmp_path, _RUN2, _ONE_LATER, OTHER_BILL)
    assert len(after) == 1 and after[0]["api_document_id"] == "101"
    assert after[0]["md5"] == hashlib.md5(OTHER_BILL).hexdigest()
    text = (tmp_path / after[0]["text_path"]).read_text()
    assert "homestead" in text and "appropriating" not in text
    assert [e["summary"] for e in log] == ["bill_text 1", "bill_text 1 (replaced)"]
    assert log[1]["detail"]["replaced"] is True
    assert log[1]["detail"]["previous_md5"] == before[0]["md5"]

    routes, summary, again, log = await _sync_one(tmp_path, _RUN3, _ONE_LATER, OTHER_BILL)
    assert routes["download"].call_count == 0 and summary["skipped"] == 1
    assert again == after and len(log) == 2


@respx.mock
async def test_same_bytes_with_a_newer_date_is_not_a_change(tmp_path: Path) -> None:
    _write_bill(tmp_path, 20271)
    await _sync_one(tmp_path, _RUN1, _ONE, NORMAL)
    _, _, index, log = await _sync_one(tmp_path, _RUN2, _ONE_LATER, NORMAL)
    assert index[0]["extracted_at"] == _RUN2 and len(log) == 1
    routes, _, _, _ = await _sync_one(tmp_path, _RUN3, _ONE_LATER, NORMAL)
    assert routes["download"].call_count == 0


@respx.mock
async def test_rerendered_pdf_with_the_same_text_is_not_logged(tmp_path: Path) -> None:
    _write_bill(tmp_path, 20271)
    await _sync_one(tmp_path, _RUN1, _ONE, NORMAL)
    rerendered = NORMAL + b"\n% rendered again\n"
    _, _, index, log = await _sync_one(tmp_path, _RUN2, _ONE_LATER, rerendered)
    assert index[0]["md5"] == hashlib.md5(rerendered).hexdigest()
    assert len(log) == 1


@respx.mock
async def test_failed_refetch_keeps_the_old_text_and_tries_again(tmp_path: Path) -> None:
    _write_bill(tmp_path, 20271)
    _, _, before, _ = await _sync_one(tmp_path, _RUN1, _ONE, NORMAL)
    _, summary, index, _ = await _sync_one(tmp_path, _RUN2, _ONE_LATER, b"")
    assert summary["failures"] and index == before
    _, _, index, _ = await _sync_one(tmp_path, _RUN3, _ONE_LATER, OTHER_BILL)
    assert index[0]["md5"] == hashlib.md5(OTHER_BILL).hexdigest()


@respx.mock
async def test_replacement_that_is_a_scan_drops_the_old_text(tmp_path: Path) -> None:
    _write_bill(tmp_path, 20271)
    _, _, before, _ = await _sync_one(tmp_path, _RUN1, _ONE, NORMAL)
    _, _, index, _ = await _sync_one(tmp_path, _RUN2, _ONE_LATER, NEAR_EMPTY)
    assert index[0]["extraction"] == "suspect" and index[0]["text_path"] is None
    assert not (tmp_path / before[0]["text_path"]).exists()


@respx.mock
async def test_touched_scan_keeps_its_ocr_text(tmp_path: Path) -> None:
    _write_bill(tmp_path, 20271)
    (tmp_path / "changelog").mkdir()
    (tmp_path / "changelog/20271.jsonl").touch()
    _, _, index, _ = await _sync_one(tmp_path, _RUN1, _ONE, NEAR_EMPTY)
    ocr = {**index[0], "extraction": "ocr", "text_path": "text/x.md", "chars": 9}
    (tmp_path / "raw/20271/documents-index.json").write_text(json.dumps([ocr]))
    _, _, index, _ = await _sync_one(tmp_path, _RUN2, _ONE_LATER, NEAR_EMPTY)
    assert index == [{**ocr, "extracted_at": _RUN2}]


# --- sessions.json coverage follows the document index ------------------------

_LIVE_COVERAGE = ["bills", "actions", "votes", "ballots"]


def _write_sessions(data_root: Path, sessions: dict | None = None) -> Path:
    if sessions is None:
        sessions = {
            "20251": {"name": "2025", "plane": "live", "coverage": ["bills", "actions"]},
            "20271": {
                "name": "2027",
                "plane": "live",
                "coverage": list(_LIVE_COVERAGE),
                "bill_count": 1,
            },
        }
    path = data_root / "sessions.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sessions, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _write_index(data_root: Path, ordinal: int, entries: list[dict]) -> None:
    path = data_root / "raw" / str(ordinal) / "documents-index.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries), encoding="utf-8")


def _index_entry(doc_id: int, extraction: str) -> dict:
    has_text = extraction in ("ok", "ocr")
    return {
        "bill_key": "HB 1",
        "doc_type": "bill_text",
        "api_document_id": str(doc_id),
        "extraction": extraction,
        "text_path": f"text/20271/HB-1/{doc_id}.md" if has_text else None,
    }


@respx.mock
async def test_sync_records_documents_and_text_coverage(tmp_path: Path) -> None:
    """The 2027 defect: text was indexed, but coverage never said so."""
    _write_bill(tmp_path, 20271)
    sessions_file = _write_sessions(tmp_path)
    before = json.loads(sessions_file.read_text())

    await _sync_one(tmp_path, _RUN1, _ONE, NORMAL)

    after = json.loads(sessions_file.read_text())
    assert after["20271"]["coverage"] == [*_LIVE_COVERAGE, "documents", "text"]
    # Nothing else in the entry, and no other session, is touched.
    assert {**after["20271"], "coverage": _LIVE_COVERAGE} == before["20271"]
    assert after["20251"] == before["20251"]

    # A second run finds nothing new and leaves the file byte-identical.
    written = sessions_file.read_bytes()
    stamp = sessions_file.stat().st_mtime_ns
    _, summary, _, _ = await _sync_one(tmp_path, _RUN2, _ONE, NORMAL)
    assert summary["downloaded"] == 0
    assert sessions_file.read_bytes() == written
    assert sessions_file.stat().st_mtime_ns == stamp


@respx.mock
async def test_sync_that_finds_no_documents_records_no_coverage(tmp_path: Path) -> None:
    _write_bill(tmp_path, 20271)
    sessions_file = _write_sessions(tmp_path)
    written = sessions_file.read_bytes()
    _setup_routes(versions=[], fiscal=[])

    await run_sync(session_ordinal=20271, legislature_ordinal=70, data_root=tmp_path)

    assert sessions_file.read_bytes() == written


@pytest.mark.parametrize("index", [None, []], ids=["missing", "empty"])
def test_record_coverage_adds_nothing_without_documents(tmp_path: Path, index) -> None:
    sessions_file = _write_sessions(tmp_path)
    written = sessions_file.read_bytes()
    if index is not None:
        _write_index(tmp_path, 20271, index)

    assert sync_documents.record_coverage(tmp_path, 20271) == []
    assert sessions_file.read_bytes() == written


def test_record_coverage_without_extracted_text_lists_documents_only(
    tmp_path: Path,
) -> None:
    sessions_file = _write_sessions(tmp_path)
    _write_index(
        tmp_path, 20271, [_index_entry(1, "suspect"), _index_entry(2, "failed")]
    )

    assert sync_documents.record_coverage(tmp_path, 20271) == ["documents"]
    coverage = json.loads(sessions_file.read_text())["20271"]["coverage"]
    assert coverage == [*_LIVE_COVERAGE, "documents"]

    # Once one document has text (here, OCR of the scan) "text" follows, and
    # the "documents" already recorded is not repeated.
    _write_index(tmp_path, 20271, [_index_entry(1, "ocr"), _index_entry(2, "failed")])
    assert sync_documents.record_coverage(tmp_path, 20271) == ["text"]
    coverage = json.loads(sessions_file.read_text())["20271"]["coverage"]
    assert coverage == [*_LIVE_COVERAGE, "documents", "text"]


def test_record_coverage_leaves_a_session_without_an_entry_alone(tmp_path: Path) -> None:
    """The scrape or the archive backfill creates a session's entry, not this job."""
    _write_index(tmp_path, 20291, [_index_entry(1, "ok")])
    assert sync_documents.record_coverage(tmp_path, 20291) == []
    assert not (tmp_path / "sessions.json").exists()

    sessions_file = _write_sessions(tmp_path)
    written = sessions_file.read_bytes()
    assert sync_documents.record_coverage(tmp_path, 20291) == []
    assert sessions_file.read_bytes() == written

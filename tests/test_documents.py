"""Tests for pipeline.fetch.documents — pure helpers + respx-mocked fetchers."""

from __future__ import annotations

import httpx
import pytest
import respx

from pipeline.fetch.client import PRIMARY_BASE, LegmtClient
from pipeline.fetch.documents import (
    classify_other,
    dedup_latest,
    document_link,
    download_pdf,
    find_document_link,
    list_documents,
    logical_key,
    parse_version_label,
    regenerations_newest_first,
    resolve_pdf_url,
)

DOCS = f"{PRIMARY_BASE}/docs/v1/documents"


# --- pure helpers --------------------------------------------------------


def test_logical_key_strips_regeneration_counter() -> None:
    assert logical_key("SB0045_1(10).pdf") == "SB0045_1.pdf"
    assert logical_key("x_final-full(2).pdf") == "x_final-full.pdf"
    assert logical_key("SB0045_1.pdf") == "SB0045_1.pdf"
    assert logical_key("HB0002GovVeto(1).pdf") == "HB0002GovVeto.pdf"
    # 2023-archive style: a space before the counter (must not leave a
    # trailing space in the stem, which would collide after sanitizing).
    assert logical_key("HB0016_full-condensed (1).pdf") == "HB0016_full-condensed.pdf"
    assert logical_key("HB0125_full (12).pdf") == "HB0125_full.pdf"


def test_classify_other() -> None:
    assert classify_other("SB0100 Legal Review Note.pdf") == "legal_note"
    assert classify_other("HB0002GovVeto(1).pdf") == "veto_letter"
    assert classify_other("SomethingElse.pdf") == "other"


def test_parse_version_label() -> None:
    assert parse_version_label("SB0045_1(10).pdf", "bill_text") == "1"
    assert parse_version_label("HB0317_X.pdf", "bill_text") == "X"
    assert parse_version_label("HB0002 Introduced.pdf", "bill_text") == "Introduced"
    # non-bill_text falls back to the logical stem
    assert parse_version_label("HB0009.001.004_full.pdf", "amendment") == (
        "HB0009.001.004_full"
    )


def test_parse_version_label_pre2023_conventions() -> None:
    # 2003-2021 dot style: numeric versions drop leading zeros; letter tokens
    # uppercase. "EN" is the enrolled marker (ranked with "X" by the server).
    assert parse_version_label("HB0002.01.pdf", "bill_text") == "1"
    assert parse_version_label("HB0002.06.pdf", "bill_text") == "6"
    assert parse_version_label("HB0002.en.pdf", "bill_text") == "EN"
    assert parse_version_label("HB0002.ap.pdf", "bill_text") == "AP"
    # 2001 underscore style, mixed case as served ("Hb0002_ap.pdf")
    assert parse_version_label("HB0002_x.pdf", "bill_text") == "X"
    assert parse_version_label("Hb0002_ap.pdf", "bill_text") == "AP"
    # un-versioned special-session names fall back to the stem
    assert parse_version_label("HB0002.pdf", "bill_text") == "HB0002"


def test_dedup_latest_keeps_newest_per_logical_key() -> None:
    docs = [
        {"id": 1, "fileName": "SB0045_1.pdf", "date": "2025-01-01 00:00:00 -0700"},
        {"id": 2, "fileName": "SB0045_1(1).pdf", "date": "2025-02-01 00:00:00 -0700"},
        {"id": 3, "fileName": "SB0045_2.pdf", "date": "2025-03-01 00:00:00 -0700"},
    ]
    winners = dedup_latest(docs)
    ids = {d["id"] for d in winners}
    assert ids == {2, 3}  # id 1 collapsed into its newer regeneration (id 2)


# The real 20011 HB 248 shape: the (1) re-upload carries an IDENTICAL timestamp
# and the next sequential id, so the id tie-break picks it. That behavior is
# deliberate and must not change -- the 0-byte fallback lives in the sync job.
_HB248 = [
    {"id": 101231, "fileName": "HB0248_1.pdf", "date": "2024-05-01 09:00:00 -0600"},
    {"id": 101232, "fileName": "HB0248_1(1).pdf", "date": "2024-05-01 09:00:00 -0600"},
]


def test_dedup_latest_id_breaks_identical_timestamp_tie() -> None:
    assert [d["id"] for d in dedup_latest(_HB248)] == [101232]


def test_regenerations_newest_first_groups_and_orders() -> None:
    docs = [
        {"id": 1, "fileName": "SB0045_1.pdf", "date": "2025-01-01 00:00:00 -0700"},
        {"id": 3, "fileName": "SB0045_2.pdf", "date": "2025-03-01 00:00:00 -0700"},
        {"id": 2, "fileName": "SB0045_1(1).pdf", "date": "2025-02-01 00:00:00 -0700"},
    ]
    groups = regenerations_newest_first(docs)
    assert list(groups) == ["SB0045_1.pdf", "SB0045_2.pdf"]  # sorted by logical key
    assert [d["id"] for d in groups["SB0045_1.pdf"]] == [2, 1]  # newest first
    assert [d["id"] for d in groups["SB0045_2.pdf"]] == [3]


def test_regenerations_newest_first_head_matches_dedup_winner() -> None:
    """The fallback chain must start at exactly the document dedup would pick."""
    for docs in (
        _HB248,
        [
            {"id": 1, "fileName": "SB0045_1.pdf", "date": "2025-01-01 00:00:00 -0700"},
            {"id": 2, "fileName": "SB0045_1(1).pdf", "date": "2025-02-01 00:00:00 -0700"},
            {"id": 3, "fileName": "SB0045_2.pdf", "date": "2025-03-01 00:00:00 -0700"},
        ],
        # No date at all (older archive rows): id alone decides.
        [
            {"id": 10, "fileName": "HB0002_1.pdf"},
            {"id": 11, "fileName": "HB0002_1(1).pdf"},
        ],
    ):
        heads = [group[0] for group in regenerations_newest_first(docs).values()]
        assert heads == dedup_latest(docs)


def test_regenerations_newest_first_does_not_chain_unnamed_documents() -> None:
    """Documents with no fileName share an empty key but are NOT siblings."""
    docs = [
        {"id": 500, "date": "2019-01-01 00:00:00 -0700"},
        {"id": 501, "date": "2019-01-01 00:00:00 -0700"},
    ]
    groups = regenerations_newest_first(docs)
    assert list(groups) == [""]
    # Head only: falling back here would swap in a different document entirely.
    assert [d["id"] for d in groups[""]] == [501]
    assert [d["id"] for d in dedup_latest(docs)] == [501]  # winner unchanged


# --- respx-mocked fetchers ----------------------------------------------


@respx.mock
async def test_list_documents_fan_out_and_other_classification() -> None:
    respx.get(f"{DOCS}/getBillVersions").mock(
        return_value=httpx.Response(200, json=[{"id": 1, "fileName": "HB0001_1.pdf"}])
    )
    respx.get(f"{DOCS}/getBillAmendments").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"{DOCS}/getBillFiscalNotes").mock(
        return_value=httpx.Response(200, json=[{"id": 2, "fileName": "HB0001_1.pdf"}])
    )
    respx.get(f"{DOCS}/getBillFiscalNotesRebuttals").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"{DOCS}/getBillOther").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": 3, "fileName": "HB0001 Legal Review Note.pdf"},
                {"id": 4, "fileName": "HB0001GovVeto.pdf"},
                {"id": 5, "fileName": "HB0001 Misc.pdf"},
            ],
        )
    )

    async with LegmtClient() as client:
        result = await list_documents(client, "HB", 1, 69, 20251)

    assert [d["id"] for d in result["bill_text"]] == [1]
    assert [d["id"] for d in result["fiscal_note"]] == [2]
    assert result["amendment"] == []
    assert [d["id"] for d in result["legal_note"]] == [3]
    assert [d["id"] for d in result["veto_letter"]] == [4]
    assert [d["id"] for d in result["other"]] == [5]


@respx.mock
async def test_list_documents_404_listing_means_empty_category() -> None:
    """The 2023 archive returns 404 (not []) for categories with no documents."""
    respx.get(f"{DOCS}/getBillVersions").mock(
        return_value=httpx.Response(200, json=[{"id": 1, "fileName": "SJ0024_1.pdf"}])
    )
    respx.get(f"{DOCS}/getBillAmendments").mock(return_value=httpx.Response(404))
    respx.get(f"{DOCS}/getBillFiscalNotes").mock(return_value=httpx.Response(404))
    respx.get(f"{DOCS}/getBillFiscalNotesRebuttals").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"{DOCS}/getBillOther").mock(return_value=httpx.Response(404))

    async with LegmtClient() as client:
        result = await list_documents(client, "SJ", 24, 68, 20231)

    assert [d["id"] for d in result["bill_text"]] == [1]
    assert result["amendment"] == []
    assert result["fiscal_note"] == []
    assert result["legal_note"] == []
    assert result["veto_letter"] == []
    assert result["other"] == []


@respx.mock
async def test_resolve_pdf_url_returns_plaintext() -> None:
    respx.post(f"{DOCS}/shortPdfUrl").mock(
        return_value=httpx.Response(200, text="  https://docs.example/dl?x=1  ")
    )
    async with LegmtClient() as client:
        url = await resolve_pdf_url(client, 300485)
    assert url == "https://docs.example/dl?x=1"


# --- DocumentLink: the listing's own download URL -------------------------


def _linked(doc_id: int, link: str | None) -> dict:
    attrs = [] if link is None else [{"name": "DocumentLink", "stringValue": link}]
    return {"id": doc_id, "fileName": f"{doc_id}.pdf", "attributes": attrs}


def test_document_link_reads_the_attribute() -> None:
    assert document_link(_linked(1, "https://docs.example/t?x=1")) == (
        "https://docs.example/t?x=1"
    )
    assert document_link(_linked(1, None)) is None
    assert document_link({"id": 1}) is None
    assert document_link(_linked(1, "")) is None
    # Only an https URL is something to download.
    assert document_link(_linked(1, "javascript:alert(1)")) is None


@respx.mock
async def test_download_pdf_uses_the_link_and_skips_short_pdf_url(tmp_path) -> None:
    short = respx.post(f"{DOCS}/shortPdfUrl").mock(return_value=httpx.Response(401))
    respx.get("https://docs.example/t?x=1").mock(
        return_value=httpx.Response(200, content=b"%PDF-1.4")
    )
    async with LegmtClient() as client:
        dest = await download_pdf(
            client, 7, tmp_path / "a.pdf", link="https://docs.example/t?x=1"
        )
    assert dest.read_bytes() == b"%PDF-1.4"
    assert not short.called


@respx.mock
async def test_download_pdf_without_a_link_falls_back_to_short_pdf_url(
    tmp_path,
) -> None:
    short = respx.post(f"{DOCS}/shortPdfUrl").mock(
        return_value=httpx.Response(200, text="https://docs.example/dl?x=2")
    )
    respx.get("https://docs.example/dl?x=2").mock(
        return_value=httpx.Response(200, content=b"%PDF-old")
    )
    async with LegmtClient() as client:
        dest = await download_pdf(client, 7, tmp_path / "a.pdf")
    assert dest.read_bytes() == b"%PDF-old"
    assert short.called


@respx.mock
async def test_find_document_link_reads_the_doc_types_listing() -> None:
    route = respx.get(f"{DOCS}/getBillFiscalNotes").mock(
        return_value=httpx.Response(
            200,
            json=[
                _linked(1, "https://docs.example/t?x=1"),
                _linked(2, "https://docs.example/t?x=2"),
            ],
        )
    )
    kwargs = {
        "doc_type": "fiscal_note", "bill_type": "HB", "bill_number": 3,
        "legislature_ordinal": 69, "session_ordinal": 20251,
    }
    async with LegmtClient() as client:
        assert await find_document_link(client, "2", **kwargs) == (
            "https://docs.example/t?x=2"
        )
        assert await find_document_link(client, 99, **kwargs) is None
    assert dict(route.calls[0].request.url.params) == {
        "legislatureOrdinal": "69", "sessionOrdinal": "20251",
        "billType": "HB", "billNumber": "3",
    }


@respx.mock
async def test_find_document_link_is_none_when_the_listing_fails() -> None:
    respx.get(f"{DOCS}/getBillOther").mock(return_value=httpx.Response(404))
    async with LegmtClient() as client:
        link = await find_document_link(
            client, 5, doc_type="veto_letter", bill_type="HB", bill_number=3,
            legislature_ordinal=69, session_ordinal=20251,
        )
    assert link is None


@pytest.mark.parametrize(
    "date, expected",
    [
        ("2026-12-23 10:47:20 -0700", True),
        ("2026-12-17 05:23:55 -0700", True),  # 12:23:55 UTC, one second later
        ("2026-12-17 05:23:53 -0700", False),
        (None, False),
        ("soon", False),
    ],
)
def test_modified_since(date, expected):
    from pipeline.fetch.documents import modified_since

    assert modified_since({"date": date}, "2026-12-17T12:23:54+00:00") is expected

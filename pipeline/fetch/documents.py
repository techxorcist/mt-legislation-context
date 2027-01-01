"""Docs-service fetchers + pure document-selection helpers.

The Montana docs service exposes one listing endpoint per document category. Each
listing returns raw document objects (``id``, ``fileName``, ``date`` ...), each
carrying its own public download URL in a ``DocumentLink`` attribute. That link is
what gets downloaded. ``shortPdfUrl``, the older way to turn a document id into a
URL, began answering 401 without a bearer token on 2026-12-16 and is kept only as
the fallback for a document whose listing carries no link.

An important wrinkle the pure helpers here handle: the ``getBillVersions`` (and, to
a lesser degree, amendments) listings contain many *regenerations* of the same
logical document -- ``SB0045_1.pdf``, ``SB0045_1(1).pdf`` ... ``SB0045_1(15).pdf``
are 16 uploads of bill-text version 1, not 16 distinct texts. ``dedup_latest``
collapses these to one document per logical key (newest wins).

In a live session a document id is not permanent content either: the Legislature
replaces a PDF under the same id and moves the listing's ``date`` forward
(``creation`` stays). That happens for corrections, and when a bill number is
given to a different LC (2027 HB 200). See :func:`modified_since`.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from pipeline.fetch.client import LegmtClient

# doc_type -> listing endpoint (the five GETs, minus the client-classified "other").
DOC_TYPE_ENDPOINTS: dict[str, str] = {
    "bill_text": "getBillVersions",
    "amendment": "getBillAmendments",
    "fiscal_note": "getBillFiscalNotes",
    "fiscal_rebuttal": "getBillFiscalNotesRebuttals",
}

_OTHER_ENDPOINT = "getBillOther"

# doc_types produced by classifying the getBillOther listing by fileName.
_OTHER_DOC_TYPES = ("legal_note", "veto_letter", "other")

# Full set of doc_types this module can emit (stable key set for callers).
ALL_DOC_TYPES: tuple[str, ...] = tuple(DOC_TYPE_ENDPOINTS) + _OTHER_DOC_TYPES

_DOCS_PREFIX = "/docs/v1/documents"

# Strip a trailing "(<n>)" regeneration counter that sits right before the
# extension: "SB0045_1(10).pdf" -> "SB0045_1.pdf"; "x_full(2).pdf" -> "x_full.pdf".
# The 2023 archive puts a space before the counter ("x_full (1).pdf") -- strip
# that too, or the space-variant escapes dedup and its sanitized markdown
# filename collides with the base document's.
_REGEN_RE = re.compile(r"\s*\((\d+)\)(\.[^.]*)$")

# Recognizable, human-named bill-text stages.
_STAGE_WORDS = ("introduced", "engrossed", "enrolled")


def classify_other(file_name: str) -> str:
    """Classify a getBillOther document by fileName into a doc_type."""
    if "Legal Review Note" in file_name:
        return "legal_note"
    if "Veto" in file_name:
        return "veto_letter"
    return "other"


def logical_key(file_name: str) -> str:
    """Collapse a regeneration counter so re-uploads share one logical key."""
    return _REGEN_RE.sub(r"\2", file_name or "")


def _stem(file_name: str) -> str:
    return Path(logical_key(file_name)).stem


def parse_version_label(file_name: str, doc_type: str) -> str:
    """Human-ish label for a document version.

    Prefers a recognizable stage word (Introduced/Engrossed/Enrolled); for bill
    text, falls back to the trailing version token; otherwise the logical
    fileName stem. Deliberately simple.

    Version-token conventions vary by era (all still served by the docs
    service): 2023+ uses ``SB0045_1`` / ``_X``; 2003-2021 uses dot style
    ``HB0002.01`` / ``.en`` / ``.ap``; 2001 uses underscore style with the
    same letter tokens (``HB0002_x``, ``Hb0002_ap``). Numeric tokens drop
    leading zeros ("01" -> "1") so labels are era-independent; letter tokens
    are uppercased ("X", "EN", "AP").
    """
    stem = _stem(file_name)
    low = stem.lower()
    for word in _STAGE_WORDS:
        if word in low:
            return word.capitalize()
    if doc_type == "bill_text":
        m = re.search(r"[_.]([0-9]+|[Xx]|[Ee][Nn]|[Aa][Pp])$", stem)
        if m:
            token = m.group(1).upper()
            return str(int(token)) if token.isdigit() else token
    return stem


def _doc_date(doc: dict) -> str:
    # The API date string sorts lexically in chronological order within a bill
    # ("2025-03-28 15:44:02 -0600"); good enough to pick the newest regeneration.
    return str(doc.get("date") or doc.get("creation") or "")


def modified_since(doc: dict, when: str) -> bool:
    """True if the listing dates ``doc`` later than ``when`` (ISO, with offset).

    False when the listing date is missing or unreadable: without it there is no
    evidence of a change, and guessing would re-download the corpus every run.
    """
    try:
        listed = datetime.strptime(str(doc.get("date")), "%Y-%m-%d %H:%M:%S %z")
        return listed > datetime.fromisoformat(when)
    except (TypeError, ValueError):
        return False


# The logical key of a document with no ``fileName``. Every such document in one
# listing collapses to this single key -- and an empty key is NOT evidence that
# they are the same document. Two untitled documents are not regenerations of
# each other; they are merely both unnamed. ``dedup_latest`` may keep picking one
# winner per key here (it only ever discards the rest, which is harmless), but a
# fallback chain must not: substituting a genuinely different document's bytes,
# md5, id and version_label into this entry would produce a MISLABELED document,
# which is worse than an honestly recorded missing one. So this chain is
# truncated to its head in :func:`regenerations_newest_first` and behaves exactly
# as it did before fallback existed.
_UNNAMED_KEY = ""


def _rank(doc: dict) -> tuple[str, int]:
    """Selection rank within one logical key: newest ``date``, id breaks ties.

    The single definition of "which regeneration wins", shared by
    :func:`dedup_latest` and :func:`regenerations_newest_first` so the two can
    never drift.
    """
    return (_doc_date(doc), int(doc.get("id", 0)))


def dedup_latest(docs: list[dict]) -> list[dict]:
    """One document per logical key: newest ``date`` wins, id breaks ties.

    Output is ordered by logical key for deterministic downstream processing.
    """
    winners: dict[str, dict] = {}
    for doc in docs:
        key = logical_key(doc.get("fileName") or "")
        cur = winners.get(key)
        if cur is None:
            winners[key] = doc
            continue
        if _rank(doc) > _rank(cur):
            winners[key] = doc
    return [winners[k] for k in sorted(winners)]


def regenerations_newest_first(docs: list[dict]) -> dict[str, list[dict]]:
    """``{logical key: [every regeneration, newest first]}``.

    Same grouping and same ordering as :func:`dedup_latest` -- ``[0]`` of each
    list *is* that key's deduped winner -- but the passed-over regenerations are
    kept instead of dropped, so a caller can fall back to the next-newest when
    the winner turns out to be unusable (the docs service serves a handful of
    documents as HTTP 200 with zero bytes; see
    ``docs/legmt-docs-service-report.md``).

    Keys are ordered as in ``dedup_latest`` (sorted by logical key); ties on
    ``(date, id)`` cannot happen because ids are unique, and ``sorted`` is
    stable regardless.

    One chain is deliberately NOT fallbackable: see :data:`_UNNAMED_KEY`.
    """
    groups: dict[str, list[dict]] = {}
    for doc in docs:
        groups.setdefault(logical_key(doc.get("fileName") or ""), []).append(doc)
    chains: dict[str, list[dict]] = {}
    for key in sorted(groups):
        chain = sorted(groups[key], key=_rank, reverse=True)
        chains[key] = chain if key != _UNNAMED_KEY else chain[:1]
    return chains


async def list_documents(
    client: LegmtClient,
    bill_type: str,
    bill_number: int,
    legislature_ordinal: int,
    session_ordinal: int,
) -> dict[str, list[dict]]:
    """Run the five listing GETs; return ``{doc_type: [raw doc, ...]}``.

    getBillOther is classified client-side by fileName into legal_note /
    veto_letter / other. Every key in :data:`ALL_DOC_TYPES` is present (possibly
    with an empty list).

    A listing 404 means "no documents in this category" (the 2023 archive
    responds 404 where the 2025 live plane responds ``[]``) and yields an
    empty list rather than an error.
    """
    params = {
        "legislatureOrdinal": legislature_ordinal,
        "sessionOrdinal": session_ordinal,
        "billType": bill_type,
        "billNumber": bill_number,
    }
    result: dict[str, list[dict]] = {dt: [] for dt in ALL_DOC_TYPES}

    async def _listing(endpoint: str) -> list[dict]:
        try:
            docs = await client.get_json(f"{_DOCS_PREFIX}/{endpoint}", params=params)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return []
            raise
        return list(docs or [])

    for doc_type, endpoint in DOC_TYPE_ENDPOINTS.items():
        result[doc_type] = await _listing(endpoint)

    for doc in await _listing(_OTHER_ENDPOINT):
        result[classify_other(doc.get("fileName") or "")].append(doc)

    return result


_LINK_ATTRIBUTE = "DocumentLink"


def document_link(doc: dict) -> str | None:
    """The public download URL a listing carries for ``doc``, if it has one."""
    for attr in doc.get("attributes") or []:
        if isinstance(attr, dict) and attr.get("name") == _LINK_ATTRIBUTE:
            link = str(attr.get("stringValue") or "").strip()
            if link.startswith("https://"):
                return link
    return None


async def find_document_link(
    client: LegmtClient,
    document_id: int | str,
    *,
    doc_type: str,
    bill_type: str,
    bill_number: int,
    legislature_ordinal: int,
    session_ordinal: int,
) -> str | None:
    """Look one document up in its bill's listing and return its download URL.

    For callers that hold only an indexed document id (the OCR pass). One GET,
    of the listing ``doc_type`` comes from. None when the listing fails or no
    longer carries the document; the caller falls back to ``shortPdfUrl``.
    """
    endpoint = DOC_TYPE_ENDPOINTS.get(doc_type, _OTHER_ENDPOINT)
    params = {
        "legislatureOrdinal": legislature_ordinal,
        "sessionOrdinal": session_ordinal,
        "billType": bill_type,
        "billNumber": bill_number,
    }
    try:
        docs = await client.get_json(f"{_DOCS_PREFIX}/{endpoint}", params=params)
    except httpx.HTTPError:
        return None
    for doc in docs or []:
        if str(doc.get("id")) == str(document_id):
            return document_link(doc)
    return None


async def resolve_pdf_url(client: LegmtClient, document_id: int | str) -> str:
    """Resolve a document id to a PDF URL through ``shortPdfUrl`` (the fallback)."""
    text = await client.post_text(
        f"{_DOCS_PREFIX}/shortPdfUrl", params={"documentId": document_id}
    )
    return text.strip()


async def download_pdf(
    client: LegmtClient,
    document_id: int | str,
    dest_path: str | Path,
    *,
    link: str | None = None,
) -> Path:
    """Download one document's PDF to ``dest_path``.

    ``link`` is the document's listing URL (:func:`document_link`); without one
    the id is resolved through ``shortPdfUrl``.
    """
    url = link or await resolve_pdf_url(client, document_id)
    return await client.download(url, dest_path)

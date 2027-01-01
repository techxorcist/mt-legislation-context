# Report — two observations on `api.legmt.gov`: documents served as 0-byte files, and mis-keyed bill-status results after the August 2026 change

**Prepared:** 2026-07-30; §5 added 2026-10-12. **Verified against:** `api.legmt.gov` on 2026-07-30 and again on 2026-10-06 (every byte count and status in §1–§4 reproduced exactly); §5 verified 2026-10-12.
**Audience:** Montana Legislative Services / legislative IT staff.
**Contact:** support@techxorcist.net (the `User-Agent` this project sends).

This document records what was observed, in a form that can be sent or pasted
into an email or a ticket. How this project recovers the affected documents on
its own side is in `docs/PLAN-document-recovery.md`.

---

## Summary

We maintain a public-record mirror of the Montana Legislature's bill data
(1999–2025), built entirely from `api.legmt.gov`. Across **62,588 indexed
documents**, we find **11** that the docs service serves as **0-byte files** —
returning `HTTP 200` with `Content-Type: application/pdf` and an empty body,
rather than a 404 or an error.

Ten of the eleven are duplicate uploads that have an intact sibling, so we can
work around them on our end and are not asking for anything. We are reporting
them because the pattern looks like a repairable artifact of the 2024 archive
migration, and because a 200-with-empty-body is hard for any consumer to
distinguish from a valid empty document.

**One** of the eleven has no intact copy and appears to be genuine data loss.
That is the only item in the documents report where we would value a response.

Separately (§5), since the bills service began reporting action outcomes in the
new `result` field in August 2026, two entries in that mapping appear to be
inverted. They affect 287 actions on 274 bills in the 2025 session, 214 of
which became law, and the inverted outcome is visible on each bill's page in
the Bill Explorer. That one is worth a look before the 2027 session convenes.

## 1. The behavior

For each affected document, the two-hop retrieval succeeds at every step:

1. `POST /docs/v1/documents/shortPdfUrl?documentId=<id>` returns a
   `docs.legmt.gov/download-ticket/...` URL — no error.
2. `GET` on that URL returns `HTTP 200`, `Content-Type:
   application/pdf;charset=UTF-8`, and **0 bytes**.

There is no `Content-Length` header and no error signal of any kind. A consumer
has to inspect the body to discover the document is not there.

Control documents from the same sessions, fetched the same way in the same
session, return normal PDFs (e.g. 2001 HB 1 document 98421 → 77,697 bytes;
2019 HB 1 document 48825 → 66,248 bytes), so this is not an access,
authentication, or rate-limiting issue on our side.

### Suggested change

If a stored object is empty, `shortPdfUrl` (or the download ticket) returning
**404** rather than 200 would let every downstream consumer — ours and anyone
else's — detect the condition without a body inspection. That alone would be a
worthwhile improvement independent of whether the files themselves are repaired.

## 2. The 11 documents

### 2a. Genuine data loss — 1 document

This document has no other regeneration in the listing. It is the only bill text
for the bill, so the 2011 HB 335 introduced text is currently unavailable from
the docs service in any form.

| Session | Bill | Type | Document id | File name | Bytes |
| --- | --- | --- | --- | --- | --- |
| 2011 Regular (62nd) | HB 335 | bill text | **80144** | `HB0335_1.pdf` | 0 |

*(The same bill's fiscal note, document 80145, is intact at 54,142 bytes — so
the bill is present in the system; only its text object is empty.)*

**This is the one item we would ask about.** If a copy exists in a pre-migration
backup or in the Legislative Services document archive, we would be glad to see
it restored; if it is simply gone, knowing that is equally useful, and we will
record it as a permanent gap rather than retrying it indefinitely.

### 2b. Empty duplicate uploads — 10 documents

Each of these is a `(1)`-suffixed regeneration whose base document is intact.
Note that in every case the empty duplicate carries an **identical timestamp**
and the **next sequential id** — consistent with a re-upload step during the 2024
archive migration that created the record but never stored the bytes.

| Session | Bill | Type | Empty id | File name | Intact sibling id | Sibling bytes |
| --- | --- | --- | --- | --- | --- | --- |
| 2001 (57th) | HB 248 | bill text | 101232 | `HB0248_1(1).pdf` | 101231 | 89,726 |
| 2001 (57th) | HB 248 | bill text | 101234 | `HB0248_2(1).pdf` | 101233 | 90,452 |
| 2019 (66th) | HB 111 | fiscal note | 48268 | `HB0111_1(1).pdf` | 48267 | 988,245 |
| 2019 (66th) | HB 111 | fiscal note | 48270 | `HB0111_2(1).pdf` | 48269 | 1,361,430 |
| 2019 (66th) | HB 684 | fiscal note | 48726 | `HB0684_1(1).pdf` | 48725 | 2,436,378 |
| 2019 (66th) | HB 684 | fiscal note | 48724 | `HB0684_2(1).pdf` | 48723 | 2,435,150 |
| 2019 (66th) | HB 709 | fiscal note | 48745 | `HB0709_1(1).pdf` | 48744 | 1,346,123 |
| 2021 (67th) | HB 483 | amendment | 40040 | `HB0483001CWH15239.hlc(1).pdf` | 40039 | 104,581 |
| 2021 (67th) | HB 483 | amendment | 40042 | `HB0483001SCH.hlc(1).pdf` | 40041 | 92,495 |
| 2021 (67th) | SB 288 | fiscal note | 24740 | `SB0288_1(1).pdf` | 24739 | 747,079 |

We are not blocked by these — we will prefer the intact sibling. If the empty
records are removable, or the bytes restorable, that would spare other consumers
the same discovery; if not, no action is needed on our account.

## 3. Separate observation — the 1999 session has no documents

Not a defect report, and possibly expected: for the **1999 Regular Session (56th
Legislature)**, the document-listing endpoints return no documents for any bill
we have tried. Verified 2026-07-30 and 2026-10-06 for HB 1, HB 2, HB 540, and
SB 1:

```
GET /docs/v1/documents/getBillVersions?legislatureOrdinal=56&sessionOrdinal=19991&billType=HB&billNumber=2
  -> 404 (likewise getBillAmendments, getBillFiscalNotes, getBillOther)
GET /docs/v1/documents/getBillFiscalNotesRebuttals?legislatureOrdinal=56&sessionOrdinal=19991&billType=HB&billNumber=2
  -> 200 []
```

The same requests with `legislatureOrdinal=57&sessionOrdinal=20011` (2001)
return 200 with document lists, so the 404s are specific to the 1999 ordinals.

Bill and action records for 1999 are present and complete via the archive API —
only documents are absent. Every session from 2001 onward returns documents
normally.

If 1999 documents were never digitized into the docs service, we will record
1999 as bills-and-actions-only and stop asking. If they exist under a different
ordinal or endpoint convention, we would appreciate the pointer.

## 4. Reproducing any row above

Two commands, no credentials required:

```sh
# 1. Resolve a document id to a download URL (returns plaintext)
curl -s -X POST "https://api.legmt.gov/docs/v1/documents/shortPdfUrl?documentId=80144"

# 2. Fetch it and observe status + size
curl -s -o /dev/null -w "status=%{http_code} bytes=%{size_download}\n" "<url from step 1>"
```

Expected for an affected document: `status=200 bytes=0`.
Expected for a control (e.g. `documentId=80145`): `status=200 bytes=54142`.

## 5. Separate observation — two inverted entries in the August 2026 bill-status mapping

Between our scrapes of 2026-07-06 and 2026-08-10 the bills service changed how
it reports action outcomes. Status names dropped their outcome clause (for
example `(H) Committee Report--Bill Concurred as Amended` became
`(H) Committee Report`) and a new `result` field appeared on each
`billStatuses[]` record carrying the outcome as an enum
(`BILL_CONCURRED_AS_AMENDED`, `BILL_NOT_PASSED`, and so on). We have adapted to
the new shape and are not asking for it to change.

Because status ids were stable across the change, we could join every 2025
action we hold under the old naming to the same action under the new naming:
57,399 of 57,399 matched. The join shows the change was a one-to-one mapping
from old name to new name-plus-result, with 223 of 227 old names mapping to
exactly one new pair. **Two entries in that mapping read as inverted:**

| Old status name (both chambers) | New name | New `result` | Actions | Bills |
| --- | --- | --- | --- | --- |
| `Committee Report--Bill Concurred as Amended` | `Committee Report` | `BILL_NOT_CONCURRED_AS_AMENDED` | 273 | 266 |
| `3rd Reading Failed`, on a bill originating in the other chamber | `3rd Reading` | `BILL_CONCURRED` | 14 | 14 |

Neighbouring entries are consistent with the old names: `Committee Executive
Action--Bill Concurred as Amended` became `BILL_CONCURRED_AS_AMENDED` on all 277
of its actions, and `3rd Reading Failed` on a chamber's own bills became
`BILL_NOT_PASSED` on all 21. Only the two rows above flip the sense of the
outcome, and together they account for every action whose `result` disagrees
with its pre-August name.

Each affected committee report also carries a record-level
`billProgressCategory` of "Progress Stopped", and the Bill Explorer displays
`result` in the "Vote Results" column of each bill's status tab, so the inverted
outcome is visible on the Legislature's own pages. Of the 266 bills with the
committee-report entry, 213 are now session law.

### One bill, checked against the rest of the record

SB 163 (2025), bill id 8, draft LC0005, Chapter 345:

```
GET https://api.legmt.gov/bills/v1/bills/8
  draft.billStatuses[] id 42906, 2025-02-22 09:25
    billStatusCode.name  "(H) Committee Report"
    result               "BILL_NOT_CONCURRED_AS_AMENDED"
    billProgressCategory "Progress Stopped"
  (before August, the same id 42906 was named "(H) Committee Report--Bill Concurred as Amended")

GET https://api.legmt.gov/docs/v1/documents/getBillVersions?legislatureOrdinal=69&sessionOrdinal=20251&billType=SB&billNumber=163
  -> SB0163_2.pdf created 2025-02-22 10:16, fifty minutes after the committee report

GET https://api.legmt.gov/bills/v1/amendments/findByBillId?billId=8
  -> three amendments, type COMMITTEE

GET https://api.legmt.gov/bills/v1/votes/findByBillId?billId=8
  -> 2025-03-25 and 2025-03-26 House floor votes, motion "Do Concur", both carried
```

The second bill version, the committee amendments, the two House "Do Concur"
votes and the chapter number all agree with the pre-August name: the committee
concurred, as amended. The current `result` says the opposite.

For the second entry, HB 176 (bill id 2546) status id 65680, 2025-03-31, was
named `(S) 3rd Reading Failed` before August and now reads `(S) 3rd Reading`
with `result = BILL_CONCURRED`. The bill failed Senate third reading, a motion
to reconsider failed the next day, and it died in process.

### What we would ask

1. Whether the two mapping entries can be corrected at the source. If they are,
   the 287 records will right themselves on our side at the next rebuild, and
   we will retire the override we are otherwise carrying for them.
2. Whether the `result` field is intended to be the authoritative outcome of an
   action going forward. The OpenAPI document the bills service publishes
   (`/bills/api-docs`) lists the enum values but does not describe them; a
   sentence per value, or a pointer to the mapping from the old names, would
   let every consumer re-port once rather than guess.
3. Whether the record-level `billProgressCategory` is now the only one
   consumers should read. The schema marks the code-level one deprecated; if
   that is settled, we will stop reading it.

Reproducing the join needs only the 2025 bill records as they were before
August and as they are now; we are glad to share our pre-August copy, which is
in a public repository with provenance per scrape.

## 6. About this project

`mt-legislation-context` is a public-record mirror of Montana legislative data,
built to make the record queryable by AI assistants. All data comes from
`api.legmt.gov` and is redistributed as-is with provenance recorded per session;
we commit no PDFs, only extracted text. Requests carry the User-Agent
`montana-legislation-context/1.0 (support@techxorcist.net)`, are capped at 5
concurrent connections, and back off on 429/5xx.

We expect our request volume to increase during the 2027 session. If a preferred
cadence, contact, or rate limit exists, we would rather be told than guess — we
will conform to whatever you specify.

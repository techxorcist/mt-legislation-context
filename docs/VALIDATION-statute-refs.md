# Validation: `bill_statute_refs`

`bill_statute_refs` records, for each bill text version, the Montana Code
Annotated (MCA) sections that version says it amends or repeals. It is read
from the extracted bill text by `pipeline/derive/statute_refs.py`
(`method = 'regex_v1'`) and built by `pipeline/db/build.py`. This note records
how that extraction was checked against the 2025 regular session (`20251`) and
what the numbers were. Every figure below was measured on the database built
from `data/` at commit `d6811eb35` plus this change, on 2026-12-10.

## What a row means

One row per (`session_ordinal`, `bill_key`, `version_label`, `section`,
`action`). `action` is `amend` or `repeal`. `source` says where the statement
was found:

| `source` | Meaning |
| --- | --- |
| `title+body` | Stated in the title's `AMENDING SECTIONS ..., MCA` / `REPEALING SECTIONS ..., MCA` clause **and** by a body section (`Section 3. Section 2-6-1009, MCA, is amended to read:` or an entry in the repealer). |
| `body` | Stated by a body section only. |
| `title` | Stated in the title only. |

The title and the body are two statements of the same fact in the same
document, read by different patterns, so each checks the other.

Not recorded, by design:

- **NEW SECTIONs.** New law has no MCA number until it is codified after the
  session, so there is no section to record and none is invented.
- **Session-law references** (`SECTION 5, CHAPTER 123, LAWS OF 2023`). These
  amend an uncodified act, not an MCA section.
- **Sections that are only cited**, in statute text or in a title clause that
  is not an amending or repealing clause.
- **The inside of a range.** `SECTIONS 2-6-1501 THROUGH 2-6-1505` would yield
  the two endpoints only, because MCA numbering has gaps. No amending or
  repealing clause in the 2025 text uses a range, so this is untested on real
  text.

## Coverage (20251)

| | |
| --- | --- |
| Bills in the session | 1,759 |
| Bills with at least one readable `bill_text` version | 1,759 (1,516 HB/SB, 243 resolutions) |
| `bill_text` documents | 3,837 |
| Read | 3,836 |
| Not read: `suspect` (image scan, no text) | 1 (HB 259, version `X`) |
| Not read: `failed` | 0 |
| Versions with at least one row | 2,656 |
| Rows | 9,870 (8,969 amend, 901 repeal) |

A `suspect` or `failed` document has no text and contributes no rows, the same
way it contributes no searchable text. Its absence of rows is unknown, not
"amends nothing": join `documents` to tell the two apart.

Sessions before `20231` are not read at all. Their text comes from a different
document layout that this parser has not been checked against.

## Title against body (all 3,836 documents read)

| | Rows | Share |
| --- | --- | --- |
| `title+body` | 9,435 | 95.59% |
| `body` only | 433 | 4.39% |
| `title` only | 2 | 0.02% |

- Of the 2,656 versions with rows, the title and body sets are identical in
  **2,345 (88.3%)**.
- Taking the union as the reference, the body patterns find 9,868 of 9,870
  rows (99.98%) and the title pattern finds 9,437 (95.61%).
- In **78 versions (59 bills)** the title yields nothing while the body yields
  118 rows. A title-only parse would have missed these bills entirely.
- The 2 `title`-only rows are HB 331 v1 (the title lists 16-12-211 under both
  AMENDING and REPEALING; the body only repeals it) and SB 531 v1 (the title
  says it amends 15-30-2303; no body section does). Both are what the
  documents say, not parser errors.

Every `body`-only row that was inspected (about 15 during development, plus
the 10-document sample below) was a title the extractor damaged, not a
disagreement in the bill: a section number that lost its hyphen at a line wrap
(`2-16405` for 2-16-405, common in enrolled versions), a strike boundary that
fell inside a number, or a title list that does not close with `MCA`. The
parser drops a damaged number instead of guessing it, which is why title
recall is lower than body recall.

## Hand check

Three fixed-seed samples of 20251 `bill_text` documents, 52 documents from 52
bills in all. For each document the expected (section, action) set was written
down from the text before comparing it with the parser's output: the full
title, every bill-section heading in the body, and the full text of every
repealer. The reading was done by the agent that wrote the parser, from a
digest printed by a script that does not call the parser. It was not a
line-by-line reading of the statute text under each heading, and it has not
been repeated by a second reader.

| Sample | How drawn | Documents | With sections | Expected rows | False positives | Missed |
| --- | --- | --- | --- | --- | --- | --- |
| Random | `random.Random(20251)`: 30 of the 1,516 HB/SB bills, then one version of each | 30 | 22 | 156 | 0 | 0 |
| Strike markup | `random.Random(20252)`: 12 of the 286 versions with struck text in the title's amend/repeal clause or on a body section heading | 12 | 9 | 25 | 0 | 0 |
| Title silent | `random.Random(20253)`: 10 of the versions where the title yielded nothing and the body yielded rows | 10 | 10 | 24 | 0 | 0 |
| **All** | | **52** | **41** | **205** | **0** | **0** |

Measured precision and recall on these 205 rows are both 205/205. With no
errors observed in 205 rows, the 95% upper bound on the true error rate is
about 1.5% (rule of three); the samples do not show it is zero.

By where the statement was found, on the same samples:

| Sample | Body recall | Title recall | Title false positives |
| --- | --- | --- | --- |
| Random | 156/156 | 152/156 (97.4%) | 0 |
| Strike markup | 25/25 | 24/25 (96.0%) | 0 |
| Title silent | 24/24 | 1/24 | 0 |

The third sample was drawn when the pool held 89 versions. A later refinement
(a number next to a struck *word* is no longer treated as damaged) recovered
the title in 11 of them, including one in the sample, which is why its title
recall is 1/24 and not 0/24, and why the pool is 78 in the table above.

The expected sets are committed as
`tests/fixtures/statute_refs/handcheck_20251.json` and
`tests/test_statute_refs.py::test_handcheck_sample` re-runs the parser against
them on every test run, so a change that breaks any of the 52 fails the suite.

## Overlap (20251)

| | Any version | Latest version of each bill |
| --- | --- | --- |
| Bills with at least one section | 1,188 | 1,176 |
| Distinct sections | 3,350 | 3,257 |
| Sections touched by 2 or more bills | 671 | 639 |
| Bill pairs sharing at least one section | | 2,306 (2,286 on rows the body states) |

"Latest version" is the enrolled text (`X`) when there is one, otherwise the
highest numbered version, the same rule `get_bill_text` uses for its default.
The most shared sections in latest versions are 17-7-502 (29 bills),
15-30-2303 (21), 15-30-2120 (20) and 15-10-420 (18).

## Other sessions

Not hand-checked. The title/body comparison, which needs no reading, gives:

| Session | Documents read | Rows | `title+body` | `body` | `title` | Versions agreeing exactly |
| --- | --- | --- | --- | --- | --- | --- |
| 20231 | 3,730 (4 suspect) | 11,952 | 11,364 | 581 | 7 | 2,410 of 2,748 |
| 20271 | 160 | 473 | 462 | 11 | 0 | 115 of 124 |

## Known limits

- **The title is a lossy witness.** About 4% of rows have no title
  confirmation because of extraction damage. Those rows rest on the body
  patterns alone.
- **A struck body heading the extractor did not mark as struck** would be read
  as live. None was found in the samples; the check cannot rule it out.
- **A body heading the extractor damaged** (for example a strike boundary
  inside the section number) is dropped, so a section can be missing from an
  amended version. None was found in the samples.
- **Coordination instructions** that restate another bill's amendment are not
  treated specially. In the 2025 text no `Section N. Section X, MCA, is
  amended to read:` heading directly follows "as follows:" or "to read:", so
  none is being picked up this way today.
- A bill that changes the law only through NEW SECTIONs has no rows, though it
  may be codified next to sections other bills amend.

## Reproducing the corpus numbers

```sh
uv run python -m pipeline.db.build
```

```sql
-- rows by where found
SELECT source, COUNT(*) FROM bill_statute_refs
WHERE session_ordinal = 20251 GROUP BY source;

-- versions whose title and body sets are identical
SELECT COUNT(*) FROM (
  SELECT bill_key, version_label FROM bill_statute_refs
  WHERE session_ordinal = 20251
  GROUP BY bill_key, version_label
  HAVING SUM(source <> 'title+body') = 0
);

-- documents that could not be read
SELECT bill_key, version_label, extraction FROM documents
WHERE session_ordinal = 20251 AND doc_type = 'bill_text' AND extraction <> 'ok';
```

## Bills sharing a section

One edge per pair of bills whose latest readable text touches the same
section, with the sections they share. `source <> 'title'` keeps rows the body
states; drop that line to include the title-only rows as well.

```sql
WITH ranked AS (
  SELECT session_ordinal, bill_key, version_label,
         ROW_NUMBER() OVER (
           PARTITION BY session_ordinal, bill_key
           ORDER BY CASE upper(trim(version_label))
                      WHEN 'X' THEN 2 WHEN 'EN' THEN 2 WHEN 'ENROLLED' THEN 2
                      WHEN 'AP' THEN 1 ELSE 0 END DESC,
                    CASE WHEN version_label <> '' AND version_label NOT GLOB '*[^0-9]*'
                         THEN CAST(version_label AS INTEGER) ELSE -1 END DESC,
                    CAST(api_document_id AS INTEGER) DESC
         ) AS rn
  FROM documents
  WHERE doc_type = 'bill_text' AND extraction = 'ok' AND text_path IS NOT NULL
),
touches AS (
  SELECT DISTINCT r.session_ordinal, r.bill_key, r.section
  FROM bill_statute_refs r
  JOIN ranked k
    ON k.session_ordinal = r.session_ordinal AND k.bill_key = r.bill_key
   AND k.version_label = r.version_label AND k.rn = 1
  WHERE r.session_ordinal = :session
    AND r.source <> 'title'
)
SELECT a.bill_key AS bill_a, b.bill_key AS bill_b,
       COUNT(*) AS shared_sections,
       group_concat(a.section, ', ') AS sections
FROM touches a
JOIN touches b
  ON b.session_ordinal = a.session_ordinal AND b.section = a.section
 AND a.bill_key < b.bill_key
GROUP BY a.bill_key, b.bill_key
ORDER BY shared_sections DESC, bill_a, bill_b;
```

For 20251 this returns 2,286 pairs (2,306 without the `source` filter: SB 531's
title-only 15-30-2303 is a section 20 other bills touch). Three things to know
when using it:

- The latest version is ranked from `documents`, not from this table, so a
  bill whose final text no longer amends a section correctly drops out.
- A bill whose latest version is `suspect`/`failed` falls back to its latest
  *readable* version (in 20251: HB 259, whose enrolled text is an image scan).
- `action` is ignored here; add it to `touches` to separate amend from repeal.

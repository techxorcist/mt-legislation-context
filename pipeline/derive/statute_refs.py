"""Extract the Montana Code Annotated (MCA) sections a bill amends or repeals.

Pure text-in, references-out: :func:`parse_statute_refs` takes the extracted
markdown of one bill text version and returns the MCA sections that version
says it amends or repeals, each tagged with where the statement was found.

Two independent statements of the same fact exist in a Montana bill, and the
parser reads both so they can check each other:

* the **title**, which by drafting convention closes with clauses like
  ``AMENDING SECTIONS 2-6-1006 AND 2-6-1009, MCA; REPEALING SECTION
  30-14-1704, MCA; AND PROVIDING AN EFFECTIVE DATE``;
* the **body**, where each amended section has its own heading
  (``Section 3. Section 2-6-1009, MCA, is amended to read:``) and repealed
  sections are listed under a repealer (``The following sections of the
  Montana Code Annotated are repealed: 47-1-120. Training program ...``).

What is deliberately NOT emitted:

* **Session-law references.** ``SECTION 5, CHAPTER 123, LAWS OF 2023`` amends
  an uncodified act, not an MCA section. Only ``title-chapter-section``
  numbers are ever emitted, and a title clause must close with ``MCA``.
* **NEW SECTIONs.** New law has no MCA number until the code commissioner
  codifies it after the session; inventing one would be wrong.
* **Interior sections of a range.** ``SECTIONS 2-6-1501 THROUGH 2-6-1505``
  yields the two endpoints only. MCA numbering has gaps, so the sections in
  between cannot be known from the text; the body names each one separately.
* **Sections merely cited.** A cross-reference inside statute text, or a title
  clause such as ``DIRECTING THE CODE COMMISSIONER ... IN SECTION 5-11-222,
  MCA``, is not an amendment.

Extraction noise this handles (all observed in the 2025 corpus):

* PDF line numbers interleaved with the text, at line starts (``- 13 1009``)
  and inline (``REPEALING SECTIONS 14 87-2-523``), including a section number
  wrapped at a hyphen (``2-6-`` / ``- 13 1009`` is ``2-6-1009``). A wrap
  that lost its hyphen (``2-614 1009``, ``2-16405``) cannot be recovered and
  yields nothing; the body states the same section on a line of its own.
* Running page headers/footers that interrupt a title or repealer, and pages
  rendered as markdown tables.
* Amended versions mark changes with ``~~strikethrough~~`` and
  ``<u>underline</u>``. Struck text is removed before parsing. The extractor's
  strike boundaries are sometimes off by a character
  (``76-2-30 ~~4,~~`` or ``8~~ 0-6-1106``), so a section number that touches a
  struck span with no delimiter between them is treated as damaged and
  dropped rather than guessed at.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

AMEND = "amend"
REPEAL = "repeal"
TITLE = "title"
BODY = "body"

# Stamped on every row the build writes, so a later extraction method can be
# told apart from this one.
METHOD = "regex_v1"


@dataclass(frozen=True, order=True)
class StatuteRef:
    """One (section, action) statement and where in the text it was found."""

    section: str       # "2-6-1006"; chapter letters upper-cased ("30-9A-101")
    action: str        # AMEND | REPEAL
    where_found: str   # TITLE | BODY


# A struck span is replaced by a 4-char marker recording whether the struck
# text began / ended with a digit or hyphen, i.e. could be the cut-off part of
# a section number (see _is_damaged): "\x00" + start flag + end flag + "\x00".
_MARK = r"\x00[01][01]\x00"
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_MARKUP_RE = re.compile(r"\*\*|</?u>")

# Line-number noise that may sit between two words: whitespace, a list dash,
# a 1-2 digit PDF line number, or a strike marker.
_NOISE = rf"(?:\s+|-\s+|\d{{1,2}}\s+|{_MARK})*"

# Where a section number may wrap after a hyphen: optional newline/space, list
# dash and line number ("2-6-\n\n- 13 1009", "2- 17 15-116").
_WRAP = r"(?:\s+(?:-\s+)?(?:\d{1,2}\s+)?)?"

# title-chapter-section. MCA titles run 1-90; chapters may carry a letter
# ("30-9A-101"); the last group is the part+section, 3 or 4 digits.
_SECTION_RE = re.compile(
    rf"(?<![\w-])([1-9]\d?)-{_WRAP}(\d{{1,3}}[A-Za-z]?)-{_WRAP}(\d{{3,4}})(?![\w-])"
)

_ENACTING_RE = re.compile(r"BE\s+IT\s+ENACTED\s+BY\s+THE\s+(?:LEGISLATURE|PEOPLE)")

# "AMENDING SECTIONS" / "REPEALING SECTION". The leading letter is optional
# because a strike boundary can swallow it ("~~AND A~~ MENDING SECTION ...").
_TITLE_CLAUSE_RE = re.compile(
    rf"(?<![A-Z])(A?MENDING|R?EPEALING){_NOISE}SECTIONS?\b"
)
_MCA_RE = re.compile(r"\bMCA\b")

# A bill-section heading, "Section 3.". Letters may be split by a table cell
# border ("**Sectio**|**n 10.**"), and sections added by amendment are set in
# capitals ("SECTION 4. SECTION 90-4-615, MCA, IS AMENDED TO READ:").
_BILL_SECTION = r"\bS\s*e\s*c\s*t\s*i\s*o\s*n\s+\d+\."

# "Section 3. Section 2-6-1009, MCA, is amended to read:". The bill-section
# heading is required so that an amendment quoted from another act is not read
# as this bill's own.
_BODY_AMEND_RE = re.compile(
    rf"{_BILL_SECTION}(?:\s|{_MARK})*Section\s+(?P<sec>[\dA-Za-z-]+),\s+MCA,\s+is\s+amended\s+to\s+read\b",
    re.IGNORECASE,
)
# "The following sections of the Montana Code Annotated are repealed:"
_REPEALER_RE = re.compile(
    rf"The\s+following\s+sections?\s+of\s+the\s+Montana\s+Code\s+Annotated"
    rf"{_NOISE}(?:is|are){_NOISE}repealed\s*:",
    re.IGNORECASE,
)
# The repealer's list runs until the next bill section starts.
_REPEALER_END_RE = re.compile(
    rf"\bNEW\s+SECTION\b|{_BILL_SECTION}|-\s+END\s+-", re.IGNORECASE
)
# A repealer entry is "<section>. <Catchline>" (the period is sometimes
# missing). A section number cited inside a catchline is not followed by one.
_CATCHLINE_START_RE = re.compile(r"\.?\s+[A-Z(\"“]")


def _strike_marker(match: re.Match[str]) -> str:
    content = _MARKUP_RE.sub("", match.group(1)).strip()

    def flag(ch: str) -> str:
        return "1" if ch.isdigit() or ch == "-" else "0"

    if not content:
        return "\x0000\x00"
    return f"\x00{flag(content[0])}{flag(content[-1])}\x00"


# Running page headers and footers. They interrupt a title or a repealer that
# continues onto the next page, so they are removed before parsing.
_FURNITURE_RE = re.compile(
    r"""^[ \t]*(?:
        -\s*\d+\s*-                                   # "- 3 -" page number
      | _?Authorized\ Print\ Version_?.*
      | (?:\*{4}\s*|-\s*\d+\s+)?\d+(?:st|nd|rd|th)\ Legislature(?:\s+-?\s*\d+)*
      | [HS][BJR]\ ?\d+(?:\.\d+)?                      # "HB 100.1", "HB0167"
      | \*\*ENROLLED\ BILL\*\*
    )[ \t]*$""",
    re.MULTILINE | re.VERBOSE,
)


def _clean(text: str) -> str:
    """Drop struck text (leaving a marker), page furniture, table cell
    borders and bold/underline markup."""
    text = text.replace("\x00", " ")
    text = _FURNITURE_RE.sub("", text)
    text = _STRIKE_RE.sub(_strike_marker, text)
    text = text.replace("<br>", " ").replace("|", " ")
    return _MARKUP_RE.sub("", text)


_DAMAGED_BEFORE_RE = re.compile(r"\x00[01]1\x00\s*\Z")
_DAMAGED_AFTER_RE = re.compile(r"\s*\x001[01]\x00")


def _is_damaged(text: str, start: int, end: int) -> bool:
    """True when a section number directly abuts struck text that began or
    ended with a digit or hyphen: the strike boundary may have cut the number,
    so what is left ("15-30-210" from "15-30-2101") cannot be trusted."""
    if _DAMAGED_BEFORE_RE.search(text, max(0, start - 12), start):
        return True
    return _DAMAGED_AFTER_RE.match(text, end) is not None


def _sections(text: str) -> list[str]:
    """Every intact MCA section number in ``text``, in order of appearance."""
    out = []
    for m in _SECTION_RE.finditer(text):
        if _is_damaged(text, m.start(), m.end()):
            continue
        out.append(f"{m.group(1)}-{m.group(2).upper()}-{m.group(3)}")
    return out


def section_sort_key(section: str) -> tuple[int, int, str, int]:
    """Numeric ordering for section numbers: 2-6-1006 before 10-1-101."""
    title, chapter, sec = section.split("-")
    digits = re.match(r"\d+", chapter).group(0)  # type: ignore[union-attr]
    return (int(title), int(digits), chapter[len(digits):], int(sec))


def split_title_body(text: str) -> tuple[str, str]:
    """Split bill text at the enacting clause into (title, body).

    Text with no enacting clause (resolutions, or a damaged extraction) has no
    title to read: it is returned whole as body, where only the strict
    section-heading patterns apply.
    """
    m = _ENACTING_RE.search(text)
    if m is None:
        return "", text
    return text[: m.start()], text[m.end():]


def _title_refs(title: str) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    clauses = list(_TITLE_CLAUSE_RE.finditer(title))
    for i, m in enumerate(clauses):
        action = AMEND if m.group(1).endswith("MENDING") else REPEAL
        # The clause ends at its semicolon or where the next clause begins.
        end = clauses[i + 1].start() if i + 1 < len(clauses) else len(title)
        semi = title.find(";", m.end(), end)
        if semi != -1:
            end = semi
        clause = title[m.end():end]
        # Only what precedes the closing "MCA" is a list of code sections.
        mca = [x.start() for x in _MCA_RE.finditer(clause)]
        if not mca:
            continue
        for section in _sections(clause[: mca[-1]]):
            found.add((section, action))
    return found


def _body_refs(body: str) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for m in _BODY_AMEND_RE.finditer(body):
        sec = _SECTION_RE.fullmatch(m.group("sec"))
        if sec and not _is_damaged(body, m.start("sec"), m.end("sec")):
            found.add((f"{sec.group(1)}-{sec.group(2).upper()}-{sec.group(3)}", AMEND))
    for m in _REPEALER_RE.finditer(body):
        stop = _REPEALER_END_RE.search(body, m.end())
        block = body[m.end(): stop.start() if stop else len(body)]
        for e in _SECTION_RE.finditer(block):
            if _is_damaged(block, e.start(), e.end()):
                continue
            if _CATCHLINE_START_RE.match(block, e.end()):
                found.add(
                    (f"{e.group(1)}-{e.group(2).upper()}-{e.group(3)}", REPEAL)
                )
    return found


def parse_statute_refs(text: str | None) -> list[StatuteRef]:
    """The MCA sections one bill text version amends or repeals.

    Returns de-duplicated :class:`StatuteRef` rows in a deterministic order
    (section numerically, then action, then where_found). A section stated in
    both the title and the body yields two rows, one per ``where_found``.
    Empty, ``None`` or reference-free text returns ``[]``.
    """
    if not text:
        return []
    title, body = split_title_body(_clean(text))
    refs = {StatuteRef(s, a, TITLE) for s, a in _title_refs(title)}
    refs |= {StatuteRef(s, a, BODY) for s, a in _body_refs(body)}
    return sorted(
        refs, key=lambda r: (section_sort_key(r.section), r.action, r.where_found)
    )

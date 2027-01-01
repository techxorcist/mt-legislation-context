"""Tests for the MCA statute-reference parser (pipeline.derive.statute_refs).

The inline texts reproduce extraction patterns observed in the 2025 corpus
(PDF line numbers, wrapped section numbers, strike/underline markup, page
furniture, table cells). ``test_handcheck_sample`` re-runs the hand-checked
validation sample (docs/VALIDATION-statute-refs.md) against the committed text.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline.derive.statute_refs import (
    AMEND,
    BODY,
    REPEAL,
    TITLE,
    StatuteRef,
    parse_statute_refs,
    section_sort_key,
    split_title_body,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HANDCHECK = _REPO_ROOT / "tests" / "fixtures" / "statute_refs" / "handcheck_20251.json"

ENACT = "\n\n- 15 BE IT ENACTED BY THE LEGISLATURE OF THE STATE OF MONTANA:\n\n"


def _triples(text: str | None, where: str | None = None) -> set[tuple[str, str]]:
    return {
        (r.section, r.action)
        for r in parse_statute_refs(text)
        if where is None or r.where_found == where
    }


@pytest.fixture
def introduced_bill() -> str:
    """An introduced-version bill as the extractor renders it: numbered lines,
    a title wrapped mid-section-number, two amended sections, a repealer."""
    return (
        "**** 69th Legislature 2025\n\nHB 100.1\n\n1\n\nHOUSE BILL NO. 100\n\n"
        "- 5 A BILL FOR AN ACT ENTITLED: “AN ACT GENERALLY REVISING PUBLIC RECORD LAWS;\n\n"
        "- 12 GOVERNMENT FAILS TO MEET THE RESPONSE DEADLINE; AMENDING SECTIONS 2-6-1006 AND 2-6-\n\n"
        "- 13 1009, MCA; REPEALING SECTIONS 14 47-1-120 AND 47-1-121, MCA; AND PROVIDING EFFECTIVE DATES.”\n\n"
        "- 14" + ENACT +
        "- 17 **Section 1.** Section 2-6-1006, MCA, is amended to read:\n\n"
        '- 18 " **2-6-1006. Public information requests -- fees.** (1) A person may request '
        "public information as provided in 2-6-1003.\"\n\n"
        "- 10 **Section 2.** Section 2-6-1009, MCA, is amended to read:\n\n"
        '- 11 " **2-6-1009. Written notice of denial.** (1) A public agency shall respond."\n\n'
        "- 19 <u>NEW SECTION.</u> **Section 3. Repealer.** The following sections of the "
        "Montana Code Annotated are 20 repealed: 21 47-1-120. Training program -- coordinator. "
        "22 47-1-121. Contracted services.\n\n"
        "- 24 <u>NEW SECTION.</u> **Section 4. Codification instruction.** [Section 5] is intended "
        "to be codified as an integral part of Title 2, chapter 6, part 10.\n\n"
        "- 26 - END -\n"
    )


def test_title_and_body_agree(introduced_bill):
    expected = {
        ("2-6-1006", AMEND), ("2-6-1009", AMEND),
        ("47-1-120", REPEAL), ("47-1-121", REPEAL),
    }
    assert _triples(introduced_bill, TITLE) == expected
    assert _triples(introduced_bill, BODY) == expected


def test_returns_sorted_refs_one_per_where_found(introduced_bill):
    refs = parse_statute_refs(introduced_bill)
    assert refs[0] == StatuteRef("2-6-1006", AMEND, BODY)
    assert refs[1] == StatuteRef("2-6-1006", AMEND, TITLE)
    assert [r.section for r in refs] == sorted(
        (r.section for r in refs), key=section_sort_key
    )
    assert len(refs) == len(set(refs)) == 8


def test_cited_sections_are_not_refs(introduced_bill):
    """2-6-1003 is only cross-referenced inside statute text."""
    assert "2-6-1003" not in {r.section for r in parse_statute_refs(introduced_bill)}


@pytest.mark.parametrize("text", [None, "", "   \n\n", "A JOINT RESOLUTION URGING CONGRESS TO ACT."])
def test_empty_or_reference_free_text(text):
    assert parse_statute_refs(text) == []


def test_bill_with_only_new_sections_has_no_refs():
    text = (
        "A BILL FOR AN ACT ENTITLED: “AN ACT CREATING A PROGRAM; AND PROVIDING AN EFFECTIVE DATE.”"
        + ENACT
        + "<u>NEW SECTION.</u> **Section 1. Program.** There is a program as defined in 2-15-102.\n\n"
        "<u>NEW SECTION.</u> **Section 2. Effective date.** [This act] is effective July 1, 2025.\n"
    )
    assert parse_statute_refs(text) == []


def test_singular_section_and_inline_line_number():
    text = "“AN ACT REVISING LAWS; REPEALING SECTION 11 39-51-703, MCA; AND PROVIDING EFFECTIVE DATES.”" + ENACT
    assert _triples(text) == {("39-51-703", REPEAL)}


def test_section_number_wrapped_with_inline_line_number():
    text = "AN ACT; AND AMENDING SECTIONS 2-6-1102, 2- 17 15-116, AND 2-15-401, MCA.”" + ENACT
    assert _triples(text) == {
        ("2-6-1102", AMEND), ("2-15-116", AMEND), ("2-15-401", AMEND),
    }


def test_wrap_that_lost_its_hyphen_is_not_guessed():
    """'2-6-' + line 14 + '1009' is sometimes extracted as '2-614 1009'. The
    section cannot be recovered from that, so nothing is emitted for it."""
    text = "AN ACT; AMENDING SECTIONS 2-6-1006 AND 2-614 1009, MCA.”" + ENACT
    assert _triples(text) == {("2-6-1006", AMEND)}


def test_range_emits_endpoints_only():
    text = "AN ACT; AMENDING SECTIONS 2-6-1501 THROUGH 2-6-1505 AND 2-6-1507, MCA.”" + ENACT
    assert _triples(text) == {
        ("2-6-1501", AMEND), ("2-6-1505", AMEND), ("2-6-1507", AMEND),
    }


def test_malformed_range_emits_what_is_stated():
    text = "AN ACT; AMENDING SECTIONS 2-6-1501 THROUGH , MCA; REPEALING SECTIONS THROUGH 3-1-101, MCA.”" + ENACT
    assert _triples(text) == {("2-6-1501", AMEND), ("3-1-101", REPEAL)}


def test_session_law_references_are_not_mca_sections():
    text = (
        "AN ACT; AMENDING SECTIONS 15-31-1002 AND 15-31-1003, MCA; AMENDING SECTION 12, "
        "CHAPTER 563, LAWS OF 2021, AND SECTION 10, CHAPTER 758, LAWS OF 2023; "
        "REPEALING SECTIONS 1 THROUGH 9, CHAPTER 509, LAWS OF 2021; AND PROVIDING AN EFFECTIVE DATE.”"
        + ENACT
        + "**Section 1.** Section 15-31-1002, MCA, is amended to read:\n\n"
        "**Section 2.** Section 15-31-1003, MCA, is amended to read:\n\n"
        "**Section 3.** Section 12, Chapter 563, Laws of 2021, is amended to read:\n\n"
        '" **Section 12. Termination.** [This act] terminates June 30, 2029."\n\n'
        "<u>NEW SECTION.</u> **Section 4. Repealer.** Sections 1, 2, 3, 4, 5, 6, 7, 8, and 9, "
        "Chapter 509, Laws of 2021, are repealed.\n"
    )
    expected = {("15-31-1002", AMEND), ("15-31-1003", AMEND)}
    assert _triples(text, TITLE) == expected
    assert _triples(text, BODY) == expected


def test_title_clause_without_mca_is_ignored():
    """A list that never closes with 'MCA' is not trusted as code sections."""
    text = "AN ACT; AMENDING SECTIONS 76-6-103 AND 76-6-104.”" + ENACT
    assert parse_statute_refs(text) == []


def test_sections_named_outside_an_amending_clause_are_ignored():
    text = (
        "AN ACT DIRECTING THE CODE COMMISSIONER TO STRIKE THAT REPORT FROM SECTION 5-11-222, MCA; "
        "AND AMENDING SECTION 2-6-1102, MCA.”" + ENACT
    )
    assert _triples(text) == {("2-6-1102", AMEND)}


def test_only_text_before_the_closing_mca_is_a_section_list():
    text = "AN ACT; AMENDING SECTION 2-1-101, MCA, TO CONFORM WITH 3-1-101; AND PROVIDING A DATE.”" + ENACT
    assert _triples(text) == {("2-1-101", AMEND)}


def test_chapter_letter_is_upper_cased():
    text = "AN ACT; AMENDING SECTION 30-9a-101, MCA.”" + ENACT + "**Section 1.** Section 30-9A-101, MCA, is amended to read:"
    assert parse_statute_refs(text) == [
        StatuteRef("30-9A-101", AMEND, BODY), StatuteRef("30-9A-101", AMEND, TITLE),
    ]


def test_struck_text_is_removed():
    """Amended versions strike what was removed; underlined text is live."""
    text = (
        "AN ACT; AMENDING ~~SECTIONS~~ <u>SECTION 50-1-119</u> ~~AND 53-6-149,~~ MCA; "
        "~~AND REPEALING SECTION 46-5-614, MCA~~ .”" + ENACT
        + "**Section 1.** Section 50-1-119, MCA, is amended to read:\n\n"
        "**~~Section 2.~~** ~~Section 53-6-149, MCA, is amended to read:~~\n\n"
        "**<u>SECTION 2.</u>** <u>SECTION 90-4-615, MCA, IS AMENDED TO READ:</u>\n"
    )
    assert _triples(text, TITLE) == {("50-1-119", AMEND)}
    assert _triples(text, BODY) == {("50-1-119", AMEND), ("90-4-615", AMEND)}


def test_section_number_cut_by_a_strike_boundary_is_dropped():
    """'76-2-30 ~~4,~~' and '8~~ 0-6-1106' are strike boundaries that landed
    inside a number. The remnant is not a trustworthy section number -- here
    '15-30-210' would be a valid-looking but wrong one."""
    text = (
        "AN ACT; AMENDING SECTIONS ~~7-14-4501,~~ 76-2-30 ~~4,~~ 15-30-210 ~~1,~~ "
        "~~80-6-1105, 8~~ 0-6-1106, AND 76-25-303, MCA.”" + ENACT
    )
    assert _triples(text) == {("76-25-303", AMEND)}


def test_keyword_with_struck_first_letter():
    text = "AN ACT REVISING LAWS; ~~AND A~~ MENDING SECTION 90-5-101, MCA; AND <u>PROVIDING A DATE.”</u>" + ENACT
    assert _triples(text) == {("90-5-101", AMEND)}


def test_repealer_across_page_break_and_missing_period():
    text = (
        "AN ACT.”" + ENACT
        + "- 28 <u>NEW SECTION.</u> **Section 3. Repealer.** The following sections of the Montana Code Annotated are\n\n\n\n"
        "_Authorized Print Version_ – HB 160\n\n- 4 -\n\n**** 69th Legislature 2025\n\nHB 160.1\n\n"
        "- 1 repealed: 2 7-1-121. Statewide uniformity -- exception to 7-1-111.\n\n"
        "- 3 41-3-115 Foster care review committee.\n\n"
        "- 5 <u>NEW SECTION.</u> **Section 4. Effective date.** [This act] is effective on passage, "
        "and 2-15-151. Is not repealed.\n"
    )
    assert _triples(text) == {("7-1-121", REPEAL), ("41-3-115", REPEAL)}


def test_amend_heading_split_by_table_cells():
    text = "AN ACT.”" + ENACT + "|16|**Sectio**|**n 10.**Section 87-5-806, MCA, is amended to read:|\n|17|\"**87-5-**|**806. Administration.**|\n"
    assert _triples(text) == {("87-5-806", AMEND)}


def test_title_repeated_after_the_body_is_not_read_as_body():
    """Enrolled bills print the title again at the end. Its prose ('... SECTION
    5-11-210, MCA, IS REPEALED OR STRICKEN ...') must not become a repeal."""
    text = (
        "AN ACT; AMENDING SECTION 5-11-222, MCA." + ENACT
        + "**Section 1.** Section 5-11-222, MCA, is amended to read:\n\n- END -\n\n"
        "AN ACT DIRECTING THE CODE COMMISSIONER THAT WHEREVER A REFERENCE TO SECTION 5-11-210, MCA, "
        "IS REPEALED OR STRICKEN, THE CODE COMMISSIONER SHALL STRIKE IT; AMENDING SECTION 5-11-222, MCA.\n"
    )
    assert _triples(text, BODY) == {("5-11-222", AMEND)}
    assert _triples(text, TITLE) == {("5-11-222", AMEND)}


def test_amend_heading_needs_its_bill_section_number():
    text = "AN ACT.”" + ENACT + "The court noted that Section 2-1-101, MCA, is amended to read differently.\n"
    assert parse_statute_refs(text) == []


def test_text_without_enacting_clause_is_read_as_body_only():
    text = "AN ACT; AMENDING SECTION 2-1-101, MCA.\n\n**Section 1.** Section 3-1-101, MCA, is amended to read:\n"
    assert parse_statute_refs(text) == [StatuteRef("3-1-101", AMEND, BODY)]


def test_split_title_body():
    assert split_title_body("TITLE" + ENACT + "BODY")[0] == "TITLE\n\n- 15 "
    assert split_title_body("no enacting clause") == ("", "no enacting clause")
    assert split_title_body("") == ("", "")


def test_section_sort_key_orders_numerically():
    sections = ["10-1-101", "2-6-1006", "2-15-116", "30-9A-101", "30-9-101", "2-6-101"]
    assert sorted(sections, key=section_sort_key) == [
        "2-6-101", "2-6-1006", "2-15-116", "10-1-101", "30-9-101", "30-9A-101",
    ]


def _handcheck_cases() -> list[dict]:
    return json.loads(_HANDCHECK.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "case", _handcheck_cases(), ids=lambda c: f"{c['bill_key']} v{c['version_label']}"
)
def test_handcheck_sample(case):
    """The parser reproduces every hand-recorded (section, action) of the
    validation sample, and nothing else."""
    path = _REPO_ROOT / "data" / case["text_path"]
    if not path.exists():
        pytest.skip(f"{case['text_path']} not present")
    expected = {(s, AMEND) for s in case["amend"]} | {(s, REPEAL) for s in case["repeal"]}
    assert _triples(path.read_text(encoding="utf-8")) == expected

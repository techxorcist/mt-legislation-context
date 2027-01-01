"""Tests for pipeline.text.extract — PDF->markdown with a real (in-test) PDF."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from pipeline.text.extract import SUSPECT_CHARS_PER_PAGE, extract_markdown


def _make_pdf(path: Path, text: str) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    if text:
        # Wrap into a textbox so long strings actually render on the page.
        page.insert_textbox(pymupdf.Rect(36, 36, 560, 760), text, fontsize=11)
    doc.save(str(path))
    doc.close()


def test_extract_normal_pdf_yields_text(tmp_path: Path) -> None:
    body = ("An act appropriating money to the department of transportation. " * 40)
    pdf = tmp_path / "normal.pdf"
    _make_pdf(pdf, body)

    result = extract_markdown(pdf)

    assert result.pages == 1
    assert result.chars > 0
    assert "appropriating" in result.markdown
    assert result.suspect is False
    # Normalized: single trailing newline, no trailing spaces on any line.
    assert result.markdown.endswith("\n")
    assert not result.markdown.endswith("\n\n")
    assert all(line == line.rstrip() for line in result.markdown.splitlines())


def test_extract_near_empty_pdf_is_suspect(tmp_path: Path) -> None:
    pdf = tmp_path / "scan.pdf"
    _make_pdf(pdf, "")  # a blank page ~ an unreadable scan

    result = extract_markdown(pdf)

    assert result.pages == 1
    assert result.chars < SUSPECT_CHARS_PER_PAGE
    assert result.suspect is True


def test_chars_counted_matches_markdown_length(tmp_path: Path) -> None:
    pdf = tmp_path / "x.pdf"
    _make_pdf(pdf, "Short bill text here. " * 30)
    result = extract_markdown(pdf)
    assert result.chars == len(result.markdown)

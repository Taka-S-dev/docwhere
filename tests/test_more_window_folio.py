"""Printed page numbers: from the PDF's own labels, from the numbers in its margins, or none."""

from __future__ import annotations

import json
import random

import pymupdf
import pytest

from docwhere import folio
from docwhere.folio import offset_of, page_label, printed, printed_offset


def _pages(count: int, footer=None) -> pymupdf.Document:
    doc = pymupdf.open()
    for i in range(1, count + 1):
        page = doc.new_page()
        page.insert_text((72, 100), f"bread recipe step {i}")
        if footer is not None and (text := footer(i)) is not None:
            page.insert_text((500, 820), str(text))
    return doc


def test_a_short_document_has_no_printed_numbers_worth_reading():
    assert printed_offset(_pages(3, footer=lambda i: i + 10)) is None


def test_labels_that_start_the_count_elsewhere_give_the_offset():
    doc = _pages(10)
    doc.set_page_labels([{"startpage": 0, "prefix": "", "style": "D", "firstpagenum": 3}])
    assert printed_offset(doc) == -2
    assert printed(-2, 5) == 7 and page_label(5, printed(-2, 5)) == "p.5（印刷 7）"


def test_labels_that_are_not_plain_numbers_are_passed_over_for_the_margins():
    doc = _pages(30, footer=lambda i: i - 4 if i > 4 else None)
    doc.set_page_labels([{"startpage": 0, "prefix": "", "style": "r", "firstpagenum": 1},
                         {"startpage": 4, "prefix": "", "style": "D", "firstpagenum": 1}])
    assert printed_offset(doc) == 4


def test_labels_that_disagree_through_the_document_are_not_trusted():
    doc = _pages(30)
    doc.set_page_labels([{"startpage": 0, "prefix": "", "style": "D", "firstpagenum": 5},
                         {"startpage": 20, "prefix": "", "style": "D", "firstpagenum": 1}])
    assert printed_offset(doc) is None


def test_labels_that_cannot_be_read_are_passed_over(monkeypatch):
    doc = _pages(30, footer=lambda i: i - 2 if i > 2 else None)

    def broken():
        raise RuntimeError("damaged label tree")

    monkeypatch.setattr(doc, "get_page_labels", broken)
    assert printed_offset(doc) == 2


def test_numbers_in_the_margins_that_do_not_agree_give_no_offset():
    rng = random.Random(7)
    assert printed_offset(_pages(40, footer=lambda i: rng.randint(1, 40))) is None


def test_numbers_in_the_body_of_the_page_do_not_count():
    doc = pymupdf.open()
    for i in range(1, 31):
        doc.new_page().insert_text((72, 400), f"see page {i - 3}")  # mid-page, not a folio
    assert printed_offset(doc) is None


def test_numbers_that_would_mean_an_implausible_offset_are_ignored():
    assert printed_offset(_pages(40, footer=lambda i: i + 500)) is None  # printed past the end
    assert printed_offset(_pages(40, footer=lambda i: 1)) is None  # the same number on every page


def test_a_folio_in_the_top_margin_counts_too():
    doc = pymupdf.open()
    for i in range(1, 31):
        page = doc.new_page()
        page.insert_text((72, 400), "dough")
        if i > 3:
            page.insert_text((500, 30), f"{i - 3}")
    assert printed_offset(doc) == 3


def test_printed_numbers_before_the_first_are_none():
    assert printed(2, 1) is None and printed(2, 2) is None and printed(2, 3) == 1
    assert printed(0, 5) is None and page_label(5, None) == "p.5"


def test_an_unreadable_pdf_has_no_offset_and_is_read_again_later(tmp_path):
    pdf = tmp_path / "broken.pdf"
    pdf.write_bytes(b"%PDF-1.7 not really")
    cache = tmp_path / "folios.json"
    assert offset_of(pdf, cache) is None
    assert not cache.exists()  # not kept: it may only be half written for now
    assert not any(key[0].endswith("broken.pdf") for key in folio._OFFSETS)


def test_a_cache_that_cannot_be_written_or_holds_nonsense_is_passed_over(tmp_path):
    pdf = tmp_path / "manual.pdf"
    _pages(30, footer=lambda i: i - 2 if i > 2 else None).save(pdf)
    unwritable = tmp_path / "no-such-folder" / "folios.json"
    assert offset_of(pdf, unwritable) == 2 and not unwritable.exists()
    folio._OFFSETS.clear()
    odd = tmp_path / "folios.json"
    odd.write_text(json.dumps(["not", "a", "mapping"]), encoding="utf-8")
    assert offset_of(pdf, odd) == 2
    saved = json.loads(odd.read_text(encoding="utf-8"))
    assert list(saved.values())[0][2] == 2


def test_the_cache_keeps_other_files_written_meanwhile(tmp_path):
    a, b = tmp_path / "a.pdf", tmp_path / "b.pdf"
    _pages(30, footer=lambda i: i - 2 if i > 2 else None).save(a)
    _pages(30, footer=lambda i: i - 5 if i > 5 else None).save(b)
    cache = tmp_path / "folios.json"
    folio._OFFSETS.clear()
    assert offset_of(a, cache) == 2 and offset_of(b, cache) == 5
    assert sorted(v[2] for v in json.loads(cache.read_text(encoding="utf-8")).values()) == [2, 5]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("front", [1, 12])
def test_offsets_are_read_from_footers_at_either_end_of_the_plausible_range(front):
    assert printed_offset(_pages(60, footer=lambda i: i - front if i > front else None)) == front

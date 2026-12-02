"""Reading-view pieces that must hold up when a file moved, changed or will not open."""

from __future__ import annotations

import pymupdf
import pytest

from docwhere import viewer


def _pdf(path, text="Knead the dough for ten minutes"):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), text)
    doc.save(path)
    doc.close()
    return path


def test_the_size_of_a_drawn_page_is_read_from_its_jpeg(tmp_path):
    data = viewer.render_page(str(_pdf(tmp_path / "a.pdf")), 1, [], 72, "jpeg")
    with pymupdf.open(tmp_path / "a.pdf") as doc:
        rect = doc[0].rect
    assert viewer._jpeg_size(data) == (round(rect.width), round(rect.height))


@pytest.mark.parametrize("data", [b"", b"\xff\xd8", b"\x89PNG\r\n\x1a\n" + b"\x00" * 40, b"\xff\xd8" + b"\xff" * 30,
                                  b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 4])
def test_a_picture_that_is_not_a_whole_jpeg_has_no_size(data):
    assert viewer._jpeg_size(data) == (0, 0)


def test_why_a_hit_shows_text_only_is_said_in_each_case():
    reason = viewer._text_only_reason
    word = {"path": r"C:\a\手順.docx"}
    assert "PDF にできなかった" in reason(word, set(), {}, set())
    assert reason({"path": r"C:\a\notes.md"}, set(), {}, set()) == ""
    pdf = {"path": r"C:\a\m.pdf", "pdf": r"C:\a\m.pdf"}
    assert "読めませんでした" in reason(pdf, {3}, {}, {(pdf["pdf"], 3)})
    assert f"{viewer.MAX_PAGE_IMAGES} 枚まで" in reason(pdf, {3, 4}, {(pdf["pdf"], 3): None}, set())
    assert "今の PDF にありません" in reason(pdf, {3}, {(pdf["pdf"], 3): None}, set())
    assert reason(pdf, set(), {}, set()) == ""


def test_a_band_says_how_many_pages_are_text_only():
    assert viewer._undrawn_html(0) == ""
    assert "残りの 3 ページ" in viewer._undrawn_html(3)


def test_a_closeup_of_a_file_that_is_gone_or_broken_is_none(tmp_path):
    hit = {"pdf": str(tmp_path / "gone.pdf"), "terms": []}
    assert viewer._closeup(hit, 1, "dough") == {}
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF nothing")
    assert viewer._closeup({"pdf": str(broken), "terms": []}, 1, "dough") == {}
    pdf = _pdf(tmp_path / "a.pdf")
    assert viewer._closeup({"pdf": str(pdf), "terms": []}, 2, "dough") == {}  # past the last page
    shot = viewer._closeup({"pdf": str(pdf), "terms": []}, 1, "KNEAD THE DOUGH")
    assert shot["count"] == 1 and all(0 <= v <= 1 for v in shot["rect"]) and shot["image"].startswith("data:image/jpeg")


def test_a_closeup_is_refused_for_a_quote_not_on_the_page(tmp_path):
    pdf = _pdf(tmp_path / "a.pdf")
    with pytest.raises(LookupError):
        viewer.render_page(str(pdf), 1, [], 72, closeup=True, quotes=["rye bread"])
    with pymupdf.open(pdf) as doc, pytest.raises(LookupError):
        viewer.render_page(str(pdf), 2, [], 72, source=doc)


def test_a_figure_named_on_a_file_that_will_not_open_is_reported_missing(tmp_path):
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF nothing")
    hit = {"n": 1, "path": str(broken), "pdf": str(broken), "anchor": {"page": 1}, "crumb": "", "title": "x", "terms": []}
    for spec in ("p.1#1", "図1 生地の流れ"):
        ev = viewer._locate_figure(spec, [hit], {str(broken): hit})
        assert ev["hit"] is None and ev["kind"] == "figure"


def test_a_sheet_that_will_not_open_shows_no_table(tmp_path):
    book = tmp_path / "原価.xlsx"
    book.write_bytes(b"not a workbook")
    hit = {"n": 1, "path": str(book), "terms": []}
    assert viewer._sheet_table(hit, {("S", 2)}, {}, [], 1) == ""


def test_a_sheet_named_in_the_evidence_but_gone_from_the_book_is_skipped(tmp_path):
    from openpyxl import Workbook

    book = tmp_path / "原価.xlsx"
    wb = Workbook()
    wb.active.title = "今年"
    wb.active.append(["食パン", 120])
    wb.save(book)
    hit = {"n": 1, "path": str(book), "terms": []}
    assert viewer._sheet_table(hit, {("去年", 1)}, {}, [], 1) == ""
    assert "食パン" in viewer._sheet_table(hit, {("今年", 1), ("去年", 1)}, {}, [], 1)

"""PDF outlines that are odd in the ways real ones are, and pages the layout reader has to put
back together."""

from __future__ import annotations

from pathlib import Path

import pytest

from docwhere.extractors import COUNT_PICTURES_ENV, extract, notes, pictures
from docwhere.extractors.pdf import _edge_text, _level


def _pages(path: Path, texts: list[str], toc: list | None = None) -> Path:
    import pymupdf

    doc = pymupdf.open()
    for text in texts:
        page = doc.new_page()
        if text:
            page.insert_text((72, 300), text)
    if toc:
        doc.set_toc(toc)
    doc.save(path)
    return path


def test_bookmarks_without_a_page_or_a_title_are_ignored(tmp_path):
    path = _pages(tmp_path / "toc.pdf", ["front matter", "chapter one text", "same page", "deep page", "after"],
                  [[1, "Ch1", 2], [1, "Ch1b", 2], [2, "Deep", 4], [1, "  ", 5], [1, "NoDest", -1]])
    chunks = extract(path)
    assert [(c.title, c.crumb, c.anchors) for c in chunks] == [
        ("", "", [{"page": 1}]),  # before the first bookmark
        ("Ch1 / Ch1b", "Ch1b", [{"page": 2}]),  # two bookmarks start on one page: both searchable
        ("Ch1b", "Ch1b", [{"page": 3}]),
        ("Deep", "Ch1b > Deep", [{"page": 4}]),
        ("Deep", "Ch1b > Deep", [{"page": 5}]),  # the blank-titled bookmark changes nothing
    ]


def test_an_outline_of_only_unusable_bookmarks_is_read_by_layout(tmp_path):
    path = _pages(tmp_path / "bad.pdf", ["plain body text"], [[1, "nowhere", -1]])
    [chunk] = extract(path)
    assert chunk.lines == ["plain body text"] and chunk.title == ""


def test_a_blank_page_in_a_bookmarked_pdf_is_skipped_and_not_noted(tmp_path):
    path = _pages(tmp_path / "gap.pdf", ["one", "", "three"], [[1, "A", 1]])
    chunks = extract(path)
    assert [c.anchors for c in chunks] == [[{"page": 1}], [{"page": 3}]]
    assert notes() == []  # a blank page holds no picture: nothing there to miss


def test_a_running_header_and_page_number_are_left_out_of_each_page(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    for i in range(1, 5):
        page = doc.new_page()
        page.insert_text((72, 40), "Bakery Manual")
        page.insert_text((72, 300), f"body of page {i}")
        page.insert_text((300, 820), str(i))
    doc.set_toc([[1, "Intro", 1]])
    doc.save(tmp_path / "run.pdf")
    assert [c.lines for c in extract(tmp_path / "run.pdf")] == [[f"body of page {i}"] for i in range(1, 5)]


def test_a_page_holding_only_its_running_header_keeps_it(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    for i in range(4):
        page = doc.new_page()
        page.insert_text((72, 40), "Bakery Manual")
        if i != 2:
            page.insert_text((72, 300), f"body {i}")
    doc.set_toc([[1, "Intro", 1]])
    doc.save(tmp_path / "only.pdf")
    assert extract(tmp_path / "only.pdf")[2].lines == ["Bakery Manual"]


def test_a_japanese_sentence_wrapped_over_lines_is_one_line(tmp_path):
    import pymupdf

    sentence = "生地は室温で一時間ほど発酵させてから、二つに分けて丸め直し、さらに三十分休ませます。"
    doc = pymupdf.open()
    doc.new_page().insert_textbox(pymupdf.Rect(72, 100, 250, 300), sentence, fontname="japan", fontsize=11)
    doc.set_toc([[1, "発酵", 1]])
    doc.save(tmp_path / "wrap.pdf")
    [chunk] = extract(tmp_path / "wrap.pdf")
    assert chunk.lines == [sentence]


def test_without_bookmarks_chapters_numbers_sizes_and_bold_make_headings(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    for y, text, font, size in [(80, "第1章 材料", "japan", 18), (120, "小麦粉を用意する。", "japan", 11),
                                (160, "1.2 計量", "japan", 14), (200, "はかりで量る。", "japan", 11),
                                (240, "Bold note", "hebo", 11), (280, "plain words here", "helv", 11),
                                (300, "plain words again", "helv", 11)]:
        page.insert_text((72, y), text, fontname=font, fontsize=size)
    doc.save(tmp_path / "layout.pdf")
    chunks = extract(tmp_path / "layout.pdf")
    assert [c.crumb for c in chunks] == ["第1章 材料", "第1章 材料 > 1.2 計量", "第1章 材料 > 1.2 計量 > Bold note"]
    assert chunks[0].lines == ["第1章 材料", "小麦粉を用意する。"]
    assert chunks[-1].lines == ["Bold note", "plain words here", "plain words again"]


def test_a_line_repeated_on_most_pages_is_not_taken_for_a_heading(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    for i in range(4):
        page = doc.new_page()
        page.insert_text((72, 40), "CONFIDENTIAL", fontsize=20)
        page.insert_text((72, 300), f"text of page {i}", fontsize=11)
    doc.save(tmp_path / "rep.pdf")
    chunks = extract(tmp_path / "rep.pdf")
    assert all(c.title != "CONFIDENTIAL" for c in chunks)


@pytest.mark.parametrize("text, size, sizes, level", [
    ("第3章 焼成", 12.0, [], 1),
    ("第2節 予熱", 12.0, [], 2),
    ("2.1.4 温度", 12.0, [], 3),
    ("2.1.4.5.6 深い", 12.0, [], 3),
    ("材料", 16.0, [18.0, 16.0], 2),
    ("材料", 13.0, [18.0, 16.0], 3),
])
def test_a_headings_level_comes_from_its_chapter_its_number_or_its_size(text, size, sizes, level):
    assert _level(text, size, sizes) == level


@pytest.mark.parametrize("text, folio, kept", [
    ("Bakery Manual 12", "12", "Bakery Manual"),
    ("12", "12", ""),
    ("12 Bakery Manual", "12", "Bakery Manual"),
    ("Version 2.12", "12", "Version 2.12"),  # a number's tail, not the page number
    ("Item 112", "12", "Item 112"),
    ("Bakery Manual", "", "Bakery Manual"),
])
def test_the_page_number_is_taken_off_a_header_line_only_when_it_stands_apart(text, folio, kept):
    assert _edge_text(text, folio) == kept


def test_pictures_are_not_counted_when_the_count_is_turned_off(tmp_path, monkeypatch):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "see the figure")
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 200), False)
    pix.clear_with(90)
    page.insert_image(pymupdf.Rect(72, 100, 500, 400), pixmap=pix)
    doc.save(tmp_path / "fig.pdf")
    extract(tmp_path / "fig.pdf")
    assert pictures() == {1: (1, pytest.approx(0.24, abs=0.02))}
    monkeypatch.setenv(COUNT_PICTURES_ENV, "0")
    extract(tmp_path / "fig.pdf")
    assert pictures() == {}


def test_many_scanned_pages_are_named_up_to_ten_and_counted(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "the only text page")
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 50, 50), False)
    pix.clear_with(30)
    for _ in range(12):
        doc.new_page().insert_image(pymupdf.Rect(0, 0, 595, 842), pixmap=pix)
    doc.save(tmp_path / "scans.pdf")
    extract(tmp_path / "scans.pdf")
    [note] = notes()
    assert note.startswith("12 of 13 pages are pictures")
    assert "p.2, " in note and "p.11" in note and "and 2 more" in note

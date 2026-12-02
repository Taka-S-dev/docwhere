"""Files that are empty, cut short, password protected or not what their name says: each is
recorded as unreadable with a reason, and never stops the other files from being read."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from docwhere import extractors
from docwhere.extractors import NeedsApplication, set_worker
from docwhere.extractors import legacy as legacy_module
from docwhere.index import Index, _extract_job
from docwhere.search import search

MODERN = (".pdf", ".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm")


def _pdf(path: Path, text: str = "bread dough rises overnight", **save) -> None:
    import pymupdf

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), text)
    doc.save(path, **save)


def _docx(path: Path) -> None:
    from docx import Document

    doc = Document()
    doc.add_paragraph("flour, water and salt")
    doc.save(path)


def _xlsx(path: Path) -> None:
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["材料", "分量"])
    wb.active.append(["強力粉", "250g"])
    wb.save(path)


def _pptx(path: Path) -> None:
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "焼き方"
    prs.save(path)


@pytest.fixture
def pooled():
    """Read as a pooled worker reads: no Office application may be started."""
    set_worker("pooled")
    yield
    set_worker(None)


@pytest.mark.parametrize("ext", MODERN)
def test_an_empty_office_or_pdf_file_is_unreadable_with_a_reason(tmp_path, ext):
    path = tmp_path / f"empty{ext}"
    path.write_bytes(b"")
    chunks, error, digest, note, drawn = _extract_job(str(path))
    assert chunks == []
    assert error and ":" in error  # "Kind: what went wrong"
    assert digest is not None  # the empty content is still hashed, so an unchanged file is not retried


@pytest.mark.parametrize("ext", MODERN)
def test_a_file_of_random_bytes_under_an_office_or_pdf_name_is_unreadable(tmp_path, ext):
    path = tmp_path / f"junk{ext}"
    path.write_bytes(b"not a document \x00\x01\x02\xff" * 40)
    chunks, error, *_ = _extract_job(str(path))
    assert chunks == [] and error


@pytest.mark.parametrize("make, ext", [(_docx, ".docx"), (_xlsx, ".xlsx"), (_pptx, ".pptx"), (_pdf, ".pdf")])
def test_a_file_cut_off_half_way_is_unreadable_not_fatal(tmp_path, make, ext):
    whole = tmp_path / f"whole{ext}"
    make(whole)
    cut = tmp_path / f"cut{ext}"
    data = whole.read_bytes()
    cut.write_bytes(data[: len(data) // 2])
    chunks, error, *_ = _extract_job(str(cut))
    assert chunks == [] and error


@pytest.mark.parametrize("ext", [".docx", ".xlsx", ".pptx"])
def test_a_zip_that_is_not_an_office_package_is_unreadable(tmp_path, ext):
    path = tmp_path / f"other{ext}"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("recipe.txt", "knead for ten minutes")
    chunks, error, *_ = _extract_job(str(path))
    assert chunks == [] and "Content_Types" in error


def test_a_pdf_that_asks_for_a_password_is_said_to_be_protected(tmp_path):
    import pymupdf

    path = tmp_path / "locked.pdf"
    _pdf(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="crust", owner_pw="crumb")
    chunks, error, *_ = _extract_job(str(path))
    assert chunks == [] and error == "ValueError: password protected"


def test_a_pdf_locked_only_against_editing_is_read(tmp_path):
    import pymupdf

    path = tmp_path / "print-only.pdf"
    _pdf(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="crumb", user_pw="")
    chunks, error, *_ = _extract_job(str(path))
    assert error is None
    assert chunks[0].lines == ["bread dough rises overnight"]


def test_a_pdf_of_blank_pages_is_said_to_have_no_text_layer(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    doc.new_page()
    doc.new_page()
    doc.save(tmp_path / "blank.pdf")
    chunks, error, *_ = _extract_job(str(tmp_path / "blank.pdf"))
    assert chunks == [] and "no text layer" in error


def test_a_pdf_of_a_scanned_picture_only_is_said_to_need_ocr(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 100), False)
    pix.clear_with(180)
    page.insert_image(pymupdf.Rect(50, 50, 450, 250), pixmap=pix)
    doc.save(tmp_path / "scan.pdf")
    chunks, error, *_ = _extract_job(str(tmp_path / "scan.pdf"))
    assert chunks == [] and "OCR" in error


def test_a_file_that_vanishes_before_it_is_read_is_an_os_error(tmp_path):
    chunks, error, digest, *_ = _extract_job(str(tmp_path / "gone.docx"))
    assert chunks == [] and error.startswith("FileNotFoundError") and digest is None


def test_an_unchanged_file_is_not_read_again_by_its_hash(tmp_path, monkeypatch):
    path = tmp_path / "same.txt"
    path.write_text("knead", encoding="utf-8")
    _, _, digest, *_ = _extract_job(str(path))
    monkeypatch.setattr(extractors, "_REGISTRY", {})  # any read now would fail
    assert _extract_job(str(path), digest) == (None, None, digest, None, None)


@pytest.mark.parametrize("ext", [".doc", ".ppt", ".xls"])
def test_a_damaged_legacy_file_in_a_pooled_reader_is_handed_on_to_office(tmp_path, monkeypatch, pooled, ext):
    monkeypatch.setenv(extractors.DOC_READER_ENV, "fast")
    path = tmp_path / f"junk{ext}"
    path.write_bytes(b"\xd0\xcf\x11\xe0 not really a compound file" * 20)
    with pytest.raises(NeedsApplication):
        _extract_job(str(path))


@pytest.mark.parametrize("ext, through", [(".doc", "doc_through_word"), (".ppt", "ppt_through_powerpoint"),
                                          (".xls", "_xls_through_excel")])
def test_a_damaged_legacy_file_in_the_office_reader_goes_to_the_application(tmp_path, monkeypatch, ext, through):
    monkeypatch.setenv(extractors.DOC_READER_ENV, "fast")
    set_worker("serial")
    try:
        asked = []
        monkeypatch.setattr(legacy_module, through, lambda p: asked.append(p) or [])
        path = tmp_path / f"junk{ext}"
        path.write_bytes(b"garbage" * 30)
        assert extractors.extract(path) == []
        assert asked == [path]
    finally:
        set_worker(None)


def test_an_xls_said_to_be_encrypted_is_refused_without_starting_excel(tmp_path, monkeypatch):
    import xlrd

    def encrypted(*a, **k):
        raise xlrd.XLRDError("Workbook is encrypted")

    monkeypatch.setattr(xlrd, "open_workbook", encrypted)
    monkeypatch.setattr(legacy_module, "_xls_through_excel", lambda p: pytest.fail("Excel was started"))
    (tmp_path / "locked.xls").write_bytes(b"x")
    with pytest.raises(ValueError, match="password-protected"):
        extractors.extract(tmp_path / "locked.xls")


def test_a_folder_of_broken_files_records_each_and_reads_the_good_one(tmp_path):
    root = tmp_path / "レシピ 集"
    root.mkdir()
    (root / "empty.pdf").write_bytes(b"")
    (root / "junk.docx").write_bytes(b"PK\x03\x04 broken zip")
    (root / "junk.xlsx").write_bytes(b"")
    (root / "junk.pptx").write_bytes(b"\x00" * 64)
    _pdf(root / "locked.pdf", encryption=4, user_pw="a", owner_pw="b")  # 4: AES-256
    (root / "ok.md").write_text("# 発酵\n生地を一晩寝かせる\n", encoding="utf-8")
    index = Index(tmp_path / "index.db")
    try:
        stats = index.sync(root, workers=1)
        assert (stats.files, stats.updated, stats.failed) == (6, 6, 5)
        errors = dict((Path(p).name, e) for p, e in index.errors([root]))
        assert set(errors) == {"empty.pdf", "junk.docx", "junk.xlsx", "junk.pptx", "locked.pdf"}
        assert "password protected" in errors["locked.pdf"]
        assert [Path(h.path).name for h in search(index, [root], ["一晩"])] == ["ok.md"]
        # unchanged and still unreadable: not read again on the next sync
        assert index.sync(root, workers=1).updated == 0
    finally:
        index.close()

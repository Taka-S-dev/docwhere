"""What the reading page may ask of Python through the window's bridge, and what it may not."""

from __future__ import annotations

import inspect
import io
import json
import logging
import os
import sys
import types
from pathlib import Path

import pymupdf
import pytest

from docwhere import window
from docwhere.index import Index
from docwhere.settings import load_settings, save_settings


def _trusted(db: Path) -> window.Api:
    api = window.Api(db)
    api._trusted = True  # as while a signed docwhere page is showing
    return api


def _pdf(path: Path, pages: int = 3, toc: list | None = None) -> Path:
    doc = pymupdf.open()
    for i in range(1, pages + 1):
        doc.new_page().insert_text((72, 72), f"page {i} bread dough")
    if toc:
        doc.set_toc(toc)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    doc.close()
    return path


@pytest.fixture
def exported(tmp_path):
    """An index path and its renditions folder: PDFs docwhere exported may be read without
    being in the index, so no indexing is needed for them."""
    db = tmp_path / "index.db"
    folder = tmp_path / "renditions"
    folder.mkdir()
    return db, folder


@pytest.fixture
def indexed(docs, tmp_path):
    db = tmp_path / "idx" / "index.db"
    index = Index(db)
    index.sync(docs, workers=1)
    index.close()
    return db, docs


# ---- every method is guarded ------------------------------------------------------------------


def _public_methods():
    return sorted(name for name, member in inspect.getmembers(window.Api, inspect.isfunction) if not name.startswith("_"))


def test_every_method_the_page_can_reach_checks_that_a_signed_page_is_showing():
    for name in _public_methods():
        assert hasattr(getattr(window.Api, name), "__wrapped__"), f"{name} is reachable without the signature check"


CALLS = {
    "page": ("x.pdf", 1, [], []),
    "questions": ("20260101-000000.html",),
    "remember_scroll": ("20260101-000000.html", 10),
    "search_in_window": ("発酵",),
    "keep_question": ("20260101-000000.html", True),
    "forget_question": ("20260101-000000.html",),
    "page_text": ("x.pdf", 1),
    "copy_page": ("x.pdf", 1, [], [], None, "", [], None),
    "copy_options": (),
    "save_copy_options": ({"copy_caption": False},),
    "zoom": (),
    "save_zoom": ("fit", 2.0),
    "toc": ("x.pdf",),
    "links": ("x.pdf", 1),
    "open": ('{"path": "x.pdf"}',),
    "reveal": ("x.pdf",),
    "open_url": ("https://wiki.example.com/x",),
    "copy": ("text",),
    "settings": (),
    "preset": ("SumatraPDF.exe",),
    "choose_program": (),
    "save_settings": ({"title": "hijacked", "viewer": "browser"},),
    "try_pdf": ("", "", "x.pdf", 1),
    "pin": (True,),
    "pinned": (),
    "has_page": ("20260101-000000.html",),
    "changed_files": ([["x.pdf", 1.0]],),
}


def test_the_list_of_refused_calls_covers_every_method():
    assert sorted(CALLS) == _public_methods()


@pytest.mark.parametrize("name", sorted(CALLS))
def test_an_unsigned_page_gets_nothing_from_any_method_and_changes_nothing(name, tmp_path, monkeypatch, caplog):
    db = tmp_path / "index.db"
    monkeypatch.setattr(window, "_set_topmost", lambda on: pytest.fail("the window was changed"))
    monkeypatch.setattr(window, "_set_window_title", lambda text: pytest.fail("the title was changed"))
    stranger = window.Api(db)
    with caplog.at_level(logging.WARNING, logger="docwhere.window"), pytest.raises(PermissionError):
        getattr(stranger, name)(*CALLS[name])
    assert not (tmp_path / "settings.json").exists() and stranger._scroll == {} and not stranger._pinned
    assert any(name in r.getMessage() and "refused" in r.getMessage() for r in caplog.records)


def test_a_failing_or_slow_call_is_logged_for_diagnosis(tmp_path, monkeypatch, caplog):
    api = _trusted(tmp_path / "index.db")
    with caplog.at_level(logging.INFO, logger="docwhere.window"):
        with pytest.raises(ValueError):
            api.remember_scroll("20260101-000000.html", "not a number")
        assert any("remember_scroll failed" in r.getMessage() for r in caplog.records)
        monkeypatch.setattr(window, "SLOW_CALL", -1.0)  # every call counts as slow
        api.pinned()
    assert any("pinned took" in r.getMessage() for r in caplog.records)


# ---- zoom, pin, scroll, history ---------------------------------------------------------------


@pytest.mark.parametrize("saved, shown", [
    ({"mode": "huge", "scale": "big"}, {"mode": "width", "scale": 1.0}),
    ({"mode": "fit", "scale": None}, {"mode": "fit", "scale": 1.0}),
    ({"mode": "fit", "scale": 0.01}, {"mode": "fit", "scale": window.MIN_ZOOM}),
    ({"scale": 1e9}, {"mode": "width", "scale": window.MAX_ZOOM}),
    ("fit", {"mode": "width", "scale": 1.0}),  # not even a mapping: a hand-edited settings file
    (["fit", 2], {"mode": "width", "scale": 1.0}),
])
def test_a_damaged_saved_zoom_falls_back_to_a_usable_one(tmp_path, saved, shown):
    db = tmp_path / "index.db"
    save_settings(db, zoom=saved)
    assert _trusted(db).zoom() == shown


def test_a_zoom_below_the_smallest_is_saved_as_the_smallest(tmp_path):
    db = tmp_path / "index.db"
    assert _trusted(db).save_zoom("width", 0.0) == {"mode": "width", "scale": window.MIN_ZOOM}
    assert load_settings(db)["zoom"] == {"mode": "width", "scale": window.MIN_ZOOM}


def test_keeping_the_window_on_top_is_applied_and_remembered(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    applied = []
    monkeypatch.setattr(window, "_set_topmost", applied.append)
    api = _trusted(db)
    assert api.pinned() is False
    assert api.pin(1) is True and api.pinned() is True
    assert load_settings(db)["pinned"] is True
    assert api.pin("") is False and load_settings(db)["pinned"] is False
    assert applied == [True, False]


def test_scroll_positions_are_kept_for_history_pages_only_and_never_negative(tmp_path):
    api = _trusted(tmp_path / "index.db")
    api.remember_scroll("20260101-000000.html", -50)
    assert api.questions("20260101-000000.html")["scroll"] == 0.0
    for bad in ("index.html", "evil.html", "20260101.htm", "C:\\x\\20260101.html", "2026/01.html"):
        api.remember_scroll(bad, 5)
    assert list(api._scroll) == ["20260101-000000.html"]
    assert api.questions("20269999-000000.html")["scroll"] == 0  # never scrolled: the top


def test_only_the_latest_two_hundred_scroll_positions_are_kept(tmp_path):
    api = _trusted(tmp_path / "index.db")
    for i in range(205):
        api.remember_scroll(f"{i}.html", i)
    assert len(api._scroll) == 200
    assert "0.html" not in api._scroll and "4.html" not in api._scroll and api._scroll["204.html"] == 204


def test_the_questions_around_a_page_come_with_where_it_was_left(tmp_path):
    db = tmp_path / "index.db"
    views = tmp_path / "views"
    views.mkdir()
    names = ["20260103-000000.html", "20260102-000000.html", "20260101-000000.html"]
    for name in names:
        (views / name).write_text("x", encoding="utf-8")
    (views / "history.json").write_text(json.dumps([{"file": n, "title": f"パンの質問 {i}"} for i, n in enumerate(names)]),
                                        encoding="utf-8")
    api = _trusted(db)
    api.remember_scroll(names[1], 300)
    assert api.questions(names[1]) == {"older": {"file": names[2], "title": "パンの質問 2"},
                                       "newer": {"file": names[0], "title": "パンの質問 0"}, "scroll": 300.0}


@pytest.mark.parametrize("content", ["5", '"text"', "null", "{}", '{"file": "x"}'])
def test_a_history_file_that_is_not_a_list_gives_no_neighbours(tmp_path, content):
    views = tmp_path / "views"
    views.mkdir()
    (views / "history.json").write_text(content, encoding="utf-8")
    assert window.history_neighbours(views, "20260101-000000.html") == (None, None)


def test_long_history_titles_are_cut_and_pages_gone_are_skipped(tmp_path):
    views = tmp_path / "views"
    views.mkdir()
    (views / "20260102-000000.html").write_text("x", encoding="utf-8")
    entries = [{"file": "20260103-000000.html", "title": "gone"}, {"file": "20260102-000000.html", "title": "ク" * 500},
               {"file": 20260101, "title": None}]
    (views / "history.json").write_text(json.dumps(entries), encoding="utf-8")
    older, newer = window.history_neighbours(views, "20260109-000000.html")
    assert older == {"file": "20260102-000000.html", "title": "ク" * 200} and newer is None


# ---- copy options and settings ----------------------------------------------------------------


def test_copy_options_saved_with_unknown_values_read_back_as_the_defaults(tmp_path):
    db = tmp_path / "index.db"
    save_settings(db, cite_heading="every", cite_page=3, copy_caption=0)
    assert _trusted(db).copy_options() == {"copy_caption": True, "cite_path": "root", "cite_heading": "all", "cite_page": "both"}


def test_copy_options_take_only_their_own_choices(tmp_path):
    db = tmp_path / "index.db"
    api = _trusted(db)
    saved = api.save_copy_options({"copy_caption": "", "cite_path": "full", "cite_heading": "none", "cite_page": "pdf",
                                   "title": "not a copy option", "viewer": "browser"})
    assert saved == {"copy_caption": False, "cite_path": "full", "cite_heading": "none", "cite_page": "pdf"}
    assert "title" not in load_settings(db) and window.mode(db) == "window"
    assert api.save_copy_options({}) == saved  # nothing given: nothing changed


def test_the_settings_dialog_saves_the_reader_and_picture_count_choices(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    titles = []
    monkeypatch.setattr(window, "_set_window_title", titles.append)
    api = _trusted(db)
    saved = api.save_settings({"title": "製パン手順 " * 20, "viewer": "nonsense", "count_pictures": 0, "doc_reader": "fast"})
    assert len(saved["title"]) <= 80 and saved["viewer"] == "window"
    assert saved["count_pictures"] is False and saved["doc_reader"] == "fast"
    assert titles == [saved["title"]]  # the open window takes the new title at once
    again = api.save_settings({"title": "x", "viewer": "browser", "doc_reader": "turbo"})
    assert again["doc_reader"] == "fast" and again["count_pictures"] is False  # unknown or absent: kept


def test_arguments_without_the_file_get_it_added_so_the_pdf_is_always_named(tmp_path):
    exe = tmp_path / "Viewer.exe"
    exe.write_bytes(b"")
    db = tmp_path / "index.db"
    window.save_settings_values(db, {"pdf_program": f"  {exe}  ", "pdf_args": "-page {page}", "title": "", "viewer": "window"})
    assert window.pdf_app(db) == {"command": [str(exe.resolve()), "-page", "{page}", "{file}"]}
    assert window.settings_values(db)["pdf_args"] == "-page {page} {file}"


@pytest.mark.parametrize("name", ["python3.11.exe", "py.exe", "PERL.EXE", "explorer.exe", "rundll32.exe", "Pwsh.exe",
                                  "rubyw.exe", "msiexec.exe", "wsl.exe"])
def test_programs_that_run_other_code_are_refused_whatever_their_spelling(tmp_path, name):
    exe = tmp_path / name
    exe.write_bytes(b"")
    with pytest.raises(PermissionError):
        window.checked_command([str(exe)])


def test_only_an_existing_exe_file_can_be_the_pdf_app(tmp_path):
    script = tmp_path / "viewer.bat"
    script.write_bytes(b"")
    folder = tmp_path / "Viewer.exe"
    folder.mkdir()
    for program in (script, folder, tmp_path / "missing.exe"):
        with pytest.raises(FileNotFoundError):
            window.checked_command([str(program), "{file}"])
    exe = tmp_path / "ビューア.exe"
    exe.write_bytes(b"")
    assert window.checked_command([str(exe)]) == [str(exe.resolve()), "{file}"]


def test_a_saved_pdf_app_of_the_wrong_shape_counts_as_none(tmp_path):
    db = tmp_path / "index.db"
    for value in ("C:/x/viewer.exe", {"command": "C:/x/viewer.exe {file}"}, ["C:/x/viewer.exe"], {"cmd": ["x"]}):
        save_settings(db, pdf_app=value)
        assert window.pdf_app(db) == {}
        assert window.settings_values(db)["pdf_program"] == ""
    exe = tmp_path / "Viewer.exe"
    exe.write_bytes(b"")
    window.set_pdf_app(db, [str(exe)])
    window.set_pdf_app(db, None)  # back to the default
    assert window.pdf_app(db) == {}


@pytest.mark.parametrize("program, args", [
    ("AcroRd32.exe", "/A page={page} {file}"),
    (r"C:\Program Files\Adobe\Acrobat.exe", "/A page={page} {file}"),
    ("sumatrapdf.EXE", "-reuse-instance -page {page} {file}"),
    ("", "{file}"),
    ("pdfviewer.exe", "{file}"),
])
def test_known_viewers_get_arguments_that_open_the_page(program, args, tmp_path):
    assert _trusted(tmp_path / "index.db").preset(program) == args


def test_trying_a_pdf_app_with_no_program_uses_the_default_and_saves_nothing(exported, monkeypatch):
    db, folder = exported
    from docwhere import opener

    pdf = _pdf(folder / "0123456789abcdef0123.pdf")
    calls = []
    monkeypatch.setattr(opener, "open_at", lambda path, anchor, app=None: calls.append((path, anchor, app)) or "開きました")
    assert _trusted(db).try_pdf("  ", "-page {page}", str(pdf), "2") == f"{pdf.name}: 開きました"
    assert calls == [(str(pdf), {"page": 2}, None)]
    assert not (db.parent / "settings.json").exists()


def test_trying_a_refused_program_opens_nothing(exported, monkeypatch, tmp_path):
    db, folder = exported
    from docwhere import opener

    pdf = _pdf(folder / "0123456789abcdef0123.pdf")
    monkeypatch.setattr(opener, "open_at", lambda *a, **k: pytest.fail("opened"))
    shell = tmp_path / "cmd.exe"
    shell.write_bytes(b"")
    with pytest.raises(PermissionError):
        _trusted(db).try_pdf(str(shell), "/c calc {file}", str(pdf), 1)
    word = folder / "0123456789abcdef0124.docx"
    word.write_bytes(b"")
    with pytest.raises(PermissionError):
        _trusted(db).try_pdf("", "", str(word), 1)  # only a PDF


def test_choosing_a_program_needs_the_window_and_returns_the_file_picked(tmp_path, monkeypatch):
    fake = types.SimpleNamespace(FileDialog=types.SimpleNamespace(OPEN="open"))
    monkeypatch.setitem(sys.modules, "webview", fake)
    api = _trusted(tmp_path / "index.db")
    assert api.choose_program() is None  # no window yet
    asked = []

    class Window:
        def __init__(self, answer):
            self.answer = answer

        def create_file_dialog(self, kind, file_types=()):
            asked.append((kind, file_types))
            return self.answer

    api._window = Window((Path(r"C:\Tools\Viewer.exe"),))
    assert api.choose_program() == r"C:\Tools\Viewer.exe"
    api._window = Window(None)  # cancelled
    assert api.choose_program() is None
    api._window = Window(())
    assert api.choose_program() is None
    assert asked[0] == ("open", ("プログラム (*.exe)",))


# ---- the clipboard ----------------------------------------------------------------------------


@pytest.fixture
def clipboard(monkeypatch):
    """A stand-in clipboard, so the user's own is never touched."""
    held = {"open": 0, "text": None, "fail": False}

    def set_text(text, fmt):
        if held["fail"]:
            raise RuntimeError("clipboard busy")
        held["text"] = text

    fake = types.SimpleNamespace(
        CF_UNICODETEXT=13, CF_DIB=8,
        OpenClipboard=lambda: held.__setitem__("open", held["open"] + 1),
        CloseClipboard=lambda: held.__setitem__("open", held["open"] - 1),
        EmptyClipboard=lambda: None,
        SetClipboardText=set_text,
        RegisterClipboardFormat=lambda name: 49000,
        SetClipboardData=lambda fmt, data: held.__setitem__(fmt, data),
    )
    monkeypatch.setitem(sys.modules, "win32clipboard", fake)
    return held


def test_copied_text_is_cut_to_a_sane_length(tmp_path, clipboard):
    api = _trusted(tmp_path / "index.db")
    assert api.copy("小麦粉 200g") is True and clipboard["text"] == "小麦粉 200g"
    api.copy("あ" * 50000)
    assert len(clipboard["text"]) == 20000
    api.copy(12345)
    assert clipboard["text"] == "12345"


def test_the_clipboard_is_released_even_when_copying_fails(tmp_path, clipboard):
    clipboard["fail"] = True
    with pytest.raises(RuntimeError):
        _trusted(tmp_path / "index.db").copy("x")
    assert clipboard["open"] == 0  # not left open, which would block every other program


def test_a_picture_goes_on_the_clipboard_as_png_and_bitmap(clipboard):
    window._put_picture(b"png-bytes", b"dib-bytes")
    assert clipboard[49000] == b"png-bytes" and clipboard[8] == b"dib-bytes" and clipboard["open"] == 0


# ---- pictures and their captions --------------------------------------------------------------


def _png(width: int, height: int) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(out, "PNG")
    return out.getvalue()


def test_a_region_reaching_past_the_page_is_cut_at_its_edges():
    png, _, size = window.page_picture(_png(400, 300), [-0.5, -1, 1.5, 2], "")
    assert size == (400, 300)


def test_a_long_source_under_a_narrow_region_wraps_instead_of_being_cut():
    caption = "製パン手順書.pdf「第3章 生地 > 3.2 一次発酵」 p.12"
    _, _, wide = window.page_picture(_png(1200, 400), None, caption)
    _, _, narrow = window.page_picture(_png(1200, 400), [0, 0, 0.1, 1], caption)
    assert narrow[0] == 120 and narrow[1] > wide[1]  # more lines under the narrow one


def test_the_bitmap_has_no_file_header_and_matches_the_picture():
    png, dib, size = window.page_picture(_png(50, 40), None, "")
    assert dib[:2] != b"BM" and int.from_bytes(dib[0:4], "little") == 40  # starts at the info header
    assert int.from_bytes(dib[4:8], "little") == 50 and size == (50, 40)


@pytest.mark.parametrize("printed, page_mode, shown", [
    (12, "both", "p.12"),  # printed as its index: said once
    ("10", "both", "p.12（印刷 10）"),
    (None, "print", "p.12"),
    (0, "both", "p.12"),
])
def test_the_page_under_a_picture_is_said_once_when_both_numbers_agree(printed, page_mode, shown):
    options = {"cite_heading": "all", "cite_page": page_mode}
    assert window.picture_caption("a.pdf", [], 12, printed, options) == f"a.pdf {shown}"


def test_the_source_under_a_picture_is_capped():
    caption = window.picture_caption("a.pdf", ["見出し" * 300], 1, None, {"cite_heading": "all", "cite_page": "pdf"})
    assert len(caption) == 400


# ---- pages, outlines and links of PDFs --------------------------------------------------------


def test_texts_from_the_page_keep_strings_only_and_at_most_twenty(tmp_path):
    assert window._texts("config") == [] and window._texts(None) == [] and window._texts({"a": 1}) == []
    assert window._texts(["a", 1, None, ["b"], "c"]) == ["a", "c"]
    assert window._texts([str(i) for i in range(30)]) == [str(i) for i in range(20)]
    assert window._texts(["x" * 5000]) == ["x" * window.MAX_TEXT]


def test_an_exported_pdf_shows_its_outline_and_cross_references(exported):
    db, folder = exported
    pdf = _pdf(folder / "0123456789abcdef0123.pdf", pages=4,
               toc=[[1, "1 材料", 1], [2, "1.1 粉", 2], [1, "2 焼成", 4]])
    with pymupdf.open(pdf) as doc:
        doc[0].insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(50, 50, 150, 80), "page": 3})
        doc[0].insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(50, 100, 150, 120), "uri": "https://example.com"})
        doc.saveIncr()
    api = _trusted(db)
    assert api.toc(str(pdf)) == [[1, "1 材料", 1], [2, "1.1 粉", 2], [1, "2 焼成", 4]]
    info = api.links(str(pdf), 1)
    assert info["pages"] == 4 and info["offset"] == 0 and info["printed"] is None
    assert [link["page"] for link in info["links"]] == [4]  # the web link is not a page to turn to
    link = info["links"][0]
    assert 0 < link["x"] < link["x"] + link["w"] <= 1 and 0 < link["y"] < 1
    assert api.links(str(pdf), 3)["trail"] == [["1 材料", 1], ["1.1 粉", 2]]
    for page in (0, 5, -1):
        with pytest.raises(LookupError):
            api.links(str(pdf), page)


def test_open_pdfs_are_kept_up_to_a_few_and_reopened_when_the_file_changes(exported):
    db, folder = exported
    api = _trusted(db)
    pdfs = [str(_pdf(folder / f"{i:020x}.pdf", pages=i + 1)) for i in range(window.OPEN_PDFS + 1)]
    for pdf in pdfs:
        api.toc(pdf)
    assert len(api._docs) == window.OPEN_PDFS and pdfs[0] not in api._docs and pdfs[-1] in api._docs
    changed = pdfs[-1]
    first = api._docs[changed][1]
    later = os.stat(changed).st_mtime + 10
    os.utime(changed, (later, later))  # replaced since it was opened, as far as its time says
    api.toc(changed)
    assert api._docs[changed][1] is not first and first.is_closed
    assert api._docs[changed][0] == later
    for _, doc in api._docs.values():
        doc.close()


def test_a_page_is_drawn_with_the_start_of_a_departing_quote(exported):
    db, folder = exported
    pdf = _pdf(folder / "0123456789abcdef0123.pdf")
    api = _trusted(db)
    plain = api.page(str(pdf), 1, [], [])
    marked = api.page(str(pdf), 1, [], [], 0, ["bread dough"])
    assert plain.startswith("data:image/jpeg;base64,") and marked != plain
    with pytest.raises(LookupError):
        api.page(str(pdf), 9, [], [])
    for _, doc in api._docs.values():
        doc.close()


# ---- which files may be touched ---------------------------------------------------------------


def test_nothing_is_allowed_without_a_file(tmp_path):
    with pytest.raises(PermissionError):
        window.allowed(tmp_path / "index.db", "", renditions=True)


def test_an_exported_pdf_is_readable_but_never_opened_in_another_program(exported):
    db, folder = exported
    pdf = _pdf(folder / "0123456789abcdef0123.pdf")
    window.allowed(db, str(pdf), renditions=True, pdf_only=True)
    with pytest.raises(PermissionError):
        window.allowed(db, str(pdf), renditions=False)  # not in the index: not opened, not shown in its folder
    with pytest.raises(PermissionError):
        _trusted(db).open(json.dumps({"path": str(pdf), "anchor": {"page": 1}}))


def test_a_path_climbing_out_of_the_renditions_folder_is_judged_where_it_lands(exported, tmp_path):
    db, folder = exported
    outside = _pdf(tmp_path / "secret.pdf")
    climbing = folder / ".." / outside.name
    with pytest.raises(PermissionError, match="今のインデックスにありません"):
        window.allowed(db, str(climbing), renditions=True, pdf_only=True)
    nested = _pdf(folder / "excerpts" / "x-0123.pdf")  # a subfolder is not the renditions folder
    with pytest.raises(PermissionError):
        window.allowed(db, str(nested), renditions=True, pdf_only=True)


def test_an_indexed_file_is_allowed_however_its_path_is_written(indexed):
    db, docs = indexed
    pdf = docs / "sub" / "設計書.pdf"
    for spelling in (str(pdf), str(pdf).upper(), f"{docs}\\sub\\..\\sub\\設計書.pdf", str(pdf).replace("\\", "/")):
        window.allowed(db, spelling, renditions=False)
    with pytest.raises(PermissionError, match="PDF ではありません"):
        window.allowed(db, str(docs / "運用マニュアル.docx"), renditions=True, pdf_only=True)


def test_opening_needs_a_mapping_for_its_place(indexed, monkeypatch):
    db, docs = indexed
    from docwhere import opener

    monkeypatch.setattr(opener, "open_at", lambda *a, **k: pytest.fail("opened"))
    api = _trusted(db)
    target = str(docs / "運用マニュアル.docx")
    with pytest.raises(ValueError):
        api.open(json.dumps({"path": target, "anchor": ["page", 1]}))
    with pytest.raises(ValueError):
        api.open("{not json")
    with pytest.raises(PermissionError):
        api.open(json.dumps({"anchor": {}}))  # no file named


def test_opening_releases_com_even_when_the_program_fails(indexed, monkeypatch):
    db, docs = indexed
    from docwhere import opener

    calls = []
    monkeypatch.setitem(sys.modules, "pythoncom", types.SimpleNamespace(CoInitialize=lambda: calls.append("init"),
                                                                        CoUninitialize=lambda: calls.append("uninit")))

    def broken(path, anchor, app=None):
        raise OSError("Word did not answer")

    monkeypatch.setattr(opener, "open_at", broken)
    with pytest.raises(OSError):
        _trusted(db).open(json.dumps({"path": str(docs / "運用マニュアル.docx"), "anchor": None}))
    assert calls == ["init", "uninit"]


def test_the_saved_pdf_app_is_used_when_a_pdf_is_opened(indexed, monkeypatch, tmp_path):
    db, docs = indexed
    from docwhere import opener

    exe = tmp_path / "Viewer.exe"
    exe.write_bytes(b"")
    window.set_pdf_app(db, [str(exe), "{file}"])
    used = []
    monkeypatch.setattr(opener, "open_at", lambda path, anchor, app=None: used.append(app) or "ok")
    pdf = str(docs / "sub" / "設計書.pdf")
    assert _trusted(db).open(json.dumps({"path": pdf, "anchor": {"page": 2}})) == "設計書.pdf: ok"
    assert used == [{"command": [str(exe.resolve()), "{file}"]}]


# ---- showing a file in its folder -------------------------------------------------------------


def test_a_file_whose_name_holds_a_comma_is_still_selected_in_its_folder(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(window.subprocess, "Popen", started.append)
    monkeypatch.setattr(window, "_let_take_foreground", lambda: None)
    target = tmp_path / "パン, ケーキ 一覧.docx"
    target.write_bytes(b"")
    assert window.show_in_folder(target) == f"{target.name} のフォルダを開きました"
    explorer = Path(os.environ.get("SystemRoot") or "C:/Windows") / "explorer.exe"
    assert started == [f'"{explorer}" /select,"{target}"']


def test_a_folder_that_is_gone_is_said_to_be_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(window.subprocess, "Popen", lambda command: pytest.fail("explorer started"))
    monkeypatch.setattr(window, "_is_network_drive", lambda path: False)
    with pytest.raises(FileNotFoundError, match="フォルダが見つかりません"):
        window.show_in_folder(tmp_path / "gone" / "a.docx")
    monkeypatch.setattr(window, "_is_network_drive", lambda path: True)
    with pytest.raises(FileNotFoundError, match="ネットワーク"):
        window.show_in_folder(tmp_path / "gone" / "a.docx")


def test_a_relative_path_is_shown_from_where_it_stands_not_resolved(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(window.subprocess, "Popen", started.append)
    monkeypatch.setattr(window, "_let_take_foreground", lambda: None)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.docx").write_bytes(b"")
    window.show_in_folder(Path("a.docx"))
    assert started[0].endswith(f'/select,"{tmp_path / "a.docx"}"')


# ---- the pipe ---------------------------------------------------------------------------------


def test_each_index_and_window_kind_gets_its_own_pipe(tmp_path):
    a, b = tmp_path / "a" / "index.db", tmp_path / "b" / "index.db"
    assert window.pipe_address(a) != window.pipe_address(b)
    assert window.pipe_address(a) != window.pipe_address(a, "manage") and window.pipe_address(a, "manage").startswith(r"\\.\pipe\docwhere-manage-")
    assert window.pipe_address(Path(str(a).upper())) == window.pipe_address(a)  # Windows paths ignore case


@pytest.mark.parametrize("data", [b"[1, 2]", b'"page"', b"\xff\xfe", b"not json"])
def test_a_pipe_message_that_is_not_a_json_object_is_refused(data):
    with pytest.raises(ValueError):
        window.unpack(data)


def test_nothing_is_sent_when_no_window_is_listening(tmp_path):
    assert window.send(tmp_path / "index.db", {"page": "x.html"}) is False

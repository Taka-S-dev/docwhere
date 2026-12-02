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


CALLS = {
    "page": ("x.pdf", 1, [], []),
    "questions": ("20260101-000000.html",),
    "remember_scroll": ("20260101-000000.html", 10),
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
}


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


@pytest.mark.parametrize("content", ["5", '"text"', "null", "{}", '{"file": "x"}'])
def test_a_history_file_that_is_not_a_list_gives_no_neighbours(tmp_path, content):
    views = tmp_path / "views"
    views.mkdir()
    (views / "history.json").write_text(content, encoding="utf-8")
    assert window.history_neighbours(views, "20260101-000000.html") == (None, None)


# ---- copy options and settings ----------------------------------------------------------------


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


# ---- pictures and their captions --------------------------------------------------------------


def _png(width: int, height: int) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(out, "PNG")
    return out.getvalue()


# ---- pages, outlines and links of PDFs --------------------------------------------------------


# ---- which files may be touched ---------------------------------------------------------------


# ---- showing a file in its folder -------------------------------------------------------------


# ---- the pipe ---------------------------------------------------------------------------------

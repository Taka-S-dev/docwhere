"""The map tab: the notes map read, marked and saved through the index window, and the map file
itself kept as the user wrote it, whatever shape it is in."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from docwhere import background, manage, notes
from docwhere.index import Index


@pytest.fixture
def folder(tmp_path) -> Path:
    root = tmp_path / "レシピ 集"
    (root / "パン").mkdir(parents=True)
    (root / "パン" / "食パン.md").write_text("# 食パン\n強力粉を捏ねる\n", encoding="utf-8")
    return root


@pytest.fixture
def db(tmp_path, folder) -> Path:
    path = tmp_path / "db" / "index.db"
    index = Index(path)
    index.sync(folder)
    index.close()
    return path


@pytest.fixture
def api(db, monkeypatch) -> manage.ManageApi:
    a = manage.ManageApi(db)
    a._trusted = True
    monkeypatch.setattr(a, "_wikis", lambda: [{"name": "社内", "spaces": ["料理", "OPS"]}, {"name": "外部"}])
    return a


# ---- the map tab


# ---- the map file


def _write(db: Path, text: str) -> Path:
    path = notes.notes_path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _lines(db: Path) -> list[str]:
    """The map's lines as written on disk (CRLF), the BOM aside."""
    return notes.notes_path(db).read_bytes().decode("utf-8-sig").split("\r\n")


def test_a_lone_quote_written_by_hand_in_a_value_does_not_drop_the_rows_after_it(tmp_path):
    db = tmp_path / "index.db"
    _write(db, 'path,section,kind,note\r\nD:\\型,,型,6" の型\r\nD:\\パン,,パン,食パン\r\nD:\\菓子,,菓子,\r\n')
    loaded = notes.load(db)
    assert [it["cells"]["path"] for it in loaded["items"]] == ["D:\\型", "D:\\パン", "D:\\菓子"]
    assert loaded["items"][0]["cells"]["note"] == '6" の型'
    # and a save of what was shown keeps every row
    notes.save(db, loaded["items"], loaded["version"])
    assert [it["cells"]["path"] for it in notes.load(db)["items"]] == ["D:\\型", "D:\\パン", "D:\\菓子"]


def test_two_lone_quotes_on_two_lines_keep_both_rows(tmp_path):
    db = tmp_path / "index.db"
    _write(db, 'path,kind\r\nD:\\丸型,6" 型\r\nD:\\角型,7" 型\r\nD:\\他,x\r\n')
    assert [it["cells"]["kind"] for it in notes.load(db)["items"]] == ['6" 型', '7" 型', "x"]

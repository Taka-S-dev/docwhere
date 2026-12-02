"""docwhere:// links: every part of a link from outside is checked before anything is looked up,
and a link that passes lands on the section it names."""

from __future__ import annotations

import sys
import types
from urllib.parse import quote as encode

import pytest

from docwhere import links
from docwhere.index import Index
from docwhere.links import BadLink, NotIndexed, find_section, hit_for, link_for, parse_link


def _url(**params) -> str:
    return "docwhere://open?" + "&".join(f"{k}={encode(str(v), safe='')}" for k, v in params.items())


# ---- what a link may hold ---------------------------------------------------------------------


def test_a_link_that_would_be_too_long_to_open_drops_what_is_only_shown_and_keeps_the_place():
    path = r"C:\レシピ集\食パン.docx"
    url = link_for(path, {}, "生地を一晩寝かせる。" * 20, title="質問" * 200, heading="見出し" * 50,
                   terms=["発酵" * 30] * 5)
    assert len(url) <= links.MAX_URL
    link = parse_link(url)
    assert link.path == path and link.quote == links.short_quote("生地を一晩寝かせる。" * 20)
    assert link.terms == () and link.title == ""  # dropped before the heading, which is a Word file's only place
    assert link.heading == "見出し" * 50


def test_the_longest_link_docwhere_makes_is_one_it_reads_back(tmp_path):
    path = "C:\\" + "\\".join(["フォルダ" * 10] * 6) + "\\レシピ.pdf"
    url = link_for(path, {"page": 9999}, "あ" * 1000, title="い" * 1000, terms=["う" * 100] * 9)
    assert len(url) <= links.MAX_URL
    link = parse_link(url)
    assert link.path == path and link.anchor == {"page": 9999}


# ---- finding the section a link names ---------------------------------------------------------


@pytest.fixture
def bakery(tmp_path, monkeypatch):
    from openpyxl import Workbook

    folder = tmp_path / "bakery"
    folder.mkdir()
    (folder / "手順.md").write_text(
        "# 仕込み\n生地を冷蔵庫で一晩寝かせる。\n粉をふるう。\n\n"
        "# 成形\n丸めてから型に入れる。\n\n"
        "# 翌日\n生地を冷蔵庫で一晩寝かせる。\n朝に焼く。\n",
        encoding="utf-8")
    wb = Workbook()
    ws = wb.active
    ws.title = "100%_原価"
    ws.append(["品名", "原価"])
    ws.append(["食パン", "120"])
    ws.append(["バゲット", "90"])
    other = wb.create_sheet("100X原価")
    other.append(["品名", "原価"])
    other.append(["クロワッサン", "70"])
    other.append(["マフィン", "60"])
    wb.save(folder / "原価表.xlsx")
    db = tmp_path / "index" / "index.db"
    index = Index(db)
    index.sync(folder, workers=1)
    yield index, folder
    index.close()


# ---- registering with Windows -----------------------------------------------------------------


@pytest.fixture
def registry(monkeypatch):
    """A stand-in for the registry, so the user's own is never touched."""
    keys: dict[str, dict] = {}

    class Key:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def create(root, path, reserved, access):
        parts = path.split("\\")
        for i in range(1, len(parts) + 1):
            keys.setdefault("\\".join(parts[:i]), {})
        return Key(path)

    def open_key(root, path, reserved=0, access=0):
        if path not in keys:
            raise FileNotFoundError(path)
        return Key(path)

    def enum(key, i):
        children = sorted(k for k in keys if k.startswith(key.path + "\\") and "\\" not in k[len(key.path) + 1:])
        if i >= len(children):
            raise OSError("no more")
        return children[i].rsplit("\\", 1)[1]

    def delete(root, path):
        if any(k.startswith(path + "\\") for k in keys):
            raise PermissionError("has subkeys")
        del keys[path]

    def query(root, path):
        if path not in keys:
            raise FileNotFoundError(path)
        return keys[path].get("", "")

    fake = types.SimpleNamespace(
        HKEY_CURRENT_USER="HKCU", KEY_WRITE=2, KEY_READ=1, REG_SZ=1,
        CreateKeyEx=create, OpenKey=open_key, EnumKey=enum, DeleteKey=delete, QueryValue=query,
        SetValueEx=lambda key, name, reserved, kind, value: keys[key.path].__setitem__(name, value),
    )
    monkeypatch.setitem(sys.modules, "winreg", fake)
    return keys

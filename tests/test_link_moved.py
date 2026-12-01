"""A source link to a file the index no longer holds where the link says: the file of the same
name is offered, or the index window to add the folder."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from docwhere import background, cli, links, manage, opener, window
from docwhere.cli import main
from docwhere.index import Index


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "索引" / "index.db"))
    monkeypatch.setattr(background, "spawn_detached", lambda arguments: None)
    monkeypatch.setattr(window, "available", lambda: False)
    monkeypatch.setattr(opener, "start_file", lambda path: None)


@pytest.fixture
def moved(tmp_path) -> Path:
    """The bakery's folder, indexed after it was renamed: links still name the old folder."""
    folder = tmp_path / "パン 新"
    folder.mkdir()
    (folder / "手順.md").write_text("# 手順\n\n## 成形\n生地を丸めてから型に入れる。\n", encoding="utf-8")
    assert main(["index", str(folder)]) == 0
    return folder


@pytest.fixture
def shown(monkeypatch) -> list[str]:
    pages: list[str] = []
    monkeypatch.setattr(cli, "_write_view", lambda index, terms, hits, context, options, open_it, reading=None:
                        pages.append(hits[0]["path"]) or "page.html")
    return pages


def _without_console(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "stdout", None)


def test_the_index_is_asked_for_files_of_the_same_name(moved, tmp_path):
    index = Index(tmp_path / "索引" / "index.db")
    old = str(tmp_path / "パン 旧" / "手順.md")
    assert links.same_name(index, old) == [str(moved / "手順.md")]
    assert links.same_name(index, str(moved / "手順.md")) == []  # the file itself is not another place
    assert links.same_name(index, str(tmp_path / "x" / "%.md")) == []  # LIKE's wildcards are taken as written
    (moved / "手順.md").unlink()
    assert links.same_name(index, old) == []  # gone from the disk too: nothing to offer


def test_yes_opens_the_file_of_the_same_name_at_the_quote(moved, tmp_path, monkeypatch, shown):
    asked: list[str] = []
    monkeypatch.setattr(links, "ask", lambda text, title: asked.append(text) or True)
    _without_console(monkeypatch)
    url = links.link_for(str(tmp_path / "パン 旧" / "手順.md"), {"line": 4}, "生地を丸めてから型に入れる。")
    assert main(["link", "--", url]) == 0
    assert asked[0].endswith(f"同じ名前の資料がインデックスにあります: {moved}。そちらで開きますか？")
    assert shown == [str(moved / "手順.md")]


def test_no_opens_nothing(moved, tmp_path, monkeypatch, shown):
    monkeypatch.setattr(links, "ask", lambda text, title: False)
    _without_console(monkeypatch)
    assert main(["link", "--", links.link_for(str(tmp_path / "旧" / "手順.md"), {"line": 4}, "")]) == 2
    assert shown == []


def test_with_no_file_of_that_name_the_index_window_is_offered(moved, tmp_path, monkeypatch, shown):
    asked: list[str] = []
    opened: list[str] = []
    monkeypatch.setattr(links, "ask", lambda text, title: asked.append(text) or True)
    monkeypatch.setattr(manage, "open_manager", lambda db, tab: opened.append(tab) or True)
    _without_console(monkeypatch)
    assert main(["link", "--", links.link_for(str(tmp_path / "旧" / "ほか.md"), {"line": 4}, "")]) == 2
    assert "フォルダを追加・更新してからもう一度押してください。インデックスの窓を開きますか？" in asked[0]
    assert opened == ["folders"] and shown == []


def test_from_a_console_the_other_place_is_printed_and_nothing_opens(moved, tmp_path, capsys, shown):
    assert main(["link", "--", links.link_for(str(tmp_path / "旧" / "手順.md"), {"line": 4}, "")]) == 2
    err = capsys.readouterr().err
    assert "インデックスにない" in err and f"同じ名前の資料がインデックスにあります: {moved}" in err and shown == []

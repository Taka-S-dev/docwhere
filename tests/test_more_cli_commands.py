"""The search, show, open, view, link and snap commands, end to end through main()."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from docwhere import background, cli, opener, window
from docwhere.cli import main
from docwhere.index import Index


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Its own index, no background reader started, no window and no program opened."""
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "索引" / "index.db"))
    monkeypatch.setattr(background, "spawn_detached", lambda arguments: None)
    monkeypatch.setattr(window, "available", lambda: False)
    opened: list[str] = []
    monkeypatch.setattr(opener, "start_file", opened.append)
    return opened


@pytest.fixture
def db(tmp_path) -> Path:
    return tmp_path / "索引" / "index.db"


@pytest.fixture
def recipes(tmp_path) -> Path:
    folder = tmp_path / "レシピ 集"
    folder.mkdir()
    (folder / "パン.md").write_text(
        "# パンの焼き方\n\n## 予熱\nオーブンの予熱は 200 度で 10 分。\n\n## 生地\n強力粉 300g に水を加える。\n", encoding="utf-8")
    (folder / "ご飯.md").write_text("# ご飯\n\n## 水加減\n米 1 合に水 200ml。予熱は要らない。\n", encoding="utf-8")
    return folder


def _search(capsys, *argv) -> dict:
    capsys.readouterr()
    assert main(["search", *argv, "--json"]) == 0
    return json.loads(capsys.readouterr().out)


# ---- search --json: what the agent skill reads ----------------------------------------------------------

AGENT_FIELDS = {"terms", "mode", "not", "must", "also_searched", "suggest", "pictures_unread", "capped", "matched",
                "roots", "reading", "changed", "index", "timed_out", "unlisted", "unreachable", "disk_low", "excludes", "excluded_roots", "hits",
                "unreadable", "unreadable_count", "partly_unreadable", "partly_unreadable_count", "wikis", "next"}
HIT_FIELDS = {"id", "n", "path", "title", "crumb", "location", "snippet", "terms", "modified", "line"}


def test_search_json_carries_every_field_the_agent_skill_relies_on(recipes, capsys):
    out = _search(capsys, "予熱", "--in", str(recipes))
    assert AGENT_FIELDS <= set(out) and "once" not in out
    assert out["terms"] == ["予熱"] and out["mode"] == "text" and out["not"] == [] and out["must"] == []
    assert out["roots"] == [str(recipes.resolve())]
    assert out["reading"] == {"complete": True, "files": 2, "read": 2, "remaining": 0}
    assert out["changed"] == {"count": 0, "kept": False, "files": []}
    assert out["index"] == {"files": 2, "updated": 2, "removed": 0}
    assert out["unreadable"] == [] and out["unreadable_count"] == 0 and out["partly_unreadable_count"] == 0
    assert out["wikis"] == [] and out["next"] == cli.HINT
    first = out["hits"][0]
    assert HIT_FIELDS <= set(first) and "anchor" not in first and "chunk_id" not in first
    assert first["crumb"] == "パンの焼き方 > 予熱" and first["line"] == "オーブンの予熱は 200 度で 10 分。"
    assert isinstance(first["id"], int)


def test_an_indexed_folder_not_reachable_now_is_said_and_not_searched(recipes, tmp_path, capsys):
    gone = tmp_path / "共有"
    gone.mkdir()
    (gone / "a.md").write_text("# a\n予熱\n", encoding="utf-8")
    main(["index", str(recipes), str(gone)])
    for f in gone.iterdir():
        f.unlink()
    gone.rmdir()
    capsys.readouterr()
    assert main(["search", "予熱", "--json"]) == 0
    captured = capsys.readouterr()
    assert f"not searched, not reachable now: {gone.resolve()}" in captured.err
    out = json.loads(captured.out)
    assert out["roots"] == [str(recipes.resolve())] and out["unreachable"] == [str(gone.resolve())]


def test_a_nearly_full_index_drive_is_in_the_search_json(recipes, capsys, monkeypatch):
    import docwhere.index as index_module

    monkeypatch.setattr(index_module, "MIN_FREE_BYTES", 2 * 2**30)
    monkeypatch.setattr(index_module, "free_bytes", lambda path: 10 * 2**30)
    assert _search(capsys, "予熱", "--in", str(recipes))["disk_low"] is None
    monkeypatch.setattr(index_module, "free_bytes", lambda path: 2**29)
    assert _search(capsys, "予熱", "--in", str(recipes), "--no-update")["disk_low"] == {"free_gb": 0.5}


# ---- show ---------------------------------------------------------------------------------------------------


def _pdf(path: Path, pages: list[str]) -> None:
    import pymupdf

    doc = pymupdf.open()
    for text in pages:
        doc.new_page().insert_text((72, 72), text)
    doc.save(path)


# ---- open ---------------------------------------------------------------------------------------------------


# ---- view ---------------------------------------------------------------------------------------------------


# ---- link ---------------------------------------------------------------------------------------------------


# ---- snap ---------------------------------------------------------------------------------------------------

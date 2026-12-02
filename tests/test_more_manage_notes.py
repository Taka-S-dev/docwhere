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


def test_an_empty_map_is_offered_with_the_four_columns_and_the_indexed_folders(api, folder):
    out = api.notes()
    assert out["version"] is None and out["items"] == []
    assert out["header"] == list(notes.FIELDS)
    assert out["roots"] == [str(folder)]
    assert out["wikis"] == ["wiki:社内", "wiki:外部", "wiki:社内/料理", "wiki:社内/OPS"]


def test_each_row_is_marked_by_what_its_path_points_at(api, folder, tmp_path):
    out = api.save_notes([
        {"cells": {"path": ""}},
        {"cells": {"path": "相対\\パス"}},
        {"cells": {"path": str(folder / "パン" / "食パン.md")}},
        {"cells": {"path": "WIKI:社内/料理"}},
        {"cells": {"path": "wiki:どこか"}},
        {"cells": {"path": str(tmp_path)}},
    ], None)
    assert [it["status"] for it in out["items"]] == [
        {"kind": "empty"}, {"kind": "relative"}, {"kind": "file", "indexed": True},
        {"kind": "wiki", "known": True}, {"kind": "wiki", "known": False},
        {"kind": "folder", "indexed": False},  # the folder around an indexed one is not itself indexed
    ]


def test_describe_marks_one_path_as_it_is_typed_and_cuts_a_very_long_one(api, folder):
    assert api.describe(f"  {folder}  ") == {"kind": "folder", "indexed": True}
    assert api.describe("C:\\" + "x" * 5000) == {"kind": "missing"}
    assert api.describe("   ") == {"kind": "empty"}


def test_a_save_over_a_map_changed_on_disk_is_refused_with_a_message_and_the_file_is_kept(api, db):
    version = api.save_notes([{"cells": {"path": "D:\\レシピ", "kind": "料理"}}], None)["version"]
    path = notes.notes_path(db)
    edited = path.read_bytes() + "D:\\菓子,,菓子,\r\n".encode("utf-8")
    path.write_bytes(edited)  # saved meanwhile in Excel
    with pytest.raises(RuntimeError, match="ほかで変更されています。読み込み直して"):
        api.save_notes([], version)
    assert path.read_bytes() == edited
    # loaded again, the edit is there and a save goes through
    again = api.notes()
    assert [it["cells"]["path"] for it in again["items"]] == ["D:\\レシピ", "D:\\菓子"]
    assert api.save_notes(again["items"][:1], again["version"])["items"][0]["cells"]["path"] == "D:\\レシピ"


def test_a_map_held_open_in_excel_says_to_close_it(api, monkeypatch):
    def locked(src, dst):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(notes.os, "replace", locked)
    with pytest.raises(RuntimeError, match="Excel などで開いているため保存できません"):
        api.save_notes([{"cells": {"path": "D:\\x"}}], None)
    assert not notes.notes_path(api._db).exists()
    assert not list(notes.notes_path(api._db).parent.glob(".notes-*.tmp"))  # nothing left behind


def test_rows_that_are_not_rows_are_refused(api):
    for items in ("not a list", [5], [{"cells": "x"}], [{}]):
        with pytest.raises(ValueError):
            api.save_notes(items, None)


def test_a_map_folder_is_opened_and_one_not_on_disk_is_said_to_be_missing(api, folder, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(manage.os, "startfile", opened.append, raising=False)
    gone = tmp_path / "消えた"
    api.save_notes([{"cells": {"path": str(folder)}}, {"cells": {"path": str(gone)}}], None)
    assert api.reveal_note(str(folder).lower()) == "フォルダを開きました"  # matched whatever the case
    assert opened == [str(folder)]  # as written in the map
    with pytest.raises(FileNotFoundError, match="見つかりません"):
        api.reveal_note(str(gone))
    with pytest.raises(LookupError, match="地図にない場所です"):
        api.reveal_note(str(tmp_path))


def test_a_map_file_is_shown_selected_in_its_folder(api, folder, monkeypatch):
    shown = []
    monkeypatch.setattr(manage, "show_in_folder", lambda path: shown.append(path) or "選択して開きました")
    target = folder / "パン" / "食パン.md"
    api.save_notes([{"cells": {"path": str(target)}}], None)
    assert api.reveal_note(str(target)) == "選択して開きました" and shown == [target]


def test_only_a_folder_written_in_the_map_can_be_read_into_the_index(api, folder, tmp_path, monkeypatch):
    queued = []
    monkeypatch.setattr(background, "request", lambda index, root: queued.append(Path(root)) or True)
    target = folder / "パン" / "食パン.md"
    api.save_notes([{"cells": {"path": str(target)}}, {"cells": {"path": "wiki:社内"}}], None)
    with pytest.raises(NotADirectoryError, match="フォルダではありません"):
        api.index_note(str(target))
    with pytest.raises(LookupError):
        api.index_note("wiki:社内")  # a wiki row names no folder
    assert queued == []


def test_the_map_is_made_when_opened_for_the_first_time(api, db, monkeypatch):
    opened = []
    monkeypatch.setattr(manage.os, "startfile", opened.append, raising=False)
    path = Path(api.open_notes())
    assert path == notes.notes_path(db) and opened == [str(path)]
    assert path.read_bytes() == b"\xef\xbb\xbfpath,section,kind,note\r\n"  # as Excel reads it
    path.write_bytes(b"\xef\xbb\xbfpath,kind\r\nD:\\x,y\r\n")
    api.open_notes()
    assert path.read_bytes() == b"\xef\xbb\xbfpath,kind\r\nD:\\x,y\r\n"  # an existing map is opened as it is


def test_pick_answers_the_chosen_path_resolved_or_nothing(api, tmp_path, monkeypatch):
    asked = []
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(FOLDER="folder", OPEN="open")))
    api._window = SimpleNamespace(create_file_dialog=lambda kind: asked.append(kind) or [str(tmp_path / "a" / ".." / "b")])
    assert api.pick("folder") == str((tmp_path / "b").resolve())
    api.pick("file")
    assert asked == ["folder", "open"]
    api._window = SimpleNamespace(create_file_dialog=lambda kind: None)
    assert api.pick("folder") is None


def test_the_window_asks_before_closing_only_while_the_page_says_edits_are_unsaved(api):
    api.map_unsaved("yes")
    assert api._map_unsaved is True
    assert manage.may_close(api, lambda: 0) is False
    api.map_unsaved(0)
    assert manage.may_close(api, lambda: pytest.fail("not asked"))


# ---- the map file


def _write(db: Path, text: str) -> Path:
    path = notes.notes_path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _lines(db: Path) -> list[str]:
    """The map's lines as written on disk (CRLF), the BOM aside."""
    return notes.notes_path(db).read_bytes().decode("utf-8-sig").split("\r\n")


def test_a_map_without_a_bom_or_with_blank_lines_and_short_rows_reads_as_written(tmp_path):
    db = tmp_path / "index.db"
    _write(db, "path,kind\n\nD:\\a\nD:\\b,パン,余り1,余り2\n   \n")
    out = notes.load(db)
    assert out["header"] == ["path", "kind"]
    assert [it["cells"] for it in out["items"]] == [
        {"path": "D:\\a", "kind": ""},
        {"path": "D:\\b", "kind": "パン", "_2": "余り1", "_3": "余り2"},
    ]


def test_a_map_with_only_comments_has_the_four_columns(tmp_path):
    db = tmp_path / "index.db"
    _write(db, "# 最初のメモ\n  # 字下げしたメモ\n")
    out = notes.load(db)
    assert out["header"] == list(notes.FIELDS)
    assert out["items"] == [{"comment": "# 最初のメモ"}, {"comment": "  # 字下げしたメモ"}]


def test_a_map_that_is_not_utf8_is_still_read(tmp_path):
    db = tmp_path / "index.db"
    notes.notes_path(db).write_bytes("path,kind\r\nD:\\資料,仕様書\r\n".encode("cp932"))
    out = notes.load(db)
    assert len(out["items"]) == 1 and out["items"][0]["cells"]["path"].startswith("D:\\")


def test_a_save_adds_missing_columns_and_keeps_the_users_order(tmp_path):
    db = tmp_path / "index.db"
    _write(db, "kind,path,owner\r\n")
    version = notes.load(db)["version"]
    notes.save(db, [{"cells": {"path": "D:\\a", "kind": "パン", "note": "メモ", "owner": ""}}], version)
    lines = _lines(db)
    assert lines[0] == "kind,path,owner,section,note"
    assert lines[1] == "パン,D:\\a,,,メモ"


def test_a_users_column_left_empty_is_not_written_as_trailing_commas(tmp_path):
    db = tmp_path / "index.db"
    _write(db, "path,section,kind,note,owner,memo\r\n")
    version = notes.load(db)["version"]
    notes.save(db, [{"cells": {"path": "D:\\a", "owner": "", "memo": ""}},
                    {"cells": {"path": "D:\\b", "memo": "残す"}}], version)
    lines = _lines(db)
    assert lines[1:3] == ["D:\\a,,,", "D:\\b,,,,,残す"]


def test_values_past_the_header_are_written_back_in_order(tmp_path):
    db = tmp_path / "index.db"
    _write(db, "path,section,kind,note\r\nD:\\a,,,,x10,x11\r\n")
    loaded = notes.load(db)
    cells = loaded["items"][0]["cells"]
    assert (cells["_4"], cells["_5"]) == ("x10", "x11")
    notes.save(db, loaded["items"], loaded["version"])
    assert _lines(db)[1] == "D:\\a,,,,x10,x11"


def test_a_comment_is_kept_on_one_line_and_marked_as_a_comment(tmp_path):
    db = tmp_path / "index.db"
    notes.save(db, [{"comment": "二行の\nメモ"}, {"comment": "# もとから"}, {"comment": ""}], None)
    lines = _lines(db)
    assert lines[1:4] == ["# 二行の メモ", "# もとから", "# "]
    assert [it["comment"] for it in notes.load(db)["items"]] == ["# 二行の メモ", "# もとから", "# "]


def test_a_very_long_cell_is_cut_and_too_many_rows_are_refused(tmp_path):
    db = tmp_path / "index.db"
    notes.save(db, [{"cells": {"path": "x" * (notes.MAX_CELL + 100), "note": None}}], None)
    assert len(notes.load(db)["items"][0]["cells"]["path"]) == notes.MAX_CELL
    with pytest.raises(ValueError, match="at most"):
        notes.save(db, [{"cells": {}}] * (notes.MAX_ITEMS + 1), notes.load(db)["version"])


def test_a_save_into_a_folder_not_made_yet_makes_it(tmp_path):
    db = tmp_path / "new" / "deeper" / "index.db"
    version = notes.save(db, [{"cells": {"path": "D:\\a"}}], None)
    assert version == notes.version_of(notes.notes_path(db))
    assert os.path.isfile(notes.notes_path(db))


def test_a_save_that_fails_leaves_the_map_as_it_was_and_no_temporary_file(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    notes.save(db, [{"cells": {"path": "D:\\a"}}], None)
    before = notes.notes_path(db).read_bytes()
    version = notes.load(db)["version"]

    def interrupted(src, dst):
        raise KeyboardInterrupt

    monkeypatch.setattr(notes.os, "replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        notes.save(db, [], version)
    assert notes.notes_path(db).read_bytes() == before
    assert not list(tmp_path.glob(".notes-*"))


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

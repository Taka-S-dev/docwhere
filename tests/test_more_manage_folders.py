"""The index window's folders tab, as the page asks it: what it reports, what it may change,
and what the user is told when an action cannot be done."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from docwhere import background, manage, notes
from docwhere.index import Index


@pytest.fixture
def folder(tmp_path) -> Path:
    root = tmp_path / "レシピ 集"  # a space and Japanese in the folder's name
    (root / "パン").mkdir(parents=True)
    (root / "soup.md").write_text("# スープ\n玉ねぎを炒める\n", encoding="utf-8")
    (root / "パン" / "食パン.md").write_text("# 食パン\n強力粉を捏ねる\n", encoding="utf-8")
    (root / "cake.docx").write_bytes(b"not a zip")  # unreadable
    return root


@pytest.fixture
def db(tmp_path, folder) -> Path:
    path = tmp_path / "db" / "index.db"
    index = Index(path)
    index.sync(folder)
    index.close()
    return path


@pytest.fixture
def queued(monkeypatch) -> list[Path]:
    calls: list[Path] = []
    monkeypatch.setattr(background, "request", lambda index, root: calls.append(Path(root)) or True)
    return calls


@pytest.fixture
def api(db, queued) -> manage.ManageApi:
    a = manage.ManageApi(db)
    a._trusted = True
    return a


def _dialog(api, answer):
    """A window whose folder dialog answers ``answer`` (a list of paths, or None for cancel)."""
    asked = []
    api._window = SimpleNamespace(create_file_dialog=lambda kind, **k: asked.append(kind) or answer)
    return asked


@pytest.fixture
def webview_stub(monkeypatch):
    import sys

    stub = SimpleNamespace(FileDialog=SimpleNamespace(FOLDER="folder", OPEN="open"))
    monkeypatch.setitem(sys.modules, "webview", stub)
    return stub


# ---- what the tab shows


def test_a_folder_added_but_not_read_yet_is_listed_as_pending(api, db, tmp_path):
    new = tmp_path / "new"
    new.mkdir()
    index = Index(db)
    with index.db:
        index.db.execute("INSERT INTO queue(key, path, requested_at) VALUES (?, ?, ?)",
                         ("k-new", str(new), time.time()))
        # an indexed folder queued to be read again is not "pending": it is already in the list
        index.db.execute("INSERT INTO queue(key, path, requested_at) VALUES (?, ?, ?)",
                         ("k-old", str(api.overview()["roots"][0]["path"]), time.time() + 1))
    index.close()
    out = api.overview()
    assert out["pending"] == [str(new)]
    assert len(out["roots"]) == 1


def test_a_folder_deleted_on_disk_is_still_listed_and_said_to_be_gone(api, folder):
    import shutil

    shutil.rmtree(folder)
    [root] = api.overview()["roots"]
    assert root["exists"] is False and root["path"] == str(folder)


def test_the_overview_names_the_map_row_for_a_folder_and_counts_rows_inside_it(api, db, folder):
    notes.save(db, [
        {"cells": {"path": str(folder), "kind": "料理", "note": " 家庭の献立 "}},
        {"cells": {"path": str(folder / "パン"), "kind": "パン"}},
        {"cells": {"path": "wiki:社内/料理", "kind": "wiki"}},  # a wiki row names no folder
        {"cells": {"path": "相対/パス", "kind": "x"}},  # nor does a relative path
        {"comment": "# メモ"},
    ], None)
    [root] = api.overview()["roots"]
    assert root["map"] == {"kind": "料理", "note": "家庭の献立"}
    assert root["map_inside"] == 1  # the bread folder's row
    # a folder the map does not name
    notes.save(db, [], notes.load(db)["version"])
    [root] = api.overview()["roots"]
    assert root["map"] is None and root["map_inside"] == 0


def test_the_overview_reports_the_reader_and_status_reports_only_the_reader(api, db, folder):
    index = Index(db)
    with index.db:
        index.db.execute(
            "INSERT INTO reader(id, pid, heartbeat, started, current, done, total, reading, seconds_left, estimated_at)"
            " VALUES (1, 7, ?, ?, ?, 10, 40, ?, 120, ?)",
            (time.time(), time.time() - 100, str(folder), json.dumps([["big.docx", 31.5]]), time.time()))
    index.close()
    reader = api.overview()["reader"]
    assert (reader["current"], reader["done"], reader["total"]) == (str(folder), 10, 40)
    assert reader["reading"] == [("big.docx", 31.5)] and reader["queued"] == []
    assert 0 < reader["rate"] < 1 and 100 <= reader["seconds_left"] <= 120
    status = api.status()
    assert set(status) == {"reader", "disk_low", "disk_min", "disk", "now"}  # no folder is counted
    assert status["reader"]["current"] == str(folder)


def test_the_folder_counts_follow_a_change_to_the_index_once_the_recount_time_is_up(api, db, folder, monkeypatch):
    assert api.overview()["roots"][0]["files"] == 3
    (folder / "pie.md").write_text("# パイ\n", encoding="utf-8")
    index = Index(db)
    index.sync(folder)
    index.close()
    # while reading goes on, the counts are made again at most every ROOTS_RECOUNT seconds
    assert api.overview()["roots"][0]["files"] == 3
    monkeypatch.setattr(manage, "ROOTS_RECOUNT", 0)
    assert api.overview()["roots"][0]["files"] == 4
    # a folder new since the last count is counted all the same
    other = folder.parent / "other"
    other.mkdir()
    (other / "x.md").write_text("# x\n", encoding="utf-8")
    monkeypatch.setattr(manage, "ROOTS_RECOUNT", 3600)
    index = Index(db)
    index.sync(other)
    index.close()
    assert {r["name"]: r["files"] for r in api.overview()["roots"]} == {"レシピ 集": 4, "other": 1}


def test_the_window_title_names_the_tab_and_ignores_an_unknown_one(api, monkeypatch):
    from docwhere import window

    set_to = []
    monkeypatch.setattr(window, "_set_window_title", set_to.append)
    assert api.tab_shown("map").endswith(" - 地図")
    assert api.tab_shown("<script>").endswith(" - 地図")  # not a tab: nothing changes
    assert set_to == [api._title()]


# ---- what the tab may change


def test_changes_and_unreadable_refuse_a_folder_not_in_the_index(api, tmp_path):
    for call in (api.changes, api.unreadable, api.rebuild, api.keep, lambda p: api.remove_exclude(p, "x")):
        with pytest.raises(LookupError, match="インデックスにありません"):
            call(str(tmp_path / "elsewhere"))


def test_a_folder_is_found_whatever_the_letter_case_or_trailing_separator(api, folder):
    assert api.changes(str(folder).upper() + "\\")["path"] == str(folder)


def test_update_hands_over_at_most_a_hundred_folders_and_refuses_the_lot_for_one_unknown(api, folder, queued, tmp_path):
    assert api.update([str(folder)] * 150) == {"queued": [str(folder)] * 100}
    queued.clear()
    with pytest.raises(LookupError):
        api.update([str(folder), str(tmp_path / "unknown")])
    assert queued == []  # checked before any is handed over
    assert api.update([]) == {"queued": []}


def test_stop_says_whether_a_reader_was_running_and_empties_the_queue(api, db, folder):
    assert api.stop() == {"stopped": False}
    index = Index(db)
    with index.db:
        index.db.execute("INSERT INTO reader(id, pid, heartbeat, started) VALUES (1, 9, ?, ?)", (time.time(), time.time()))
        index.db.execute("INSERT INTO queue(key, path, requested_at) VALUES ('k', ?, 0)", (str(folder),))
    index.close()
    assert api.stop() == {"stopped": True}
    index = Index(db)
    try:
        assert index.db.execute("SELECT count(*) FROM queue").fetchone()[0] == 0
        assert index.db.execute("SELECT stop FROM reader").fetchone()[0] == 1
    finally:
        index.close()


def test_add_folder_hands_a_new_folder_to_the_reader(api, queued, tmp_path, webview_stub):
    new = tmp_path / "お菓子"
    new.mkdir()
    asked = _dialog(api, [str(new)])
    assert api.add_folder() == {"added": str(new.resolve())}
    assert asked == ["folder"] and queued == [new.resolve()]


def test_add_folder_does_nothing_when_the_dialog_is_cancelled(api, queued, webview_stub):
    _dialog(api, None)
    assert api.add_folder() == {"added": None}
    _dialog(api, [])
    assert api.add_folder() == {"added": None}
    assert queued == []


def test_add_folder_keeps_a_folder_already_in_the_index_instead_of_reading_it_again(api, db, folder, queued, webview_stub):
    index = Index(db)
    index.mark_once(folder, time.time() + 3600)
    index.close()
    _dialog(api, [str(folder)])
    assert api.add_folder() == {"added": None, "known": str(folder.resolve())}
    assert queued == []
    assert api.overview()["roots"][0]["once_until"] is None  # added by hand: kept for good


def test_add_folder_says_so_when_the_chosen_folder_is_gone(api, tmp_path, webview_stub):
    _dialog(api, [str(tmp_path / "消えた")])
    with pytest.raises(NotADirectoryError, match="フォルダが見つかりません"):
        api.add_folder()


def test_an_exclusion_is_cut_to_two_hundred_letters(api, folder):
    out = api.add_exclude(str(folder), "x" * 500)
    assert out == {"added": ["x" * 200], "dropped": 0}
    assert api.add_exclude(str(folder), "x" * 300) == {"added": [], "dropped": 0}  # the same, once


def test_an_exclusion_drops_the_files_it_matches_and_removing_one_not_set_removes_nothing(api, folder):
    assert api.add_exclude(str(folder), "パン") == {"added": ["パン"], "dropped": 1}
    assert api.overview()["roots"][0]["files"] == 2
    assert api.remove_exclude(str(folder), "never-set") == {"removed": []}


def test_rebuild_keeps_what_the_folder_leaves_out(api, db, folder, queued):
    api.add_exclude(str(folder), "パン")
    assert api.rebuild(str(folder)) == {"queued": str(folder)}
    index = Index(db)
    try:
        assert index.excludes(folder) == ["パン"]
        assert index.db.execute("SELECT count(*) FROM files").fetchone()[0] == 0
    finally:
        index.close()
    assert queued == [folder]


def test_forget_takes_the_folder_out_and_a_second_forget_is_refused(api, folder):
    out = api.forget(str(folder))
    assert out["forgotten"] == str(folder)
    with pytest.raises(LookupError):
        api.forget(str(folder))


def test_unreadable_lists_at_most_the_limit_but_gives_the_whole_count(api, db, folder, monkeypatch):
    for i in range(4):
        (folder / f"bad{i}.docx").write_bytes(b"not a zip")
    index = Index(db)
    index.sync(folder)
    index.close()
    monkeypatch.setattr(manage, "MAX_UNREADABLE", 2)
    out = api.unreadable(str(folder))
    assert out["count"] == 5 and len(out["files"]) == 2
    assert out["partly"] == [] and out["partly_count"] == 0


def test_a_file_read_only_in_part_is_listed_with_its_note(api, db, folder):
    index = Index(db)
    with index.db:
        index.db.execute("UPDATE files SET note = '3 ページは画像のみ' WHERE path LIKE '%soup.md'")
    index.close()
    out = api.unreadable(str(folder))
    assert out["partly"] == [{"path": str(folder / "soup.md"), "note": "3 ページは画像のみ"}] and out["partly_count"] == 1


def test_reveal_opens_an_indexed_folder_and_refuses_anything_else(api, folder, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(manage.os, "startfile", opened.append, raising=False)
    assert api.reveal(str(folder)) == "フォルダを開きました"
    assert opened == [str(folder)]
    with pytest.raises(LookupError, match="インデックスにないファイル"):
        api.reveal(str(folder / "パン"))  # a folder inside, not one of the index's own
    with pytest.raises(LookupError):
        api.reveal(str(tmp_path))
    assert opened == [str(folder)]


def test_times_with_no_folder_counts_every_file_and_names_no_slowest(api):
    out = api.times()
    assert out["slowest"] == [] and {k["ext"] for k in out["kinds"]} == {".md", ".docx"}

"""The commands that look after the index and the settings, and how main() turns failures into exit codes."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from docwhere import __version__, background, cli, window
from docwhere.cli import main
from docwhere.index import Index, LowDisk, NewerIndex


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "索引" / "index.db"))
    monkeypatch.setattr(background, "spawn_detached", lambda arguments: None)
    monkeypatch.setattr(window, "available", lambda: False)


@pytest.fixture
def db(tmp_path) -> Path:
    return tmp_path / "索引" / "index.db"


@pytest.fixture
def recipes(tmp_path) -> Path:
    folder = tmp_path / "レシピ 集"
    (folder / "旧版").mkdir(parents=True)
    (folder / "パン.md").write_text("# パン\n予熱は 200 度。\n", encoding="utf-8")
    (folder / "旧版" / "パン.md").write_text("# パン\n予熱は 250 度。\n", encoding="utf-8")
    (folder / "メモ_bak.md").write_text("# メモ\n古い\n", encoding="utf-8")
    return folder


# ---- main ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("error", [FileNotFoundError("ない.md"), NotADirectoryError("not a folder: x"),
                                   LookupError("no previous search"), PermissionError("拒否"),
                                   LowDisk("the drive is almost full"), NewerIndex("written by a newer docwhere")])
def test_an_expected_failure_is_one_line_on_stderr_and_exit_2(capsys, monkeypatch, error):
    def fail(args):
        raise error

    monkeypatch.setattr(cli, "cmd_status", fail)
    assert main(["status"]) == 2
    captured = capsys.readouterr()
    assert captured.err == f"docwhere: {error}\n" and captured.out == ""


@pytest.mark.parametrize("message", ["database is locked", "database table is busy"])
def test_an_index_kept_busy_by_another_docwhere_says_to_try_again(capsys, monkeypatch, message):
    def busy(args):
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(cli, "cmd_status", busy)
    assert main(["status"]) == 2
    assert "is being updated by another docwhere and stayed busy; try again in a moment" in capsys.readouterr().err


def test_another_database_error_is_not_hidden(monkeypatch):
    def broken(args):
        raise sqlite3.OperationalError("no such table: files")

    monkeypatch.setattr(cli, "cmd_status", broken)
    with pytest.raises(sqlite3.OperationalError):
        main(["status"])


def test_version_and_a_missing_command_are_argparse_exits(capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["--version"])
    assert exit_.value.code == 0 and capsys.readouterr().out.strip() == f"docwhere {__version__}"
    with pytest.raises(SystemExit) as exit_:
        main([])
    assert exit_.value.code == 2


@pytest.mark.parametrize("argv", [["search"], ["show", "x"], ["viewer", "nowhere"], ["pictures", "maybe"],
                                  ["doc-reader", "slow"], ["search", "a", "-n", "ten"], ["forget"]])
def test_bad_arguments_exit_2_before_anything_runs(capsys, argv):
    with pytest.raises(SystemExit) as exit_:
        main(argv)
    assert exit_.value.code == 2 and "usage: docwhere" in capsys.readouterr().err


def test_db_option_picks_the_index_over_the_environment(tmp_path, capsys):
    other = tmp_path / "別 の 索引" / "index.db"
    assert main(["--db", str(other), "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["db"] == str(other)


# ---- index ----------------------------------------------------------------------------------------------------


def test_index_without_folders_exits_2(capsys):
    assert main(["index"]) == 2
    assert capsys.readouterr().err == "docwhere: give the folders to index\n"


def test_index_reports_each_folder_and_rebuild_reads_everything_again(recipes, capsys):
    assert main(["index", str(recipes)]) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith(f"{recipes.resolve()}: 3 files, 3 extracted, 0 removed, 0 unreadable (")
    assert main(["index", str(recipes)]) == 0
    assert "3 files, 0 extracted" in capsys.readouterr().out
    assert main(["index", str(recipes), "--rebuild"]) == 0
    assert "3 files, 3 extracted" in capsys.readouterr().out


def test_index_says_when_a_file_was_only_re_dated(recipes, capsys):
    import os

    main(["index", str(recipes)])
    later = time.time() + 100
    os.utime(recipes / "パン.md", (later, later))
    capsys.readouterr()
    main(["index", str(recipes)])
    assert "1 only re-dated (content unchanged, not read again)," in capsys.readouterr().out


def test_index_of_a_folder_that_does_not_exist_exits_2(tmp_path, capsys):
    assert main(["index", str(tmp_path / "ない")]) == 2
    assert "not a folder" in capsys.readouterr().err


def test_index_stop_says_whether_a_reader_was_running(capsys, monkeypatch):
    monkeypatch.setattr(background, "stop", lambda index: False)
    assert main(["index", "--stop"]) == 0
    assert capsys.readouterr().out == "no background reading was running\n"
    monkeypatch.setattr(background, "stop", lambda index: True)
    main(["index", "--stop"])
    assert capsys.readouterr().out == "background reading stopped (what it read is kept)\n"


def test_a_file_given_up_on_is_named(recipes, capsys, monkeypatch):
    from docwhere.index import SyncStats

    monkeypatch.setattr(Index, "sync", lambda self, root, **kw: SyncStats(files=1, failed=1, timed_out=[str(root / "重い.pdf")]))
    assert main(["index", str(recipes)]) == 0
    assert f"gave up on (took too long, listed as unreadable): {recipes / '重い.pdf'}" in capsys.readouterr().err


# ---- exclude ------------------------------------------------------------------------------------------------


def test_exclude_adds_lists_and_removes_patterns(recipes, capsys):
    main(["index", str(recipes)])
    root = recipes.resolve()
    capsys.readouterr()
    assert main(["exclude", str(recipes), "旧版", "*_bak*"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"{root}: now excluding 旧版, *_bak* (2 indexed files removed)"
    assert out[1].startswith(f"{root}: excluding 旧版 (")
    assert main(["exclude", str(recipes)]) == 0
    assert "*_bak*" in capsys.readouterr().out
    assert main(["exclude", str(recipes), "--remove", "旧版"]) == 0
    assert f"{root}: no longer excluding 旧版; the next search or index reads their files" in capsys.readouterr().out
    assert main(["exclude", str(recipes), "--clear"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == f"{root}: nothing excluded here"


def test_removing_a_pattern_that_was_not_set_exits_1(recipes, capsys):
    main(["exclude", str(recipes), "旧版"])
    capsys.readouterr()
    assert main(["exclude", str(recipes), "--remove", "ない", "旧版"]) == 1
    captured = capsys.readouterr()
    assert f"{recipes.resolve()}: was not excluding ない" in captured.err and "no longer excluding 旧版" in captured.out


def test_remove_without_patterns_exits_2(recipes, capsys):
    assert main(["exclude", str(recipes), "--remove"]) == 2
    assert "--remove needs the patterns to stop excluding" in capsys.readouterr().err


def test_remove_and_clear_cannot_be_given_together(recipes):
    with pytest.raises(SystemExit):
        main(["exclude", str(recipes), "--remove", "--clear"])


def test_a_pattern_the_index_refuses_exits_2(recipes, capsys, monkeypatch):
    def refuse(self, root, patterns):
        raise ValueError("a pattern cannot go above the folder: ../x")

    monkeypatch.setattr(Index, "add_excludes", refuse)
    assert main(["exclude", str(recipes), "../x"]) == 2
    assert capsys.readouterr().err == "docwhere: a pattern cannot go above the folder: ../x\n"


def test_patterns_set_on_an_outer_folder_are_shown_on_an_inner_one(recipes, capsys):
    inner = recipes / "旧版"
    main(["exclude", str(recipes), "*_bak*"])
    capsys.readouterr()
    assert main(["exclude", str(inner)]) == 0
    out = capsys.readouterr().out
    assert f"{inner.resolve()}: nothing excluded here" in out
    assert f"  also applies here: *_bak* (set on {recipes.resolve()})" in out


def test_excluding_in_a_folder_that_does_not_exist_exits_2(tmp_path, capsys):
    assert main(["exclude", str(tmp_path / "ない"), "x"]) == 2


# ---- forget -------------------------------------------------------------------------------------------------


def test_forget_says_what_it_removed_and_what_was_not_indexed(recipes, tmp_path, capsys):
    main(["index", str(recipes)])
    main(["exclude", str(recipes), "旧版"])
    capsys.readouterr()
    assert main(["forget", str(recipes), str(tmp_path / "ない")]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [f"{recipes.resolve()}: index removed, and no longer excluding 旧版", f"{(tmp_path / 'ない').resolve()}: not indexed"]
    main(["status", "--json"])
    assert json.loads(capsys.readouterr().out)["roots"] == []


def test_forgetting_an_outer_folder_forgets_the_ones_inside_and_an_inner_one_stays_searchable(recipes, capsys):
    inner = recipes / "旧版"
    main(["index", str(inner)])
    main(["index", str(recipes)])
    capsys.readouterr()
    assert main(["forget", str(inner)]) == 0
    assert f"its files stay searchable as part of {recipes.resolve()}" in capsys.readouterr().out
    main(["index", str(inner)])
    capsys.readouterr()
    assert main(["forget", str(recipes), str(inner)]) == 0
    out = capsys.readouterr().out
    assert f"  also forgotten, being inside it: {inner.resolve()}" in out
    assert f"{inner.resolve()}: not indexed" in out  # forgotten with the outer folder already


# ---- status -------------------------------------------------------------------------------------------------


def test_status_json_has_the_fields_troubleshooting_reads(recipes, db, capsys):
    (recipes / "壊れた.docx").write_bytes(b"not a zip")
    main(["index", str(recipes)])
    main(["exclude", str(recipes), "旧版"])
    capsys.readouterr()
    assert main(["status", "--json", "--errors"]) == 0
    raw = capsys.readouterr().out
    out = json.loads(raw)
    assert set(out) == {"db", "roots", "errors", "background", "read_times"} and raw.count("\n") == 1
    assert out["db"] == str(db) and out["background"] is None
    [root] = out["roots"]
    assert root["path"] == str(recipes.resolve()) and root["errors"] == 1
    assert root["excludes"][0]["pattern"] == "旧版" and "matched" in root["excludes"][0]
    assert out["errors"][0][0].endswith("壊れた.docx")
    assert {"files", "seconds", "average"} <= set(out["read_times"][".md"])
    main(["status", "--json"])
    assert json.loads(capsys.readouterr().out)["errors"] == []  # listed only with --errors


def test_status_lists_folders_exclusions_unreadable_files_and_reading_times(recipes, db, capsys):
    (recipes / "壊れた.docx").write_bytes(b"not a zip")
    main(["index", str(recipes)])
    main(["exclude", str(recipes), "*_bak*"])
    capsys.readouterr()
    assert main(["status", "--errors"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"index: {db}\n")
    assert f"  {recipes.resolve()}  " in out and " 1 unreadable" in out
    assert "    excluding: *_bak* (" in out
    assert f"  ! {recipes / '壊れた.docx'}: " in out
    assert "reading time by kind: .md " in out


def test_status_flags_a_folder_not_searched_for_long_and_one_searched_once(recipes, tmp_path, db, capsys, monkeypatch):
    once = tmp_path / "一度"
    once.mkdir()
    (once / "a.md").write_text("# a\nb\n", encoding="utf-8")
    main(["index", str(recipes)])
    main(["search", "b", "--in", str(once), "--once"])
    index = Index(db)
    with index.db:
        index.db.execute("UPDATE roots SET synced_at = ? WHERE path = ?", (time.time() - 100 * 86400, str(recipes.resolve())))
    index.close()
    capsys.readouterr()
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert f"! not searched for over {cli.STALE_DAYS} days" in out
    assert "(searched with --once: dropped after " in out
    assert f'to free their space: docwhere forget "{recipes.resolve()}"' in out


def test_status_shows_the_background_readers_progress(capsys, monkeypatch):
    class Reader:
        current, done, total, queued = r"C:\レシピ", 3, 10, ["D:\\b"]

        def seconds_left(self):
            return 90.0

    monkeypatch.setattr(background, "state", lambda index: Reader())
    assert main(["status"]) == 0
    line = capsys.readouterr().out.splitlines()[1]
    assert line.startswith(r"reading in the background: C:\レシピ: 3/10 files, about ")
    assert line.endswith(", then 1 more folder(s) (docwhere index --stop to stop it)")
    main(["status", "--json"])
    assert json.loads(capsys.readouterr().out)["background"] == {"folder": r"C:\レシピ", "read": 3, "files": 10,
                                                                "queued": ["D:\\b"], "about_seconds_left": 90}


def test_status_says_a_reader_is_starting_before_it_has_a_folder(capsys, monkeypatch):
    class Reader:
        current, done, total, queued = None, 0, 0, []

        def seconds_left(self):
            return None

    monkeypatch.setattr(background, "state", lambda index: Reader())
    main(["status"])
    assert "reading in the background: starting (docwhere index --stop to stop it)" in capsys.readouterr().out


# ---- settings ---------------------------------------------------------------------------------------------------


def test_viewer_title_is_set_and_shown(capsys):
    assert main(["viewer", "title"]) == 0
    assert capsys.readouterr().out.startswith("window title: ")
    assert main(["viewer", "title", "台所", "の", "資料"]) == 0
    assert capsys.readouterr().out == "window title: 台所 の 資料\n"


def test_viewer_pdf_sets_a_program_and_auto_clears_it(tmp_path, capsys):
    exe = tmp_path / "PDF 閲覧" / "Viewer.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    assert main(["viewer", "pdf"]) == 0
    assert capsys.readouterr().out == "PDF app: auto (Acrobat if installed, else the default PDF app)\n"
    assert main(["viewer", "pdf", str(exe), "-page", "{page}"]) == 0
    assert capsys.readouterr().out == f'PDF app: "{exe.resolve()}" -page {{page}} {{file}}\n'
    assert main(["viewer", "pdf", "auto"]) == 0
    assert "auto" in capsys.readouterr().out


def test_viewer_pdf_refuses_a_program_that_is_not_there_or_a_shell(tmp_path, capsys):
    assert main(["viewer", "pdf", str(tmp_path / "ない.exe")]) == 2
    assert capsys.readouterr().err.startswith("docwhere: ")
    shell = tmp_path / "cmd.exe"
    shell.write_bytes(b"")
    assert main(["viewer", "pdf", str(shell), "/c"]) == 2
    assert "PDF アプリに指定できません" in capsys.readouterr().err


def test_viewer_window_or_browser_is_remembered(capsys, monkeypatch):
    assert main(["viewer", "browser"]) == 0
    assert capsys.readouterr().out == "view pages open in the browser\n"
    assert main(["viewer", "window"]) == 0
    assert capsys.readouterr().out == "view pages open in the docwhere window (pywebview is not installed: pages will open in the browser)\n"
    monkeypatch.setattr(window, "available", lambda: True)
    assert main(["viewer", "status"]) == 0
    assert capsys.readouterr().out == "view pages open in the docwhere window\n"


def test_doc_reader_is_switched_and_reported(capsys):
    assert main(["doc-reader"]) == 0 and capsys.readouterr().out.startswith("doc-reader: office")
    assert main(["doc-reader", "fast"]) == 0 and capsys.readouterr().out.startswith("doc-reader: fast")
    assert main(["doc-reader", "office"]) == 0 and capsys.readouterr().out.startswith("doc-reader: office")


def test_pictures_status_does_not_change_the_setting(capsys):
    main(["pictures", "off"])
    capsys.readouterr()
    assert main(["pictures", "status"]) == 0
    assert capsys.readouterr().out.startswith("pictures: off")


# ---- clean, manage and the processes the commands start -----------------------------------------------------------


def test_clean_removes_saved_pages_snapshots_and_exports(db, capsys):
    views, snaps, renditions = (db.with_name(n) for n in ("views", "snap", "renditions"))
    for folder in (views, snaps, renditions / "excerpts"):
        folder.mkdir(parents=True)
    page = views / "20260101-000000.html"
    made = [page, views / "20260101-000000.sig", views / "index.html", views / "history.json", snaps / "a_p1.png",
            renditions / "0123.pdf", renditions / "excerpts" / "e.pdf"]
    for f in made:
        f.write_bytes(b"x" * 1024)
    keep = db.with_name("notes.csv")
    keep.write_text("path\n", encoding="utf-8")
    assert main(["clean"]) == 0
    assert capsys.readouterr().out.startswith("removed saved views, snapshots and PDF exports (")
    assert not any(f.exists() for f in made) and keep.exists()


def test_clean_with_nothing_saved_frees_nothing(capsys):
    assert main(["clean"]) == 0
    assert capsys.readouterr().out == "removed saved views, snapshots and PDF exports (0.0 MB)\n"


def test_manage_opens_the_window_on_the_tab_asked(capsys, monkeypatch):
    from docwhere import manage

    opened = []
    monkeypatch.setattr(manage, "open_manager", lambda path, tab: opened.append(tab) or True)
    for argv, tab in ((["manage"], "folders"), (["manage", "--map"], "map"), (["manage", "--search"], "search")):
        assert main(argv) == 0
        assert opened[-1] == tab and capsys.readouterr().out == "opened the index window\n"


def test_manage_without_a_window_fails_unless_an_update_was_handed_over(recipes, capsys, monkeypatch):
    from docwhere import manage

    asked = []
    monkeypatch.setattr(manage, "open_manager", lambda path, tab: False)
    monkeypatch.setattr(background, "request", lambda index, folder: asked.append(folder))
    assert main(["manage"]) == 1
    assert "the index window cannot open here" in capsys.readouterr().err
    assert main(["manage", "--update", str(recipes)]) == 0
    captured = capsys.readouterr()
    assert asked == [recipes.resolve()]
    assert f"updating in the background: {recipes.resolve()}" in captured.out and "docwhere status" in captured.err


def test_manage_update_without_folders_updates_every_indexed_one_and_refuses_a_missing_one(recipes, tmp_path, capsys, monkeypatch):
    from docwhere import manage

    asked = []
    monkeypatch.setattr(manage, "open_manager", lambda path, tab: True)
    monkeypatch.setattr(background, "request", lambda index, folder: asked.append(folder))
    main(["index", str(recipes)])
    assert main(["manage", "--update"]) == 0
    assert asked == [recipes.resolve()]
    assert main(["manage", "--update", str(tmp_path / "ない")]) == 2
    assert "not a folder" in capsys.readouterr().err and len(asked) == 1  # nothing handed over


def test_the_hidden_process_commands_hand_the_index_to_their_loop(db, tmp_path, monkeypatch):
    from docwhere import manage

    ran = []
    monkeypatch.setattr(background, "serve", lambda index: ran.append(("reader", index.path)) or 0)
    monkeypatch.setattr(window, "run", lambda path, page: ran.append(("window", path, page)))
    monkeypatch.setattr(manage, "run", lambda path, tab: ran.append(("manage", path, tab)))
    page = tmp_path / "view.html"
    assert main(["reader"]) == 0
    assert main(["window", str(page)]) == 0
    assert main(["manage-window", "--tab", "map"]) == 0
    assert ran == [("reader", db), ("window", db, page), ("manage", db, "map")]

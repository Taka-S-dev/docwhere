"""Saved result pages: the history page, pruning, and whether a page opens in the docwhere
window or the browser."""

from __future__ import annotations

import json
import os
import time
import types
from pathlib import Path

import pytest

from docwhere import viewer, window
from docwhere.viewer import VIEW_RETENTION, prune, save_view


@pytest.fixture
def fixed_clock(monkeypatch):
    """Every page written within the same second, as two quick views in a row are."""
    real = time.strftime

    def strftime(fmt, *args):
        return {"%Y%m%d-%H%M%S": "20260101-120000", "%Y-%m-%d %H:%M": "2026-01-01 12:00"}.get(fmt) or real(fmt, *args)

    monkeypatch.setattr(viewer.time, "strftime", strftime)


def _history(folder: Path) -> list[dict]:
    return json.loads((folder / "history.json").read_text(encoding="utf-8"))


# ---- the history page -------------------------------------------------------------------------


def test_pages_written_in_the_same_second_each_get_their_own_file(tmp_path, fixed_clock):
    folder = tmp_path / "views"
    names = [save_view(folder, f"<p>{i}</p>", f"質問 {i}", "").name for i in range(3)]
    assert names == ["20260101-120000.html", "20260101-120000-2.html", "20260101-120000-3.html"]
    assert [h["file"] for h in _history(folder)] == list(reversed(names))  # newest first
    assert (folder / names[0]).read_text(encoding="utf-8") == "<p>0</p>"


def test_the_history_page_lists_questions_and_answers_escaped(tmp_path):
    folder = tmp_path / "views"
    save_view(folder, "<p>x</p>", '<img src=x onerror="alert(1)">発酵時間は？', "30 分 <b>&</b>")
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert "<img src=x" not in page and "&lt;img src=x" in page
    assert "<b>&</b>" not in page and "&lt;b&gt;&amp;&lt;/b&gt;" in page
    assert viewer.STATIC_CSP in page  # the history page runs no script either


def test_a_question_without_an_answer_shows_no_empty_answer_line(tmp_path):
    folder = tmp_path / "views"
    save_view(folder, "<p>x</p>", "焼成温度", "")
    assert 'class="a"' not in (folder / "index.html").read_text(encoding="utf-8")


def test_the_same_question_again_replaces_its_entry_but_keeps_both_pages(tmp_path, fixed_clock):
    folder = tmp_path / "views"
    first = save_view(folder, "<p>1</p>", "発酵時間は？", "30 分")
    save_view(folder, "<p>x</p>", "焼成温度は？", "200 度")
    again = save_view(folder, "<p>2</p>", "発酵時間は？", "40 分")
    assert [(h["file"], h["title"], h["answer"]) for h in _history(folder)] == [
        (again.name, "発酵時間は？", "40 分"), ("20260101-120000-2.html", "焼成温度は？", "200 度")]
    assert first.exists()  # an earlier page stays for a tab still showing it
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert page.count("発酵時間は？") == 1 and "30 分" not in page


def test_a_damaged_history_is_started_again(tmp_path):
    folder = tmp_path / "views"
    folder.mkdir()
    (folder / "history.json").write_text("{not json", encoding="utf-8")
    out = save_view(folder, "<p>x</p>", "q", "a")
    assert [h["file"] for h in _history(folder)] == [out.name]


def test_entries_whose_pages_are_gone_leave_the_history(tmp_path):
    folder = tmp_path / "views"
    kept = save_view(folder, "<p>x</p>", "残る質問", "")
    entries = _history(folder) + [{"file": "20200101-000000.html", "title": "消える質問", "answer": "", "when": ""}]
    (folder / "history.json").write_text(json.dumps(entries), encoding="utf-8")  # its page was pruned meanwhile
    save_view(folder, "<p>z</p>", "新しい質問", "")
    titles = [h["title"] for h in _history(folder)]
    assert titles == ["新しい質問", "残る質問"] and kept.exists()
    assert "消える質問" not in (folder / "index.html").read_text(encoding="utf-8")


def test_the_history_page_links_pages_by_name_only(tmp_path):
    folder = tmp_path / "views"
    folder.mkdir()
    (folder / "20200101-000000.html").write_text("x", encoding="utf-8")
    entry = {"file": "..\\..\\20200101-000000.html", "title": "old", "answer": "", "when": ""}
    (folder / "history.json").write_text(json.dumps([entry]), encoding="utf-8")
    save_view(folder, "<p>x</p>", "q", "")
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert 'href="20200101-000000.html"' in page and "..\\" not in page


def test_a_page_written_with_no_open_is_signed_but_not_listed(tmp_path):
    folder = tmp_path / "views"
    db = tmp_path / "index.db"
    sign = lambda p: window.sign_page(db, p)
    listed = save_view(folder, "<p>x</p>", "表示した質問", "", sign=sign)
    before = (folder / "index.html").read_bytes()
    quiet = save_view(folder, "<p>y</p>", "パスだけの質問", "", sign=sign, listed=False)
    assert [h["file"] for h in _history(folder)] == [listed.name]
    assert (folder / "index.html").read_bytes() == before and window.page_signed(db, folder / "index.html")
    assert window.page_signed(db, quiet)
    # nor does it count as a page before or after another in the reading window
    assert window.history_neighbours(folder, listed.name) == (None, None)


def test_a_first_page_written_with_no_open_makes_no_history(tmp_path):
    folder = tmp_path / "views"
    save_view(folder, "<p>y</p>", "q", "", listed=False)
    assert not (folder / "history.json").exists() and not (folder / "index.html").exists()


def test_history_pages_are_pruned_but_the_history_page_itself_never_is(tmp_path):
    folder = tmp_path / "views"
    folder.mkdir()
    old = time.time() - VIEW_RETENTION["max_age"] - 3600
    for i in range(VIEW_RETENTION["min_keep"] + 5):
        page = folder / f"2020010{i:02d}-000000.html"
        page.write_text("x", encoding="utf-8")
        os.utime(page, (old, old))
    (folder / "index.html").write_text("history", encoding="utf-8")
    os.utime(folder / "index.html", (old, old))
    save_view(folder, "<p>x</p>", "q", "")
    pages = sorted(folder.glob("[0-9]*.html"))
    assert len(pages) == VIEW_RETENTION["min_keep"]  # the newest few stay, however old
    assert (folder / "index.html").exists()


# ---- pruning ----------------------------------------------------------------------------------


def _files(folder: Path, count: int, size: int = 10, age: float = 0) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time()
    out = []
    for i in range(count):
        f = folder / f"{i:04d}.html"
        f.write_bytes(b"x" * size)
        stamp = now - age - i  # 0000 is the newest
        os.utime(f, (stamp, stamp))
        out.append(f)
    return out


def test_the_newest_files_stay_however_many_old_or_heavy(tmp_path):
    files = _files(tmp_path, 5, size=1000, age=10**6)
    assert prune(tmp_path, "*.html", min_keep=5, max_keep=0, max_age=0, max_bytes=0) == 0
    assert all(f.exists() for f in files)


def test_files_past_the_count_go_oldest_first(tmp_path):
    files = _files(tmp_path, 6)
    assert prune(tmp_path, "*.html", min_keep=1, max_keep=4, max_age=10**6, max_bytes=10**6) == 20
    assert [f.exists() for f in files] == [True, True, True, True, False, False]


def test_files_too_old_go(tmp_path):
    files = _files(tmp_path, 3)
    stale = time.time() - 7200
    os.utime(files[2], (stale, stale))
    prune(tmp_path, "*.html", min_keep=1, max_keep=10, max_age=3600, max_bytes=10**6)
    assert [f.exists() for f in files] == [True, True, False]


def test_files_that_would_make_the_folder_too_heavy_go_and_lighter_ones_after_them_may_stay(tmp_path):
    files = _files(tmp_path, 4, size=100)
    files[1].write_bytes(b"x" * 1000)
    os.utime(files[1], (time.time() - 1, time.time() - 1))
    freed = prune(tmp_path, "*.html", min_keep=1, max_keep=10, max_age=10**6, max_bytes=350)
    assert [f.exists() for f in files] == [True, False, True, True] and freed == 1000


def test_pruning_touches_only_files_of_its_pattern(tmp_path):
    _files(tmp_path, 3, age=10**6)
    other = tmp_path / "keep.txt"
    other.write_text("x", encoding="utf-8")
    os.utime(other, (0, 0))
    prune(tmp_path, "[0-9]*.html", min_keep=0, max_keep=0, max_age=0, max_bytes=0)
    assert list(tmp_path.iterdir()) == [other]


def test_a_file_that_cannot_be_deleted_is_left_for_next_time(tmp_path, monkeypatch):
    files = _files(tmp_path, 2)
    real = Path.unlink

    def locked(self, *args, **kwargs):
        if self == files[1]:
            raise PermissionError("open in a browser")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    assert prune(tmp_path, "*.html", min_keep=0, max_keep=0, max_age=10**6, max_bytes=10**6) == 10
    assert not files[0].exists() and files[1].exists()


def test_an_empty_or_missing_folder_frees_nothing(tmp_path):
    assert prune(tmp_path / "nowhere", "*.html", 0, 0, 0, 0) == 0
    assert prune(tmp_path, "*.html", 0, 0, 0, 0) == 0


# ---- window or browser ------------------------------------------------------------------------


@pytest.fixture
def opened(monkeypatch):
    """Where pages were sent: the window (show) or the browser (start_file); neither is real."""
    from docwhere import opener

    record = {"window": [], "browser": [], "built": [], "available": True, "shows": True}
    monkeypatch.setattr(window, "available", lambda: record["available"])
    monkeypatch.setattr(window, "show", lambda db, page: record["window"].append(Path(page)) or record["shows"])
    monkeypatch.setattr(opener, "start_file", lambda path: record["browser"].append(Path(path)))
    return record


def _show(db: Path, opened: dict, browser: bool = False, open_it: bool = True) -> Path:
    from docwhere.present import show_page

    options = types.SimpleNamespace(browser=browser, answer="二次発酵は 40 分")

    def build(in_window):
        opened["built"].append(in_window)
        return f"<p>{in_window}</p>"

    return Path(show_page(db, build, "発酵時間は？", options, open_it))


def test_a_page_opens_in_the_window_by_default_and_is_signed(tmp_path, opened):
    db = tmp_path / "index.db"
    out = _show(db, opened)
    assert opened["window"] == [out] and opened["browser"] == [] and opened["built"] == [True]
    assert window.page_signed(db, out) and out.parent == tmp_path / "views"


def test_a_page_opens_in_the_browser_when_that_is_the_setting(tmp_path, opened):
    db = tmp_path / "index.db"
    window.set_mode(db, "browser")
    out = _show(db, opened)
    assert opened["browser"] == [out] and opened["window"] == [] and opened["built"] == [False]


def test_asking_for_the_browser_once_overrides_the_window_setting(tmp_path, opened):
    out = _show(tmp_path / "index.db", opened, browser=True)
    assert opened["browser"] == [out] and opened["window"] == [] and opened["built"] == [False]


def test_a_window_that_cannot_start_falls_back_to_the_browser_and_says_so(tmp_path, opened, capsys):
    opened["shows"] = False
    out = _show(tmp_path / "index.db", opened)
    assert opened["window"] == [out] and opened["browser"] == [out]
    assert "opening the page in the browser" in capsys.readouterr().err


def test_without_pywebview_the_page_is_built_for_and_opened_in_the_browser(tmp_path, opened):
    opened["available"] = False
    out = _show(tmp_path / "index.db", opened)
    assert opened["built"] == [False] and opened["window"] == [] and opened["browser"] == [out]


def test_no_open_writes_the_page_and_opens_nothing(tmp_path, opened):
    out = _show(tmp_path / "index.db", opened, open_it=False)
    assert out.exists() and opened["window"] == [] and opened["browser"] == [] and opened["built"] == [False]
    assert not (out.parent / "history.json").exists()


def test_a_page_that_could_not_be_signed_still_opens_and_says_why(tmp_path, opened, capsys, monkeypatch):
    def refuse(db, page):
        raise PermissionError("the key belongs to another user")

    monkeypatch.setattr(window, "sign_page", refuse)
    out = _show(tmp_path / "index.db", opened)
    assert opened["window"] == [out]
    assert "not signed" in capsys.readouterr().err


def test_the_viewer_command_switches_and_reports_where_pages_open(tmp_path, capsys, monkeypatch):
    from docwhere.cli import main

    db = str(tmp_path / "index.db")
    monkeypatch.setattr(window, "available", lambda: False)
    assert main(["--db", db, "viewer", "browser"]) == 0
    assert "open in the browser" in capsys.readouterr().out
    assert main(["--db", db, "viewer", "window"]) == 0
    out = capsys.readouterr().out
    assert "docwhere window" in out and "pywebview is not installed" in out
    assert window.mode(Path(db)) == "window"

"""How a result reaches the user: the evidence options read in order, the page saved and opened
where the user chose, the terms marked in a terminal, the progress lines of a long read, and
the settings file those choices are kept in."""

from __future__ import annotations

import argparse
import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from docwhere import present, progress, settings
from docwhere.index import SyncProgress

# ---- --quote, --figure and --note


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(exit_on_error=False)
    p.add_argument("--quote", action=present.EvidenceStep, default=[])
    p.add_argument("--figure", action=present.EvidenceStep, default=[])
    p.add_argument("--note", action=present.EvidenceStep, default="")
    return p


def test_evidence_is_kept_in_the_order_given_with_each_note_on_the_piece_before_it():
    args = _parser().parse_args(["--quote", "生地を寝かせる", "--note", "発酵の手順", "--figure", "図 2",
                                 "--quote", "180 度で焼く"])
    assert args.steps == [("quote", "生地を寝かせる", "発酵の手順"), ("figure", "図 2", ""), ("quote", "180 度で焼く", "")]
    assert args.quote == ["生地を寝かせる", "180 度で焼く"] and args.figure == ["図 2"]


def test_a_note_with_nothing_before_it_or_a_second_note_is_refused(capsys):
    with pytest.raises(SystemExit):
        _parser().parse_args(["--note", "何の説明か"])
    assert "give that first" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        _parser().parse_args(["--quote", "a", "--note", "x", "--note", "y"])
    assert "one --note per" in capsys.readouterr().err


# ---- the page shown


@pytest.fixture
def shown(monkeypatch, tmp_path):
    """Where a page went: the docwhere window, the browser, or nowhere."""
    from docwhere import opener, window

    went = {"window": [], "browser": [], "signed": []}
    monkeypatch.setattr(window, "sign_page", lambda db, path: went["signed"].append(path))
    monkeypatch.setattr(window, "available", lambda: True)
    monkeypatch.setattr(window, "show", lambda db, page: went["window"].append(page) or True)
    monkeypatch.setattr(opener, "start_file", lambda path: went["browser"].append(path))
    return went


def _options(**k):
    return SimpleNamespace(**{"browser": False, "answer": "", **k})


def test_a_page_opens_in_the_window_built_for_the_window(tmp_path, shown):
    built = []
    out = present.show_page(tmp_path / "index.db", lambda in_window: built.append(in_window) or "<p>パン</p>",
                            "パン", _options(), True)
    assert built == [True] and shown["window"] == [Path(out)] and shown["browser"] == []
    assert Path(out).read_text(encoding="utf-8") == "<p>パン</p>" and Path(out) in shown["signed"]
    assert "パン" in (tmp_path / "views" / "history.json").read_text(encoding="utf-8")


def test_a_page_asked_for_the_browser_opens_there_built_for_it(tmp_path, shown):
    built = []
    out = present.show_page(tmp_path / "index.db", lambda in_window: built.append(in_window) or "<p/>",
                            "t", _options(browser=True), True)
    assert built == [False] and shown["browser"] == [out] and shown["window"] == []


def test_a_window_that_cannot_start_falls_back_to_the_browser_and_says_why(tmp_path, shown, monkeypatch, capsys):
    from docwhere import window

    monkeypatch.setattr(window, "show", lambda db, page: False)
    out = present.show_page(tmp_path / "index.db", lambda in_window: "<p/>", "t", _options(), True)
    assert shown["browser"] == [out]
    assert "opening the page in the browser" in capsys.readouterr().err


def test_without_pywebview_the_page_is_built_for_the_browser(tmp_path, shown, monkeypatch, capsys):
    from docwhere import window

    monkeypatch.setattr(window, "available", lambda: False)
    built = []
    out = present.show_page(tmp_path / "index.db", lambda in_window: built.append(in_window) or "<p/>", "t", _options(), True)
    assert built == [False] and shown["browser"] == [out]


def test_a_page_written_only_for_its_path_is_not_opened_or_listed(tmp_path, shown):
    out = present.show_page(tmp_path / "index.db", lambda in_window: "<p/>", "隠す", _options(), False)
    assert Path(out).is_file() and shown["window"] == shown["browser"] == []
    history = tmp_path / "views" / "history.json"
    assert not history.exists() or "隠す" not in history.read_text(encoding="utf-8")


def test_a_page_that_cannot_be_signed_is_still_shown_and_the_reason_given(tmp_path, shown, monkeypatch, capsys):
    from docwhere import window

    def refuse(db, path):
        raise PermissionError("the key file is not yours")

    monkeypatch.setattr(window, "sign_page", refuse)
    out = present.show_page(tmp_path / "index.db", lambda in_window: "<p/>", "t", _options(), True)
    assert Path(out).is_file()
    err = capsys.readouterr().err
    assert "was not signed" in err and "the key file is not yours" in err


def test_while_a_page_for_the_window_is_made_the_window_may_be_told_what_is_slow(tmp_path, shown, monkeypatch):
    from docwhere import window
    from docwhere.viewer import EXPORT_NOTICE

    said, during = [], []
    monkeypatch.setattr(window, "notify", lambda db, text: said.append((db, text)))

    def build(in_window):
        during.append(EXPORT_NOTICE.get())
        if EXPORT_NOTICE.get():
            EXPORT_NOTICE.get()("Word を PDF にしています…")
        return "<p/>"

    db = tmp_path / "index.db"
    present.show_page(db, build, "t", _options(), True)
    present.show_page(db, build, "t", _options(browser=True), True)  # no window to tell
    assert said == [(db, "Word を PDF にしています…")] and during[1] is None
    assert EXPORT_NOTICE.get() is None  # only while the page is made


def test_the_history_keeps_where_each_answer_was_looked_for(tmp_path, shown):
    db = tmp_path / "index.db"
    present.show_page(db, lambda in_window: "<p/>", "発酵の時間", _options(), True)
    present.show_page(db, lambda in_window: "<p/>", "焼成の温度", _options(), True, source="wiki")
    history = json.loads((tmp_path / "views" / "history.json").read_text(encoding="utf-8"))
    assert [(h["title"], h["source"]) for h in history] == [("焼成の温度", "wiki"), ("発酵の時間", "files")]
    listed = (tmp_path / "views" / "index.html").read_text(encoding="utf-8")
    # each row names where its answer was looked for among the row's facts
    assert listed.index("焼成の温度") < listed.index(">wiki</span>") < listed.index("発酵の時間") < listed.index(">手元の資料</span>")


def test_an_entry_of_an_older_history_is_listed_without_a_source(tmp_path):
    from docwhere.viewer import save_view

    folder = tmp_path / "views"
    save_view(folder, "<p/>", "古い質問", "")
    save_view(folder, "<p/>", "新しい質問", "", source="unknown")  # not one of the sources: not kept
    assert all("source" not in h for h in json.loads((folder / "history.json").read_text(encoding="utf-8")))
    listed = (folder / "index.html").read_text(encoding="utf-8")
    assert "手元の資料" not in listed and ">wiki<" not in listed


def test_each_word_and_powerpoint_file_to_export_is_said_before_it_is_exported(tmp_path, monkeypatch):
    from docwhere import rendition, viewer

    for name in ("手順.docx", "説明.pptx", "済み.docx", "表.pdf"):
        (tmp_path / name).write_bytes(b"x")
    exported = {str(tmp_path / "済み.docx")}  # exported before: nothing to wait for
    monkeypatch.setattr(rendition, "as_pdf", lambda path, cache, export=True: tmp_path / "x.pdf" if path in exported else None)
    order = []
    monkeypatch.setattr(viewer, "_paged", lambda hit, renditions, export=True: order.append(("paged", Path(hit["path"]).name)) or hit)
    hits = [{"path": str(tmp_path / n)} for n in ("手順.docx", "表.pdf", "説明.pptx", "手順.docx", "済み.docx")]
    token = viewer.EXPORT_NOTICE.set(lambda text: order.append(("said", text)))
    try:
        assert viewer._paged_all(hits, tmp_path / "renditions") == hits
    finally:
        viewer.EXPORT_NOTICE.reset(token)
    assert order == [("said", "Word を PDF にしています…（2 件中 1 件）"), ("paged", "手順.docx"), ("paged", "表.pdf"),
                     ("said", "PowerPoint を PDF にしています…（2 件中 2 件）"), ("paged", "説明.pptx"),
                     ("paged", "手順.docx"), ("paged", "済み.docx")]
    order.clear()
    viewer._paged_all(hits[:1], tmp_path / "renditions")  # nobody to tell: nothing is looked up
    assert order == [("paged", "手順.docx")]


# ---- terms marked in a terminal


def _terminal(monkeypatch) -> None:
    # set inside the test: pytest puts its own stdout back between a fixture and the test
    monkeypatch.setattr(present.sys, "stdout", SimpleNamespace(isatty=lambda: True))
    monkeypatch.delenv("NO_COLOR", raising=False)


def test_terms_are_marked_ignoring_case_and_overlaps_are_marked_once(monkeypatch):
    _terminal(monkeypatch)
    on, off = "\x1b[1;33m", "\x1b[0m"
    assert present.highlight("Bake the BREAD", ["bread", "bake"]) == f"{on}Bake{off} the {on}BREAD{off}"
    assert present.highlight("パンパン", ["パン"]) == f"{on}パンパン{off}"
    assert present.highlight("abcd", ["abc", "bcd"]) == f"{on}abcd{off}"
    assert present.highlight("abc", ["", "zz"]) == "abc"


def test_nothing_is_marked_when_the_output_is_not_a_terminal_or_colour_is_off(monkeypatch):
    _terminal(monkeypatch)
    monkeypatch.setenv("NO_COLOR", "1")
    assert present.highlight("bread", ["bread"]) == "bread"
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setattr(present.sys, "stdout", io.StringIO())
    assert present.highlight("bread", ["bread"]) == "bread"


# ---- progress of a long read


def test_durations_change_unit_at_a_minute_and_an_hour():
    assert [progress.duration(s) for s in (0, 59.9, 60, 3599, 3600, 90061)] == ["0s", "59s", "1m 00s", "59m 59s", "1h 00m", "25h 01m"]


def test_a_terminal_line_is_rewritten_in_place_and_ends_once(monkeypatch):
    clock = [50.0]
    monkeypatch.setattr(progress.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(progress.shutil, "get_terminal_size", lambda: SimpleNamespace(columns=61))
    out = io.StringIO()
    report = progress.Reporter("reading パン", out, live=True)
    report(SyncProgress(0, 4, [(Path("生地.docx"), 1.0)]))
    clock[0] += 2
    report(SyncProgress(4, 4, []))
    report(SyncProgress(4, 4, []))  # after the end: nothing
    first, second = out.getvalue().split("\r")[1:]
    # a slow file is named on a terminal even before it is slow, and the line fills the width
    assert first == "reading パン: 0/4 files (0%); reading 生地.docx".ljust(60)
    assert second == "reading パン: 4/4 files (100%) in 2s".ljust(60) + "\n"


def test_the_readers_own_estimate_is_preferred_to_the_rate():
    report = progress.Reporter("x", io.StringIO(), live=False)
    report.started = 0.0
    line = report.line(SyncProgress(10, 100, [], seconds_left=3700), 10.0)
    assert line == "x: 10/100 files (10%), 1.0 files/s, about 1h 01m left"
    # under a second in, no rate is guessed
    assert report.line(SyncProgress(1, 100, []), 0.5) == "x: 1/100 files (1%)"


def test_an_empty_folder_reads_as_done():
    out = io.StringIO()
    progress.Reporter("x", out, live=False)(SyncProgress(0, 0, []))
    assert out.getvalue() == "x: 0/0 files (0%) in 0s\n"


# ---- the settings file


def test_settings_are_not_read_from_a_folder_others_can_write_to(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    settings.save_settings(db, viewer="browser")
    monkeypatch.setattr(settings, "private", lambda folder: False)
    assert settings.load_settings(db) == {}


def test_reading_without_office_and_counting_pictures_follow_the_saved_choice(tmp_path):
    db = tmp_path / "index.db"
    assert settings.read_without_office(db) is False and settings.count_pictures(db) is True
    settings.save_settings(db, doc_reader="fast", count_pictures=False)
    assert settings.read_without_office(db) is True and settings.count_pictures(db) is False
    settings.save_settings(db, doc_reader="office", count_pictures=0)  # only False turns it off
    assert settings.read_without_office(db) is False and settings.count_pictures(db) is True


def test_how_a_source_is_named_falls_back_to_from_the_folder(tmp_path):
    db = tmp_path / "index.db"
    assert settings.cite_mode(db) == "root"
    settings.save_settings(db, cite_path="full")
    assert settings.cite_mode(db) == "full"
    settings.save_settings(db, cite_path="everything")
    assert settings.cite_mode(db) == "root"


def test_a_source_is_named_from_the_outermost_indexed_folder_it_lies_in():
    path = r"D:\レシピ\パン\食パン.docx"
    roots = [r"D:\レシピ\パン", r"d:\レシピ", r"D:\レシピ2"]
    assert settings.cite_name(path, "root", roots) == "レシピ\\パン\\食パン.docx"
    assert settings.cite_name(path, "root", [r"D:\レシ"]) == "食パン.docx"  # a name's start is not a folder
    assert settings.cite_name(path, "root", []) == "食パン.docx"
    assert settings.cite_name(path, "name", roots) == "食パン.docx"
    assert settings.cite_name(path, "full", roots) == path
    assert settings.cite_name(r"D:\a.md", "root", ["D:\\"]) == "D:\\a.md"  # a drive is named by its letter


def test_a_folder_not_made_yet_is_judged_by_the_folder_it_would_be_made_in(tmp_path):
    assert settings.private(tmp_path / "not" / "yet") == settings.private(tmp_path)


def test_a_save_waits_while_the_settings_file_is_being_read_and_then_goes_through(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    settings.save_settings(db, title="台所")
    real, refused = settings.os.replace, []

    def busy_twice(src, dst):
        if len(refused) < 2:
            refused.append(1)
            raise PermissionError(13, "in use")
        real(src, dst)

    monkeypatch.setattr(settings.os, "replace", busy_twice)
    settings.save_settings(db, zoom=1.5)
    assert settings.load_settings(db) == {"title": "台所", "zoom": 1.5} and len(refused) == 2


def test_a_save_gives_up_on_a_file_held_too_long_and_leaves_no_temporary_file(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    settings.save_settings(db, title="台所")
    monkeypatch.setattr(settings, "SAVE_WAIT", 0.05)

    def held(src, dst):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(settings.os, "replace", held)
    with pytest.raises(PermissionError):
        settings.save_settings(db, zoom=1.5)
    assert json.loads(settings.settings_path(db).read_text(encoding="utf-8")) == {"title": "台所"}
    assert not list(tmp_path.glob("settings.*.tmp"))


def test_a_save_while_another_window_holds_the_lock_too_long_says_so(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    settings.save_settings(db, title="台所")
    monkeypatch.setattr(settings, "SAVE_WAIT", 0.1)
    held, release = threading.Event(), threading.Event()

    def hold():
        with settings._locked(settings.settings_path(db).with_name("settings.lock")):
            held.set()
            release.wait(5)

    other = threading.Thread(target=hold)
    other.start()
    held.wait(5)
    try:
        with pytest.raises(TimeoutError, match="ほかの窓が保存を続けています"):
            settings.save_settings(db, zoom=1.5)
    finally:
        release.set()
        other.join(5)
    settings.save_settings(db, zoom=1.5)  # free again
    assert settings.load_settings(db) == {"title": "台所", "zoom": 1.5}

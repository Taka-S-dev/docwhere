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


def test_search_json_is_one_compact_line(recipes, capsys):
    capsys.readouterr()
    main(["search", "予熱", "--in", str(recipes), "--json"])
    raw = capsys.readouterr().out
    assert raw.count("\n") == 1 and '", "' not in raw and '": ' not in raw


def test_regex_and_name_searches_say_their_mode(recipes, capsys):
    assert _search(capsys, r"\d+ 度", "--regex", "--in", str(recipes))["mode"] == "text regex"
    assert _search(capsys, "パン", "--name", "--regex", "--in", str(recipes))["mode"] == "name regex"


def test_a_search_that_finds_nothing_suggests_the_parts_that_are_there(recipes, capsys):
    out = _search(capsys, "オーブンレンジ", "--in", str(recipes))
    assert out["hits"] == [] and out["suggest"] == [{"term": "オーブンレンジ", "part": "オーブン", "sections": 1}]
    assert main(["search", "オーブンレンジ", "--in", str(recipes)]) == 0
    captured = capsys.readouterr()
    assert captured.out == "no hits\n" and "not found as written; these parts of it are in the documents: オーブン (1)" in captured.err


def test_no_update_skips_the_change_scan_and_says_reading_was_not_checked(recipes, capsys):
    _search(capsys, "予熱", "--in", str(recipes))
    (recipes / "新しい.md").write_text("# 新\n予熱を忘れない\n", encoding="utf-8")
    out = _search(capsys, "予熱", "--in", str(recipes), "--no-update")
    assert out["reading"] == {"complete": None} and out["changed"] is None
    assert out["index"] == {"files": 0, "updated": 0, "removed": 0}
    assert all(not h["path"].endswith("新しい.md") for h in out["hits"])


def test_keep_changed_searches_a_modified_file_as_last_read_and_marks_its_hits(recipes, capsys):
    import os

    _search(capsys, "予熱", "--in", str(recipes))
    bread = recipes / "パン.md"
    bread.write_text(bread.read_text(encoding="utf-8").replace("200 度", "180 度"), encoding="utf-8")
    later = bread.stat().st_mtime + 5
    os.utime(bread, (later, later))
    out = _search(capsys, "予熱", "--in", str(recipes), "--keep-changed")
    assert out["changed"] == {"count": 1, "kept": True, "files": [str(bread)]}
    hit = next(h for h in out["hits"] if h["path"] == str(bread))
    assert hit["changed_since_read"] is True and "200 度" in hit["line"]
    assert main(["search", "予熱", "--in", str(recipes), "--keep-changed"]) == 0
    captured = capsys.readouterr()
    assert "! modified since it was read; this is the earlier content" in captured.out
    assert "1 file(s) modified since they were read were searched as last read" in captured.err
    out = _search(capsys, "予熱", "--in", str(recipes))  # without it, the file is read again
    assert out["changed"]["kept"] is False and "180 度" in next(h for h in out["hits"] if h["path"] == str(bread))["line"]


def test_once_says_when_the_folder_leaves_the_index_and_keeps_one_indexed_before(recipes, tmp_path, capsys):
    other = tmp_path / "一度だけ"
    other.mkdir()
    (other / "a.md").write_text("# a\n予熱\n", encoding="utf-8")
    assert main(["index", str(recipes)]) == 0
    out = _search(capsys, "予熱", "--in", str(recipes), "--in", str(other), "--once")
    assert out["once"]["folders"] == [str(other.resolve())] and out["once"]["kept"] == [str(recipes.resolve())]
    assert len(out["once"]["dropped_after"]) == len("2026-01-01 00:00")
    assert main(["search", "予熱", "--in", str(other), "--once"]) == 0
    err = capsys.readouterr().err
    assert "not kept: dropped from the index after" in err and str(other.resolve()) in err


def test_a_folder_searched_once_is_dropped_after_its_day(recipes, db, capsys, monkeypatch):
    _search(capsys, "予熱", "--in", str(recipes), "--once")
    monkeypatch.setattr(background.time, "time", lambda: 10 ** 11)
    assert main(["search", "予熱", "--in", str(recipes)]) == 0
    assert f"dropped from the index (searched with --once a day ago): {recipes.resolve()}" in capsys.readouterr().err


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


def test_when_no_indexed_folder_can_be_reached_the_search_exits_2(tmp_path, capsys):
    gone = tmp_path / "共有"
    gone.mkdir()
    main(["index", str(gone)])
    gone.rmdir()
    capsys.readouterr()
    assert main(["search", "予熱"]) == 2
    assert "none of the indexed folders can be reached now" in capsys.readouterr().err


def test_searching_a_folder_that_does_not_exist_exits_2(tmp_path, capsys):
    assert main(["search", "予熱", "--in", str(tmp_path / "ない")]) == 2
    assert capsys.readouterr().err.startswith("docwhere: not a folder")


def test_text_output_lists_each_hit_with_its_heading_place_and_path(recipes, capsys):
    capsys.readouterr()
    assert main(["search", "強力粉", "--in", str(recipes)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(" 1. パン.md  パンの焼き方 > 生地  L")
    assert "強力粉" in lines[1] and lines[2].strip() == str(recipes / "パン.md")


def test_more_matches_than_shown_are_counted_on_stderr(tmp_path, capsys):
    folder = tmp_path / "多い"
    folder.mkdir()
    (folder / "a.md").write_text("".join(f"## 節 {i}\n塩をひとつまみ。\n\n" for i in range(6)), encoding="utf-8")
    capsys.readouterr()
    assert main(["search", "塩", "--in", str(folder), "--per-file", "2"]) == 0
    assert "6 section(s) in 1 file(s) matched; 2 shown (at most 2 a file)" in capsys.readouterr().err


def test_an_unreadable_file_is_counted_on_stderr_and_listed_in_the_json(recipes, capsys):
    (recipes / "壊れた.docx").write_bytes(b"not a zip")
    capsys.readouterr()
    assert main(["search", "予熱", "--in", str(recipes)]) == 0
    assert "1 file(s) here could not be searched; see: docwhere status --errors" in capsys.readouterr().err
    out = _search(capsys, "予熱", "--in", str(recipes))
    assert out["unreadable_count"] == 1 and out["unreadable"][0]["path"].endswith("壊れた.docx") and out["unreadable"][0]["error"]


def test_exclusions_that_left_files_out_are_said(recipes, capsys):
    (recipes / "旧版").mkdir()
    (recipes / "旧版" / "古い.md").write_text("# 古い\n予熱 250 度\n", encoding="utf-8")
    assert main(["exclude", str(recipes), "旧版"]) == 0
    capsys.readouterr()
    assert main(["search", "予熱", "--in", str(recipes)]) == 0
    assert "left out by exclusions, not searched: 旧版 (1); see: docwhere status" in capsys.readouterr().err
    out = _search(capsys, "予熱", "--in", str(recipes))
    assert out["excludes"] == [{"pattern": "旧版", "set_on": str(recipes.resolve()), "left_out": 1}]
    assert out["excluded_roots"] == []
    out = _search(capsys, "予熱", "--in", str(recipes), "--no-update")
    assert out["excludes"] == [{"pattern": "旧版", "set_on": str(recipes.resolve()), "left_out": None}]


def test_searching_inside_an_excluded_folder_says_the_folder_itself_is_excluded(recipes, capsys):
    inner = recipes / "旧版"
    inner.mkdir()
    (inner / "古い.md").write_text("# 古い\n予熱\n", encoding="utf-8")
    main(["exclude", str(recipes), "旧版"])
    out = _search(capsys, "予熱", "--in", str(inner))
    assert out["excluded_roots"] == [{"root": str(inner.resolve()), "set_on": str(recipes.resolve()), "pattern": "旧版"}]
    assert main(["search", "予熱", "--in", str(inner)]) == 0
    assert f'docwhere exclude "{recipes.resolve()}" --remove "旧版"' in capsys.readouterr().err


def test_search_names_the_wikis_on_stderr_too(recipes, capsys):
    main(["wiki", "add", "社内", "http://wiki.example.invalid"])
    capsys.readouterr()
    main(["search", "予熱", "--in", str(recipes)])
    assert "also added: wiki 社内; search it with: docwhere wiki search" in capsys.readouterr().err


def test_ext_keeps_only_the_kinds_asked(recipes, capsys):
    (recipes / "メモ.txt").write_text("予熱のメモ\n", encoding="utf-8")
    hits = _search(capsys, "予熱", "--in", str(recipes), "--ext", " txt , pdf")["hits"]
    assert [Path(h["path"]).name for h in hits] == ["メモ.txt"]


def test_search_view_writes_the_page_and_says_where(recipes, capsys, isolated):
    capsys.readouterr()
    assert main(["search", "予熱", "--in", str(recipes), "--view", "--title", "予熱は何度？", "--browser"]) == 0
    err = capsys.readouterr().err
    page = Path(err.split("view: ", 1)[1].splitlines()[0])
    assert page.is_file() and "予熱は何度？" in page.read_text(encoding="utf-8") and isolated == [str(page)]


def test_a_large_folder_is_handed_to_the_background_reader_and_the_search_says_it_is_not_finished(recipes, capsys, monkeypatch):
    asked = []
    monkeypatch.setattr(cli, "_estimate", lambda todo: 10 ** 6)
    monkeypatch.setattr(background, "request", lambda index, root: asked.append(root) or True)
    monkeypatch.setattr(background, "state", lambda index: None)
    out = _search(capsys, "予熱", "--in", str(recipes), "--wait", "0")
    assert asked and out["reading"]["complete"] is False
    assert out["reading"]["files"] == 2 and out["reading"]["read"] == 0 and out["reading"]["remaining"] == 2
    assert out["reading"]["remaining_types"] == {".md": 2} and out["reading"]["background"] is False
    assert isinstance(out["reading"]["about_seconds_left"], int)
    assert main(["search", "予熱", "--in", str(recipes), "--wait", "0"]) == 0
    err = capsys.readouterr().err
    assert "not finished reading: this searched 0 of 2 files; 2 are still being read in the background (mostly .md)" in err
    assert "--wait-all" in err


def test_the_readers_own_estimate_is_reported_once_it_has_one(recipes, capsys, monkeypatch):
    class Reader:
        def seconds_left(self):
            return 125.4

    monkeypatch.setattr(cli, "_estimate", lambda todo: 10 ** 6)
    monkeypatch.setattr(background, "request", lambda index, root: True)
    monkeypatch.setattr(background, "state", lambda index: Reader())
    out = _search(capsys, "予熱", "--in", str(recipes), "--wait", "0")
    assert out["reading"]["about_seconds_left"] == 125 and out["reading"]["background"] is True


def test_waiting_for_the_reader_restarts_it_when_it_has_died_and_returns_once_all_is_read(monkeypatch):
    requested, sleeps = [], []
    pending = iter([[("k", "a.md")], [("k", "a.md")], []])
    scan = type("Scan", (), {"root": Path("r"), "todo": [("k", "a.md")]})()
    fake = type("I", (), {"pending": lambda self, todo: next(pending, [])})()
    monkeypatch.setattr(background, "request", lambda index, root: requested.append(root))
    monkeypatch.setattr(background, "state", lambda index: None)
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    assert cli._wait_for_reader(fake, [scan], None) == []
    assert len(requested) >= 2 and sleeps  # asked again after finding no reader
    assert cli._wait_for_reader(fake, [], 5) == []


def test_reading_estimates_count_office_conversions_apart():
    plain = cli._estimate([("k", Path("a.md"))] * 10)
    office = cli._estimate([("k", Path("a.doc"))] * 10)
    assert plain == pytest.approx(cli.READ_STARTUP + 10 * cli.SECONDS_PER_FILE)
    assert office == pytest.approx(cli.READ_STARTUP + 10 * cli.SECONDS_PER_CONVERSION)


def test_a_search_that_stops_reading_for_a_full_disk_still_answers(recipes, capsys, monkeypatch):
    from docwhere.index import LowDisk

    def full(self, scan, progress=None):
        raise LowDisk("the drive holding the index is almost full")

    monkeypatch.setattr(Index, "extract", full)
    capsys.readouterr()
    assert main(["search", "予熱", "--in", str(recipes), "--json"]) == 0
    captured = capsys.readouterr()
    assert "docwhere: the drive holding the index is almost full" in captured.err
    assert json.loads(captured.out)["hits"] == []


def test_a_nearly_full_index_drive_is_in_the_search_json(recipes, capsys, monkeypatch):
    import docwhere.index as index_module

    monkeypatch.setattr(index_module, "MIN_FREE_BYTES", 2 * 2**30)
    monkeypatch.setattr(index_module, "free_bytes", lambda path: 10 * 2**30)
    assert _search(capsys, "予熱", "--in", str(recipes))["disk_low"] is None
    monkeypatch.setattr(index_module, "free_bytes", lambda path: 2**29)
    assert _search(capsys, "予熱", "--in", str(recipes), "--no-update")["disk_low"] == {"free_gb": 0.5}


# ---- show ---------------------------------------------------------------------------------------------------


def test_show_without_a_hit_number_or_id_exits_2(recipes, capsys):
    assert main(["show"]) == 2
    assert "give a hit number N or --id" in capsys.readouterr().err


def test_show_before_any_search_says_to_search_first(capsys):
    assert main(["show", "1"]) == 2
    assert "no previous search; run docwhere search first" in capsys.readouterr().err


def test_show_prints_the_file_its_path_and_the_hit_section_marked(recipes, capsys):
    hit = _search(capsys, "強力粉", "--in", str(recipes))["hits"][0]
    assert main(["show", "--id", str(hit["id"]), "-C", "1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"# パン.md\n# {recipes / 'パン.md'}\n")
    assert "## パンの焼き方 > 生地 ◀ hit" in out and "## パンの焼き方 > 予熱\n" in out


def test_show_grep_prints_only_the_lines_asked_and_a_mark_between_gaps(tmp_path, capsys):
    folder = tmp_path / "手順"
    folder.mkdir()
    (folder / "a.md").write_text("## 手順\n" + "\n".join(f"行 {i}" + (" 塩" if i in (1, 8) else "") for i in range(12)) + "\n",
                                 encoding="utf-8")
    hit = _search(capsys, "塩", "--in", str(folder))["hits"][0]
    assert main(["show", "--id", str(hit["id"]), "--grep", "塩", "-L", "1"]) == 0
    out = capsys.readouterr().out
    assert "行 0" in out and "行 2" in out and "行 4" not in out and "行 9" in out and "  …" in out


def test_show_page_is_for_pdf_hits_only_and_takes_a_number(recipes, capsys):
    hit = _search(capsys, "強力粉", "--in", str(recipes))["hits"][0]
    assert main(["show", "--id", str(hit["id"]), "--page", "3"]) == 2
    assert "--page reads a page of a PDF hit" in capsys.readouterr().err


def _pdf(path: Path, pages: list[str]) -> None:
    import pymupdf

    doc = pymupdf.open()
    for text in pages:
        doc.new_page().insert_text((72, 72), text)
    doc.save(path)


def test_show_page_refuses_what_is_not_a_page_number(tmp_path, capsys):
    folder = tmp_path / "pdf"
    folder.mkdir()
    _pdf(folder / "m.pdf", ["oven preheat", "dough flour"])
    hit = _search(capsys, "preheat", "--in", str(folder))["hits"][0]
    assert main(["show", "--id", str(hit["id"]), "--page", "two"]) == 2
    assert "--page takes a page number such as 5021, or p5023: two" in capsys.readouterr().err
    assert main(["show", "--id", str(hit["id"]), "--page", "p2"]) == 0
    assert "dough flour" in capsys.readouterr().out


def test_show_of_a_hit_whose_section_is_gone_says_to_search_again(recipes, db, capsys):
    _search(capsys, "強力粉", "--in", str(recipes))
    last = json.loads(db.with_name("last_search.json").read_text(encoding="utf-8"))
    last["hits"][0]["chunk_id"] = 10 ** 9
    db.with_name("last_search.json").write_text(json.dumps(last), encoding="utf-8")
    assert main(["show", "1"]) == 2
    assert "the index changed since that search; search again" in capsys.readouterr().err


def test_show_labels_each_pdf_line_with_its_page(tmp_path, capsys):
    folder = tmp_path / "pdf"
    folder.mkdir()
    _pdf(folder / "m.pdf", ["oven preheat", "dough flour"])
    hit = _search(capsys, "preheat", "--in", str(folder))["hits"][0]
    assert main(["show", "--id", str(hit["id"])]) == 0
    assert "[p.1]" in capsys.readouterr().out


# ---- open ---------------------------------------------------------------------------------------------------


def test_open_n_opens_the_hit_of_the_last_search_and_says_what_was_opened(recipes, capsys, monkeypatch):
    _search(capsys, "強力粉", "--in", str(recipes))
    seen = []
    monkeypatch.setattr(opener, "open_at", lambda path, anchor, app: seen.append((path, anchor)) or
                        f"既定の PDF アプリで開きました（{opener.PDF_SETTING_HINT}）")
    assert main(["open", "1"]) == 0
    assert seen[0][0] == str(recipes / "パン.md") and "line" in seen[0][1]
    out = capsys.readouterr().out
    assert out.startswith("パン.md: ") and opener.PDF_COMMAND_HINT in out and "窓" not in out


def test_open_of_a_hit_number_past_the_last_search_exits_2(recipes, capsys):
    _search(capsys, "強力粉", "--in", str(recipes))
    assert main(["open", "5"]) == 2
    assert "hit 5 does not exist (last search had 1)" in capsys.readouterr().err
    assert main(["open", "--id", "999999"]) == 2
    assert "no section with id 999999; search again" in capsys.readouterr().err


def test_open_of_a_file_deleted_since_the_search_exits_2(recipes, capsys):
    _search(capsys, "強力粉", "--in", str(recipes))
    (recipes / "パン.md").unlink()
    assert main(["open", "1"]) == 2
    assert "パン.md" in capsys.readouterr().err


# ---- view ---------------------------------------------------------------------------------------------------


def test_view_writes_the_last_searchs_hits_and_prints_only_the_path(recipes, capsys, isolated):
    _search(capsys, "予熱", "--in", str(recipes))
    assert main(["view", "--no-open", "--answer", "200 度", "--quote", "オーブンの予熱は 200 度で 10 分。", "--quote", "ない文"]) == 0
    captured = capsys.readouterr()
    page = Path(captured.out.strip())
    assert page.is_file() and isolated == []
    assert "quotes found: 1/2" in captured.err and "not found: ない文" in captured.err


def test_view_by_id_highlights_the_terms_given_or_else_the_hits_own(recipes, capsys):
    hit = _search(capsys, "強力粉", "--in", str(recipes))["hits"][0]
    assert main(["view", "--no-open", "--id", str(hit["id"]), "--term", "水"]) == 0
    assert Path(capsys.readouterr().out.strip()).is_file()


def test_view_refuses_hit_numbers_with_ids_and_unknown_ids(recipes, capsys):
    hit = _search(capsys, "強力粉", "--in", str(recipes))["hits"][0]
    assert main(["view", "1", "--id", str(hit["id"])]) == 2
    assert "give hit numbers or --id, not both" in capsys.readouterr().err
    assert main(["view", "--id", "999999"]) == 2
    assert "no section with id 999999" in capsys.readouterr().err
    assert main(["view", "7", "--no-open"]) == 2


def test_view_opens_the_page_in_the_browser_when_the_window_cannot_start(recipes, capsys, isolated):
    _search(capsys, "予熱", "--in", str(recipes))
    assert main(["view"]) == 0
    captured = capsys.readouterr()
    assert isolated == [captured.out.strip()] and "opening the page in the browser" in captured.err


# ---- link ---------------------------------------------------------------------------------------------------


def test_link_needs_an_id(capsys):
    assert main(["link"]) == 2
    assert "give --id" in capsys.readouterr().err


def test_link_prints_a_docwhere_link_to_the_quote(recipes, capsys):
    hit = _search(capsys, "予熱", "--in", str(recipes))["hits"][0]
    assert main(["link", "--id", str(hit["id"]), "--quote", "オーブンの予熱は 200 度で 10 分。", "--title", "予熱は？"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("docwhere://open?") and captured.out.count("\n") == 1 and captured.err == ""


def test_link_markdown_labels_the_link_with_the_file_and_place_escaped(tmp_path, capsys):
    folder = tmp_path / "md"
    folder.mkdir()
    (folder / "[下書き] パン.md").write_text("# 焼き方\n予熱は 200 度。\n", encoding="utf-8")
    hit = _search(capsys, "予熱", "--in", str(folder))["hits"][0]
    assert main(["link", "--id", str(hit["id"]), "--markdown"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith(r"[\[下書き\] パン.md ") and "](docwhere://open?" in out


def test_link_warns_when_the_quote_is_not_word_for_word_in_the_section(recipes, capsys):
    hit = _search(capsys, "予熱", "--in", str(recipes))["hits"][0]
    assert main(["link", "--id", str(hit["id"]), "--quote", "まったく違う文です"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("docwhere://") and f"the quote is not word for word in section {hit['id']}" in captured.err


def test_link_of_an_unknown_section_exits_2(capsys):
    assert main(["link", "--id", "424242"]) == 2
    assert "no section with id 424242; search again" in capsys.readouterr().err


def test_registering_links_is_for_windows_only(capsys, monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    assert main(["link", "--register"]) == 2
    assert "registered with Windows only" in capsys.readouterr().err


def test_register_and_unregister_say_what_they_did(capsys, monkeypatch):
    from docwhere import links

    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(links, "register", lambda db: '"python.exe" -m docwhere link "%1"')
    assert main(["link", "--register"]) == 0
    assert "docwhere:// links now open the reading view, with: " in capsys.readouterr().out
    monkeypatch.setattr(links, "unregister", lambda: True)
    assert main(["link", "--unregister"]) == 0
    assert capsys.readouterr().out == "docwhere:// links no longer open docwhere\n"
    monkeypatch.setattr(links, "unregister", lambda: False)
    main(["link", "--unregister"])
    assert capsys.readouterr().out == "docwhere:// links were not registered\n"


def test_register_and_unregister_cannot_be_given_together(capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["link", "--register", "--unregister"])
    assert exit_.value.code == 2


def test_a_link_made_by_link_opens_the_reading_view(recipes, capsys, isolated):
    hit = _search(capsys, "予熱", "--in", str(recipes))["hits"][0]
    main(["link", "--id", str(hit["id"]), "--quote", "オーブンの予熱は 200 度で 10 分。"])
    url = capsys.readouterr().out.strip()
    assert main(["link", url]) == 0
    page = capsys.readouterr().out.strip()
    assert Path(page).is_file() and isolated == [page]


def test_a_bad_link_is_refused_with_a_message(capsys):
    assert main(["link", "docwhere://open?path=x"]) == 2
    assert capsys.readouterr().err.startswith("docwhere: ")
    assert main(["link", "https://example.invalid/"]) == 2


def test_a_link_before_any_index_exists_says_there_is_none(recipes, tmp_path, capsys, monkeypatch):
    from docwhere import links

    url = links.link_for(str(recipes / "パン.md"), {"line": 3}, "予熱")
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "まだない" / "index.db"))
    assert main(["link", url]) == 2
    assert "インデックスがまだないので、リンクを開けません" in capsys.readouterr().err


def test_a_link_to_a_file_not_in_the_index_is_not_opened(recipes, tmp_path, capsys):
    from docwhere import links

    _search(capsys, "予熱", "--in", str(recipes))
    outside = tmp_path / "外" / "秘密.md"
    outside.parent.mkdir()
    outside.write_text("# 秘密\n予熱\n", encoding="utf-8")
    assert main(["link", links.link_for(str(outside), {"line": 2}, "予熱")]) == 2
    assert capsys.readouterr().err.startswith("docwhere: ")


def test_a_link_opened_without_a_console_says_why_in_a_message_box(tmp_path, monkeypatch):
    from docwhere import links

    shown = []
    monkeypatch.setattr(links, "message_box", lambda text, title: shown.append((text, title)))
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "まだない" / "index.db"))
    assert main(["link", "docwhere://open?broken"]) == 2
    assert shown and shown[0][0].startswith("リンクを開けませんでした。")


def test_an_unexpected_failure_opening_a_link_without_a_console_is_still_said(recipes, capsys, monkeypatch):
    from docwhere import links

    _search(capsys, "予熱", "--in", str(recipes))
    url = links.link_for(str(recipes / "パン.md"), {"line": 4}, "")
    shown = []

    def boom(*args, **kwargs):
        raise RuntimeError("壊れた")

    monkeypatch.setattr(links, "message_box", lambda text, title: shown.append(text))
    monkeypatch.setattr(links, "find_section", boom)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "stdout", None)
    assert main(["link", url]) == 2
    assert "思わぬエラーが起きました: RuntimeError: 壊れた" in shown[0]


def test_an_unexpected_failure_opening_a_link_from_a_console_is_raised(recipes, capsys, monkeypatch):
    from docwhere import links

    _search(capsys, "予熱", "--in", str(recipes))
    url = links.link_for(str(recipes / "パン.md"), {"line": 4}, "")

    def boom(*args, **kwargs):
        raise RuntimeError("壊れた")

    monkeypatch.setattr(links, "find_section", boom)
    with pytest.raises(RuntimeError):
        main(["link", url])


# ---- snap ---------------------------------------------------------------------------------------------------


def test_snap_saves_the_pdf_page_and_its_neighbours_as_png(tmp_path, db, capsys):
    folder = tmp_path / "pdf 資料"
    folder.mkdir()
    _pdf(folder / "取扱 説明書.pdf", ["oven preheat", "dough flour", "bake"])
    hit = _search(capsys, "flour", "--in", str(folder))["hits"][0]
    assert main(["snap", "--id", str(hit["id"]), "--term", "flour", "-P", "5"]) == 0
    saved = [Path(line) for line in capsys.readouterr().out.splitlines()]
    assert [p.name for p in saved] == ["取扱 説明書_p1.png", "取扱 説明書_p2.png", "取扱 説明書_p3.png"]
    assert all(p.parent == db.with_name("snap") and p.read_bytes()[:4] == b"\x89PNG" for p in saved)
    assert main(["snap", "1"]) == 0
    assert capsys.readouterr().out.strip().endswith("_p2.png")


def test_snap_is_for_pdf_hits_only(recipes, capsys):
    hit = _search(capsys, "予熱", "--in", str(recipes))["hits"][0]
    assert main(["snap", "--id", str(hit["id"])]) == 2
    assert "page images are only available for PDF hits; use docwhere show" in capsys.readouterr().err
    assert main(["snap"]) == 2 and main(["snap", "--id", "999999"]) == 2

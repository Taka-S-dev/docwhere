"""What search --json tells an agent to say (notices), errors as JSON, and options typed after "--"."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from docwhere import background, cli, opener, window
from docwhere.cli import main


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "索引" / "index.db"))
    monkeypatch.setattr(background, "spawn_detached", lambda arguments: None)
    monkeypatch.setattr(window, "available", lambda: False)
    monkeypatch.setattr(opener, "start_file", lambda path: None)


@pytest.fixture
def recipes(tmp_path) -> Path:
    folder = tmp_path / "レシピ 集"
    folder.mkdir()
    (folder / "パン.md").write_text("# パンの焼き方\n\n## 予熱\nオーブンの予熱は 200 度で 10 分。\n", encoding="utf-8")
    (folder / "ご飯.md").write_text("# ご飯\n\n## 水加減\n米 1 合に水 200ml。\n", encoding="utf-8")
    return folder


def _search(capsys, *argv) -> dict:
    capsys.readouterr()
    assert main(["search", *argv, "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def _kinds(out: dict) -> dict:
    return {n["kind"]: n for n in out["notices"]}


# ---- notices ---------------------------------------------------------------------------------------------


def test_a_plain_search_has_no_notices(recipes, capsys):
    out = _search(capsys, "予熱", "--in", str(recipes))
    assert out["notices"] == []


def test_reading_not_finished_says_how_far_and_offers_to_wait(recipes, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_estimate", lambda todo: 10 ** 6)
    monkeypatch.setattr(background, "request", lambda index, root: True)
    monkeypatch.setattr(background, "state", lambda index: None)
    out = _search(capsys, "予熱", "--in", str(recipes), "--wait", "0")
    notice = _kinds(out)["reading_incomplete"]
    assert notice["say"].startswith("2 件中 0 件を読んだ時点の答えです（残りは主に .md、あと")
    assert "まだ読んでいないファイル" in notice["say"]  # nothing found: the answer may be in the rest
    assert notice["ask"].endswith("待ちますか？")
    # the same search, waiting for every file: --wait and its value are dropped
    assert notice["then"] == f"docwhere search --wait-all 予熱 --in '{recipes}' --json"
    assert "first" not in notice


def test_changed_files_kept_as_read_are_said_and_the_hit_from_one_is_named(recipes, capsys):
    _search(capsys, "予熱", "--in", str(recipes))
    bread = recipes / "パン.md"
    bread.write_text(bread.read_text(encoding="utf-8").replace("200 度", "180 度"), encoding="utf-8")
    later = bread.stat().st_mtime + 5
    os.utime(bread, (later, later))
    out = _search(capsys, "予熱", "--in", str(recipes), "--keep-changed")
    notice = _kinds(out)["changed_kept"]
    assert notice["say"] == "前回読んだ後に更新されたファイルが 1 件あり、更新前の内容で探しました（パン.md）。パン.md は更新前の内容です。"
    assert notice["ask"] == "読み直して探し直しますか？"
    assert notice["then"] == f"docwhere search 予熱 --in '{recipes}' --json"


def test_unreadable_files_are_named_with_how_many_more(recipes, capsys):
    for n in range(4):
        (recipes / f"壊れた{n}.docx").write_bytes(b"not a zip")
    notice = _kinds(_search(capsys, "予熱", "--in", str(recipes)))["unreadable"]
    assert notice["say"].startswith("読めなかったファイルが 4 件あり、その中は探していません（壊れた0.docx、")
    assert notice["say"].endswith(" ほか 1 件）。") and "ask" not in notice and "then" not in notice


def test_exclusions_are_said_and_offered_off_only_when_nothing_was_found(recipes, capsys):
    (recipes / "旧版").mkdir()
    (recipes / "旧版" / "古い.md").write_text("# 古い\n予熱 250 度\nスコーン\n", encoding="utf-8")
    main(["exclude", str(recipes), "旧版"])
    notice = _kinds(_search(capsys, "予熱", "--in", str(recipes)))["excludes"]
    assert notice == {"kind": "excludes", "say": "除外中: 旧版（1 か所） は探していません。"}
    notice = _kinds(_search(capsys, "スコーン", "--in", str(recipes)))["excludes"]
    assert notice["ask"] == "除外をやめて探し直しますか？"
    assert notice["then"] == f"docwhere exclude '{recipes.resolve()}' --remove 旧版 ; docwhere search スコーン --in '{recipes}' --json"


def test_a_searched_folder_that_is_excluded_is_said_first(recipes, capsys):
    inner = recipes / "旧版"
    inner.mkdir()
    (inner / "古い.md").write_text("# 古い\n予熱\n", encoding="utf-8")
    main(["exclude", str(recipes), "旧版"])
    notice = _search(capsys, "予熱", "--in", str(inner))["notices"][0]
    assert notice["kind"] == "excluded_root" and notice["first"] is True
    assert notice["say"].startswith(f"{inner.resolve()} は、{recipes.resolve()} に設定した除外「旧版」に当たるため")


def test_unreachable_folders_a_full_drive_and_once_are_said(recipes, tmp_path, capsys, monkeypatch):
    import docwhere.index as index_module

    gone = tmp_path / "共有"
    gone.mkdir()
    main(["index", str(gone)])
    main(["index", str(recipes)])
    gone.rmdir()
    monkeypatch.setattr(index_module, "MIN_FREE_BYTES", 2 * 2**30)
    monkeypatch.setattr(index_module, "free_bytes", lambda path: 2**29)
    kinds = _kinds(_search(capsys, "予熱", "--no-update"))
    assert kinds["unreachable"]["say"] == f"つながっていないため探していないフォルダがあります: {gone.resolve()}。"
    assert kinds["disk_low"]["say"].startswith("インデックスのドライブの空きが少ないため（残り 0.5 GB）")
    monkeypatch.setattr(index_module, "free_bytes", lambda path: 10 * 2**30)
    other = tmp_path / "一度だけ"
    other.mkdir()
    (other / "a.md").write_text("# a\n予熱\n", encoding="utf-8")
    once = _kinds(_search(capsys, "予熱", "--in", str(other), "--in", str(recipes), "--once"))["once"]
    assert f"{other.resolve()} はインデックスに残さず" in once["say"]
    assert f"{recipes.resolve()} は前からインデックスにあるので残します。" in once["say"]


def test_partly_read_files_are_said_only_when_nothing_was_found(recipes, capsys, monkeypatch):
    from docwhere.index import Index

    monkeypatch.setattr(Index, "partly_read", lambda self, roots: [(str(recipes / "スキャン.pdf"), "pages 2-3: no text")])
    assert "partly_unreadable" not in _kinds(_search(capsys, "予熱", "--in", str(recipes)))
    notice = _kinds(_search(capsys, "ないことば", "--in", str(recipes)))["partly_unreadable"]
    assert notice["say"] == "一部のページを読めないファイルが 1 件あり、そのページは探していません（スキャン.pdf）。"


def test_a_command_given_back_quotes_only_what_needs_it():
    assert cli._shell_word(r"D:\docs\仕様書") == r"D:\docs\仕様書"
    assert cli._shell_word("接続 タイムアウト") == "'接続 タイムアウト'"
    assert cli._shell_word("E\\d{4}") == "'E\\d{4}'"
    assert cli._shell_word("pdf,docx") == "'pdf,docx'"  # a comma makes a list in PowerShell
    # inside single quotes both shells take $, ` and " as written: nothing is run or expanded
    assert cli._shell_word('$(calc) `x` "q"') == "'$(calc) `x` \"q\"'"
    # a single quote or a control character has no form both shells read alike: no command at all
    assert cli._shell_word("it's") == cli.UNQUOTABLE
    assert cli._shell_word("a\nb") == cli.UNQUOTABLE
    for quote in "‘’‚‛":  # PowerShell ends a quoted word at these too
        assert cli._shell_word(f"x{quote}; calc") == cli.UNQUOTABLE
    assert cli._shell_word("a\x85b") == cli.UNQUOTABLE  # a C1 control character


def test_no_command_is_given_back_for_a_word_no_quoting_keeps_as_typed(recipes, capsys):
    (recipes / "旧版").mkdir()
    (recipes / "旧版" / "古い.md").write_text("# 古い\nit's\n", encoding="utf-8")
    main(["exclude", str(recipes), "旧版"])
    notice = _kinds(_search(capsys, "it's", "--in", str(recipes)))["excludes"]
    # the question is still asked; the command that would search again is left to the agent
    assert notice["ask"] and "then" not in notice


def test_the_again_command_keeps_what_comes_after_the_double_dash():
    from argparse import Namespace

    args = Namespace(command="search", argv=["--db", "x.db", "search", "--keep-changed", "--wait=5", "--", "--x", "a b"])
    assert cli._again(args, drop={"--keep-changed": False, "--wait": True}, add=["--wait-all"]) == \
        "docwhere --db x.db search --wait-all -- --x 'a b'"


def test_japanese_durations():
    assert cli._jp_duration(20) == "1 分足らず"
    assert cli._jp_duration(170) == "約 3 分"
    assert cli._jp_duration(3 * 3600 + 600) == "約 3 時間 10 分"


# ---- errors as JSON ---------------------------------------------------------------------------------------


def test_with_json_an_error_is_json_on_stdout_and_still_exits_2(tmp_path, capsys):
    assert main(["search", "予熱", "--in", str(tmp_path / "ない"), "--json"]) == 2
    captured = capsys.readouterr()
    error = json.loads(captured.out)["error"]
    assert error["code"] == "not_a_folder" and error["message"].startswith("not a folder") and captured.err == ""
    assert main(["search", "予熱", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "nothing_indexed"
    assert main(["search", "E(", "--regex", "--in", str(tmp_path), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "bad_pattern"


def test_without_json_an_error_stays_plain_text_on_stderr(tmp_path, capsys):
    assert main(["search", "予熱", "--in", str(tmp_path / "ない")]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("docwhere: not a folder")


def test_a_mistyped_option_with_json_is_a_json_usage_error(capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["search", "予熱", "--json", "--bogus"])
    assert exit_.value.code == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "usage" and "--bogus" in error["message"]


def test_a_section_id_that_is_gone_is_named_in_the_error(recipes, capsys):
    _search(capsys, "予熱", "--in", str(recipes))
    assert main(["show", "--id", "999999"]) == 2
    assert "no section with id 999999; search again" in capsys.readouterr().err


# ---- options after "--" --------------------------------------------------------------------------------------


def test_an_option_typed_after_the_double_dash_is_refused(recipes, capsys):
    assert main(["search", "--in", str(recipes), "--", "-旧版", "--json", "--keep-changed"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "option_after_terms" and "--json is after --" in error["message"]
    assert main(["search", "--in", str(recipes), "--", "予熱", "--all"]) == 2
    assert "put the options before --" in capsys.readouterr().err


def test_a_term_starting_with_a_dash_is_searched_and_the_not_option_is_pointed_to(recipes, capsys):
    capsys.readouterr()
    assert main(["search", "--json", "--in", str(recipes), "--", "-旧版"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["terms"] == ["-旧版"]
    assert "to leave out sections with 旧版, use --not 旧版" in captured.err


# ---- status --json ---------------------------------------------------------------------------------------------


def test_status_json_says_whether_each_folder_exists(recipes, tmp_path, capsys):
    gone = tmp_path / "共有"
    gone.mkdir()
    main(["index", str(gone)])
    main(["index", str(recipes)])
    gone.rmdir()
    capsys.readouterr()
    assert main(["status", "--json"]) == 0
    roots = {r["path"]: r["exists"] for r in json.loads(capsys.readouterr().out)["roots"]}
    assert roots == {str(gone.resolve()): False, str(recipes.resolve()): True}

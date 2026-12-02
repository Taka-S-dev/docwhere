"""The regular-expression job, run here as a function: the search starts it in a process of its own."""

from __future__ import annotations

import io
import json
import sqlite3
import sys

import pytest

from docwhere import regexjob


def _run(monkeypatch, job: dict) -> list:
    stdin = type("Stdin", (), {"buffer": io.BytesIO(json.dumps(job).encode("utf-8"))})()
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    regexjob.main()
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


def _index(path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE chunks (id INTEGER PRIMARY KEY, title TEXT, crumb TEXT, body TEXT)")
    con.executemany("INSERT INTO chunks VALUES (?, ?, ?, ?)", rows)
    con.commit()
    con.close()


def test_each_text_a_pattern_matches_is_written_with_its_count_and_strings_then_the_end(monkeypatch):
    out = _run(monkeypatch, {"patterns": [r"e\d{4}"], "seconds": 30,
                             "texts": ["E1001 と E2041 と E1001", "番号なし", "e9999"]})
    assert out == [[0, [[3, ["E1001", "E2041"]]], False], [2, [[1, ["e9999"]]], False], ["end", "all"]]


def test_case_is_ignored_and_each_pattern_is_counted_on_its_own(monkeypatch):
    out = _run(monkeypatch, {"patterns": ["TIMEOUT_[A-Z]+", "パン"], "seconds": 30,
                             "texts": ["timeout_read と食パン"]})
    assert out[0] == [0, [[1, ["timeout_read"]], [1, ["パン"]]], False]


def test_no_more_than_five_distinct_strings_are_sent_per_pattern_but_every_match_is_counted(monkeypatch):
    text = " ".join(f"E{n:04d}" for n in range(8)) + " E0000"
    [hit, end] = _run(monkeypatch, {"patterns": [r"E\d{4}"], "seconds": 30, "texts": [text]})
    assert hit[1] == [[9, ["E0000", "E0001", "E0002", "E0003", "E0004"]]]
    assert end == ["end", "all"]


def test_an_empty_match_is_counted_but_not_shown(monkeypatch):
    [hit, _] = _run(monkeypatch, {"patterns": ["x*"], "seconds": 30, "texts": ["ab"]})
    assert hit[1][0][1] == [] and hit[1][0][0] > 0


def test_nothing_matched_writes_only_the_end(monkeypatch):
    assert _run(monkeypatch, {"patterns": ["zzz"], "seconds": 30, "texts": ["砂糖", ""]}) == [["end", "all"]]
    assert _run(monkeypatch, {"patterns": ["zzz"], "seconds": 30, "texts": []}) == [["end", "all"]]


def test_a_deadline_already_past_ends_before_the_first_text(monkeypatch):
    assert _run(monkeypatch, {"patterns": ["a"], "seconds": -1, "texts": ["a"]}) == [["end", "deadline"]]


def test_sections_are_read_from_the_index_with_whether_the_heading_matches(tmp_path, monkeypatch):
    db = tmp_path / "索引 フォルダ" / "index.db"  # spaces and Japanese in the path
    db.parent.mkdir()
    _index(db, [(1, "E1001 一覧", "章 > E1001 一覧", "本文"), (2, "はじめに", "はじめに", "E2041 は時間切れ"),
                (3, "別", "別", "なし")])
    out = _run(monkeypatch, {"patterns": [r"E\d{4}"], "seconds": 30, "db": str(db), "ids": [1, 2, 3, 404]})
    by_id = {row[0]: row for row in out[:-1]}
    assert set(by_id) == {1, 2} and out[-1] == ["end", "all"]
    assert by_id[1][2] is True and by_id[1][1] == [[2, ["E1001"]]]  # title and crumb are part of the text
    assert by_id[2][2] is False


def test_more_ids_than_one_query_takes_are_read_in_batches(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    _index(db, [(n, "t", "c", "パン" if n % 500 == 0 else "米") for n in range(1, 2001)])
    out = _run(monkeypatch, {"patterns": ["パン"], "seconds": 30, "db": str(db), "ids": list(range(1, 2001))})
    assert sorted(row[0] for row in out[:-1]) == [500, 1000, 1500, 2000]


def test_a_sections_text_is_its_title_heading_path_and_body_and_the_index_is_not_written(tmp_path):
    db = tmp_path / "index.db"
    _index(db, [(1, "t", "c", "b")])
    before = db.read_bytes()
    assert list(regexjob._items({"db": str(db), "ids": [1]})) == [(1, "t\nc\nb", "t")]
    assert db.read_bytes() == before and not (tmp_path / "index.db-journal").exists()


def test_a_missing_index_is_an_error_not_an_empty_answer(tmp_path, monkeypatch):
    with pytest.raises(sqlite3.Error):
        _run(monkeypatch, {"patterns": ["a"], "seconds": 30, "db": str(tmp_path / "none.db"), "ids": [1]})

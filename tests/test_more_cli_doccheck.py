"""docwhere doc-check: .doc and .ppt read without Office and by Office, compared, with Office stood in for."""

from __future__ import annotations

import datetime
import json
import types
from pathlib import Path

import pytest

from docwhere import doccheck, workers
from docwhere.cli import main
from docwhere.extractors import legacy, msdoc, msppt


@pytest.fixture(autouse=True)
def own_index(tmp_path, monkeypatch):
    db = tmp_path / "索引" / "index.db"
    monkeypatch.setenv("DOCWHERE_DB", str(db))
    return db


def _chunk(title, lines, crumb=""):
    return types.SimpleNamespace(title=title, crumb=crumb or title, lines=list(lines))


def _files(folder: Path, names) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for name in names:
        (folder / name).write_bytes(b"x")
        out.append(folder / name)
    return out


# ---- finding and sampling the files --------------------------------------------------------------


def test_doc_and_ppt_files_are_found_below_the_folders_leaving_out_office_lock_files(tmp_path):
    root = tmp_path / "資料 フォルダ"
    _files(root, ["献立.DOC", "~$献立.doc", "説明.ppt", "新.docx", "表.xls"])
    _files(root / "古い", ["前年.doc"])
    found = doccheck.doc_files([root])
    assert found == sorted(found) and {p.name for p in found} == {"献立.DOC", "説明.ppt", "前年.doc"}


def test_files_larger_than_an_index_reads_are_left_out(tmp_path, monkeypatch):
    import docwhere.index

    root = tmp_path / "docs"
    small, large = _files(root, ["a.doc", "b.doc"])
    large.write_bytes(b"x" * 20)
    monkeypatch.setattr(docwhere.index, "MAX_FILE_BYTES", 10)
    assert doccheck.doc_files([root]) == [small]


def test_a_file_that_cannot_be_measured_counts_as_empty(tmp_path):
    assert doccheck._size(tmp_path / "gone.doc") == 0


def test_a_sample_of_zero_or_of_more_than_there_are_is_every_file():
    paths = [Path(f"{i}.doc") for i in range(5)]
    assert doccheck.sample(paths, 0) == paths
    assert doccheck.sample(paths, 5) == paths
    assert doccheck.sample(paths, 50) == paths


def test_a_sample_is_spread_over_the_list_and_keeps_each_kind_in_proportion():
    docs = [Path(f"d{i:03d}.doc") for i in range(90)]
    ppts = [Path(f"p{i:03d}.ppt") for i in range(10)]
    picked = doccheck.sample(sorted(docs + ppts), 10)
    assert len(picked) == 10 and len(set(picked)) == 10
    assert sum(p.suffix == ".ppt" for p in picked) == 1
    assert picked[0] == docs[0] and picked[-1] != docs[-1]  # spread, not the first ten
    assert max(int(p.stem[1:]) for p in picked if p.suffix == ".doc") > 50


def test_a_rare_kind_is_sampled_at_least_once():
    docs = [Path(f"d{i:03d}.doc") for i in range(200)]
    picked = doccheck.sample(docs + [Path("only.ppt")], 4)
    assert len(picked) == 4 and Path("only.ppt") in picked


def test_upper_case_extensions_are_sampled_by_their_kind():
    paths = [Path(f"{i}.DOC") for i in range(6)] + [Path(f"{i}.PPT") for i in range(6)]
    picked = doccheck.sample(paths, 4)
    assert len(picked) == 4 and {p.suffix for p in picked} == {".DOC", ".PPT"}


# ---- reading one file both ways --------------------------------------------------------------------


def test_one_file_is_read_without_office_and_by_office(monkeypatch):
    monkeypatch.setattr(msdoc, "extract", lambda path: [_chunk("材料", ["小麦粉 200g"])])
    monkeypatch.setattr(legacy, "doc_through_word", lambda path: [_chunk("材料", ["小麦粉 200g"])])
    out = doccheck.check_one("C:/資料/レシピ.doc")
    assert out["fast"] == out["office"] == [["材料", "材料", ["小麦粉 200g"]]]
    assert out["reason"] is None and out["office_error"] is None
    assert out["fast_s"] >= 0 and out["office_s"] >= 0


def test_a_ppt_is_read_by_the_slide_reader_and_powerpoint(monkeypatch):
    monkeypatch.setattr(msppt, "extract", lambda path: [_chunk("スライド 1", ["パン"])])
    monkeypatch.setattr(msdoc, "extract", lambda path: pytest.fail("a .ppt is not a Word file"))
    monkeypatch.setattr(legacy, "ppt_through_powerpoint", lambda path: [_chunk("スライド 1", ["パン"])])
    assert doccheck.check_one("説明.PPT")["fast"] == [["スライド 1", "スライド 1", ["パン"]]]


def test_a_file_the_reader_leaves_to_office_is_reported_with_its_reason(monkeypatch):
    def unsupported(path):
        raise msdoc.Unsupported("暗号化されています")

    monkeypatch.setattr(msdoc, "extract", unsupported)
    monkeypatch.setattr(legacy, "doc_through_word", lambda path: [])
    out = doccheck.check_one("a.doc")
    assert out["fast"] is None and out["reason"] == "暗号化されています" and out["office"] == []


def test_a_fault_in_the_reader_or_in_office_is_a_finding_not_the_end_of_the_check(monkeypatch):
    def broken(path):
        raise IndexError("list index out of range")

    def office(path):
        raise OSError("Word が応答しません")

    monkeypatch.setattr(msdoc, "extract", broken)
    monkeypatch.setattr(legacy, "doc_through_word", office)
    out = doccheck.check_one("a.doc")
    assert out["reason"] == "reader fault: IndexError: list index out of range"
    assert out["office"] is None and out["office_error"] == "OSError: Word が応答しません"


# ---- comparing -------------------------------------------------------------------------------------


def _outcomes(monkeypatch, results: dict):
    """workers.run stood in for: each path's result, or a string for a worker that failed."""
    asked = {}

    def run(tasks, job, workers, timeout):
        asked.update(job=job, workers=workers, timeout=timeout, serial=[t.serial for t in tasks])
        for task in tasks:
            r = results[task.path]
            yield types.SimpleNamespace(task=task, failure=r if isinstance(r, str) else None,
                                        result=None if isinstance(r, str) else r)

    monkeypatch.setattr(workers, "run", run)
    return asked


def _result(fast, office, reason=None, office_error=None, fast_s=0.5, office_s=2.0):
    return {"fast": fast, "office": office, "reason": reason, "office_error": office_error,
            "fast_s": fast_s, "office_s": office_s}


SAME = [["材料", "材料", ["小麦粉", "砂糖"]]]


def test_files_are_sorted_into_same_left_to_office_differing_and_failed(monkeypatch):
    results = {
        "same.doc": _result(SAME, SAME),
        "left.doc": _result(None, SAME, reason="暗号化"),
        "left2.ppt": _result(None, SAME, reason="暗号化"),
        "differ.doc": _result([["材料", "材料", ["小麦粉", "塩"]]], SAME),
        "office.doc": _result(SAME, None, office_error="com_error: busy"),
        "worker.doc": "stopped after 120s",
    }
    asked = _outcomes(monkeypatch, results)
    seen = []
    report = doccheck.check([Path(p) for p in results], 99, progress=lambda done, total: seen.append((done, total)))
    assert asked["job"] is doccheck.check_one and asked["workers"] == 1 and asked["timeout"] == doccheck.TIMEOUT
    assert all(asked["serial"])  # one Office conversion at a time
    assert seen == [(n, 6) for n in range(1, 7)]
    assert report.total == 99 and report.checked == 6 and report.same == 1
    assert report.to_office == {"暗号化": 2}
    assert report.differ == [{"path": "differ.doc", "section": 0, "title": "材料", "fast": "塩", "office": "砂糖"}]
    assert report.office_failed == [{"path": "office.doc", "error": "com_error: busy"},
                                    {"path": "worker.doc", "error": "stopped after 120s"}]
    assert report.fast_seconds == pytest.approx(2.5) and report.office_seconds == pytest.approx(10.0)


def test_the_report_as_json_keeps_only_paths_and_places_of_the_differences():
    report = doccheck.Report(total=3, checked=2, same=1, fast_seconds=1.234, office_seconds=5.678)
    report.to_office["暗号化"] += 1
    report.differ.append({"path": "a.doc", "section": 2, "title": "手順", "fast": "秘密の行", "office": "別の行"})
    out = report.as_dict()
    assert out == {"total": 3, "checked": 2, "same": 1, "to_office": {"暗号化": 1},
                   "differ": [{"path": "a.doc", "section": 2, "title": "手順"}], "office_failed": [],
                   "seconds": {"without_office": 1.23, "by_office": 5.68}}
    assert "秘密の行" not in json.dumps(out, ensure_ascii=False)


def test_the_first_difference_is_found_in_lines_titles_and_counts():
    a = [["t1", "c", ["x"]], ["t2", "c", ["y", "z"]]]
    assert doccheck._first_difference("p", a, [["t1", "c", ["x"]], ["t2", "c", ["y", "Z"]]]) == {
        "path": "p", "section": 1, "title": "t2", "fast": "z", "office": "Z"}
    # one side has a line more: the line past the shorter one
    assert doccheck._first_difference("p", [["t", "c", ["x"]]], [["t", "c", ["x", "more"]]]) == {
        "path": "p", "section": 0, "title": "t", "fast": None, "office": "more"}
    # only the heading differs: the first line
    assert doccheck._first_difference("p", [["A", "c", ["x"]]], [["B", "c", ["x"]]])["section"] == 0
    # one side has a section more
    assert doccheck._first_difference("p", a[:1], a) == {"path": "p", "section": 1, "title": "t2", "fast": None, "office": None}
    assert doccheck._first_difference("p", a, a[:1])["title"] == "t2"


DAY = datetime.date(2026, 3, 9)  # a Monday


@pytest.mark.parametrize("line", ["2026/3/9", "2026年3月9日", "2026-03-09", "26/03/09", "2026年3月9日（月）",
                                  "Monday, March 9, 2026", "9 Mar 2026", "2026/3/9 月曜日"])
def test_todays_date_in_the_ways_powerpoint_writes_it_is_recognised(line):
    assert doccheck._is_today(line, DAY)


@pytest.mark.parametrize("line", ["2026/3/10", "2025/3/9", "3/9", "2026/3/9 締め切り", "予算 2026 年 9 件", ""])
def test_other_dates_and_text_holding_a_date_are_not_todays_date(line):
    assert not doccheck._is_today(line, DAY)


def test_a_slide_date_powerpoint_fills_in_with_today_does_not_count_as_a_difference(monkeypatch):
    today = datetime.date.today()
    office = [["スライド 1", "スライド 1", ["パン教室", f"{today.year}/{today.month}/{today.day}"]]]
    fast = [["スライド 1", "スライド 1", ["パン教室"]]]
    assert doccheck._without_today(office) == fast
    _outcomes(monkeypatch, {"a.ppt": _result(fast, office)})
    report = doccheck.check([Path("a.ppt")], 1)
    assert report.same == 1 and report.differ == []


# ---- docwhere doc-check ------------------------------------------------------------------------------


def _fake_check(monkeypatch, report_for):
    calls = []

    def check(paths, total, progress=None):
        calls.append((list(paths), total))
        if progress:
            progress(1, len(paths))
        return report_for(paths, total)

    monkeypatch.setattr(doccheck, "check", check)
    return calls


def _report(total, same=0, differ=(), to_office=None, failed=(), checked=None):
    r = doccheck.Report(total=total, checked=total if checked is None else checked, same=same, fast_seconds=1.0, office_seconds=4.0)
    r.differ = list(differ)
    r.office_failed = list(failed)
    r.to_office.update(to_office or {})
    return r


def test_doc_check_of_a_folder_that_does_not_exist_exits_2(tmp_path, capsys):
    assert main(["doc-check", str(tmp_path / "ない")]) == 2
    assert "not a folder" in capsys.readouterr().err


def test_doc_check_says_when_there_is_nothing_to_check(tmp_path, capsys):
    empty = tmp_path / "空"
    empty.mkdir()
    assert main(["doc-check", str(empty)]) == 1
    assert capsys.readouterr().err.strip() == "no .doc or .ppt files found"
    assert main(["doc-check"]) == 1
    assert "in the indexed folders; name a folder" in capsys.readouterr().err


def test_doc_check_takes_the_indexed_files_when_no_folder_is_named(tmp_path, capsys, monkeypatch):
    from docwhere.index import Index, path_key

    folder = tmp_path / "docs"
    doc, ppt = _files(folder, ["献立.doc", "説明.ppt"])
    _files(folder, ["表.docx"])
    index = Index(Path(str(tmp_path / "索引" / "index.db")))
    for path in (doc, ppt, folder / "表.docx", folder / "gone.doc"):
        index.db.execute("INSERT INTO files (key, path, mtime_ns, size, version) VALUES (?, ?, 0, 0, 1)",
                         (path_key(path), str(path)))
    index.db.commit()
    index.close()
    calls = _fake_check(monkeypatch, lambda paths, total: _report(total, same=total))
    assert main(["doc-check"]) == 0
    assert calls == [([doc, ppt], 2)]  # the file gone since it was indexed is left out


def test_doc_check_prints_a_summary_and_suggests_the_fast_reader_when_all_are_the_same(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "資料 2026"
    _files(folder, [f"{i}.doc" for i in range(4)])
    calls = _fake_check(monkeypatch, lambda paths, total: _report(total, same=len(paths), checked=len(paths)))
    assert main(["doc-check", str(folder), "-n", "2"]) == 0
    assert len(calls[0][0]) == 2 and calls[0][1] == 4
    captured = capsys.readouterr()
    assert "checking 2 of 4 .doc/.ppt file(s)" in captured.err
    out = captured.out
    assert "checked 2 of 4" in out and "the same as Office: 2" in out and "read differently from Office: 0" in out
    assert "docwhere doc-reader fast" in out and "(or doc-check --enable)" in out
    assert main(["doc-reader"]) == 0 and "doc-reader: office" in capsys.readouterr().out  # not turned on unasked


def test_doc_check_enable_turns_the_fast_reader_on_only_when_nothing_differs(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "docs"
    _files(folder, ["a.doc", "b.ppt"])
    differs = [{"path": str(folder / "b.ppt"), "section": 2, "title": "t", "fast": "x", "office": "y"}]
    _fake_check(monkeypatch, lambda paths, total: _report(total, same=1, differ=differs))
    assert main(["doc-check", str(folder), "--enable", "--show"]) == 0
    out = capsys.readouterr().out
    assert f"{folder / 'b.ppt'}: slide 3" in out and "without Office: 'x'" in out and "by Office:      'y'" in out
    assert "keep reading .doc and .ppt by Office" in out and "; not turned on" in out
    main(["doc-reader"])
    assert "doc-reader: office" in capsys.readouterr().out

    _fake_check(monkeypatch, lambda paths, total: _report(total, same=2))
    assert main(["doc-check", str(folder), "--enable"]) == 0
    assert "are now read without Office (doc-reader fast)" in capsys.readouterr().out
    main(["doc-reader"])
    assert "doc-reader: fast" in capsys.readouterr().out


def test_doc_check_enable_does_nothing_when_no_file_could_be_compared(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "docs"
    _files(folder, ["a.doc"])
    failed = [{"path": str(folder / "a.doc"), "error": "Word が見つかりません"}]
    _fake_check(monkeypatch, lambda paths, total: _report(total, failed=failed, to_office={"暗号化": 0}))
    assert main(["doc-check", str(folder), "--enable"]) == 0
    out = capsys.readouterr().out
    assert "Office could not read: 1" in out and "Word が見つかりません" in out
    assert "now read without Office" not in out and "doc-reader fast" not in out
    main(["doc-reader"])
    assert "doc-reader: office" in capsys.readouterr().out


def test_doc_check_names_the_reasons_files_were_left_to_office(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "docs"
    _files(folder, ["a.doc", "b.doc", "c.doc"])
    _fake_check(monkeypatch, lambda paths, total: _report(total, same=0, to_office={"暗号化": 2, "古い形式": 1}))
    assert main(["doc-check", str(folder)]) == 0
    out = capsys.readouterr().out
    assert "left to Office by the reader (read by Word or PowerPoint as now): 3 - 暗号化 2, 古い形式 1" in out
    assert "time: without Office 1.0s, by Office 4.0s" in out


def test_doc_check_json_has_the_counts_and_the_lines_only_when_shown(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "docs"
    _files(folder, ["a.doc", "b.doc"])
    differs = [{"path": str(folder / "a.doc"), "section": 0, "title": "t", "fast": "秘", "office": "密"}]
    _fake_check(monkeypatch, lambda paths, total: _report(total, same=1, differ=differs))
    assert main(["doc-check", str(folder), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"total", "checked", "same", "to_office", "differ", "office_failed", "seconds", "enabled"}
    assert out["differ"] == [{"path": str(folder / "a.doc"), "section": 0, "title": "t"}] and out["enabled"] is False
    assert main(["doc-check", str(folder), "--json", "--show"]) == 0
    assert json.loads(capsys.readouterr().out)["differ"] == differs

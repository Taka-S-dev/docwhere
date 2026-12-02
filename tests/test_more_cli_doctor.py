"""docwhere doctor: each check's verdict, with Office, the registry and the probe process stood in for."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from docwhere import background, doctor, window, workers
from docwhere.cli import main
from docwhere.index import Index

HEADER = "---\nname: {name}\ndescription: {description}\n---\n\n# body\n"


@pytest.fixture(autouse=True)
def own_index(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "索引 フォルダ" / "index.db"))
    monkeypatch.setattr(background, "spawn_detached", lambda arguments: None)


@pytest.fixture
def index(tmp_path):
    idx = Index(tmp_path / "idx" / "index.db")
    yield idx
    idx.close()


# ---- the whole command ---------------------------------------------------------------------------


def _checks(monkeypatch, office=(), window_check=None):
    monkeypatch.setattr(doctor, "_office_checks", lambda: list(office))
    monkeypatch.setattr(doctor, "_window_check", lambda: window_check or doctor.Check("viewer window", True, "WebView2 Runtime 1"))


def test_each_check_is_one_line_marked_ok_skipped_or_fail(monkeypatch, capsys):
    _checks(monkeypatch, office=[doctor.Check("Word (.doc)", True, "converted"),
                                 doctor.Check("Excel (.xls)", None, "not installed"),
                                 doctor.Check("PowerPoint (.ppt)", False, "stopped after 60s")])
    assert main(["doctor"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert "ok   Word (.doc): converted" in lines
    assert "--   Excel (.xls): not installed" in lines
    assert "FAIL PowerPoint (.ppt): stopped after 60s" in lines
    assert all(line[:5] in ("ok   ", "--   ", "FAIL ") for line in lines)


def test_skipped_checks_alone_do_not_fail_the_doctor(monkeypatch, capsys):
    _checks(monkeypatch, office=[doctor.Check("Word (.doc)", None, "not installed")])
    assert main(["doctor"]) == 0  # the background check is not known on a first run either
    out = capsys.readouterr().out
    assert "--   background reading: not known yet" in out and "--   skill copy: give --skill" in out


def test_no_office_leaves_the_office_checks_out(monkeypatch, capsys):
    monkeypatch.setattr(doctor, "_office_checks", lambda: pytest.fail("Office was asked"))
    monkeypatch.setattr(doctor, "_window_check", lambda: doctor.Check("viewer window", True, "x"))
    assert main(["doctor", "--no-office"]) == 0


def test_doctor_json_is_a_list_of_name_ok_and_detail(monkeypatch, capsys):
    _checks(monkeypatch, window_check=doctor.Check("viewer window", False, "pywebview is missing"))
    assert main(["doctor", "--json"]) == 1
    checks = json.loads(capsys.readouterr().out)
    assert all(set(c) == {"name", "ok", "detail"} for c in checks)
    by_name = {c["name"]: c for c in checks}
    assert by_name["viewer window"]["ok"] is False and by_name["background reading"]["ok"] is None
    assert by_name["index"]["ok"] is True and "索引 フォルダ" in by_name["index"]["detail"]


def test_a_folder_to_time_is_resolved_and_a_missing_one_fails(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "レシピ 集"
    folder.mkdir()
    (folder / "a.md").write_text("x", encoding="utf-8")
    _checks(monkeypatch)
    assert main(["doctor", "--no-office", str(folder), str(tmp_path / "ない")]) == 1
    out = capsys.readouterr().out
    assert f"ok   change check {folder.resolve()}: 1 files listed in" in out
    assert f"FAIL change check {(tmp_path / 'ない').resolve()}: no such folder" in out


# ---- the index -------------------------------------------------------------------------------------


def test_the_index_and_the_search_engine_are_checked(index):
    checks = doctor._index_checks(index)
    assert [(c.name, c.ok) for c in checks] == [("index", True), ("search engine", True)]
    assert "trigram" in checks[1].detail
    assert not index.path.with_name("doctor_write.tmp").exists()  # the probe file is removed


def test_an_index_folder_that_cannot_be_written_fails_the_index_check(tmp_path):
    fake = types.SimpleNamespace(db=sqlite3.connect(":memory:"), path=tmp_path / "gone" / "index.db")
    check = doctor._index_checks(fake)[0]
    assert check.ok is False and str(fake.path) in check.detail


def test_a_sqlite_without_trigram_search_fails_the_search_engine_check(index, monkeypatch):
    real = sqlite3.connect

    class NoTrigram:
        def execute(self, sql):
            raise sqlite3.OperationalError("no such tokenizer: trigram")

        def close(self):
            pass

    monkeypatch.setattr(doctor.sqlite3, "connect", lambda *a, **k: NoTrigram() if a == (":memory:",) else real(*a, **k))
    check = doctor._index_checks(index)[1]
    assert check.ok is False and "cannot search Japanese text" in check.detail and "trigram" in check.detail


# ---- surviving the command -------------------------------------------------------------------------


def test_a_broken_probe_record_is_read_as_not_known_and_replaced(index):
    record = index.path.with_name(doctor.PROBE_FILE)
    record.write_text("{not json", encoding="utf-8")
    assert doctor._survival(index).ok is None
    assert set(json.loads(record.read_text(encoding="utf-8"))) == {"id", "spawned"}


def test_a_probe_just_spawned_that_has_not_started_yet_is_not_known(index):
    record = index.path.with_name(doctor.PROBE_FILE)
    record.write_text(json.dumps({"id": "x", "spawned": time.time() - 3}), encoding="utf-8")
    check = doctor._survival(index)
    assert check.ok is None and "again in 10 seconds" in check.detail


def test_the_probe_is_started_with_this_index_and_this_process(index, monkeypatch):
    started = []
    monkeypatch.setattr(background, "spawn_detached", started.append)
    doctor._survival(index)
    record = index.path.with_name(doctor.PROBE_FILE)
    probe = json.loads(record.read_text(encoding="utf-8"))["id"]
    assert started == [["--db", str(index.path), "doctor-probe", str(os.getpid()), str(record), probe]]


def test_the_probe_records_its_process_then_that_it_survived(tmp_path, monkeypatch):
    record = tmp_path / "probe.json"
    record.write_text(json.dumps({"id": "mine", "spawned": 1}), encoding="utf-8")
    seen = []
    monkeypatch.setattr(doctor, "PROBE_GRACE", 0)
    monkeypatch.setattr(doctor, "_wait_for_exit", lambda pid, limit: seen.append(
        (pid, limit, json.loads(record.read_text(encoding="utf-8")))))
    assert doctor.cmd_probe(types.SimpleNamespace(parent=1234, record=record, id="mine")) == 0
    assert seen == [(1234, doctor.PROBE_WAIT, {"id": "mine", "spawned": 1, "pid": os.getpid()})]
    assert json.loads(record.read_text(encoding="utf-8")) == {"id": "mine", "spawned": 1, "pid": os.getpid(), "survived": True}


def test_a_probe_whose_record_is_gone_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "PROBE_GRACE", 0)
    monkeypatch.setattr(doctor, "_wait_for_exit", lambda pid, limit: None)
    record = tmp_path / "gone.json"
    assert doctor.cmd_probe(types.SimpleNamespace(parent=1, record=record, id="x")) == 0
    assert not record.exists()


def test_a_running_process_is_alive_and_an_ended_one_is_not():
    assert doctor._alive(os.getpid()) is True
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait()
    assert doctor._alive(ended.pid) is False


def test_waiting_for_an_ended_process_returns_at_once_and_for_a_running_one_at_the_limit():
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait()
    started = time.monotonic()
    doctor._wait_for_exit(ended.pid, 5)
    assert time.monotonic() - started < 2
    started = time.monotonic()
    doctor._wait_for_exit(os.getpid(), 0.2)
    assert 0.1 < time.monotonic() - started < 2


# ---- Office ------------------------------------------------------------------------------------------


def _office_run(monkeypatch, outcomes: dict):
    asked = {}

    def run(tasks, job, workers, timeout):
        asked.update(kinds=[t.path for t in tasks], job=job, workers=workers, timeout=timeout)
        for task in tasks:
            yield types.SimpleNamespace(task=task, **outcomes[task.path])

    monkeypatch.setattr(workers, "run", run)
    return asked


def test_each_office_application_gets_its_own_verdict(monkeypatch):
    asked = _office_run(monkeypatch, {
        "word": {"timed_out": False, "failure": None, "result": (True, "converted and read in 2.0s")},
        "excel": {"timed_out": True, "failure": "stopped", "result": None},
        "powerpoint": {"timed_out": False, "failure": "the worker died", "result": None},
    })
    checks = doctor._office_checks()
    assert asked == {"kinds": ["word", "excel", "powerpoint"], "job": doctor.office_probe, "workers": 1,
                     "timeout": doctor.OFFICE_TIMEOUT}
    assert [(c.name, c.ok) for c in checks] == [("Word (.doc)", True), ("Excel (.xls)", False), ("PowerPoint (.ppt)", False)]
    assert "most likely a dialog" in checks[1].detail and checks[2].detail == "the worker died"


def test_office_is_not_tried_off_windows(monkeypatch):
    monkeypatch.setattr(workers, "run", lambda *a, **k: pytest.fail("no Office off Windows"))
    with monkeypatch.context() as m:
        m.setattr(doctor.os, "name", "posix")
        checks = doctor._office_checks()
    assert len(checks) == 1 and checks[0].ok is None and "Microsoft Office on Windows" in checks[0].detail


def _probe(monkeypatch, read, made=lambda kind, folder: folder / f"probe.{kind}", own=None):
    from docwhere.extractors import legacy, msdoc, msppt

    monkeypatch.setattr(doctor, "_make_legacy", made)
    for name in ("_xls_through_excel", "doc_through_word", "ppt_through_powerpoint"):
        monkeypatch.setattr(legacy, name, read)
    monkeypatch.setattr(msdoc, "extract", own or read)
    monkeypatch.setattr(msppt, "extract", own or read)


def _chunks(*lines):
    return [types.SimpleNamespace(title="doctor", lines=list(lines))]


def _com_error(hresult):
    import pywintypes

    return pywintypes.com_error(hresult, "message", None, None)


def test_a_probe_converted_and_read_back_passes_and_says_how_it_reads_without_office(monkeypatch):
    _probe(monkeypatch, lambda path: _chunks(doctor.TOKEN))
    ok, detail = doctor.office_probe("word")
    assert ok is True and detail.startswith("converted and read in") and "read without Word too, the same" in detail
    ok, detail = doctor.office_probe("excel")
    assert ok is True and "without" not in detail  # only .doc and .ppt have a reader of their own


def test_a_probe_read_differently_without_office_says_so(monkeypatch):
    _probe(monkeypatch, lambda path: _chunks(doctor.TOKEN), own=lambda path: _chunks("ほかの文"))
    assert "NOT the same as PowerPoint" in doctor.office_probe("powerpoint")[1]


def test_a_probe_the_reader_leaves_to_office_or_fails_on_says_so(monkeypatch):
    from docwhere.extractors import msdoc

    def unsupported(path):
        raise msdoc.Unsupported("暗号化")

    def broken(path):
        raise ValueError("壊れた")

    _probe(monkeypatch, lambda path: _chunks(doctor.TOKEN), own=unsupported)
    assert "; without Word: left to Word (暗号化)" in doctor.office_probe("word")[1]
    _probe(monkeypatch, lambda path: _chunks(doctor.TOKEN), own=broken)
    assert "; without Word: failed (ValueError: 壊れた)" in doctor.office_probe("word")[1]


def test_a_conversion_that_loses_the_text_fails(monkeypatch):
    _probe(monkeypatch, lambda path: _chunks("空"))
    assert doctor.office_probe("excel") == (False, "converted, but the text did not come through")


@pytest.mark.parametrize(("kind", "said"), [
    ("excel", "not installed; .xls files are still read, except those saved as HTML or XML"),
    ("word", "not installed; these files are listed as unreadable"),
    ("powerpoint", "not installed; these files are listed as unreadable"),
])
def test_an_application_not_installed_is_skipped_with_what_that_means(monkeypatch, kind, said):
    def missing(kind, folder):
        raise _com_error(-2147221005)

    _probe(monkeypatch, lambda path: [], made=missing)
    assert doctor.office_probe(kind) == (None, said)


def test_an_application_that_refuses_or_breaks_fails(monkeypatch):
    def refused(kind, folder):
        raise _com_error(-2147418111)  # RPC_E_CALL_REJECTED: busy

    _probe(monkeypatch, lambda path: [], made=refused)
    ok, detail = doctor.office_probe("word")
    assert ok is False and detail.startswith("Office refused:")

    def broken(kind, folder):
        raise PermissionError("書けません")

    _probe(monkeypatch, lambda path: [], made=broken)
    assert doctor.office_probe("word") == (False, "PermissionError: 書けません")


def test_the_word_probe_carries_a_link_to_another_file(tmp_path):
    import docx

    doc = docx.Document()
    doctor._add_link(doc, tmp_path / "フォルダ 名" / "linked.docx")
    doc.save(tmp_path / "probe.docx")
    xml = docx.Document(tmp_path / "probe.docx").element.xml
    assert "INCLUDETEXT" in xml and "linked.docx" in xml


# ---- the viewer window ---------------------------------------------------------------------------------


def test_without_pywebview_the_window_check_fails(monkeypatch):
    monkeypatch.setattr(window, "available", lambda: False)
    check = doctor._window_check()
    assert check.ok is False and "pywebview is missing" in check.detail


def test_the_window_needs_the_webview2_runtime_on_windows(monkeypatch):
    monkeypatch.setattr(window, "available", lambda: True)
    monkeypatch.setattr(doctor, "_webview2_version", lambda: None)
    assert doctor._window_check().ok is False
    monkeypatch.setattr(doctor, "_webview2_version", lambda: "131.0.2903.70")
    assert doctor._window_check() == doctor.Check("viewer window", True, "WebView2 Runtime 131.0.2903.70")


def test_off_windows_pywebview_is_enough(monkeypatch):
    monkeypatch.setattr(window, "available", lambda: True)
    monkeypatch.setattr(doctor, "_webview2_version", lambda: pytest.fail("no registry off Windows"))
    with monkeypatch.context() as m:
        m.setattr(doctor.os, "name", "posix")
        check = doctor._window_check()
    assert check.ok is True


class _Key:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _registry(monkeypatch, values: dict):
    def open_key(hive, key):
        if (hive, key) not in values:
            raise OSError("no key")
        return _Key(values[(hive, key)])

    fake = types.SimpleNamespace(HKEY_LOCAL_MACHINE="HKLM", HKEY_CURRENT_USER="HKCU", OpenKey=open_key,
                                 QueryValueEx=lambda key, name: (key.value, 1))
    monkeypatch.setitem(sys.modules, "winreg", fake)


def test_the_webview2_version_is_read_from_any_of_its_registry_keys(monkeypatch):
    user = ("HKCU", rf"Software\Microsoft\EdgeUpdate\Clients\{doctor.WEBVIEW2}")
    machine = ("HKLM", rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{doctor.WEBVIEW2}")
    _registry(monkeypatch, {user: "130.0.1"})
    assert doctor._webview2_version() == "130.0.1"
    _registry(monkeypatch, {machine: "0.0.0.0", user: "129.0.5"})  # an uninstalled runtime leaves 0.0.0.0
    assert doctor._webview2_version() == "129.0.5"
    _registry(monkeypatch, {machine: ""})
    assert doctor._webview2_version() is None


# ---- the skill file ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("text", "problems"), [
    ("no header at all", ["no header between --- lines at the top"]),
    ("---\nname: s\n", ["no header between --- lines at the top"]),
    ("---\ndescription: ok\n---\n", ["no name"]),
    ("---\nname: s\n---\n", ["no description"]),
    ("---\ndescription: a #tag\nname: s\n---\n", ["the description has ': ' or ' #', which breaks a plain YAML value; "
                                                  "write it as a >- block"]),
    ("---\nname: s\ndescription: |\n  line one: fine\n\n  line two #fine\nother: x\n---\n", []),
])
def test_skill_header_problems_an_agent_would_refuse(text, problems):
    assert doctor.skill_problems(text, "s") == problems


def test_a_block_description_is_measured_by_its_joined_lines():
    long_block = "---\nname: s\ndescription: >-\n" + "".join(f"  {'あ' * 100}\n" for _ in range(11)) + "---\n"
    [problem] = doctor.skill_problems(long_block, "s")
    assert "1110 characters" in problem


def test_the_bundled_skill_loads_and_a_copy_is_asked_for():
    checks = doctor._skill_checks([])
    assert checks[-1].name == "skill copy" and checks[-1].ok is None
    assert len(checks) > 1 and all(c.ok is True for c in checks[:-1]), checks


def test_a_copy_is_compared_with_the_bundled_skill_of_the_same_folder_name(tmp_path):
    bundled = Path(doctor.__file__).resolve().parents[2] / "skills" / "office-search" / "SKILL.md"
    copy = tmp_path / "agent skills" / "office-search" / "SKILL.md"
    copy.parent.mkdir(parents=True)
    copy.write_text(bundled.read_text(encoding="utf-8") + "\nedited\n", encoding="utf-8")
    checks = doctor._skill_checks([copy])
    mine = checks[-1]
    assert mine.name == f"skill {copy}" and mine.ok is False and "differs from" in mine.detail


def test_a_renamed_copy_is_checked_on_its_own_and_not_compared(tmp_path):
    copy = tmp_path / "my-search" / "SKILL.md"
    copy.parent.mkdir()
    copy.write_text(HEADER.format(name="my-search", description="Find documents."), encoding="utf-8")
    assert doctor._skill_checks([copy])[-1].ok is True


def test_a_skill_file_that_cannot_be_read_fails(tmp_path):
    check = doctor._skill_check(tmp_path / "office-search" / "SKILL.md", None)
    assert check.ok is False and "cannot be read" in check.detail


def test_doctor_names_a_missing_skill_copy(tmp_path, monkeypatch, capsys):
    _checks(monkeypatch)
    assert main(["doctor", "--no-office", "--skill", str(tmp_path / "ない" / "SKILL.md")]) == 1
    assert "FAIL skill" in capsys.readouterr().out


# ---- the change check ---------------------------------------------------------------------------------


def test_a_slow_change_check_is_flagged_but_not_failed(tmp_path, index, monkeypatch):
    clock = iter([100.0, 107.5])
    monkeypatch.setattr(doctor.time, "monotonic", lambda: next(clock))
    check = doctor._scan_check(index, tmp_path)
    assert check.ok is None and "listed in 7.5s" in check.detail


def test_a_file_given_instead_of_a_folder_is_no_such_folder(tmp_path, index):
    f = tmp_path / "a.md"
    f.write_text("x", encoding="utf-8")
    assert doctor._scan_check(index, f).ok is False

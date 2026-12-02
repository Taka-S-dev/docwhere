"""Worker processes and the applications they start, stood in for: which processes are tied
to the reader's life, and how a worker is stopped when it will not stop by itself."""

from __future__ import annotations

import sys

import pytest

from docwhere import workers


def test_nothing_is_adopted_where_windows_jobs_are_missing(monkeypatch):
    monkeypatch.setattr(workers, "_job", None)
    monkeypatch.setitem(sys.modules, "win32job", None)  # the import fails
    assert workers._the_job() is False
    assert workers.adopt(1234) is False
    assert workers._job is False  # decided once


@pytest.fixture
def win32(monkeypatch):
    """A job in place, and the process calls of pywin32 stood in for: no real process is touched."""
    if sys.platform != "win32":
        pytest.skip("pywin32")
    import pywintypes
    import win32api
    import win32job
    import win32process

    calls = {"assigned": [], "closed": [], "name": r"C:\Program Files\Microsoft Office\WINWORD.EXE", "open": None}
    monkeypatch.setattr(workers, "_job", "the job")

    def open_process(access, inherit, pid):
        if calls["open"]:
            raise calls["open"]
        return f"handle-{pid}"

    def assign(job, handle):
        if calls.get("assign"):
            raise calls["assign"]
        calls["assigned"].append((job, handle))

    monkeypatch.setattr(win32api, "OpenProcess", open_process)
    monkeypatch.setattr(win32api, "CloseHandle", calls["closed"].append)
    monkeypatch.setattr(win32process, "GetModuleFileNameEx", lambda handle, module: calls["name"])
    monkeypatch.setattr(win32job, "AssignProcessToJobObject", assign)
    calls["error"] = pywintypes.error
    return calls


def test_word_started_by_a_worker_is_tied_to_the_reader(win32):
    assert workers.adopt(77) is True
    assert win32["assigned"] == [("the job", "handle-77")] and win32["closed"] == ["handle-77"]


def test_powerpoint_is_never_tied_to_the_reader_as_it_may_hold_the_users_own_slides(win32):
    win32["name"] = r"C:\Program Files\Microsoft Office\root\Office16\POWERPNT.EXE"
    assert workers.adopt(78) is False
    assert win32["assigned"] == [] and win32["closed"] == ["handle-78"]


def test_a_process_already_gone_or_not_ours_is_not_adopted(win32):
    win32["open"] = win32["error"](87, "OpenProcess", "The parameter is incorrect.")
    assert workers.adopt(79) is False
    assert win32["closed"] == []


def test_a_process_that_refuses_the_job_is_not_adopted_and_its_handle_is_closed(win32):
    win32["assign"] = win32["error"](5, "AssignProcessToJobObject", "Access is denied.")
    assert workers.adopt(80) is False
    assert win32["closed"] == ["handle-80"]


class _Proc:
    def __init__(self, exits: bool) -> None:
        self.exits, self.killed, self.joined, self.pid = exits, False, [], 1

    def join(self, timeout=None):
        self.joined.append(timeout)

    def is_alive(self):
        return not self.exits and not self.killed

    def kill(self):
        self.killed = True


class _Conn:
    def __init__(self, broken: bool = False) -> None:
        self.broken, self.sent, self.closed = broken, [], False

    def send(self, message):
        if self.broken:
            raise OSError("pipe closed")
        self.sent.append(message)

    def close(self):
        self.closed = True


def test_a_worker_that_closes_its_application_in_time_is_let_go(monkeypatch):
    w = workers._Worker(False, len, proc=_Proc(exits=True), conn=_Conn())
    conn, proc = w.conn, w.proc
    w.stop()
    assert conn.sent == [None] and proc.joined == [workers.STOP_GRACE] and not proc.killed
    assert conn.closed and w.proc is None and w.conn is None


def test_a_worker_that_does_not_stop_in_time_is_killed_with_its_application(monkeypatch):
    killed = []

    def kill(pid, sig):
        killed.append(pid)
        if pid == 2:
            raise OSError("already gone")

    monkeypatch.setattr(workers.os, "kill", kill)
    w = workers._Worker(True, len, proc=_Proc(exits=False), conn=_Conn(broken=True), apps={1, 2})
    proc = w.proc
    w.stop()
    assert proc.killed and sorted(killed) == [1, 2] and w.apps == set()
    assert w.proc is None and w.conn is None and w.task is None


def test_stopping_a_worker_that_never_started_does_nothing():
    w = workers._Worker(False, len)
    w.stop()
    w.kill()
    assert w.proc is None

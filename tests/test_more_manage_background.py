"""The background reader's life: started once, beating while it reads, stopped when asked,
moving on past a folder that is gone, giving up on a full drive, and leaving nothing behind;
and the folders searched once, which leave the index when their time is up."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from docwhere import background
from docwhere.index import Index, LowDisk, SyncProgress, path_key


@pytest.fixture
def spawned(monkeypatch) -> list[Path]:
    calls: list[Path] = []
    monkeypatch.setattr(background, "_spawn", calls.append)
    return calls


def _folder(tmp_path: Path, name: str = "パン 教室", n: int = 3) -> Path:
    root = tmp_path / name
    root.mkdir()
    for i in range(n):
        (root / f"生地{i}.md").write_text(f"# 生地 {i}\n発酵は{i}時間\n", encoding="utf-8")
    return root


def _reader(index: Index, **cells) -> None:
    row = {"id": 1, "pid": 99, "heartbeat": time.time(), "started": time.time(), "current": None, "done": 0,
           "total": 0, "stop": 0, **cells}
    with index.db:
        index.db.execute(f"INSERT OR REPLACE INTO reader({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                         tuple(row.values()))


# ---- the reader's state as the window shows it


def test_the_rate_is_given_only_after_a_few_files(monkeypatch):
    monkeypatch.setattr(background.time, "time", lambda: 110.0)
    state = background.ReaderState(1, "x", 4, 10, 100.0, [])
    assert state.rate() is None
    state.done = 5
    assert state.rate() == 0.5
    assert background.ReaderState(1, "x", 5, 10, 110.0, []).rate() is None  # no time has passed


def test_the_time_left_counts_down_from_the_readers_estimate_and_stops_at_nothing(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(background.time, "time", lambda: clock[0])
    state = background.ReaderState(1, "x", 5, 10, 900.0, [], estimate=60.0, estimated_at=1000.0)
    clock[0] += 20
    assert state.seconds_left() == 40.0
    clock[0] += 100
    assert state.seconds_left() == 0.0
    assert background.ReaderState(1, "x", 5, 10, 900.0, []).seconds_left() is None


def test_the_reader_state_leaves_out_the_folder_being_read_and_survives_a_garbled_list(index, tmp_path):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    with index.db:
        index.db.execute("INSERT INTO queue(key, path, requested_at) VALUES ('a', ?, 1), ('b', ?, 2)", (a, b))
    _reader(index, current=a, reading="not json")
    state = background.state(index)
    assert state.queued == [b] and state.reading == []
    _reader(index, current=a, reading=json.dumps([["x.doc", "slow"]]))
    assert background.state(index).reading == []


def test_a_reader_with_no_heartbeat_yet_is_not_running(index):
    _reader(index, heartbeat=None)
    assert background.state(index) is None


# ---- starting and stopping


def test_a_request_after_a_dead_reader_starts_a_new_one_from_nothing(index, tmp_path, spawned):
    root = _folder(tmp_path)
    _reader(index, heartbeat=time.time() - background.STALE - 5, done=50, total=80, stop=1, current="old")
    assert background.request(index, root) is True
    row = index.db.execute("SELECT pid, done, total, stop, current FROM reader").fetchone()
    assert tuple(row) == (None, 0, 0, 0, None)
    assert spawned == [index.path]


def test_a_request_that_fails_leaves_the_queue_as_it_was(index, tmp_path, spawned, monkeypatch):
    root = _folder(tmp_path)

    def broken(row):
        raise RuntimeError("disk error")

    monkeypatch.setattr(background, "_alive", broken)
    with pytest.raises(RuntimeError):
        background.request(index, root)
    assert index.db.execute("SELECT count(*) FROM queue").fetchone()[0] == 0
    assert spawned == []
    index.db.execute("SELECT 1").fetchone()  # the connection is usable again


def test_stop_with_no_reader_still_empties_the_queue(index, tmp_path):
    with index.db:
        index.db.execute("INSERT INTO queue(key, path, requested_at) VALUES ('k', ?, 1)", (str(tmp_path),))
    assert background.stop(index) is False
    assert index.db.execute("SELECT count(*) FROM queue").fetchone()[0] == 0


def test_a_reader_does_not_start_while_another_is_alive(index, tmp_path, spawned):
    root = _folder(tmp_path)
    background.request(index, root)
    with index.db:
        index.db.execute("UPDATE reader SET pid = 4242")  # someone else, beating
    assert background.serve(Index(index.path)) == 0
    assert index.files_in([root]) == []  # nothing read
    assert index.db.execute("SELECT pid FROM reader").fetchone()[0] == 4242  # its row is left alone


def test_a_reader_takes_over_from_one_that_stopped_beating(index, tmp_path, spawned):
    root = _folder(tmp_path)
    background.request(index, root)
    with index.db:
        index.db.execute("UPDATE reader SET pid = 4242, heartbeat = ?", (time.time() - background.STALE - 1,))
    assert background.serve(Index(index.path)) == 0
    assert len(index.files_in([root])) == 3
    assert index.db.execute("SELECT count(*) FROM reader").fetchone()[0] == 0


def test_a_folder_gone_before_its_turn_is_skipped_and_the_next_is_read(index, tmp_path, spawned):
    gone = _folder(tmp_path, "消える")
    kept = _folder(tmp_path, "残る")
    background.request(index, gone)
    background.request(index, kept)
    import shutil

    shutil.rmtree(gone)
    background.serve(Index(index.path))
    assert len(index.files_in([kept])) == 3
    assert index.db.execute("SELECT count(*) FROM queue").fetchone()[0] == 0
    log = index.path.with_name(background.LOG_NAME).read_text(encoding="utf-8")
    assert f"skipped {gone}" in log


def test_a_full_drive_stops_the_reader_and_keeps_the_folder_queued(index, tmp_path, spawned, monkeypatch):
    root = _folder(tmp_path)
    background.request(index, root)

    def full(self, *a, **k):
        raise LowDisk("only 1 GB left")

    monkeypatch.setattr(Index, "extract", full)
    assert background.serve(Index(index.path)) == 0
    assert [r["path"] for r in index.db.execute("SELECT path FROM queue")] == [str(root.resolve())]
    assert background.state(index) is None  # the reader is gone, so the next search starts it again
    assert "stopped: only 1 GB left" in index.path.with_name(background.LOG_NAME).read_text(encoding="utf-8")


def test_a_stop_asked_while_reading_ends_the_reader_and_says_so(index, tmp_path, spawned, monkeypatch):
    root = _folder(tmp_path)
    other = _folder(tmp_path, "other")
    background.request(index, root)
    background.request(index, other)
    real = Index.extract

    def stop_midway(self, scan, progress=None, *, should_stop=None, **k):
        background.stop(Index(self.path))
        return real(self, scan, progress, should_stop=should_stop, **k)

    monkeypatch.setattr(Index, "extract", stop_midway)
    background.serve(Index(index.path))
    assert index.files_in([other]) == []
    assert "stopped" in index.path.with_name(background.LOG_NAME).read_text(encoding="utf-8")
    assert index.db.execute("SELECT count(*) FROM reader").fetchone()[0] == 0


def test_a_reader_whose_row_was_removed_takes_it_as_a_stop():
    class NoRow:
        class db:  # noqa: N801
            @staticmethod
            def execute(sql):
                class Rows:
                    def fetchone(self):
                        return None
                return Rows()

    assert background._stop_asked(NoRow) is True


def test_the_heartbeat_beats_until_told_to_stop(index, monkeypatch):
    monkeypatch.setattr(background, "HEARTBEAT", 0.05)
    _reader(index, pid=os.getpid(), heartbeat=1.0)
    done = threading.Event()
    beat = threading.Thread(target=background._heartbeat, args=(index.path, os.getpid(), done))
    beat.start()
    deadline = time.monotonic() + 5
    while index.db.execute("SELECT heartbeat FROM reader").fetchone()[0] == 1.0 and time.monotonic() < deadline:
        time.sleep(0.02)
    done.set()
    beat.join(5)
    assert not beat.is_alive()
    assert index.db.execute("SELECT heartbeat FROM reader").fetchone()[0] > 1.0


def test_progress_is_written_to_the_index_every_few_seconds_and_at_the_end(index, monkeypatch):
    _reader(index)
    clock = [100.0]
    monkeypatch.setattr(background.time, "monotonic", lambda: clock[0])
    reported = []
    progress = background._Progress(index, reported.append)
    progress(SyncProgress(1, 10, [], 90.0))
    progress(SyncProgress(2, 10, []))  # too soon: only the log hears it
    assert index.db.execute("SELECT done, seconds_left FROM reader").fetchone()[:] == (1, 90.0)
    progress(SyncProgress(10, 10, []))  # the end, however soon
    assert index.db.execute("SELECT done FROM reader").fetchone()[0] == 10
    assert len(reported) == 3


def test_the_reader_is_started_with_no_window_and_without_the_documents_folder_on_its_path(monkeypatch, tmp_path):
    started = []

    def popen(command, **options):
        started.append((command, options))
        if len(started) == 1 and os.name == "nt":
            raise OSError("the job forbids breaking away")

    monkeypatch.setattr(subprocess, "Popen", popen)
    background.spawn_detached(["--db", str(tmp_path / "index.db"), "reader"])
    command, options = started[-1]
    assert command[1:4] == ["-P", "-m", "docwhere"] and command[-1] == "reader"
    assert options["stdin"] is subprocess.DEVNULL and options["stdout"] is subprocess.DEVNULL
    if os.name == "nt":
        # tried first out of the caller's job, then within it
        assert started[0][1]["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB
        assert not options["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB
        assert options["creationflags"] & subprocess.CREATE_NO_WINDOW


# ---- folders searched once


def test_nothing_expires_before_its_time(index, tmp_path):
    root = _folder(tmp_path)
    index.sync(root)
    index.mark_once(root, 2000.0)
    assert background.expire(index, now=1999.0) == []
    assert background.expire(index, now=2000.0) == [str(root.resolve())]
    assert index.root_paths() == []


def test_a_folder_due_is_kept_while_it_or_a_folder_inside_it_is_queued(index, tmp_path):
    root = _folder(tmp_path)
    (root / "sub").mkdir()
    index.sync(root)
    index.mark_once(root, 1.0)
    with index.db:
        index.db.execute("INSERT INTO queue(key, path, requested_at) VALUES (?, ?, 1)",
                         (path_key((root / "sub").resolve()), str(root / "sub")))
    assert background.expire(index) == []
    with index.db:
        index.db.execute("DELETE FROM queue")
    assert background.expire(index) == [str(root.resolve())]


def test_a_folder_due_is_kept_while_the_reader_is_on_it_but_not_after_the_reader_died(index, tmp_path):
    root = _folder(tmp_path)
    index.sync(root)
    index.mark_once(root, 1.0)
    _reader(index, current=str(root.resolve()))
    assert background.expire(index) == []
    _reader(index, current=str(root.resolve()), heartbeat=time.time() - background.STALE - 1)
    assert background.expire(index) == [str(root.resolve())]


def test_a_request_starts_the_reader_on_this_index_out_of_the_callers_job(index, tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda command, **options: started.append((command, options)))
    background.request(index, _folder(tmp_path))
    [(command, options)] = started
    assert command[-3:] == ["--db", str(index.path), "reader"]
    if os.name == "nt":
        assert options["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB

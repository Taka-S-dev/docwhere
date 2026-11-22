"""What the index keeps through re-reads, failed reads and versions it cannot read."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

import docwhere.index as index_module
from docwhere.index import Index, NewerIndex, path_key
from docwhere.search import search


def test_an_id_a_search_printed_never_names_another_section(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    (root / "old.txt").write_text("original evidence", encoding="utf-8")
    index = Index(tmp_path / "index.db")
    try:
        index.sync(root)
        [hit] = search(index, [root], ["original"])
        index.forget(root)
        (root / "old.txt").unlink()
        (root / "other.txt").write_text("unrelated evidence", encoding="utf-8")
        index.sync(root)
        # the id is gone with the section it named: show --id says "search again"
        assert index.chunk_with_neighbors(hit.chunk_id) == []
        [now] = search(index, [root], ["unrelated"])
        assert now.chunk_id > hit.chunk_id
    finally:
        index.close()


def test_an_index_a_newer_docwhere_wrote_is_left_as_it_is(tmp_path):
    db = tmp_path / "index.db"
    root = tmp_path / "docs"
    root.mkdir()
    index = Index(db)
    index.sync(root)
    index.add_excludes(root, ["old"])
    index.db.execute("PRAGMA user_version=2")
    index.db.commit()
    index.close()
    with pytest.raises(NewerIndex, match="newer docwhere"):
        Index(db)
    with sqlite3.connect(db) as con:  # the folders and their exclusions are still there
        assert con.execute("SELECT excludes FROM roots").fetchone()[0] == '["old"]'


def _locked(path: str, previous: str | None = None) -> tuple:
    """A reader that finds the file held by another program, as Word holds an open document."""
    return [], f"PermissionError: [Errno 13] in use by another program: '{path}'", None, None, None


def _read_once(tmp_path) -> tuple[Path, Path, Index]:
    root = tmp_path / "docs"
    root.mkdir()
    path = root / "spec.txt"
    path.write_text("first text", encoding="utf-8")
    index = Index(tmp_path / "index.db")
    index.sync(root)
    return root, path, index


def test_a_file_that_cannot_be_opened_keeps_what_was_read_and_is_tried_again(tmp_path, monkeypatch):
    root, path, index = _read_once(tmp_path)
    try:
        path.write_text("second text", encoding="utf-8")
        real = index_module._extract_job
        monkeypatch.setattr(index_module, "_extract_job", _locked)
        index.sync(root)
        # Word holds it: the text as last read is still searched, and said to be so
        assert search(index, [root], ["first"])
        [(_, note)] = index.partly_read([root])
        assert "could not be read again" in note
        assert index.sync(root).updated == 0  # not tried at once on every search

        monkeypatch.setattr(index_module, "_extract_job", real)
        index.db.execute("UPDATE files SET retry_at = ?", (time.time() - 1,))  # RETRY_SECONDS on
        assert index.sync(root).updated == 1  # tried again after a while
        assert search(index, [root], ["second"]) and not search(index, [root], ["first"])
        assert index.partly_read([root]) == []
    finally:
        index.close()


def test_a_new_file_that_cannot_be_opened_is_tried_again_though_unchanged(tmp_path, monkeypatch):
    root = tmp_path / "docs"
    root.mkdir()
    (root / "locked.txt").write_text("locked text", encoding="utf-8")
    index = Index(tmp_path / "index.db")
    try:
        real = index_module._extract_job
        monkeypatch.setattr(index_module, "_extract_job", _locked)
        index.sync(root)
        [(_, error)] = index.errors([root])
        assert error.startswith("PermissionError")
        monkeypatch.setattr(index_module, "_extract_job", real)
        assert index.sync(root).updated == 0
        index.db.execute("UPDATE files SET retry_at = ?", (time.time() - 1,))  # RETRY_SECONDS on
        assert index.sync(root).updated == 1 and search(index, [root], ["locked"])
        assert index.errors([root]) == []
    finally:
        index.close()


def test_a_file_whose_details_cannot_be_had_stays_in_the_index(tmp_path, monkeypatch):
    root, path, index = _read_once(tmp_path)
    try:
        real = Path.stat

        def stat(p, *args, **kwargs):
            if path_key(p) == path_key(path):
                raise PermissionError(13, "access denied", str(p))
            return real(p, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)
        stats = index.scan(root).stats
        assert stats.removed == 0 and stats.unlisted == [str(path.resolve())]
        assert search(index, [root], ["first"])
    finally:
        index.close()

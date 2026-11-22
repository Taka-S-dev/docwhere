"""What the index keeps through re-reads, failed reads and versions it cannot read."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from docwhere.index import Index, NewerIndex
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

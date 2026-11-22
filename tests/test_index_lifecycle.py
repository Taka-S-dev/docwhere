"""What the index keeps through re-reads, failed reads and versions it cannot read."""

from __future__ import annotations

from pathlib import Path

from docwhere.index import Index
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

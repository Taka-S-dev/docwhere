"""The index through the life of a folder: files renamed, deleted and changed between syncs, an
index from an older docwhere, and folders searched once."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

import docwhere.index as index_module
from docwhere.extractors import EXTRACTOR_VERSION, OUTPUT_VERSION
from docwhere.index import (
    SCHEMA_VERSION,
    Index,
    LowDisk,
    Stopped,
    _pack_anchors,
    _pool_size,
    default_db_path,
    free_bytes,
    path_key,
)
from docwhere.search import search


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "レシピ 帳"
    (root / "sub").mkdir(parents=True)
    (root / "scone.md").write_text("# スコーン\nバターを刻む\n", encoding="utf-8")
    (root / "sub" / "muffin.txt").write_text("マフィン型に流す\n", encoding="utf-8")
    index = Index(tmp_path / "index" / "index.db")
    index.sync(root, workers=1)
    yield root, index
    index.close()


def _found(index, root, term) -> list[str]:
    return [Path(h.path).name for h in search(index, [root], [term], limit=20)]


def test_a_renamed_file_is_found_under_its_new_name_only(folder):
    root, index = folder
    [old] = search(index, [root], ["バター"])
    (root / "scone.md").rename(root / "スコーン.md")
    stats = index.sync(root, workers=1)
    assert (stats.updated, stats.removed) == (1, 1)
    assert _found(index, root, "バター") == ["スコーン.md"]
    assert index.chunk_with_neighbors(old.chunk_id) == []


def test_a_file_moved_to_another_subfolder_is_one_file_still(folder):
    root, index = folder
    (root / "sub" / "muffin.txt").rename(root / "muffin.txt")
    index.sync(root, workers=1)
    assert [Path(p).name for p in (r["path"] for r in index.files_in([root]))].count("muffin.txt") == 1


def test_a_deleted_file_and_a_deleted_subfolder_leave_the_search(folder):
    root, index = folder
    (root / "sub" / "muffin.txt").unlink()
    (root / "sub").rmdir()
    assert index.sync(root, workers=1).removed == 1
    assert _found(index, root, "マフィン") == []


def test_a_changed_file_is_searched_as_it_is_now(folder):
    root, index = folder
    path = root / "scone.md"
    path.write_text("# スコーン\nクロテッドクリームを添える\n", encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert index.sync(root, workers=1).updated == 1
    assert _found(index, root, "バター") == []
    assert _found(index, root, "クロテッド") == ["scone.md"]


def test_a_folder_that_is_gone_cannot_be_synced_and_says_so_in_its_changes(folder, tmp_path):
    root, index = folder
    with pytest.raises(NotADirectoryError):
        index.sync(tmp_path / "missing")
    assert index.changes(tmp_path / "missing") == {"exists": False}
    with pytest.raises(NotADirectoryError):
        index.add_excludes(tmp_path / "missing", ["old"])


def test_changes_are_counted_without_touching_the_index(folder):
    root, index = folder
    (root / "new.md").write_text("新しい\n", encoding="utf-8")
    (root / "sub" / "muffin.txt").unlink()
    path = root / "scone.md"
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 3_000_000_000))
    synced = index.roots()[0]["synced_at"]
    changes = index.changes(root, inside=[root / "sub", root / "nowhere"])
    assert {k: changes[k] for k in ("files", "new", "changed", "gone")} == {"files": 2, "new": 1, "changed": 1, "gone": 1}
    assert changes["inside"][str((root / "sub").resolve())] == {"exists": True, "files": 0, "new": 0, "changed": 0, "gone": 1}
    assert changes["inside"][str((root / "nowhere").resolve())] == {"exists": False}
    assert _found(index, root, "マフィン") == ["muffin.txt"]  # nothing was dropped
    assert index.roots()[0]["synced_at"] == synced


def test_a_folder_left_out_by_a_parent_pattern_shows_no_changes(folder):
    root, index = folder
    index.add_excludes(root, ["sub"])
    assert index.changes(root / "sub")["files"] == 0
    stats = index.scan(root / "sub").stats
    assert stats.excluded_by == (str(root.resolve()), "sub")


def test_files_read_by_older_extractors_are_read_again_and_current_ones_are_not(folder):
    root, index = folder
    with index.db:
        index.db.execute("UPDATE files SET version = ? WHERE path LIKE '%scone.md'", (OUTPUT_VERSION - 1,))
        index.db.execute("UPDATE files SET version = ? WHERE path LIKE '%muffin.txt'", (EXTRACTOR_VERSION + 1,))
    todo = [Path(t[1]).name for t in index.scan(root).todo]
    # older output is out of date; a version from the future is not trusted either
    assert sorted(todo) == ["muffin.txt", "scone.md"]


def test_an_unreadable_file_is_tried_again_when_the_extractors_change(folder):
    root, index = folder
    with index.db:
        index.db.execute("UPDATE files SET error = 'ValueError: x', version = ? WHERE path LIKE '%scone.md'",
                         (EXTRACTOR_VERSION - 1,))
        index.db.execute("UPDATE files SET error = 'ValueError: x' WHERE path LIKE '%muffin.txt'")
    assert [Path(t[1]).name for t in index.scan(root).todo] == ["scone.md"]


def test_a_sync_asked_to_stop_keeps_what_it_read_and_raises(folder):
    root, index = folder
    for i in range(3):
        (root / f"extra{i}.txt").write_text(f"追加 {i}\n", encoding="utf-8")
    seen = []
    with pytest.raises(Stopped):
        index.extract(index.scan(root), progress=seen.append, workers=1, should_stop=lambda: bool(seen))
    assert seen and seen[0].total == 3


def test_progress_reports_each_file_and_an_estimate(folder):
    root, index = folder
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "b.txt").write_text("b\n", encoding="utf-8")
    seen = []
    index.sync(root, progress=seen.append, workers=1)
    assert seen[-1].done == 2 and seen[-1].total == 2
    assert all(p.seconds_left is None or p.seconds_left >= 0 for p in seen)


def test_a_drive_almost_full_stops_reading_before_it_starts(folder, monkeypatch):
    root, index = folder
    (root / "c.txt").write_text("c\n", encoding="utf-8")
    monkeypatch.setattr(index_module, "free_bytes", lambda path: 10 * 2**20)
    with pytest.raises(LowDisk, match="0.0 GB free"):
        index.sync(root, workers=1)
    assert index.disk_low() == 10 * 2**20


def test_free_space_that_cannot_be_told_is_none(tmp_path, monkeypatch):
    import shutil

    def broken(path):
        raise OSError("no drive")

    monkeypatch.setattr(shutil, "disk_usage", broken)
    assert free_bytes(tmp_path / "x.db") is None


# ---- the index file itself -----------------------------------------------------------------------

_OLD_SCHEMA = """
CREATE TABLE roots(key TEXT PRIMARY KEY, path TEXT NOT NULL, synced_at REAL);
CREATE TABLE files(id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, version INTEGER NOT NULL, error TEXT);
CREATE TABLE reader(id INTEGER PRIMARY KEY CHECK (id = 1), pid INTEGER, heartbeat REAL, started REAL,
    current TEXT, done INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0, stop INTEGER NOT NULL DEFAULT 0);
"""


def test_an_index_from_the_first_release_gains_every_later_column_and_keeps_its_files(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as con:
        con.executescript(_OLD_SCHEMA)
        con.execute("INSERT INTO roots VALUES ('k', 'C:\\\\docs', 1.0)")
        con.execute("INSERT INTO files(key, path, mtime_ns, size, version) VALUES ('k1', 'C:\\docs\\仕様書_v2.docx', 1, 1, 1)")
    con.close()
    index = Index(db)
    try:
        files = {r["name"] for r in index.db.execute("PRAGMA table_info(files)")}
        assert {"read_ms", "sha256", "note", "pictures", "family", "retry_at"} <= files
        assert {"excludes", "exclude_hits", "once_until"} <= {r["name"] for r in index.db.execute("PRAGMA table_info(roots)")}
        assert {"reading", "seconds_left", "estimated_at"} <= {r["name"] for r in index.db.execute("PRAGMA table_info(reader)")}
        assert index.db.execute("SELECT family FROM files").fetchone()[0] == "仕様書"
        assert index.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert index.root_paths() == ["C:\\\\docs"]
    finally:
        index.close()
    Index(db).close()  # opened again: nothing left to add


def test_the_index_path_comes_from_the_environment_or_local_app_data(monkeypatch, tmp_path):
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "mine.db"))
    assert default_db_path() == tmp_path / "mine.db"
    monkeypatch.delenv("DOCWHERE_DB")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert default_db_path() == tmp_path / "local" / "docwhere" / "index.db"
    monkeypatch.delenv("LOCALAPPDATA")
    assert default_db_path().parts[-3:] == (".cache", "docwhere", "index.db")


def test_an_anchor_shared_by_every_line_is_stored_once():
    assert _pack_anchors([{"page": 3}, {"page": 3}]) == '[{"page":3}]'
    assert json.loads(_pack_anchors([{"line": 1}, {"line": 2}])) == [{"line": 1}, {"line": 2}]
    assert _pack_anchors([]) == "[]"
    assert _pack_anchors([{"sheet": "表"}]) == '[{"sheet":"表"}]'  # not escaped


def test_the_section_on_a_page_and_its_neighbours_are_found_by_id(tmp_path):
    import pymupdf

    root = tmp_path / "pdf"
    root.mkdir()
    doc = pymupdf.open()
    for n in range(1, 13):
        doc.new_page().insert_text((72, 300), f"page text {n}")
    doc.set_toc([[1, "All", 1]])
    doc.save(root / "book.pdf")
    index = Index(tmp_path / "index.db")
    try:
        index.sync(root, workers=1)
        [hit] = search(index, [root], ["page text 1"], limit=1)
        assert index.chunk_on_page(hit.chunk_id, 10) == hit.chunk_id + 9  # p.10, not p.1 or p.100
        assert index.chunk_on_page(hit.chunk_id, 99) is None
        assert index.chunk_on_page(999_999, 1) is None
        rows = index.chunk_with_neighbors(hit.chunk_id + 5, context=1)
        assert [json.loads(r["anchors"])[0]["page"] for r in rows] == [5, 6, 7]
    finally:
        index.close()


# ---- reading what the index holds ----------------------------------------------------------------

def test_read_times_and_the_slowest_files_are_given_per_folder(folder, tmp_path):
    root, index = folder
    with index.db:
        index.db.execute("UPDATE files SET read_ms = 1500 WHERE path LIKE '%scone.md'")
        index.db.execute("UPDATE files SET read_ms = 500 WHERE path LIKE '%muffin.txt'")
    assert index.read_times(root) == {".md": {"files": 1, "seconds": 1.5, "average": 1.5},
                                      ".txt": {"files": 1, "seconds": 0.5, "average": 0.5}}
    assert list(index.read_times(root / "sub")) == [".txt"]
    assert [Path(s["path"]).name for s in index.slowest(root, limit=1)] == ["scone.md"]
    assert index.slowest(tmp_path / "elsewhere") == []


def test_errors_and_partly_read_files_are_listed_by_folder(folder):
    root, index = folder
    with index.db:
        index.db.execute("UPDATE files SET error = 'ValueError: bad' WHERE path LIKE '%muffin.txt'")
        index.db.execute("UPDATE files SET note = 'p.3 is a picture' WHERE path LIKE '%scone.md'")
    assert [(Path(p).name, e) for p, e in index.errors([root])] == [("muffin.txt", "ValueError: bad")]
    assert index.errors([root / "sub"]) == index.errors()
    assert [(Path(p).name, n) for p, n in index.partly_read([root])] == [("scone.md", "p.3 is a picture")]
    row = next(r for r in index.roots() if r["key"] == path_key(root.resolve()))
    assert (row["files"], row["errors"], row["partly"]) == (2, 1, 1)


def test_pictures_are_listed_most_first_and_hidden_while_the_count_is_off(folder, monkeypatch):
    root, index = folder
    with index.db:
        index.db.execute("""UPDATE files SET pictures = '{"2":[3,0.5],"4":[1,0.1]}' WHERE path LIKE '%scone.md'""")
        index.db.execute("""UPDATE files SET pictures = '{"1":[1,0.2]}' WHERE path LIKE '%muffin.txt'""")
    assert [(Path(p).name, n, pages) for p, n, pages in index.pictures_in([root])] == [
        ("scone.md", 4, 2), ("muffin.txt", 1, 1)]
    assert index.pictures(str(root / "scone.md")) == {2: (3, 0.5), 4: (1, 0.1)}
    assert index.pictures(str(root / "nothing.md")) == {}
    monkeypatch.setattr(Index, "counting_pictures", lambda self: False)
    assert index.pictures_in([root]) == [] and index.pictures(str(root / "scone.md")) == {}


def test_versions_are_looked_up_only_among_the_families_asked_for(tmp_path):
    root = tmp_path / "specs"
    root.mkdir()
    for name, age in (("手順書_v1.md", 3), ("手順書_v2.md", 2), ("別紙.md", 1)):
        path = root / name
        path.write_text("x\n", encoding="utf-8")
        os.utime(path, (time.time() - age * 100, time.time() - age * 100))
    index = Index(tmp_path / "index.db")
    try:
        index.sync(root, workers=1)
        newer = index.newer_among({"手順書"}, [root])
        assert {Path(k).name: Path(v).name for k, v in newer.items()} == {"手順書_v1.md": "手順書_v2.md"}
        assert index.newer_among({"手順書"}, [tmp_path / "other"]) == {}
        assert index.newer_among(set(), [root]) == {}
    finally:
        index.close()


# ---- folders inside folders, and folders searched once -------------------------------------------

def test_a_folder_searched_once_inside_a_kept_one_leaves_the_kept_files(folder):
    root, index = folder
    index.sync(root / "sub", workers=1)
    index.mark_once(root / "sub", time.time() - 1)
    assert index.lifetime(root / "sub") == "kept"  # the outer folder keeps it
    assert [k for k, _, _ in index.once_roots()] == [path_key((root / "sub").resolve())]
    index.drop_once(root / "sub")
    assert _found(index, root, "マフィン") == ["muffin.txt"]  # still the outer folder's file
    assert index.root_paths() == [str(root.resolve())]


def test_an_outer_folder_searched_once_spares_the_folder_kept_inside_it(folder, tmp_path):
    root, index = folder
    outer = root.parent
    index.sync(outer, workers=1)
    index.mark_once(outer, time.time() + 60)
    assert index.lifetime(outer) == "once" and index.lifetime(root) == "kept"
    assert index.lifetime(tmp_path.parent / "unindexed elsewhere") is None
    index.drop_once(outer)
    assert _found(index, root, "バター") == ["scone.md"]
    assert index.root_paths() == [str(root.resolve())]


def test_keeping_a_folder_keeps_the_once_folders_around_it(folder):
    root, index = folder
    index.sync(root / "sub", workers=1)
    index.mark_once(root, time.time() + 60)
    assert index.keep(root / "sub") == [str(root.resolve())]
    assert index.once_roots() == [] and index.keep(root) == []


def test_forgetting_an_outer_folder_forgets_the_folders_indexed_inside(folder):
    root, index = folder
    index.sync(root / "sub", workers=1)
    gone = index.forget(root)
    assert gone == {"inside": [str((root / "sub").resolve())], "kept_by": None}
    assert index.root_paths() == [] and index.files_in([root]) == []


def test_forgetting_an_inner_folder_keeps_its_files_for_the_outer_one(folder):
    root, index = folder
    index.sync(root / "sub", workers=1)
    assert index.forget(root / "sub")["kept_by"] == str(root.resolve())
    assert _found(index, root, "マフィン") == ["muffin.txt"]
    assert index.enclosing(path_key(root.resolve())) is None


def test_removing_patterns_that_were_never_set_says_so(folder):
    root, index = folder
    index.add_excludes(root, ["*.txt", "*.TXT", "old"])
    assert index.excludes(root) == ["*.txt", "old"]  # case-insensitive: added once
    removed, unknown = index.remove_excludes(root, ["OLD", "never"])
    assert removed == ["old"] and unknown == ["never"]
    assert index.remove_excludes(root) == (["*.txt"], [])


def test_a_folder_registered_only_for_its_patterns_goes_with_its_last_one(tmp_path):
    root = tmp_path / "patterns-only"
    root.mkdir()
    index = Index(tmp_path / "index.db")
    try:
        index.add_excludes(root, ["tmp"])
        assert index.excludes_applying(root) == [{"pattern": "tmp", "set_on": str(root.resolve())}]
        index.remove_excludes(root, ["tmp"])
        assert index.root_paths() == []
    finally:
        index.close()


# ---- how many readers ----------------------------------------------------------------------------

def test_readers_are_as_many_as_asked_else_as_files_processors_and_memory_allow(monkeypatch):
    todo = [("k", Path(f"f{i}.txt"), 0, 0, None) for i in range(100)]
    assert _pool_size(todo, 3) == 3
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    monkeypatch.setattr(index_module, "available_memory", lambda: None)
    assert _pool_size(todo, None) == 5  # 100 files, 20 a reader
    assert _pool_size(todo[:1], None) == 1
    monkeypatch.setattr(index_module, "available_memory", lambda: index_module.MEMORY_KEPT_FREE)
    assert _pool_size(todo, None) == 1  # no memory to spare: one reader still
    assert _pool_size([], None) == 1

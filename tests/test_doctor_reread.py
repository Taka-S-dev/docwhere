"""doctor says, after an update, how many indexed files the next search reads again."""

from __future__ import annotations

from docwhere import doctor
from docwhere.index import Index


def test_an_empty_index_says_how_to_start(tmp_path):
    check = doctor._reread_check(Index(tmp_path / "index.db"))
    assert check.ok is True and check.detail.startswith("nothing indexed yet")


def test_files_read_by_an_earlier_version_are_counted(tmp_path, monkeypatch):
    folder = tmp_path / "レシピ"
    folder.mkdir()
    for name in ("パン.md", "ご飯.md"):
        (folder / name).write_text(f"# {name}\n予熱\n", encoding="utf-8")
    index = Index(tmp_path / "index.db")
    index.sync(folder)
    assert doctor._reread_check(index).detail == "2 files, all read the way this version reads them"
    with index.db:
        index.db.execute("UPDATE files SET version = 1 WHERE key LIKE '%パン.md'")
    check = doctor._reread_check(index)
    assert check.ok is True and check.detail.startswith("1 of 2 files were read by an earlier version and are read again")
    # what the scan itself would read again, so the count says what will happen
    assert len(index.scan(folder).todo) == 1

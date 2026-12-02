"""Fixes to what a person meets in the windows and the command line."""

from __future__ import annotations

import pytest

from docwhere import background, manage, viewer
from docwhere.cli import main
from docwhere.index import Index


@pytest.fixture
def api(tmp_path, monkeypatch):
    root = tmp_path / "docs"
    root.mkdir()
    (root / "bread.md").write_text("# パン\n生地をこねる\n", encoding="utf-8")
    index = Index(tmp_path / "db" / "index.db")
    index.sync(root)
    index.close()
    monkeypatch.setattr(background, "request", lambda index, root: True)
    a = manage.ManageApi(tmp_path / "db" / "index.db")
    a._trusted = True
    return a


def test_the_windows_say_in_japanese_why_a_file_cannot_be_opened(tmp_path):
    from docwhere import window

    with pytest.raises(PermissionError, match="ファイルが指定されていません"):
        window.allowed(tmp_path / "index.db", "", renditions=False)
    with pytest.raises(PermissionError, match="PDF ではありません"):
        window.allowed(tmp_path / "index.db", str(tmp_path / "a.docx"), renditions=False, pdf_only=True)
    assert "bridge unavailable" not in manage.MANAGE_JS and "bridge unavailable" not in viewer.APP_JS

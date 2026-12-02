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


def test_a_folder_that_cannot_be_reached_cannot_be_rebuilt_or_opened():
    # rebuilding forgets what was read of the folder, then finds nothing to read again
    js = manage.MANAGE_JS
    assert 'text: "作り直す", disabled: !root.exists' in js
    assert 'text: "エクスプローラーで開く", disabled: !root.exists' in js


def test_the_first_p_goes_to_the_last_piece_of_evidence_and_the_first_n_to_the_first():
    assert "evAt = evAt < 0 ? (step > 0 ? 0 : evidence.length - 1)" in viewer.APP_JS


def test_alt_arrows_do_not_change_the_question_while_typing_or_in_a_dialog():
    js = viewer.APP_JS
    guard = js.index("const typing = event.target.closest(")
    assert guard < js.index('goQuestion(event.key === "ArrowLeft"') and "!typing && event.altKey" in js


def test_a_number_clicked_after_the_page_was_turned_turns_it_back_and_goes_there():
    assert 'if (!page || !page.classList.contains("moved")) return;' in viewer.APP_JS


def test_home_is_described_as_what_it_does():
    assert '["Home", "検索で開いたページに戻る"]' in viewer.APP_JS


def test_the_folder_list_is_put_back_only_when_its_rows_changed():
    js = manage.MANAGE_JS
    assert "if (!same) list.replaceChildren(...order);" in js


def test_a_window_out_of_sight_looks_less_often_and_catches_up_when_shown():
    js = manage.MANAGE_JS
    assert "document.hidden && !requested.size" in js and 'addEventListener("visibilitychange"' in js


def test_the_windows_say_in_japanese_why_a_file_cannot_be_opened(tmp_path):
    from docwhere import window

    with pytest.raises(PermissionError, match="ファイルが指定されていません"):
        window.allowed(tmp_path / "index.db", "", renditions=False)
    with pytest.raises(PermissionError, match="PDF ではありません"):
        window.allowed(tmp_path / "index.db", str(tmp_path / "a.docx"), renditions=False, pdf_only=True)
    assert "bridge unavailable" not in manage.MANAGE_JS and "bridge unavailable" not in viewer.APP_JS

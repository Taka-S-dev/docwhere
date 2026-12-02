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


@pytest.mark.parametrize("text", ["-旧版", '""', "-旧版 -下書き"])
def test_a_search_of_only_words_to_leave_out_says_so_instead_of_breaking(api, text):
    out = api.search({"text": text})
    # the window reads roots and total of every answer: missing, its script stopped with an error
    assert out["hits"] == [] and out["roots"] == [] and out["total"] == 0 and out["no_terms"] is True
    assert "除外する語だけでは探せません" in manage.MANAGE_JS


def test_a_folder_that_cannot_be_reached_cannot_be_rebuilt_or_opened():
    # rebuilding forgets what was read of the folder, then finds nothing to read again
    js = manage.MANAGE_JS
    assert 'text: "作り直す", disabled: !root.exists' in js
    assert 'text: "エクスプローラーで開く", disabled: !root.exists' in js


def test_the_spoken_count_says_or_more_when_the_count_is_a_lower_bound():
    assert '${results.pooled ? "以上" : ""}見つかりました' in manage.MANAGE_JS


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


def test_help_lists_no_command_docwhere_starts_for_itself(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "==SUPPRESS==" not in out
    for hidden in ("reader", "manage-window", "doctor-probe"):
        assert f"{hidden} " not in out.replace("doc-reader", "")
    assert "search" in out and "manage" in out


def test_commands_hidden_from_help_still_run(capsys):
    with pytest.raises(SystemExit) as done:
        main(["manage-window", "--help"])
    assert done.value.code == 0


def test_a_pdf_cut_off_half_way_is_said_to_be_damaged_not_to_need_ocr(tmp_path):
    import pymupdf

    from docwhere.index import _extract_job

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "knead the dough for ten minutes")
    data = doc.tobytes()
    cut = tmp_path / "cut.pdf"
    for size in range(len(data) // 3, len(data), 16):  # a cut that still opens, repaired, with its page
        cut.write_bytes(data[:size])
        try:
            with pymupdf.open(cut) as opened:
                if opened.is_repaired and opened.page_count and not opened[0].get_text().strip():
                    break
        except Exception:
            continue
    else:
        pytest.fail("no cut of the PDF opens as a repaired, textless file")
    chunks, error, *_ = _extract_job(str(cut))
    assert chunks == [] and "damaged PDF" in error and "OCR" not in error


def test_the_folder_list_is_put_back_only_when_its_rows_changed():
    js = manage.MANAGE_JS
    assert "if (!same) list.replaceChildren(...order);" in js


def test_a_window_out_of_sight_looks_less_often_and_catches_up_when_shown():
    js = manage.MANAGE_JS
    assert "document.hidden && !requested.size" in js and 'addEventListener("visibilitychange"' in js


def test_an_error_toast_is_not_replaced_by_news_after_it():
    js = manage.MANAGE_JS
    assert 'if (!error && !action && !toastBox.hidden && toastBox.classList.contains("error"))' in js


def test_the_windows_say_in_japanese_why_a_file_cannot_be_opened(tmp_path):
    from docwhere import window

    with pytest.raises(PermissionError, match="ファイルが指定されていません"):
        window.allowed(tmp_path / "index.db", "", renditions=False)
    with pytest.raises(PermissionError, match="PDF ではありません"):
        window.allowed(tmp_path / "index.db", str(tmp_path / "a.docx"), renditions=False, pdf_only=True)
    assert "bridge unavailable" not in manage.MANAGE_JS and "bridge unavailable" not in viewer.APP_JS


def test_the_reading_view_opens_the_search_tab_with_its_own_words(tmp_path, monkeypatch):
    from docwhere import window

    opened = []
    monkeypatch.setattr(manage, "open_manager", lambda db, tab, query: opened.append((db, tab, query)))
    api = window.Api(tmp_path / "index.db")
    api._trusted = True
    assert api.search_in_window("  発酵   温度 ") is True
    for _ in range(50):
        if opened:
            break
        import time

        time.sleep(0.02)
    assert opened == [(tmp_path / "index.db", "search", {"text": "発酵 温度", "scope": ""})]
    with pytest.raises(ValueError):
        api.search_in_window("   ")
    assert 'class="terms" data-terms=' in viewer.RESULT_BODY.format(layout="", rail="", title="", answer="", cards="",
                                                                    query='<span class="terms" data-terms="x">検索語 x</span>')
    assert "api.search_in_window(termsBox.dataset.terms)" in viewer.APP_JS


def test_both_windows_show_on_the_taskbar_as_docwhere_with_its_icon():
    import inspect

    from docwhere import appid, window

    for source in (inspect.getsource(window.run), inspect.getsource(manage.run)):
        assert source.index("appid.identify()") < source.index("webview.create_window(")
        assert "icon=str(appid.ICON)" in source
    assert appid.ICON.is_file()

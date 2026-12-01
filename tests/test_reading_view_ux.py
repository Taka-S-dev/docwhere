"""The reading view's evidence, side list, page numbers and history as a reader meets them: what
can be copied, what a screen reader hears, and what stays when old views are pruned."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import pymupdf
import pytest

from docwhere import viewer, window
from docwhere.cli import main
from docwhere.viewer import VIEW_RETENTION, forget_view, page_facts, prune, save_view, set_kept, summary_html


@pytest.fixture(autouse=True)
def no_window(monkeypatch):
    from docwhere import rendition

    monkeypatch.setattr(rendition, "as_pdf", lambda path, cache: None)
    monkeypatch.setattr(window, "show", lambda db, page: True)


def _manual(tmp_path: Path, pages: dict[int, str], count: int = 6) -> Path:
    """A PDF whose page 1 is the search hit and whose other pages hold ``pages`` (page -> text)."""
    folder = tmp_path / "manual"
    folder.mkdir()
    doc = pymupdf.open()
    for i in range(1, count + 1):
        page = doc.new_page()
        page.insert_text((72, 72), "timeout overview" if i == 1 else f"page {i} body")
        if i in pages:
            page.insert_text((60, 120), pages[i], fontname="japan", fontsize=9)
    doc.save(folder / "m.pdf")
    return folder


def _view(folder: Path, tmp_path: Path, capsys, monkeypatch, *args) -> str:
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "cli" / "index.db"))
    assert main(["search", "timeout", "--in", str(folder), "--json"]) == 0
    capsys.readouterr()
    assert main(["view", "--no-open", "1", *args]) == 0
    return Path(capsys.readouterr().out.strip()).read_text(encoding="utf-8")


def _hero(html: str) -> str:
    return html[html.index('<section class="answer"') : html.index("</section>")]


def _evidence(hero: str, no: int) -> str:
    start = hero.index(f'id="ev{no}" data-ev="{no}"')
    end = hero.find('<div class="evidence', start)
    return hero[start : end if end > 0 else len(hero)]


@pytest.fixture
def three(tmp_path, capsys, monkeypatch) -> str:
    """A view with one quote found whole, one found only in part and one not found at all."""
    folder = _manual(tmp_path, {2: "ログの保存期間は 30 日とする。", 4: "発酵の時間は室温で 40 分とする。"})
    return _view(folder, tmp_path, capsys, monkeypatch, "--quote", "ログの保存期間は 30 日とする。",
                 "--quote", "発酵の時間は室温で 40 分とし、そのあと一晩冷やす。", "--quote", "どこにもない文", "--answer", "30 日")


# ---- copying one piece of evidence ------------------------------------------------------------


def test_every_piece_of_evidence_can_be_copied_with_its_source(three):
    hero = _hero(three)
    found, partly, missing = (_evidence(hero, no) for no in (1, 2, 3))
    assert all("根拠をコピー（出典つき）" in part for part in (found, partly, missing))
    assert re.search(r'data-cite="「ログの保存期間は 30 日とする。」（[^"]*m\.pdf、p\.2）"', found)
    # the Markdown choice carries a link that opens this view at the quote again
    assert re.search(r'data-cite-md="「ログの保存期間は 30 日とする。」（[^"]*m\.pdf、p\.2） \[開く\]\(docwhere://open\?', found)
    assert "資料の文と途中まで一致）" in partly and "data-cite-md=" in partly
    # nothing to link to for a quote not found: one plain copy, saying so
    assert 'data-cite="「どこにもない文」（資料に見つかりません）"' in missing and "data-cite-md=" not in missing
    assert "引用をコピー" not in three  # one name for one action


def test_the_summary_counts_each_kind_of_match(three):
    assert "根拠 3 件：原文と一致 1・途中まで一致 1・資料に見つからない 1" in _hero(three)
    assert "確認できていません" not in three


def test_the_summary_names_only_the_kinds_there_are_and_is_left_out_when_all_are_found():
    found = {"hit": {}, "match": "exact"}
    partly = {"hit": {}, "match": "partial"}
    assert summary_html([found, found]) == ""
    assert "根拠 2 件：原文と一致 1・途中まで一致 1</p>" in summary_html([found, partly])
    assert "資料に見つからない" not in summary_html([found, partly])
    assert "根拠 1 件：資料に見つからない 1" in summary_html([{"hit": None}])


# ---- what a screen reader hears -------------------------------------------------------------


def test_numbers_frames_and_pages_say_which_evidence_they_are(three):
    hero = _hero(three)
    assert 'aria-label="根拠 1（原文と一致）へ移動">1</a>' in hero
    assert 'aria-label="根拠 3（資料に見つかりません）">3</span>' in hero
    assert 'aria-label="根拠 1（原文と一致）の説明へ移動"' in three
    assert 'alt="m.pdf p.2。根拠 1 を枠で示しています"' in three
    assert 'alt="m.pdf p.1"' in three  # the hit page frames nothing


# ---- the side list ----------------------------------------------------------------------------


def test_the_side_list_names_each_document_once_and_keeps_its_path_in_the_title(three):
    rail = three[three.index('<nav class="rail"') : three.index("</nav>")]
    heads = re.findall(r'<p class="group-head" title="([^"]+)">([^<]+)</p>', rail)
    assert len(heads) == 1 and heads[0][1] == "m.pdf" and heads[0][0].endswith("m.pdf")
    assert 'class="dir"' not in rail  # no folder path under every piece
    # the piece not found comes last, under no document
    assert rail.rindex('<span class="no">3</span>見つかりません') > rail.index("</ol></li>")


def test_folder_paths_wrap_where_needed_not_after_every_character():
    assert "word-break: break-all" not in viewer.STYLE
    assert ".place { display: block; overflow-wrap: anywhere; }" in viewer.STYLE


# ---- page images and their numbers ----------------------------------------------------------


def test_a_number_sits_outside_its_frame_and_numbers_near_each_other_are_set_side_by_side():
    def ev(no, spot):
        return {"no": no, "spot": spot, "quote": f"文 {no}", "hit": {}, "match": "exact"}

    first = viewer._spot_html(ev(1, (0.2, 0.3, 0.8, 0.35)))
    assert 'class="spot st-ok"' in first and '<span class="spot-no">1</span>' in first
    assert "right: calc(100% + 5px)" in viewer.STYLE and ".spot-no { position: absolute; left: -12px" not in viewer.STYLE
    assert '<span class="spot-no" style="right:calc(100% + 30px)">2</span>' in viewer._spot_html(ev(2, (0.21, 0.305, 0.6, 0.33)), 1)
    assert viewer._near((0.2, 0.3), (0.21, 0.305)) and not viewer._near((0.2, 0.3), (0.2, 0.32))  # a line apart: each on its own
    # at the page's very left edge there is no room outside: the number goes above the frame
    assert 'class="spot st-ok edge"' in viewer._spot_html(ev(3, (0.01, 0.5, 0.4, 0.55)))
    js = viewer.APP_JS
    assert "function placeBadges(frame)" in js and "new ResizeObserver((entries) => entries.forEach((entry) => placeBadges(entry.target)))" in js


def test_page_images_may_grow_on_wide_screens_while_text_keeps_its_measure():
    style = viewer.STYLE
    assert ".page { margin: 22px 0 0; max-width: min(1400px, 100%);" in style
    assert ".top, .answer, .wrap > .partial, .region, .hit > header, .extract, .empty, .history > * { max-width: 60em; }" in style


def test_the_fit_zoom_leaves_room_for_the_floating_bar():
    assert "height: calc(100vh - var(--pager-h, 52px) - var(--qnav-h, 0px) - 24px)" in viewer.STYLE
    assert 'document.body.style.setProperty("--qnav-h"' in viewer.APP_JS
    assert 'rail.prepend(bar)' in viewer.APP_JS and ".rail .qnav.in-rail" in viewer.STYLE


# ---- a wide table -----------------------------------------------------------------------------


def test_a_wide_table_keeps_the_column_the_row_was_found_by_and_marks_the_columns_left_out(tmp_path):
    from openpyxl import Workbook

    book = tmp_path / "配合.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "配合"
    ws.append([f"列{c}" for c in range(1, 21)])
    ws.append(["x"] * 17 + ["ライ麦"] + ["y", "z"])
    wb.save(book)
    hit = {"n": 1, "path": str(book), "terms": ["ライ麦"]}
    table = viewer._sheet_table(hit, {("配合", 2)}, {"配合": 1}, [], 0)
    letters = re.findall(r"<th(?: class=\"([^\"]*)\")?(?: title=\"[^\"]*\")?>([A-Z]+)</th>", table)
    assert [name for _, name in letters][-1] == "R" and ("hit-col after-gap", "R") in letters
    assert 'title="K 列から R 列の間は省略しています"' in table
    assert "… 他 8 列" in table
    assert ".sheet-scroll" in viewer.APP_JS and 'querySelector("thead th.hit-col")' in viewer.APP_JS


# ---- the history ------------------------------------------------------------------------------


def _history(folder: Path) -> list[dict]:
    return json.loads((folder / "history.json").read_text(encoding="utf-8"))


def test_the_history_note_says_what_pruning_does():
    folder_note = viewer._HISTORY_BODY.format(min_keep=10, keep=50, days=14, mb=200, items="")
    assert "新しい 10 件は必ず残ります。それより古いものは、50 件・14 日・200 MB のどれかを超えると古い順に自動で削除されます。" in folder_note
    assert "「残す」にしたものは削除されません。" in folder_note
    assert (VIEW_RETENTION["min_keep"], VIEW_RETENTION["max_keep"]) == (10, 50)


def test_a_history_row_says_how_much_evidence_and_which_documents_the_view_holds(three, tmp_path):
    facts = page_facts(three)
    assert facts == {"evidence": 3, "files": ["m.pdf"]}
    folder = tmp_path / "views"
    save_view(folder, three, "保存期間は？", "30 日")
    page = (folder / "index.html").read_text(encoding="utf-8")
    assert '<span class="facts-line">根拠 3 件 ・ m.pdf</span>' in page
    assert 'id="history-filter" placeholder="質問を絞り込む"' in page
    assert 'data-keep="' in page and 'data-forget="' in page and "data-live hidden" in page


def test_a_wiki_view_is_tagged_as_such_in_the_history():
    assert page_facts("<p><span>社内 wiki</span></p>")["source"] == "wiki"
    assert "source" not in page_facts("<p>手元</p>")


def test_a_kept_view_survives_pruning_and_stays_kept_when_asked_again(tmp_path):
    folder = tmp_path / "views"
    first = save_view(folder, "<p>0</p>", "残したい質問", "答え")
    assert set_kept(folder, first.name, True) and _history(folder)[0]["kept"] is True
    assert 'class="tag kept-tag">残す</span>' in (folder / "index.html").read_text(encoding="utf-8")
    old = time.time() - VIEW_RETENTION["max_age"] - 3600
    os.utime(first, (old, old))
    for i in range(VIEW_RETENTION["max_keep"] + 3):
        save_view(folder, f"<p>{i}</p>", f"質問 {i}", "")
    assert first.exists()  # older and further down than any limit allows, but kept
    assert len(list(folder.glob("[0-9]*.html"))) == VIEW_RETENTION["max_keep"] + 1
    save_view(folder, "<p>again</p>", "残したい質問", "別の答え")
    assert next(h for h in _history(folder) if h["title"] == "残したい質問")["kept"] is True
    assert set_kept(folder, "20990101-000000.html", True) is False  # not in the history


def test_letting_go_of_a_kept_view_puts_it_back_under_the_limits(tmp_path):
    folder = tmp_path / "views"
    first = save_view(folder, "<p>0</p>", "q", "")
    set_kept(folder, first.name, True)
    set_kept(folder, first.name, False)
    assert "kept" not in _history(folder)[0]


def test_prune_leaves_the_files_it_is_told_to_keep(tmp_path):
    folder = tmp_path / "p"
    folder.mkdir()
    old = time.time() - 3600
    for name in ("a.html", "b.html"):
        (folder / name).write_text("x", encoding="utf-8")
        os.utime(folder / name, (old, old))
    prune(folder, "*.html", min_keep=0, max_keep=0, max_age=0, max_bytes=0, keep={"a.html"})
    assert [f.name for f in folder.iterdir()] == ["a.html"]


def test_deleting_a_view_removes_its_page_signature_and_row(tmp_path):
    folder = tmp_path / "views"
    keep = save_view(folder, "<p>1</p>", "残る質問", "")
    gone = save_view(folder, "<p>2</p>", "消す質問", "")
    Path(str(gone) + ".sig").write_text("sig", encoding="utf-8")
    assert forget_view(folder, gone.name)
    assert not gone.exists() and not Path(str(gone) + ".sig").exists()
    assert [h["file"] for h in _history(folder)] == [keep.name]
    assert "消す質問" not in (folder / "index.html").read_text(encoding="utf-8")
    # only a reading view in the history: never the history page or a path elsewhere
    assert not forget_view(folder, "index.html") and not forget_view(folder, "../index.db")
    assert not forget_view(folder, gone.name)


def test_an_empty_history_says_so(tmp_path):
    folder = tmp_path / "views"
    only = save_view(folder, "<p>1</p>", "q", "")
    forget_view(folder, only.name)
    assert "まだ質問はありません" in (folder / "index.html").read_text(encoding="utf-8")


def test_the_window_keeps_or_deletes_a_question_and_signs_the_history_page_again(tmp_path):
    db = tmp_path / "idx" / "index.db"
    db.parent.mkdir()
    views = db.with_name("views")
    page = save_view(views, "<p>1</p>", "q", "")
    api = window.Api(db)
    api._trusted = True
    assert api.keep_question(page.name, True) is True and _history(views)[0]["kept"] is True
    assert window.page_signed(db, views / "index.html")
    assert api.keep_question("20990101-000000.html", True) is False
    assert api.forget_question(page.name) is True and not page.exists()
    assert window.page_signed(db, views / "index.html")


def test_the_window_gives_a_pdf_page_text_for_copying(tmp_path, monkeypatch):
    pdf = tmp_path / "renditions" / "a.pdf"
    pdf.parent.mkdir()
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "rye bread dough")
    doc.save(pdf)
    doc.close()
    db = tmp_path / "index.db"
    api = window.Api(db)
    api._trusted = True
    assert api.page_text(str(pdf), 1) == "rye bread dough"
    with pytest.raises(LookupError):
        api.page_text(str(pdf), 2)


# ---- the script ------------------------------------------------------------------------------


def test_find_in_the_view_opens_with_ctrl_f_or_slash_and_steps_with_enter():
    js = viewer.APP_JS
    assert 'input.placeholder = "この画面の中を探す"' in js
    assert '(event.key === "f" || event.key === "F")' in js and 'event.key === "/" && !typing' in js
    assert 'step(event.shiftKey ? -1 : 1)' in js and "`${at + 1} / ${ranges.length}" in js
    assert 'CSS.highlights.set("find-all"' in js and "d.open = true" in js  # closed sections are opened
    assert "::highlight(find-now)" in viewer.STYLE
    assert '["Ctrl+F または /", "この画面の中を探す（Enter で次・Shift+Enter で前）"]' in js


def test_c_copies_the_evidence_nearest_the_middle_when_none_was_stepped_to():
    js = viewer.APP_JS
    assert "const nearestEvidence = () =>" in js and "innerHeight / 2" in js
    assert "copyCite(ev, false)" in js


def test_page_toolbars_are_one_tab_stop_and_links_on_pages_are_out_of_the_tab_order():
    js = viewer.APP_JS
    assert 'bar.setAttribute("role", "toolbar")' in js and "function fixToolbar(bar)" in js
    assert "a.tabIndex = -1;" in js
    assert 'skip.textContent = "次の資料へ"' in js and ".skip:focus" in viewer.STYLE


def test_ctrl_wheel_zooms_a_page_about_the_pointer_and_saves_the_zoom():
    js = viewer.APP_JS
    assert 'document.addEventListener("wheel"' in js and "{ passive: false }" in js
    assert "after.left + fx * after.width - event.clientX" in js
    assert "api.save_zoom(zoom.mode, zoom.scale)" in js


def test_a_page_can_be_copied_as_text():
    assert 'item("ページの文字をコピー"' in viewer.APP_JS and ".page_text(pdf, page)" in viewer.APP_JS


def test_the_history_page_script_filters_keeps_and_deletes():
    js = viewer.APP_JS
    assert "api.keep_question(keep.dataset.keep, on)" in js and "api.forget_question(forget.dataset.forget)" in js
    assert 'getElementById("history-filter")' in js


def test_one_focus_ring_and_nothing_takes_it_away():
    assert ":focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }" in viewer.THEME
    assert "outline: none" not in viewer.STYLE
    assert "@media (forced-colors: active)" in viewer.STYLE


def test_lines_and_dots_in_the_marker_colour_are_dark_enough_on_a_light_page():
    def luminance(hex_colour: str) -> float:
        rgb = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        rgb = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]

    light = viewer.THEME.split("@media", 1)[0]
    line = re.search(r"--marker-line: (#[0-9a-f]{6})", light)[1]
    background = re.search(r"--bg: (#[0-9a-f]{6})", light)[1]
    assert (luminance(background) + 0.05) / (luminance(line) + 0.05) >= 3
    assert "border-left: 6px solid var(--marker-line)" in viewer.STYLE


def test_the_reading_view_uses_the_same_words_as_the_rest_of_docwhere():
    js = viewer.APP_JS
    for old in ("回答ページ", "キャンセル", "窓を開き直して", "引用をコピー"):
        assert old not in js
    assert "<legend>読み取り画面の開き方</legend>" in js and '<button value="cancel">やめる</button>' in js

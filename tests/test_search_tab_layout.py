"""The search tab for a person: a window as narrow as one beside a chat, the notices above the
hits, the glyph marks, the empty index, the zoom kept, sharp and turned pages, the history
reached without knowing the key, the result list saved as CSV, and a search asked for from outside."""

from __future__ import annotations

import csv
import io
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from docwhere import background, cli, manage
from docwhere import window as viewer_window
from docwhere.index import Index
from docwhere.settings import load_settings, save_settings

JS, BODY, STYLE = manage.MANAGE_JS, manage.BODY, manage.STYLE


@pytest.fixture
def folder(tmp_path) -> Path:
    root = tmp_path / "bakery"
    (root / "bread").mkdir(parents=True)
    (root / "bread" / "loaf.md").write_text("# Loaf\nknead the dough, then proof it\n", encoding="utf-8")
    (root / "cake.md").write_text("# Sponge\nwhisk the eggs, fold in flour\n", encoding="utf-8")
    return root


@pytest.fixture
def db(tmp_path, folder) -> Path:
    path = tmp_path / "db" / "index.db"
    index = Index(path)
    index.sync(folder)
    index.close()
    return path


@pytest.fixture
def api(db, monkeypatch) -> manage.ManageApi:
    monkeypatch.setattr(background, "request", lambda index, root: True)
    a = manage.ManageApi(db)
    a._trusted = True
    return a


def _media(width: int) -> str:
    return STYLE.split(f"@media (max-width: {width}px) {{", 1)[1].split("\n}", 1)[0]


# ---- the narrow window


def test_under_900_px_the_pane_is_a_drawer_under_the_list_and_the_row_carries_its_buttons():
    narrow = _media(900)
    assert "grid-template-columns: minmax(0, 1fr)" in narrow and ".pv-toggle { display: flex;" in narrow
    assert ".search-body.pv-closed .preview { display: none; }" in narrow
    assert ".result.active .r-acts { display: flex; }" in narrow
    assert "#panel-search .search-head { display: none; }" in narrow  # beats .head's own display
    assert ".r-acts { display: none;" in STYLE.split("@media (max-width: 900px)")[0]  # wide: the pane has them
    assert 'id="pv-toggle"' in BODY and 'aria-controls="preview"' in BODY
    # the same buttons: the pane's, and the chosen row's
    assert "hitOps(results.hits[line.i], false)" in JS and "fileOps(line.g, false)" in JS
    assert "rowActs(line);" in JS.split("const selectLine = ")[1].split("};")[0]
    assert 'if (e.target.closest(".r-acts")) return;' in JS  # a row's button does not also choose the row


def test_under_760_px_the_words_take_the_whole_line():
    narrow = _media(760)
    assert ".search-bar { flex-wrap: wrap; }" in narrow and ".search-bar .q-box { flex: 1 1 100%; }" in narrow


def test_the_search_tabs_japanese_text_is_13_px_at_least():
    search_css = STYLE.split("/* search: one field")[1].split("/* the one thing on the page that moves")[0]
    small = [line for line in search_css.splitlines() if re.search(r"font-size: (1[01]|12)px", line)
             and not line.lstrip().startswith(".menu kbd") and "line-height: 1;" not in line]  # keys, the notice's "!"
    assert not small, small


# ---- notices and chips


def test_a_notice_is_one_line_with_one_button_and_they_fold_after_the_first_search():
    assert "const notice = (kind, text, act) =>" in JS
    render = JS.split("const renderNotes = () => {")[1].split("\n  };")[0]
    assert "told.length > 1 && (noticeSearches > 1 || noticesOpen !== null)" in render
    assert "`お知らせ ${told.length} 件`" in render
    assert 'class: "vchip"' in render and "言い換えも探しました" in render  # chips, not prose
    assert "除外: " not in JS  # the words left out are chips under the box already


def test_each_notice_comes_with_its_kind_so_the_page_can_pick_its_mark_and_button(api):
    out = api.search({"text": "e"})
    assert out["notices"] == [{"kind": "single", "text": out["hints"][0]}]
    assert "actFor(n)" in JS and 'n.kind !== "capped"' in JS


def test_a_ticked_box_is_not_also_a_chip():
    conds = JS.split("const renderConds = () => {")[1].split("\n  };")[0]
    assert 'chips.push(["", "すべての語を含む"' not in conds and 'chips.push(["範囲"' not in conds
    assert "const folded = $(\"#more-opts\").hidden;" in conds and "folded && switches.regex.checked" in conds


# ---- glyph tokens


def test_a_glyph_token_is_a_small_chip_that_shows_the_page_and_stays_a_token_for_the_agent(api):
    assert "const GLYPH = /〔[0-9a-f]{4}〕/g;" in JS
    assert "この印はページの凡例を参照してください（ページ表示で見えます）" in JS
    assert 'pvOnce = "page"; renderPreview(true);' in JS  # once, the choice of text or page kept
    assert "withGlyphs(line.split" in JS and "withGlyphs(hit.snippet" in JS
    assert ".glyph {" in STYLE


# ---- the empty index


def test_an_empty_index_offers_to_add_a_folder_on_the_search_tab():
    empty = BODY.split('id="search-empty"')[1].split("</div>")[0]
    assert "まだ探せる資料がありません" in empty and 'class="btn primary" id="search-add">フォルダを追加…' in empty
    assert '$("#search-add").addEventListener("click", () => addFolder()' in JS
    assert "Boolean(data) && !data.roots.length && !readerOf()" in JS
    assert "searchSeen(before, next);" in JS.split("const refresh = async () => {")[1]


# ---- the reading ended after the search


def test_when_the_reading_ends_after_a_search_the_tab_offers_to_search_again():
    assert "r.whileReading = Boolean(readerOf());" in JS
    seen = JS.split("const searchSeen = (before, next) => {")[1].split("\n  };")[0]
    assert "readDone = true" in seen and "renderNotes()" in seen
    assert "新しく読み込んだ分を含めて探し直す" in JS


# ---- the zoom kept


class _Control:
    def __init__(self, zoom=1.0):
        self.ZoomFactor = zoom


def _window_with_zoom(zoom=1.0):
    return SimpleNamespace(native=SimpleNamespace(webview=_Control(zoom)))


def test_zoom_steps_go_up_down_and_back_to_100(monkeypatch):
    assert manage.next_zoom(1.0, 1) == 1.1 and manage.next_zoom(1.0, -1) == 0.9 and manage.next_zoom(2.0, 0) == 1.0
    assert manage.next_zoom(3.0, 1) == 3.0 and manage.next_zoom(0.5, -1) == 0.5
    assert manage.next_zoom(1.05, 1) == 1.1  # from a Ctrl+wheel value, to the next step


def test_the_zoom_keys_set_the_windows_zoom_and_keep_it(api, db, monkeypatch):
    monkeypatch.setattr(manage, "_on_ui", lambda form, run: run())
    assert api.zoom(1) is None  # no window yet: nothing to zoom
    api._window = _window_with_zoom(1.25)
    assert api.zoom(1) == 1.5 and load_settings(db)["manage_zoom"] == 1.5
    assert api.zoom(0) == 1.0 and api.zoom(True) == 1.0  # not a step: back to 100%
    assert api.zoom(-5) == 0.9


def test_the_zoom_kept_is_read_back_within_its_range(db):
    assert manage.saved_zoom(db) == 1.0
    for kept, read in ((1.5, 1.5), (9, 3.0), (0.1, 0.5), ("x", 1.0), (float("nan"), 1.0)):
        save_settings(db, manage_zoom=kept)
        assert manage.saved_zoom(db) == read


def test_the_page_sends_ctrl_plus_minus_and_zero_to_the_window():
    assert "api.zoom(step)" in JS and 'k === "0" || c === "Numpad0" ? 0' in JS
    assert "Ctrl+＋ / Ctrl+− / Ctrl+0" in BODY


# ---- the pane's page, sharp and turned


def _pdf(path: Path, pages: int) -> Path:
    import pymupdf

    doc = pymupdf.open()
    for n in range(pages):
        doc.new_page().insert_text((72, 72), f"page {n + 1} dough")
    doc.save(path)
    doc.close()
    return path


def test_the_page_is_drawn_for_the_screens_scale_and_capped(api, folder, monkeypatch):
    pdf = _pdf(folder / "menu.pdf", 3)
    dpis = []
    monkeypatch.setattr("docwhere.viewer.render_page", lambda p, page, terms, dpi, fmt: dpis.append(dpi) or b"x")
    api._results = ([], [{"path": str(pdf), "anchor": {"page": 2}, "chunk_id": 1, "terms": ["dough"]}])
    one = api.page_image(1)
    assert one["page"] == 2 and one["hit_page"] == 2 and one["pages"] == 3
    api.page_image(1, False, 2.0)
    api.page_image(1, False, 50)  # past the cap
    api.page_image(1, False, "nonsense")
    # an A4 page: 110 dpi at 100%, twice that at 200%, and at most 3000 px high past it
    assert dpis == [110, 220, int(3000 * 72 / 842), 110]


def test_another_page_of_the_same_file_can_be_turned_to(api, folder, monkeypatch):
    pdf = _pdf(folder / "menu.pdf", 3)
    monkeypatch.setattr("docwhere.viewer.render_page", lambda *a: b"x")
    api._results = ([], [{"path": str(pdf), "anchor": {"page": 2}, "chunk_id": 1, "terms": []}])
    assert api.page_image(1, False, 1, 3)["page"] == 3
    assert api.page_image(1, False, 1, 9)["page"] == 2  # past the end: the hit's own page
    assert api.page_image(1, False, 1, True)["page"] == 2
    turn = JS.split("const turnPage = (step) => {")[1].split("\n  };")[0]
    assert "pv.page = to; drawPage(false);" in turn
    assert "Math.min(3, window.devicePixelRatio || 1)" in JS
    assert '← →（プレビューのページ表示で）' in BODY


# ---- the history and the regex explained


def test_the_history_is_reachable_by_a_button_and_ctrl_h():
    assert 'placeholder="探す語（↓ で最近の検索）"' in BODY and 'id="history-open"' in BODY
    assert 'letter(e, "h")) { e.preventDefault(); toggleHistory(); return; }' in JS
    assert "const openHistory = (any = false) =>" in JS
    assert 'title="E&#92;d{4} のような形で探します（例: エラーコード）"' in BODY


# ---- one counter word


def test_places_in_text_are_counted_in_ka_sho_and_files_by_name_as_files():
    assert "一覧に ${fmt(n)} か所" not in JS and "か所（一覧の中）" not in JS
    assert '"件" : "か所"' not in JS and '? "ファイル" : "か所"' in JS


# ---- the result list as CSV


def test_the_result_list_is_written_as_csv_that_excel_reads(api, folder, tmp_path, monkeypatch):
    out = api.search({"text": "dough"})
    assert out["hits"]
    target = tmp_path / "saved"
    dialogs = []

    class Win:
        def create_file_dialog(self, kind, **options):
            dialogs.append(options)
            return (str(target),)

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(SAVE=30)))
    api._window = Win()
    path = Path(api.export_csv())
    assert path.name == "saved.csv" and dialogs[0]["save_filename"].endswith(".csv")
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # a BOM: Excel reads it as UTF-8
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows[0] == list(manage.CSV_COLUMNS) and rows[1][0] == "1" and rows[1][1] == "loaf.md"
    assert rows[1][-1] == "dough" and len(rows) == len(out["hits"]) + 1
    api._window = SimpleNamespace(create_file_dialog=lambda kind, **o: None)
    assert api.export_csv() is None  # cancelled


def test_a_csv_cell_that_looks_like_a_formula_is_kept_as_text():
    text = manage.results_csv("=1+1", [{"path": "C:\\a\\b.md", "snippet": "@SUM(A1)", "location": "-3"}])
    row = list(csv.reader(io.StringIO(text)))[1]
    assert row[2] == "'-3" and row[4] == "'@SUM(A1)" and row[-1] == "'=1+1"


def test_there_is_nothing_to_save_before_a_search(api):
    with pytest.raises(LookupError):
        api.export_csv()
    assert '["結果の一覧を CSV で保存…", () => exportCsv()]' in JS


# ---- a search asked for from outside


def test_a_search_asked_for_is_checked_and_written_as_a_safe_script():
    assert manage._search_request({"text": "  dough   proof ", "scope": 5}) == {"text": "dough proof", "scope": "5"}
    assert manage._search_request({"text": "   "}) is None and manage._search_request("dough") is None
    script = manage._search_script({"text": "</script>\u2028'); alert(1); ('", "scope": ""})
    assert script.startswith("window.__docwhereSearch && window.__docwhereSearch({")
    assert "\u2028" not in script and "\\u2028" in script and "<\\/script>" not in script


def test_open_manager_hands_a_search_to_a_running_window_or_to_the_one_it_starts(tmp_path, monkeypatch):
    sent, spawned = [], []
    monkeypatch.setattr(viewer_window, "available", lambda: True)
    monkeypatch.setattr(viewer_window, "allow_foreground", lambda: None)
    monkeypatch.setattr(viewer_window, "send", lambda db, message, kind="": sent.append(message) or True)
    monkeypatch.setattr(background, "spawn_detached", spawned.append)
    db = tmp_path / "index.db"
    assert manage.open_manager(db, "folders", {"text": "dough", "scope": "kind:recipes"}) is True
    assert sent == [{"show": True, "tab": "search", "search": {"text": "dough", "scope": "kind:recipes"}}]

    answers = [False, True]
    monkeypatch.setattr(viewer_window, "send", lambda db, message, kind="": answers.pop(0))
    monkeypatch.setattr(manage.time, "sleep", lambda s: None)
    assert manage.open_manager(db, "search", {"text": "-old dough", "scope": ""}) is True
    assert spawned == [["--db", str(db), "manage-window", "--tab", "search", "--query=-old dough", "--scope="]]


def test_the_command_line_opens_the_search_with_the_words(tmp_path, monkeypatch):
    opened, ran = [], []
    monkeypatch.setattr(manage, "open_manager", lambda path, tab, query=None: opened.append((tab, query)) or True)
    monkeypatch.setattr(manage, "run", lambda path, tab, query=None: ran.append((tab, query)))
    db = str(tmp_path / "db" / "index.db")
    assert cli.main(["--db", db, "manage", "--query=-old dough", f"--scope={tmp_path}"]) == 0
    assert opened == [("folders", {"text": "-old dough", "scope": str(tmp_path.resolve())})]
    cli.main(["--db", db, "manage", "--search", "--query", "dough", "--scope", "kind:recipes"])
    assert opened[-1] == ("search", {"text": "dough", "scope": "kind:recipes"})
    cli.main(["--db", db, "manage-window", "--tab", "search", "--query=dough", "--scope=kind:recipes"])
    cli.main(["--db", db, "manage-window", "--tab", "map"])
    assert ran == [("search", {"text": "dough", "scope": "kind:recipes"}), ("map", None)]


def test_the_page_puts_a_search_asked_for_in_its_box_and_runs_it():
    asked = JS.split("window.__docwhereSearch = (asked) =>")[1].split("\n  }).catch")[0]
    assert 'showTab("search"); return fillScopes();' in asked and "applyState(state);" in asked
    assert "state.within = want;" in asked  # a folder below one of the index: the place within it

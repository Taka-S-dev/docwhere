"""The index window's folders tab, map tab and settings dialog, as a person uses them: the
wording, what a keyboard and a screen reader reach, and the actions behind the buttons.

The page's script is a string in Python; as in the other tests of the window, what it does is
checked in its text and in the bridge methods it calls."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from docwhere import background, doccheck, manage, notes
from docwhere.index import Index

JS = manage.MANAGE_JS
BODY = manage.BODY
STYLE = manage.STYLE


def _between(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


@pytest.fixture
def folder(tmp_path) -> Path:
    root = tmp_path / "レシピ 集"  # a space and Japanese in the folder's name
    (root / "パン").mkdir(parents=True)
    (root / "soup.md").write_text("# スープ\n玉ねぎを炒める\n", encoding="utf-8")
    (root / "パン" / "食パン.md").write_text("# 食パン\n強力粉を捏ねる\n", encoding="utf-8")
    return root


@pytest.fixture
def db(tmp_path, folder) -> Path:
    path = tmp_path / "db" / "index.db"
    index = Index(path)
    index.sync(folder)
    index.close()
    return path


@pytest.fixture
def queued(monkeypatch) -> list[Path]:
    calls: list[Path] = []
    monkeypatch.setattr(background, "request", lambda index, root: calls.append(Path(root)) or True)
    return calls


@pytest.fixture
def api(db, queued) -> manage.ManageApi:
    a = manage.ManageApi(db)
    a._trusted = True
    return a


# ---- the words used


def test_the_folders_tab_is_called_the_same_in_its_heading_as_on_the_tab():
    folders = BODY.split('id="panel-map"')[0]
    assert "<h1>フォルダ</h1>" in folders and "<h1>インデックス</h1>" not in folders
    assert "読み取って" not in BODY  # reading for the index is 読み込み; 読み取り is the reading view
    assert "キャンセル" not in BODY and "キャンセル" not in JS
    assert "この窓" not in BODY and "この窓" not in JS


# ---- keyboard and screen reader


def test_folder_rows_get_ids_that_are_never_given_twice():
    rows = _between(JS, "const rowFor = (root) => {", "rows.set(key, parts);")
    assert "rows.size" not in rows  # a count goes down when a folder is removed, and an id came back
    assert "const id = `d${++rowSeq}`;" in rows and "let rowSeq = 0;" in JS


def test_the_details_are_made_again_when_the_update_button_turns_on_or_off():
    fill = _between(JS, "const fillRow = (root, parts) => {", "const checkedWhen")
    sig = _between(fill, "const sig = JSON.stringify([", "]);")
    assert "status.busy" in sig and "root.exists" in sig


def test_a_folders_disclose_button_names_the_folder():
    assert "`「${name}」の詳細`" in _between(JS, "const fillRow = (root, parts) => {", "const checkedWhen")


def test_the_reading_band_is_not_read_aloud_every_second_but_its_start_is_said():
    assert 'id="band"' in BODY and "aria-live" not in _between(BODY, 'id="band"', ">")
    assert '<p class="sr" id="reading-live" aria-live="polite"></p>' in BODY
    band = _between(JS, "const renderBand = () => {", "const detailsOf")
    assert 'setText($("#reading-live"), `「${base(reader.current)}」の読み込みを始めました`)' in band


def test_counts_in_live_regions_are_written_only_when_they_change():
    assert 'setText($("#filter-count"),' in JS and 'setText($("#map-filter-count"),' in JS
    assert "setText(low, " in JS


def test_no_focus_ring_is_taken_away_in_the_window():
    assert ".map input:focus { outline: none" not in STYLE
    assert "outline: none; }" not in _between(STYLE, ".menu button:hover", "\n")


def test_marks_shown_only_in_colour_have_a_line_in_high_contrast_and_a_darker_light_colour():
    forced = _between(STYLE, "@media (forced-colors: active) {", "\n}\n")
    for rule in (".tabs button.unsaved::after", ".map tr.edited", ".folder.has-changes", ".folder.active > .row",
                 ".result.active", ".place-opt[aria-selected=\"true\"]"):
        assert rule in forced, rule
    assert ":root { --marker-line: #c77700; }" in STYLE
    for rule in (".folder.has-changes {", ".map tr.edited > td:first-child {", ".bar > span {", ".unsaved {"):
        line = STYLE.split(rule, 1)[1].split("}", 1)[0]
        assert "var(--marker)" not in line, rule
    assert '"地図（保存していない変更あり）"' in JS  # the unsaved dot is said in the tab's name


# ---- the settings dialog


def test_the_custom_pdf_fields_are_a_fieldset_turned_off_on_auto():
    settings = BODY.split('<dialog id="settings"')[1]
    assert '<fieldset class="custom" id="settings-custom">' in settings
    assert 'aria-disabled' not in settings and "pointer-events: none" not in STYLE  # Tab still reached them
    assert '$("#settings-custom").disabled = mode === "auto";' in JS
    assert "試す（直前の検索の 1 件目の PDF で開きます）" in settings
    # and it does what it says: the last search's first PDF, not a hit chosen long ago
    tried = _between(JS, '$("#settings-try").addEventListener("click", () => {', "});")
    assert r"hits.find((x) => /\.pdf$/i.test(String(x.path)))" in tried and "activeHit" not in tried


def test_every_setting_says_when_it_takes_effect():
    settings = BODY.split('<dialog id="settings"')[1]
    whens = settings.count('<small class="when">')
    assert whens == 7  # the PDF app, the name, the caption, the source, .doc, pictures, the viewer
    for said in ("反映: すぐ", "反映: 次の読み込みから", "反映: 次に開く読み取り画面から"):
        assert said in settings


def test_esc_in_the_settings_asks_before_dropping_changes():
    cancel = _between(JS, 'settingsBox.addEventListener("cancel", (e) => {', "});")
    assert "JSON.stringify(settingsValues()) === settingsAsOpened" in cancel
    assert "e.preventDefault();" in cancel and '"変更を捨てますか？"' in cancel
    assert "settingsAsOpened = JSON.stringify(settingsValues());" in JS


def test_the_doc_check_is_a_button_not_a_command(api, db, folder, monkeypatch):
    settings = BODY.split('<dialog id="settings"')[1]
    assert "doc-check" not in settings.replace('class="hint doc-check"', "").replace('id="settings-doc-check"', "")
    assert 'id="settings-doc-check"' in settings and "api.doc_check(start)" in JS
    # nothing to check: said, not started
    api.doc_check(True)
    api._doc_thread.join(10)
    job = api.doc_check()
    assert job["running"] is False and "ありません" in job["error"]
    # files of the index, checked through the same check as the command, with how far it went
    (folder / "献立.doc").write_bytes(b"x")
    index = Index(db)
    with index.db:
        index.db.execute("INSERT INTO files(key, path, mtime_ns, size, version) VALUES (?, ?, 0, 1, 1)",
                         (str(folder / "献立.doc").lower(), str(folder / "献立.doc")))
    index.close()
    seen = []

    def check(paths, total, progress=None):
        seen.append((paths, total))
        progress(1, 1)
        return doccheck.Report(total=total, checked=1, same=1, to_office=Counter())

    monkeypatch.setattr(doccheck, "check", check)
    started = api.doc_check(True)
    assert started["running"] is True
    api._doc_thread.join(10)
    job = api.doc_check()
    assert seen == [([folder / "献立.doc"], 1)]
    assert (job["running"], job["done"], job["total"], job["error"]) == (False, 1, 1, None)
    assert job["result"]["same"] == 1 and job["result"]["differ"] == []


def test_the_pdf_try_says_a_search_finding_a_pdf_is_needed(api):
    api._results = (["x"], [{"path": r"C:\資料\メモ.md", "anchor": {}}])
    with pytest.raises(ValueError, match="1 件目で試せます"):
        api.try_pdf(r"C:\x.exe", "{file}", 1)


# ---- the map tab


def test_a_map_that_could_not_be_loaded_says_so_and_takes_no_edits():
    assert 'id="map-failed"' in BODY and "地図を読み込めませんでした" in BODY and 'data-act="map-retry"' in BODY
    assert BODY.count('data-act="map-add" disabled>') == 2  # off until the map is loaded
    load = _between(JS, "const loadMap = (force) => {", "const unsavedRows")
    assert "else mapFailed(e);" in load and "mapReady();" in load
    assert "if (!map.loaded) return;" in _between(JS, "const addMapRow = () => {", "};")
    assert 'what === "map-retry") loadMap(true);' in JS


def test_coming_back_to_the_window_does_not_rebuild_an_unchanged_map():
    load = _between(JS, "const loadMap = (force) => {", "const unsavedRows")
    assert "data.version === map.version && statusesOf(data.items) === statusesOf(map.items)) return;" in load


def test_throwing_map_edits_away_asks_and_counts_the_rows():
    revert = _between(JS, "const revertMap = () => {", "const saveMap")
    assert "`保存していない ${n} 行の変更を捨てます。`" in revert and "confirmAction(" in revert
    assert 'what === "map-revert") revertMap();' in JS


def test_a_map_changed_elsewhere_offers_to_overwrite_or_read_the_file():
    save = _between(JS, "const saveMap = (overwrite = false) => {", "const addMapRow")
    assert '"自分の変更で上書き", "ファイルの内容を読む"' in save
    assert 'if (r === "ok") saveMap(true);' in save and 'else if (r === "alt") loadMap(true)' in save
    assert 'id="confirm-alt"' in BODY


def test_overwrite_saves_over_a_map_changed_elsewhere(api, db):
    notes.save(db, [{"cells": {"path": "C:\資料", "kind": "古い"}}], None)
    shown = api.notes()["version"]
    path = notes.notes_path(db)
    path.write_text(path.read_text(encoding="utf-8-sig") + "D:\別,,,\r\n", encoding="utf-8-sig")  # Excel meanwhile
    with pytest.raises(RuntimeError, match="ほかで変更"):
        api.save_notes([{"cells": {"path": "C:\資料", "kind": "新しい"}}], shown)
    out = api.save_notes([{"cells": {"path": "C:\資料", "kind": "新しい"}}], shown, True)
    assert [it["cells"]["kind"] for it in out["items"]] == ["新しい"]


def test_the_map_says_what_it_is_for():
    head = _between(BODY, "<h1>資料の地図</h1>", "</header>")
    assert "AI が探す場所を選ぶ手がかり" in head


def test_a_map_row_picks_a_folder_or_a_file_and_can_be_moved_and_copied():
    row = _between(JS, "const mapRow = (it) => {", "const renderMap")
    assert 'text: "参照…"' in row and 'text: "…"' not in row
    pick = _between(JS, "const pickFor = () =>", ";\n")
    assert 'api.pick(r === "ok" ? "folder" : "file")' in pick
    assert "moveRow(it, -1, tr)" in row and "moveRow(it, 1, tr)" in row and "copyRow(it)" in row
    assert 'e.altKey && !e.ctrlKey && !e.shiftKey && (e.key === "ArrowUp" || e.key === "ArrowDown")' in row
    assert "Alt+↑ Alt+↓" in BODY  # said under the map


def test_pick_answers_a_file_as_well_as_a_folder(api, tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(FOLDER="folder", OPEN="open")))
    file = tmp_path / "献立.pdf"
    file.write_bytes(b"%PDF")
    asked = []
    api._window = SimpleNamespace(create_file_dialog=lambda kind, **k: asked.append(kind) or [str(file)])
    assert api.pick("file") == str(file.resolve()) and asked == ["open"]

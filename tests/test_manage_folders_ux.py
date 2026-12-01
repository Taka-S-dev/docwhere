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
    assert whens == 8  # the PDF app, the name, the caption, the source, .doc, pictures, the viewer, a new answer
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


# ---- the folders tab: a folder that moved


def _dialog(api, answer):
    from types import SimpleNamespace

    asked = []
    api._window = SimpleNamespace(create_file_dialog=lambda kind, **k: asked.append(kind) or answer)
    return asked


@pytest.fixture
def webview_stub(monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(FOLDER="folder", OPEN="open")))


def test_a_folder_that_moved_takes_its_new_place_with_its_exclusions_reading_and_map_rows(api, db, folder, tmp_path, queued):
    index = Index(db)
    index.add_excludes(folder, ["古い版", "パン/下書き"])
    index.sync(folder / "パン")  # a folder searched on its own inside it
    index.close()
    notes.save(db, [
        {"cells": {"path": str(folder), "kind": "料理"}},
        {"cells": {"path": str(folder / "パン" / "食パン.md"), "section": "1", "kind": "パン"}},
        {"cells": {"path": str(tmp_path / "ほか"), "kind": "別"}},
        {"cells": {"path": "wiki:社内/料理", "kind": "wiki"}},
        {"comment": "# 手書きのメモ"},
    ], None)
    moved = tmp_path / "移した先" / "レシピ"
    moved.parent.mkdir()
    folder.rename(moved)  # the drive letter changed, or the share was renamed
    assert api.overview()["roots"][0]["exists"] is False

    out = api._relocate(folder, moved)

    assert out["moved"] == str(moved) and out["from"] == str(folder) and out["map_rows"] == 2 and out["map_error"] is None
    roots = {r["path"]: r for r in api.overview()["roots"]}
    assert set(roots) == {str(moved), str(moved / "パン")}
    assert [x["pattern"] for x in roots[str(moved)]["excludes"]] == ["古い版", "パン/下書き"]
    assert roots[str(moved)]["exists"] and roots[str(moved)]["files"] == 2  # what was read stays, under the new place
    assert queued == [moved.resolve()]
    index = Index(db)
    paths = sorted(r["path"] for r in index.db.execute("SELECT path FROM files"))
    assert paths == sorted([str(moved / "soup.md"), str(moved / "パン" / "食パン.md")])
    assert index.changes(moved) == {"exists": True, "files": 2, "new": 0, "changed": 0, "gone": 0}  # nothing to read again
    index.close()
    rows = [it.get("cells", {}).get("path") for it in notes.load(db)["items"]]
    assert rows == [str(moved), str(moved / "パン" / "食パン.md"), str(tmp_path / "ほか"), "wiki:社内/料理", None]


def test_a_new_place_already_indexed_or_inside_the_old_one_is_refused(api, db, folder, tmp_path):
    other = tmp_path / "別のレシピ"
    other.mkdir()
    index = Index(db)
    index.sync(other)
    index.close()
    with pytest.raises(ValueError, match="もうインデックスにあります"):
        api._relocate(folder, other)
    with pytest.raises(ValueError, match="前と同じ場所"):
        api._relocate(folder, folder)
    with pytest.raises(ValueError, match="中や外側"):
        api._relocate(folder, folder / "パン")
    with pytest.raises(NotADirectoryError):
        api._relocate(folder, tmp_path / "ない")
    assert {r["path"] for r in api.overview()["roots"]} == {str(folder), str(other)}  # nothing changed


def test_relocating_asks_for_the_new_place_and_refuses_an_inner_folder(api, db, folder, webview_stub):
    asked = _dialog(api, None)
    assert api.relocate(str(folder)) == {"moved": None} and asked == ["folder"]  # cancelled
    index = Index(db)
    index.sync(folder / "パン")
    index.close()
    with pytest.raises(ValueError, match="外側のフォルダ"):
        api.relocate(str(folder / "パン"))
    with pytest.raises(LookupError):
        api.relocate(str(folder.parent))  # not a folder of the index


def test_a_map_held_open_in_excel_does_not_stop_the_move(api, db, folder, tmp_path, monkeypatch):
    notes.save(db, [{"cells": {"path": str(folder), "kind": "料理"}}], None)
    moved = tmp_path / "移動後"
    folder.rename(moved)

    def locked(*a, **k):
        raise PermissionError("held open")

    monkeypatch.setattr(notes, "save", locked)
    out = api._relocate(folder, moved)
    assert out["moved"] == str(moved) and out["map_rows"] == 0 and "Excel" in out["map_error"]


def test_the_map_rows_of_a_moved_folder_keep_how_the_rest_was_written(tmp_path):
    db = tmp_path / "index.db"
    assert notes.relocate(db, Path("D:/資料"), Path("E:/資料")) == 0  # no map yet: nothing written
    assert not notes.notes_path(db).exists()
    notes.save(db, [
        {"cells": {"path": "d:\\資料", "kind": "a"}},  # another case
        {"cells": {"path": "D:\\資料\\第2版\\Spec.PDF", "section": "p.3"}},
        {"cells": {"path": "D:\\資料集\\x.pdf"}},  # starts alike, but another folder
        {"cells": {"path": "資料\\相対"}},
    ], None)
    assert notes.relocate(db, Path("D:\\資料"), Path("E:\\共有\\資料")) == 2
    assert [it["cells"]["path"] for it in notes.load(db)["items"]] == [
        "E:\\共有\\資料", "E:\\共有\\資料\\第2版\\Spec.PDF", "D:\\資料集\\x.pdf", "資料\\相対"]


def test_a_folder_seen_missing_is_read_again_once_it_is_back_and_its_row_offers_the_new_place():
    assert "else if (gone.delete(k) && !root.parent) back.push(root.path);" in JS
    assert "がつながったので、読み込み直します" in JS
    fill = _between(JS, "const fillRow = (root, parts) => {", "const checkedWhen")
    assert '"つながったら自動で読み込み直します"' in fill
    assert 'setText(parts.action, moved ? "場所が変わった…" : "更新");' in fill
    assert "parts.act = moved ? () => relocate(parts.root) : () => update([parts.root.path]);" in fill
    details = _between(JS, "const detailsOf = (root, parts) => {", "const toggle")
    assert 'text: "場所が変わった…"' in details and 'text: "インデックスから外す", onclick: () => forget(root)' in details


# ---- the folders tab: what fills a folder


def test_a_folder_lists_its_largest_folders_and_the_ones_tools_made(api, db, folder):
    for rel in ("outputs/run1/a.md", "outputs/run2/b.md", "パン/iteration-3/c.md", "パン/iteration-4/d.md", "パン/e.md"):
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text("# x\nパン\n", encoding="utf-8")
    index = Index(db)
    index.sync(folder)
    index.close()
    out = api.subfolders(str(folder))
    assert out["files"] == 7
    assert [(f["name"], f["files"]) for f in out["largest"]] == [("パン", 4)]  # outputs is listed with the made ones
    assert out["generated"] == [{"pattern": "iteration-*", "files": 2}, {"pattern": "outputs", "files": 2}]
    with pytest.raises(LookupError):
        api.subfolders(str(folder / "パン"))  # not a folder of the index
    details = _between(JS, "const subsSection = (root) => {", "const detailsOf")
    assert "leaveOut(root, pattern)" in details and '"ファイルの多いフォルダ"' in details


def test_adding_a_folder_with_folders_tools_made_offers_to_leave_them_out(api, db, tmp_path, queued, webview_stub):
    new = tmp_path / "プロジェクト"
    for rel in ("docs/a.md", "outputs/x/b.md", "skill/iteration-1/c.md", "skill/iteration-2/c.md", ".venv/lib/d.md"):
        (new / rel).parent.mkdir(parents=True, exist_ok=True)
        (new / rel).write_text("x", encoding="utf-8")
    _dialog(api, [str(new)])
    out = api.add_folder()
    assert out["added"] is None and out["folder"] == str(new.resolve()) and queued == []  # nothing read yet
    assert [(f["pattern"], f["folders"]) for f in out["propose"]] == [("outputs", 1), ("iteration-*", 2)]  # .venv is never read
    assert out["propose"][0]["example"] == "outputs"
    done = api.add_proposed(out["folder"], True)
    assert done == {"added": str(new.resolve()), "left_out": ["outputs", "iteration-*"]}
    assert queued == [new.resolve()]
    index = Index(db)
    assert index.excludes(new) == ["outputs", "iteration-*"]
    index.close()
    with pytest.raises(LookupError):
        api.add_proposed(out["folder"], True)  # taken once: the page cannot add a folder of its own choosing
    with pytest.raises(LookupError):
        api.add_proposed(str(tmp_path), False)


def test_a_folder_added_as_it_is_leaves_nothing_out(api, db, tmp_path, queued, webview_stub):
    new = tmp_path / "web"
    (new / "dist").mkdir(parents=True)
    _dialog(api, [str(new)])
    out = api.add_folder()
    assert api.add_proposed(out["folder"], False) == {"added": str(new.resolve())}
    index = Index(db)
    assert index.excludes(new) == []
    index.close()
    plain = tmp_path / "plain"
    plain.mkdir()
    _dialog(api, [str(plain)])
    assert api.add_folder() == {"added": str(plain.resolve())}  # nothing to offer: read at once


def test_folders_dropped_on_the_window_are_added_and_a_file_is_not(api, db, folder, tmp_path, queued):
    new = tmp_path / "落とした"
    new.mkdir()
    file = tmp_path / "メモ.txt"
    file.write_text("x", encoding="utf-8")
    event = {"type": "drop", "dataTransfer": {"files": [
        {"name": "落とした", "pywebviewFullPath": str(new)}, {"name": "メモ.txt", "pywebviewFullPath": str(file)},
        {"name": "レシピ 集", "pywebviewFullPath": str(folder)}, {"name": "no path"}]}}
    paths = manage.dropped_paths(event)
    assert paths == [str(new), str(file), str(folder)]
    out = api._dropped(paths)
    assert out == [{"added": str(new.resolve())}, {"added": None, "not_folder": str(file)},
                   {"added": None, "known": str(folder.resolve())}]
    assert manage.dropped_paths({}) == [] and manage.dropped_paths({"dataTransfer": None}) == []
    assert "window.__docwhereDropped = async (results) =>" in JS
    drops = _between(JS, 'document.addEventListener("dragover", (e) => {', "});")
    assert "e.preventDefault();" in drops  # a file let go of is not opened in place of the page


def test_the_window_follows_drops_only_while_its_signed_page_shows():
    import inspect

    source = inspect.getsource(manage.run)
    assert "DOMEventHandler(dropped, prevent_default=True)" in source
    assert "if not api._trusted:\n            return" in source


# ---- no command line in the window


def test_the_window_offers_buttons_where_it_named_commands(api, db, folder):
    for command in ("status --errors", "search --once", "docwhere doc-check", "(docwhere"):
        assert command not in JS, command
    assert "docwhere " not in BODY.replace('class="hint doc-check"', "")
    assert "moreUnreadable(root, parts, errors.count - errors.files.length)" in JS
    for n in range(manage.MAX_UNREADABLE + 3):
        (folder / f"壊れ{n}.docx").write_bytes(b"not a zip")
    index = Index(db)
    index.sync(folder)
    index.close()
    some, every = api.unreadable(str(folder)), api.unreadable(str(folder), True)
    assert some["count"] == every["count"] == manage.MAX_UNREADABLE + 3
    assert len(some["files"]) == manage.MAX_UNREADABLE and len(every["files"]) == manage.MAX_UNREADABLE + 3


def test_the_arrival_setting_is_saved_with_the_others():
    values = _between(JS, "const settingsValues = () => {", "};")
    assert 'arrival: $("input[name=arrival]:checked", settingsForm).value' in values

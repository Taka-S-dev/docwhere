"""The index window's search tab, as the page asks it: edge cases of a search, the ways out of
one that found nothing, the recent searches, the collected hits, the pane and what the user is
told when a hit cannot be shown, opened or kept."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from docwhere import background, manage, notes
from docwhere.index import Index


@pytest.fixture
def folder(tmp_path) -> Path:
    root = tmp_path / "レシピ 集"
    (root / "パン").mkdir(parents=True)
    (root / "soup.md").write_text("# スープ\n玉ねぎを炒めて煮込む\n", encoding="utf-8")
    (root / "パン" / "食パン.md").write_text("# 食パン\n強力粉を捏ねる。型に入れて焼く\n", encoding="utf-8")
    (root / "パン" / "rye bread.md").write_text("# ライ麦\nrye bread flour を捏ねる\n", encoding="utf-8")
    (root / "cake.txt").write_text("スポンジを焼く。オーブンは 180 度\n", encoding="utf-8")
    (root / "tart.docx").write_bytes(b"not a zip")  # unreadable: found by its name only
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


def _names(out: dict) -> list[str]:
    return [Path(h["path"]).name for h in out["hits"]]


# ---- the search itself


def test_a_search_with_no_term_finds_nothing_and_drops_the_hits_shown_before(api):
    assert api.search({"text": "焼く"})["hits"]
    for text in ("", "   ", "-焼く", '""', None):
        out = api.search({"text": text})
        assert out["hits"] == [] and out["terms"] == []
    with pytest.raises(LookupError, match="もう一度検索してください"):
        api.preview(1)


def test_a_search_number_that_is_not_a_number_counts_as_the_first(api):
    out = api.search({"text": "焼く", "seq": "abc"})
    assert out["hits"] and api.preview(1)["path"] == out["hits"][0]["path"]


def test_a_very_long_query_is_cut_rather_than_refused(api):
    out = api.search({"text": "焼く " + "x" * 5000})
    assert out["terms"][0] == "焼く" and len(" ".join(out["terms"])) <= 500


def test_a_kind_from_the_map_searches_only_its_folders_that_exist(api, db, folder, tmp_path):
    notes.save(db, [
        {"cells": {"path": str(folder / "パン"), "kind": "パン"}},
        {"cells": {"path": str(tmp_path / "消えた"), "kind": "パン"}},  # not on disk: not counted at all
        {"cells": {"path": "wiki:社内", "kind": "パン"}},
    ], None)
    out = api.search({"text": "捏ねる", "scope": "kind:パン"})
    assert sorted(_names(out)) == ["rye bread.md", "食パン.md"] and out["missing"] == 0
    assert api.search({"text": "捏ねる", "scope": "kind:ない種類"})["hits"] == []


def test_the_scopes_list_only_the_outer_folders_and_count_folders_per_kind(api, db, folder):
    index = Index(db)
    index.sync(folder / "パン")  # a folder inside one of the index's own
    index.close()
    notes.save(db, [
        {"cells": {"path": str(folder), "kind": "料理"}},
        {"cells": {"path": str(folder / "パン"), "kind": "料理"}},
        {"cells": {"path": str(folder / "soup.md"), "kind": ""}},  # no kind: not a scope
    ], None)
    out = api.search_scopes()
    assert out["roots"] == [{"path": str(folder), "name": "レシピ 集"}]
    assert out["kinds"] == [{"kind": "料理", "folders": 2}]


def test_a_folder_facet_with_several_folders_searched_names_the_folder_first(api, db, folder, tmp_path):
    other = tmp_path / "献立"
    (other / "パン").mkdir(parents=True)
    (other / "パン" / "naan.md").write_text("# ナン\n生地を捏ねる\n", encoding="utf-8")
    index = Index(db)
    index.sync(other)
    index.close()
    out = api.search({"text": "捏ねる"})
    folders = {x["value"]: x["count"] for x in out["facets"]["folder"]}
    assert folders == {"レシピ 集\\パン": 2, "献立\\パン": 1}
    narrowed = api.search({"text": "捏ねる", "facet": {"folder": "献立\\パン"}})
    assert _names(narrowed) == ["naan.md"]
    whole = api.search({"text": "捏ねる", "facet": {"folder": "献立"}})
    assert _names(whole) == []  # the folder itself holds no hit right in it


def test_the_place_box_says_when_its_list_is_cut(api, monkeypatch):
    monkeypatch.setattr(manage, "PLACES_LISTED", 0)
    out = api.search_places({"text": ""})
    assert out["places"] == [] and out["more"] is True


# ---- a search that found nothing: the ways out


def test_no_way_out_is_offered_for_a_search_with_no_term(api):
    assert api.relax({"text": "-焼く"}) == {"ways": [], "cut": False}


def test_each_way_out_is_offered_with_its_count(api, folder):
    out = api.relax({"text": "強力粉 存在しない語 -焼く", "all": True, "scope": str(folder),
                     "within": str(folder / "パン" / "食パン.md"), "facet": {"ext": ".md", "kind": ""}})
    ways = {w["label"]: w for w in out["ways"]}
    assert list(ways)[:3] == ["形式（.md）の絞り込みを外す", "ファイルの指定をやめる", "すべてのフォルダで探す"]
    assert ways["形式（.md）の絞り込みを外す"]["apply"] == {"facet": {"ext": "", "kind": ""}}
    assert ways["すべてのフォルダで探す"]["apply"] == {"scope": "", "within": ""}
    assert "「存在しない語」を外す" in ways and ways["「存在しない語」を外す"]["apply"]["text"] == "強力粉 -焼く"
    assert out["cut"] is True  # more than RELAX_MAX ways: the rest are not counted
    assert len(out["ways"]) <= manage.RELAX_MAX


def test_a_place_that_is_a_folder_is_given_up_as_a_place(api, folder):
    ways = [w["label"] for w in api.relax({"text": "存在しない語", "within": str(folder / "パン")})["ways"]]
    assert ways[0] == "場所の指定をやめる"


def test_a_name_search_offers_the_text_and_a_pattern_offers_plain_words(api):
    name = [w["label"] for w in api.relax({"text": "存在しない", "name": True})["ways"]]
    assert "本文で探す" in name and "言い換えも探す" not in name
    regex = {w["label"]: w for w in api.relax({"text": "焼(", "regex": True})["ways"]}
    # the pattern does not compile: only the ways that drop it can be counted
    assert list(regex) == ["正規表現をやめる"] and regex["正規表現をやめる"]["count"] == 0


def test_terms_with_spaces_or_a_leading_minus_are_written_back_quoted(api):
    out = api.relax({"text": '"rye bread" 存在しない -"bread flour"'})
    apply = {w["label"]: w["apply"].get("text") for w in out["ways"]}
    assert apply["「存在しない」を外す"] == '"rye bread" -"bread flour"'
    assert apply["除外（bread flour）を外す"] == '"rye bread" 存在しない'
    assert manage.ManageApi._query_text(["-x"], []) == '"-x"'


def test_ways_out_stop_being_counted_once_the_time_is_up(api, monkeypatch):
    monkeypatch.setattr(manage, "RELAX_SECONDS", -1)
    out = api.relax({"text": "存在しない 語"})
    assert out == {"ways": [], "cut": True}


# ---- recent searches


def test_a_search_written_in_another_shape_is_not_kept(api):
    for entry in (None, "焼く", [], {"text": "   "}, {"scope": "x"}):
        assert api.remember_search(entry) == {"items": []}


def test_a_search_kept_has_its_spaces_folded_and_long_fields_cut(api, db):
    out = api.remember_search({"text": "  焼く \n  オーブン  ", "scope": "s" * 2000, "facet": "not a dict", "at": "x"})
    [entry] = out["items"]
    assert entry["text"] == "焼く オーブン" and len(entry["scope"]) == 1000
    assert entry["facet"] == {"kind": "", "ext": "", "folder": ""} and entry["pinned"] is False
    assert entry["at"] > 0 and entry["id"]
    saved = json.loads(db.with_name(manage.HISTORY_NAME).read_text(encoding="utf-8"))
    assert saved["items"][0]["text"] == "焼く オーブン"  # written as the user typed it, not escaped


def test_a_search_typed_on_long_after_the_last_is_kept_as_its_own(api, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(manage.time, "time", lambda: clock[0])
    api.remember_search({"text": "オーブ"})
    clock[0] += manage.HISTORY_MERGE + 1
    out = api.remember_search({"text": "オーブン"})
    assert [e["text"] for e in out["items"]] == ["オーブン", "オーブ"]


def test_the_same_words_in_another_scope_are_another_search(api, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(manage.time, "time", lambda: clock[0])
    api.remember_search({"text": "オーブ", "scope": "a"})
    clock[0] += 1
    out = api.remember_search({"text": "オーブン", "scope": "b"})
    assert [e["text"] for e in out["items"]] == ["オーブン", "オーブ"]


def test_searches_pinned_stay_while_the_rest_are_pushed_out_past_the_limit(api, monkeypatch):
    monkeypatch.setattr(manage, "MAX_HISTORY", 3)
    clock = [1000.0]
    monkeypatch.setattr(manage.time, "time", lambda: clock[0])
    first = api.remember_search({"text": "最初"})["items"][0]["id"]
    api.pin_search(first, True)
    for word in ("あ", "い", "う", "え"):
        clock[0] += 100
        api.remember_search({"text": word})
    items = api.history()["items"]
    assert [e["text"] for e in items] == ["最初", "え", "う"]
    # unpinned, it goes back among the rest by its date
    assert [e["text"] for e in api.pin_search(first, False)["items"]] == ["え", "う", "最初"]


def test_pinning_or_forgetting_an_unknown_search_changes_nothing(api):
    api.remember_search({"text": "焼く"})
    before = api.history()
    assert api.pin_search("no-such-id", True) == before
    assert api.forget_search("no-such-id") == before


def test_a_history_file_that_cannot_be_read_reads_as_empty_and_is_replaced_on_the_next_search(api, db):
    path = db.with_name(manage.HISTORY_NAME)
    for text in ("{broken", "[1, 2]", '{"items": "x"}', '{"items": [{"text": "no id"}]}'):
        path.write_text(text, encoding="utf-8")
        assert api.history() == {"items": []}
    assert [e["text"] for e in api.remember_search({"text": "焼く"})["items"]] == ["焼く"]
    assert not path.with_suffix(".tmp").exists()


# ---- the pane and the hits' buttons


def test_a_hit_number_outside_the_list_or_not_a_number_is_refused(api):
    api.search({"text": "焼く"})
    for n in (0, -1, 99, "1", None, 1.0):
        with pytest.raises(LookupError, match="もう一度検索してください"):
            api.preview(n)


def test_a_file_found_by_name_shows_its_snippet_instead_of_sections(api):
    out = api.search({"text": "tart", "name": True})
    [hit] = out["hits"]
    pane = api.preview(hit["n"])
    assert pane["sections"] == [] and pane["pages"] is None and pane["path"].endswith("tart.docx")
    assert "unreadable" in pane["note"]


def test_the_pane_shows_the_hit_with_the_sections_around_it(api, db, folder):
    (folder / "steps.md").write_text("".join(f"# 手順 {i}\n工程 {i} の説明\n\n" for i in range(6)), encoding="utf-8")
    index = Index(db)
    index.sync(folder)
    index.close()
    out = api.search({"text": "工程 3"})
    hit = next(h for h in out["hits"] if h["title"] == "手順 3")
    pane = api.preview(hit["n"])
    assert [s["title"] for s in pane["sections"]] == [f"手順 {i}" for i in range(1, 6)]
    assert [s["current"] for s in pane["sections"]] == [False, False, True, False, False]
    assert pane["pages"] is None


def test_a_pdf_hit_without_a_page_says_to_switch_to_the_text(api, folder):
    import pymupdf

    pdf = folder / "menu.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "menu")
    doc.save(pdf)
    doc.close()
    api._results = ([], [{"path": str(pdf), "anchor": {}, "chunk_id": 1, "terms": []}])
    assert "ページの位置がありません" in api.page_image(1)["note"]


def test_a_pdf_changed_since_it_was_read_is_not_drawn(api, folder):
    pdf = folder / "menu.pdf"
    pdf.write_bytes(b"%PDF-1.4 broken")
    api._results = ([], [{"path": str(pdf), "anchor": {"page": 3}, "chunk_id": 1, "terms": ["menu"]}])
    assert "描けませんでした" in api.page_image(1)["note"]


def test_a_pdf_with_fewer_pages_than_the_hit_says_it_changed(api, folder):
    import pymupdf

    pdf = folder / "menu.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "menu")
    doc.save(pdf)
    doc.close()
    api._results = ([], [{"path": str(pdf), "anchor": {"page": 5}, "chunk_id": 1, "terms": ["menu"]}])
    assert "描けませんでした" in api.page_image(1)["note"]


def test_an_office_file_that_will_not_export_says_so(api, folder, monkeypatch):
    (folder / "slides.pptx").write_bytes(b"not a zip")
    monkeypatch.setattr("docwhere.rendition._export_apart", lambda src, out, ext: None)
    api._results = ([], [{"path": str(folder / "slides.pptx"), "anchor": {"slide": 1}, "chunk_id": 1, "terms": []}])
    assert api.page_image(1) == {"convert": True, "app": "PowerPoint"}
    assert "PDF に書き出せませんでした" in api.page_image(1, True)["note"]


def test_the_lists_order_and_the_panes_mode_fall_back_when_the_settings_say_something_else(api, db):
    db.with_name("settings.json").write_text(json.dumps({"search_order": "random", "search_preview": 3}), encoding="utf-8")
    assert api.result_order() == "file" and api.preview_mode() == "text"
    assert api.result_order("rank") == "rank" and api.result_order(None) == "rank"
    assert api.result_order("bogus") == "rank"
    assert json.loads(db.with_name("settings.json").read_text(encoding="utf-8"))["search_order"] == "rank"


# ---- collected hits


def test_a_file_found_by_name_cannot_be_collected_or_linked(api):
    api.search({"text": "tart", "name": True})
    with pytest.raises(LookupError, match="リストに入れられません"):
        api.collect(1)
    with pytest.raises(LookupError, match="リンクを作れません"):
        api.link(1)


def test_no_more_than_the_limit_can_be_collected(api, monkeypatch):
    monkeypatch.setattr(manage, "MAX_COLLECTED", 1)
    out = api.search({"text": "焼く"})
    assert len(out["hits"]) >= 2
    api.collect(1)
    with pytest.raises(ValueError, match="1 件まで"):
        api.collect(2)
    assert api.collect(1)["count"] == 1  # one already in: no error


def test_a_collected_list_that_cannot_be_read_reads_as_empty(api, db):
    path = db.with_name(manage.COLLECTED_NAME)
    for text in ("not json", "[]", '{"items": {}}', '{"items": [{"chunk_id": "1"}, 5]}'):
        path.write_text(text, encoding="utf-8")
        assert api.collected() == {"count": 0, "ids": [], "items": []}


def test_a_collected_hit_keeps_what_it_was_found_by_but_not_its_number(api, db):
    api.search({"text": "  焼く   オーブン "})
    out = api.collect(1)
    [item] = json.loads(db.with_name(manage.COLLECTED_NAME).read_text(encoding="utf-8"))["items"]
    assert item["query"] == "焼く オーブン" and "n" not in item
    assert out["items"][0]["query"] == "焼く オーブン"
    assert api.uncollect(12345)["count"] == 1  # not in the list: nothing removed


def test_a_link_escapes_brackets_in_the_files_name(api, db, folder):
    (folder / "[試作] パン.md").write_text("# 試作\n天然酵母で焼く\n", encoding="utf-8")
    index = Index(db)
    index.sync(folder)
    index.close()
    out = api.search({"text": "天然酵母"})
    link = api.link(out["hits"][0]["n"])
    assert link.startswith("[\\[試作\\] パン.md") and "](docwhere://" in link


def test_open_hits_refuses_files_found_by_name_and_names_the_page_after_the_words(api, monkeypatch):
    from docwhere import present

    shown = []
    monkeypatch.setattr(present, "show_page", lambda db, build, title, options, open_it: shown.append((title, options)) or "page")
    api.search({"text": "tart", "name": True})
    with pytest.raises(LookupError, match="ファイルを開いて見てください"):
        api.open_hits([1])
    api.search({"text": "焼く 捏ねる"})
    assert api.open_hits([1, 2], "") == "page"
    assert shown[0][0] == "焼く 捏ねる" and shown[0][1].browser is False


def test_open_collected_names_the_page_and_cuts_a_long_title(api, monkeypatch):
    from docwhere import present

    shown = []
    monkeypatch.setattr(present, "show_page", lambda db, build, title, options, open_it: shown.append(title) or "page")
    api.search({"text": "焼く"})
    api.collect(1)
    api.open_collected("   ")
    api.open_collected("あ" * 500)
    assert shown == ["調査リスト", "あ" * 200]


# ---- buttons that reach outside the window


def test_the_wordings_file_is_made_once_with_an_explanation_and_then_opened(api, db, monkeypatch):
    opened = []
    monkeypatch.setattr(manage.os, "startfile", opened.append, raising=False)
    path = Path(api.open_synonyms())
    assert path == db.with_name(manage.SYNONYMS_NAME) and opened == [str(path)]
    assert path.read_bytes().startswith(b"\xef\xbb\xbf# ")  # Excel and Notepad read it as UTF-8
    path.write_text("焼く,ベイク\n", encoding="utf-8")
    api.open_synonyms()
    assert path.read_text(encoding="utf-8") == "焼く,ベイク\n"  # the user's own is never written over


def test_the_users_wordings_are_searched_with_the_terms(api, db, folder):
    db.with_name(manage.SYNONYMS_NAME).write_text("# 例\n捏ねる,こねる\n", encoding="utf-8-sig")
    (folder / "hand.md").write_text("# 手ごね\nこねる 10 分\n", encoding="utf-8")
    index = Index(db)
    index.sync(folder)
    index.close()
    out = api.search({"text": "捏ねる", "variants": True})
    assert out["variants"] == ["こねる"] and "hand.md" in _names(out)
    assert "hand.md" not in _names(api.search({"text": "捏ねる"}))


def test_copy_puts_the_text_on_the_clipboard_and_closes_it_even_when_setting_it_fails(api, monkeypatch):
    calls = []

    def set_text(text, fmt):
        calls.append(("set", len(text), fmt))
        if text == "fail":
            raise RuntimeError("busy")

    clipboard = SimpleNamespace(
        CF_UNICODETEXT=13,
        OpenClipboard=lambda: calls.append("open"),
        EmptyClipboard=lambda: calls.append("empty"),
        SetClipboardText=set_text,
        CloseClipboard=lambda: calls.append("close"),
    )
    monkeypatch.setitem(sys.modules, "win32clipboard", clipboard)
    assert api.copy("あ" * 30000) is True
    assert calls == ["open", "empty", ("set", 20000, 13), "close"]
    calls.clear()
    with pytest.raises(RuntimeError):
        api.copy("fail")
    assert calls[-1] == "close"


def test_open_file_leaves_com_as_it_found_it_even_when_opening_fails(api, monkeypatch):
    from docwhere import opener

    com = []
    monkeypatch.setitem(sys.modules, "pythoncom", SimpleNamespace(
        CoInitialize=lambda: com.append("init"), CoUninitialize=lambda: com.append("uninit")))

    def fail(path, anchor, app=None):
        raise OSError("ファイルが開けません")

    monkeypatch.setattr(opener, "open_at", fail)
    api._results = ([], [{"path": "x.docx", "anchor": {"heading": "a"}}])
    with pytest.raises(OSError):
        api.open_file(1)
    assert com == ["init", "uninit"]
    with pytest.raises(LookupError):
        api.open_file(1, "0")  # a place of the section that is not a number
    with pytest.raises(LookupError):
        api.open_file(1, 0)  # a hit with no other places
    assert com == ["init", "uninit"]  # refused before COM is touched


def test_choose_program_answers_nothing_without_a_window_or_when_cancelled(api, monkeypatch):
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(OPEN="open", FOLDER="folder")))
    assert api.choose_program() is None
    api._window = SimpleNamespace(create_file_dialog=lambda kind, **k: None)
    assert api.choose_program() is None
    api._window = SimpleNamespace(create_file_dialog=lambda kind, **k: [r"C:\Tools\viewer.exe"])
    assert api.choose_program() == r"C:\Tools\viewer.exe"


def test_try_pdf_refuses_a_hit_that_is_not_listed(api):
    with pytest.raises(LookupError):
        api.try_pdf("x.exe", "{file}", 1)
    with pytest.raises((LookupError, ValueError)):
        api.try_pdf("x.exe", "{file}", "one")


def test_saving_settings_renames_the_window_after_the_title_chosen(api, monkeypatch):
    from docwhere import window

    titles = []
    monkeypatch.setattr(window, "_set_window_title", titles.append)
    api.tab_shown("search")
    api.save_settings({"title": "台所の資料"})
    assert titles[-1] == "台所の資料 - 検索"


def test_the_preset_for_a_known_program_comes_from_the_reading_window(api):
    from docwhere.window import preset_args

    assert api.preset("SumatraPDF.exe") == preset_args("SumatraPDF.exe")


def test_a_term_in_more_sections_than_are_ranked_says_a_better_hit_may_be_missed(api, monkeypatch):
    import docwhere.search as search_module

    monkeypatch.setattr(search_module, "CANDIDATES_PER_TERM", 1)
    out = api.search({"text": "焼く"})
    assert any(h.startswith("焼く は当たる節が多すぎる") for h in out["hints"])
    assert out["pooled"] is True  # the count is at least what is shown


def test_a_kind_chosen_from_the_facets_keeps_the_hits_in_its_folders(api, db, folder):
    notes.save(db, [{"cells": {"path": str(folder / "パン"), "kind": "パン"}}], None)
    out = api.search({"text": "焼く"})
    assert {x["value"]: x["count"] for x in out["facets"]["kind"]} == {"パン": 1}
    narrowed = api.search({"text": "焼く", "facet": {"kind": "パン"}})
    assert _names(narrowed) == ["食パン.md"] and narrowed["total"] == 1
    # searched within one of the kind's folders: the kind's folder covers it
    inner = api.search({"text": "焼く", "within": str(folder / "パン"), "facet": {"kind": "パン"}})
    assert _names(inner) == ["食パン.md"]


def test_the_searched_folders_own_files_are_a_facet_of_their_own(api, folder):
    out = api.search({"text": "焼く"})
    assert {x["value"]: x["count"] for x in out["facets"]["folder"]} == {"レシピ 集": 1, "パン": 1}
    top = api.search({"text": "焼く", "facet": {"folder": "レシピ 集"}})
    assert _names(top) == ["cake.txt"]
    assert api.search({"text": "焼く", "facet": {"folder": "ない"}})["hits"] == []

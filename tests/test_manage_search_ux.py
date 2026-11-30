"""The search tab's Python side: hits counted per file, the ways out of a search that found
nothing, the recent searches kept beside the index, and the light check of the reading."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from docwhere import background, manage
from docwhere.index import Index


@pytest.fixture
def folder(tmp_path) -> Path:
    root = tmp_path / "docs"
    (root / "old").mkdir(parents=True)
    for name in ("a.md", "b.md", "old/d.md"):
        (root / name).write_text(f"# {name}\ntimeout and retry\n", encoding="utf-8")
    (root / "long.md").write_text("".join(f"# part {i}\ntimeout here\n\n" for i in range(6)), encoding="utf-8")
    (root / "e.txt").write_text("timeout only\n", encoding="utf-8")
    return root


@pytest.fixture
def api(tmp_path, folder, monkeypatch):
    index = Index(tmp_path / "db" / "index.db")
    index.sync(folder)
    index.close()
    monkeypatch.setattr(background, "request", lambda index, root: True)
    a = manage.ManageApi(tmp_path / "db" / "index.db")
    a._trusted = True
    return a


def test_each_listed_file_says_how_many_of_its_sections_matched_in_all(api, folder, monkeypatch):
    out = api.search({"text": "timeout"})
    counts = {Path(p).name: n for p, n in out["file_counts"].items()}
    assert counts == {"a.md": 1, "b.md": 1, "d.md": 1, "long.md": 6, "e.txt": 1} and out["file_counts_all"]
    # past the hits the list holds, still counted from every match
    monkeypatch.setattr(manage, "SEARCH_POOL", 2)
    out = api.search({"text": "timeout"})
    assert out["file_counts_all"] and sum(out["file_counts"].values()) >= len(out["hits"])
    assert {Path(p).name for p in out["file_counts"]} == {Path(h["path"]).name for h in out["hits"]}
    # by name, a file is one hit: counted from the list
    named = api.search({"text": "long", "name": True})
    assert not named["file_counts_all"] and list(named["file_counts"].values()) == [1]


def test_the_command_lines_count_of_matches_is_left_as_it_was(api, folder, tmp_path):
    from docwhere.search import search

    index = Index(tmp_path / "db" / "index.db")
    found: dict = {}
    search(index, [folder], ["timeout"], found=found)
    index.close()
    assert "by_file" not in found and found["files"] == 5


def test_a_search_that_found_nothing_offers_each_condition_to_drop_with_its_count(api, folder):
    out = api.relax({"text": "timeout zzzz", "all": True, "variants": False})
    ways = {w["label"]: w for w in out["ways"]}
    assert ways["「すべての語を含む」を外す"]["count"] == 10 and ways["「すべての語を含む」を外す"]["apply"] == {"all": False}
    assert ways["「zzzz」を外す"]["count"] == 10 and ways["「zzzz」を外す"]["apply"] == {"text": "timeout"}
    assert ways["「timeout」を外す"]["count"] == 0
    assert ways["言い換えも探す"]["apply"] == {"variants": True}
    assert "ファイル名で探す" in ways

    left_out = api.relax({"text": "timeout -timeout"})
    [way] = [w for w in left_out["ways"] if w["label"].startswith("除外")]
    assert way["count"] == 10 and way["apply"] == {"text": "timeout"}
    # a phrase keeps its quotes when written back
    assert manage.ManageApi._query_text(["接続 タイムアウト", "x"], ["旧 版"]) == '"接続 タイムアウト" x -"旧 版"'


def test_dropping_the_place_scope_or_narrowing_is_offered_when_they_hide_the_hits(api, folder):
    within = api.relax({"text": "retry", "within": str(folder / "long.md")})
    [way] = [w for w in within["ways"] if w["apply"] == {"within": ""}]
    assert way["label"] == "ファイルの指定をやめる" and way["count"] == 3
    in_folder = api.relax({"text": "only", "within": str(folder / "old")})
    assert any(w["label"] == "場所の指定をやめる" and w["count"] == 1 for w in in_folder["ways"])
    narrowed = api.relax({"text": "retry", "facet": {"ext": ".txt"}})
    [way] = [w for w in narrowed["ways"] if "形式" in w["label"]]
    assert way["count"] == 3 and way["apply"] == {"facet": {"ext": ""}}
    assert api.relax({"text": ""}) == {"ways": [], "cut": False}


def test_the_ways_out_stop_being_counted_when_time_is_up(api, monkeypatch):
    monkeypatch.setattr(manage, "RELAX_SECONDS", -1)
    assert api.relax({"text": "timeout zzzz", "all": True}) == {"ways": [], "cut": True}


def test_recent_searches_are_kept_beside_the_index_newest_first(api, tmp_path):
    api.remember_search({"text": "timeout", "scope": "", "all": True, "facet": {"ext": ".md"}})
    api.remember_search({"text": "retry"})
    items = api.history()["items"]
    assert [e["text"] for e in items] == ["retry", "timeout"]
    assert items[1]["all"] is True and items[1]["facet"] == {"kind": "", "ext": ".md", "folder": ""}
    again = manage.ManageApi(api._db)  # the next window
    again._trusted = True
    assert again.history() == api.history()
    saved = json.loads((tmp_path / "db" / manage.HISTORY_NAME).read_text(encoding="utf-8"))
    assert len(saved["items"]) == 2
    # the same search again moves up instead of being kept twice
    api.remember_search({"text": "timeout", "all": True, "facet": {"ext": ".md"}})
    assert [e["text"] for e in api.history()["items"]] == ["timeout", "retry"]
    assert api.remember_search({"text": "   "})["items"] == api.history()["items"]  # nothing typed: nothing kept


def test_words_typed_on_the_way_are_not_kept_as_searches_of_their_own(api, monkeypatch):
    api.remember_search({"text": "time"})
    api.remember_search({"text": "timeout"})
    assert [e["text"] for e in api.history()["items"]] == ["timeout"]
    api.remember_search({"text": "timeout", "name": True})  # other switches: another search
    assert len(api.history()["items"]) == 2
    monkeypatch.setattr(manage, "HISTORY_MERGE", -1)
    api.remember_search({"text": "timeouts", "name": True})
    assert len(api.history()["items"]) == 3


def test_a_search_kept_on_top_stays_there_and_one_can_be_forgotten(api, monkeypatch):
    monkeypatch.setattr(manage, "HISTORY_MERGE", -1)
    monkeypatch.setattr(manage, "MAX_HISTORY", 3)
    first = api.remember_search({"text": "alpha"})["items"][0]
    api.pin_search(first["id"], True)
    for word in ("beta", "gamma", "delta", "epsilon"):
        api.remember_search({"text": word})
    items = api.history()["items"]
    assert [e["text"] for e in items] == ["alpha", "epsilon", "delta"]  # pinned first, never pushed out
    assert items[0]["pinned"] and not items[1]["pinned"]
    api.forget_search(items[1]["id"])
    assert [e["text"] for e in api.history()["items"]] == ["alpha", "delta"]
    api.pin_search(first["id"], False)
    assert [e["text"] for e in api.history()["items"]] == ["delta", "alpha"]


def test_a_history_file_written_by_hand_is_read_with_every_field_checked(api, tmp_path):
    path = tmp_path / "db" / manage.HISTORY_NAME
    path.write_text(json.dumps({"items": [
        {"id": "x1", "text": "a" * 900, "all": "yes", "facet": {"ext": 5}, "at": "never", "evil": "<script>"},
        {"text": "no id"}, "not a dict", {"id": "x2", "text": ""},
    ]}), encoding="utf-8")
    [entry] = api.history()["items"]
    assert len(entry["text"]) == 500 and entry["all"] is True and entry["facet"]["ext"] == "5"
    assert entry["at"] == 0.0 and "evil" not in entry
    path.write_text("{broken", encoding="utf-8")
    assert api.history() == {"items": []}


def test_the_light_check_says_only_how_the_reading_goes(api):
    out = api.status()
    assert set(out) == {"reader", "disk_low", "disk_min", "disk", "now"} and out["reader"] is None


def test_the_windows_title_names_the_tab_showing(api, monkeypatch):
    from docwhere import window

    titles = []
    monkeypatch.setattr(window, "_set_window_title", titles.append)
    assert api.tab_shown("search").endswith(" - 検索")
    api.tab_shown("nothing")  # not a tab: the title stays
    assert titles == [api._title()] and api._title().endswith(" - 検索")
    api.save_settings({"title": "資料"})
    assert titles[-1] == "資料 - 検索"


def test_the_lists_order_outlives_the_window(api, tmp_path):
    assert api.result_order() == "file"
    assert api.result_order("rank") == "rank"
    again = manage.ManageApi(tmp_path / "db" / "index.db")
    again._trusted = True
    assert again.result_order() == "rank" and again.result_order("other") == "rank"


def test_the_page_keeps_the_query_on_escape_and_hears_the_keys_anywhere_in_the_tab():
    js = manage.MANAGE_JS
    keys = js.split("const searchKeys = (e) => {", 1)[1].split("\n  };", 1)[0]
    # Esc closes what is open first, else selects the words: it never empties the box
    assert "if (closePopups()) return;" in keys and "q.select();" in keys and 'q.value = ""' not in keys
    # Enter reads, Ctrl+Enter opens the file, the pane is read on and its terms gone through
    assert "lineAction(lines[activeLine], e.ctrlKey);" in keys
    assert 'scrollPane(k === "PageDown" ? 1 : -1)' in keys and 'findTerm(k === "ArrowDown" ? 1 : -1)' in keys
    # the browser keeps F1 and F3 for itself: the keys box names only what reaches the page
    assert "F3" not in manage.BODY and "F1" not in manage.BODY
    assert "searchKeys(e)" in js  # called from the page's one key handler, not only from the box


def test_terms_are_marked_as_the_index_folds_them_and_document_text_is_only_set_as_text():
    js = manage.MANAGE_JS
    marking = js.split("const markTerms = (text, terms) => {", 1)[1].split("\n  };", 1)[0]
    assert "fold(" in marking and "toLowerCase" not in marking
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js


def test_the_page_says_how_long_a_search_took_in_seconds_and_reads_out_only_settled_counts():
    js = manage.MANAGE_JS
    assert "ミリ秒" not in js and "const took = (ms) =>" in js
    assert 'id="search-live" aria-live="polite"' in manage.BODY
    assert 'id="search-meta" aria-live' not in manage.BODY


def test_only_the_reading_is_asked_for_while_the_folders_tab_is_not_showing():
    js = manage.MANAGE_JS
    tick = js.split("const tick = async () => {", 1)[1].split("\n  };", 1)[0]
    assert 'tab === "folders"' in tick and "api.status()" in tick and "renderBand();" in tick
    # the band is written into, not built again: its 中止 button keeps the keyboard
    band = js.split("const renderBand = () => {", 1)[1].split("\n  };", 1)[0]
    assert "put(band," not in band and "band.replaceChildren" not in band


def test_the_wordings_are_the_same_across_the_window():
    page = manage.BODY + manage.MANAGE_JS
    for old in ("回答ページ", "該当箇所を詳しく見る", "docwhere manage で開いた窓の中で使えます", "最終更新 未更新"):
        assert old not in page, old
    assert "まだ読み込んでいません" in manage.MANAGE_JS


def test_a_hit_can_be_copied_as_a_markdown_link_that_opens_it(api):
    from docwhere.links import parse_link

    out = api.search({"text": "timeout"})
    md = api.link(out["hits"][0]["n"])
    label, url = md[1:].split("](", 1)
    assert label and url.endswith(")") and parse_link(url[:-1]).path == out["hits"][0]["path"]

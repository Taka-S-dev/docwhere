"""docwhere wiki: the commands, the Confluence client, the registry and HTTP, with the network stood in for."""

from __future__ import annotations

import io
import json
import socket
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from docwhere.cli import main
from docwhere.settings import save_settings
from docwhere.wiki import Page, WikiError, net, registry
from docwhere.wiki import confluence as module
from docwhere.wiki.confluence import Confluence
from docwhere.wiki.net import Response

BASE = "http://wiki.example.invalid"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("no real connection in these tests")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "索引" / "index.db"
    path.parent.mkdir()
    monkeypatch.setenv("DOCWHERE_DB", str(path))
    return path


def _json_response(data, status=200, url=None):
    return Response(status, url or BASE, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")


def _html_response(text, status=200, url=None):
    return Response(status, url or BASE, text.encode("utf-8"), "text/html; charset=utf-8")


class Server:
    """Answers by path; records each request."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.asked: list[tuple[str, dict | None]] = []

    def __call__(self, base, path, params=None):
        self.asked.append((path, params))
        for prefix, answer in self.routes.items():
            if path == prefix or (prefix.endswith("*") and path.startswith(prefix[:-1])):
                return answer(params or {}) if callable(answer) else answer
        return _html_response("not found", 404)


def _serve(monkeypatch, routes):
    server = Server(routes)
    monkeypatch.setattr(module, "get", server)
    return server


def _item(page_id, title, body, space="OPS", when="2026-02-01T09:00:00.000+09:00"):
    return {"id": page_id, "title": title, "space": {"key": space}, "version": {"when": when},
            "body": {"view": {"value": body}}, "_links": {"webui": f"/display/{space}/{title}"}}


RECIPE = _item("11", "パンの焼き方", "<h2 id='oven'>オーブン</h2><p>予熱は 200 度で 10 分。</p>"
                                    "<h2 id='dough'>生地</h2><p>強力粉を 300g 使う。</p>")


# ---- the registry -----------------------------------------------------------------------------------


def test_a_wiki_is_added_with_its_address_trimmed_and_blank_spaces_dropped(db):
    entry = registry.add_wiki(db, "  社内  ", "confluence", f" {BASE}/ ", ["OPS", " ", " DEV "])
    assert entry == {"name": "社内", "kind": "confluence", "url": BASE, "spaces": ["OPS", "DEV"]}
    assert registry.wikis(db) == [entry]


def test_adding_a_wiki_of_the_same_name_replaces_it(db):
    registry.add_wiki(db, "a", "confluence", BASE, [])
    registry.add_wiki(db, "b", "confluence", "https://other.example.invalid", [])
    registry.add_wiki(db, "a", "confluence", "https://new.example.invalid", ["X"])
    assert [(w["name"], w["url"]) for w in registry.wikis(db)] == [("b", "https://other.example.invalid"),
                                                                   ("a", "https://new.example.invalid")]


@pytest.mark.parametrize(("name", "kind", "message"), [
    ("x", "mediawiki", "unknown wiki kind 'mediawiki'"),
    ("   ", "confluence", "a wiki needs a name"),
])
def test_a_wiki_of_an_unknown_kind_or_without_a_name_is_refused(db, name, kind, message):
    with pytest.raises(WikiError, match=message):
        registry.add_wiki(db, name, kind, BASE, [])
    assert registry.wikis(db) == []


@pytest.mark.parametrize("url", ["https://wiki.example.invalid:8443/confluence", "http://127.0.0.1:8090", "HTTP://Wiki.Example.invalid"])
def test_plain_wiki_addresses_with_a_port_or_a_path_are_kept(url):
    assert registry.checked_url(url + "/") == url


@pytest.mark.parametrize("url", ["", "http://", "ftp://wiki.example.invalid", "http://wiki.example.invalid/#top",
                                 "http://:pw@wiki.example.invalid"])
def test_addresses_that_are_not_a_plain_wiki_are_refused(url):
    with pytest.raises(WikiError):
        registry.checked_url(url)


def test_settings_a_hand_could_have_broken_are_not_taken_for_wikis(db):
    save_settings(db, wikis=[{"name": "ok", "kind": "confluence", "url": BASE}, "junk", {"name": "", "kind": "confluence", "url": BASE},
                             {"name": "x", "kind": "other", "url": BASE}, {"name": "y", "kind": "confluence"}])
    assert [w["name"] for w in registry.wikis(db)] == ["ok"]
    save_settings(db, wikis=None)
    assert registry.wikis(db) == []


def test_removing_a_wiki_keeps_the_others(db):
    registry.add_wiki(db, "a", "confluence", BASE, [])
    registry.add_wiki(db, "b", "confluence", BASE, [])
    assert registry.remove_wiki(db, "a") is True and [w["name"] for w in registry.wikis(db)] == ["b"]
    assert registry.remove_wiki(db, "a") is False


def test_the_client_of_a_wiki_has_its_address_and_spaces():
    wiki = registry.client({"kind": "confluence", "url": BASE + "/", "name": "x"})
    assert isinstance(wiki, Confluence) and wiki.base == BASE and wiki.spaces == []


# ---- the commands that need no network -------------------------------------------------------------------


def test_wiki_add_says_where_it_is_saved_and_what_to_run_next(db, capsys):
    assert main(["wiki", "add", "社内", BASE, "--space", "OPS", "--space", "DEV"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"added 社内: {BASE} (spaces: OPS, DEV)"
    assert out[1].startswith("saved in ") and "every later session on this PC can search it" in out[1]
    assert out[2] == "next: docwhere wiki check 社内 --term WORD"


def test_wiki_add_with_a_bad_address_exits_2_with_one_line(db, capsys):
    assert main(["wiki", "add", "x", "wiki.example.invalid"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("docwhere: wiki URL must start with http:// or https://") and err.count("\n") == 1


def test_wiki_list_says_when_there_is_none_and_lists_each_with_its_spaces(db, capsys):
    assert main(["wiki", "list"]) == 0
    assert capsys.readouterr().out == "no wiki added; add one with: docwhere wiki add NAME URL\n"
    main(["wiki", "add", "a", BASE])
    main(["wiki", "add", "b", "https://b.example.invalid", "--space", "OPS"])
    capsys.readouterr()
    assert main(["wiki", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [f"a  confluence  {BASE}", "b  confluence  https://b.example.invalid  spaces: OPS"]


def test_wiki_remove_of_an_unknown_name_exits_2(db, capsys):
    main(["wiki", "add", "a", BASE])
    assert main(["wiki", "remove", "ない"]) == 2
    assert "no wiki named 'ない'" in capsys.readouterr().err
    assert main(["wiki", "remove", "a"]) == 0 and "removed a" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["wiki", "search", "パン"], ["wiki", "spaces"], ["wiki", "check"], ["wiki", "show", "12345", "--wiki", "x"]])
def test_commands_needing_a_wiki_say_how_to_add_one(db, capsys, argv):
    assert main(argv) == 2
    assert "no wiki added yet; add one with: docwhere wiki add NAME URL" in capsys.readouterr().err


def test_naming_a_wiki_not_added_is_said(db, capsys):
    main(["wiki", "add", "a", BASE])
    assert main(["wiki", "search", "パン", "--wiki", "b"]) == 2
    assert "no wiki named 'b'; see: docwhere wiki list" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["wiki", "view"], ["wiki", "show", "1"], ["wiki", "open", "1"]])
def test_reading_hits_before_any_wiki_search_says_to_search_first(db, capsys, argv):
    main(["wiki", "add", "a", BASE])
    assert main(argv) == 2
    assert "no wiki search yet; run: docwhere wiki search TERMS" in capsys.readouterr().err


def test_a_broken_last_search_file_is_the_same_as_none(db, capsys):
    main(["wiki", "add", "a", BASE])
    db.with_name("last_wiki.json").write_text("{broken", encoding="utf-8")
    assert main(["wiki", "show", "1"]) == 2
    assert "no wiki search yet" in capsys.readouterr().err


def test_wiki_open_refuses_what_is_not_a_hit_or_an_address(db, capsys, monkeypatch):
    import webbrowser

    monkeypatch.setattr(webbrowser, "open", lambda url: pytest.fail("opened"))
    main(["wiki", "add", "a", BASE])
    assert main(["wiki", "open", "パン"]) == 2
    assert "give a hit number from the last wiki search or a page address" in capsys.readouterr().err


# ---- searching ----------------------------------------------------------------------------------------------


def test_wiki_search_json_has_the_fields_an_agent_cites(db, capsys, monkeypatch):
    server = _serve(monkeypatch, {"/rest/api/content/search": _json_response({"results": [RECIPE]})})
    main(["wiki", "add", "社内", BASE, "--space", "OPS"])
    capsys.readouterr()
    assert main(["wiki", "search", "予熱", "--json"]) == 0
    raw = capsys.readouterr().out
    out = json.loads(raw)
    assert ", " not in raw.split('"hits"')[0]  # compact, as the local search's
    assert out["terms"] == ["予熱"] and "docwhere wiki show N" in out["next"]
    hit = out["hits"][0]
    assert {"n", "wiki", "page_id", "title", "crumb", "space", "url", "snippet", "terms", "updated"} <= set(hit)
    assert hit["n"] == 1 and hit["wiki"] == "社内" and hit["title"] == "パンの焼き方" and hit["crumb"] == "パンの焼き方 > オーブン"
    assert hit["url"] == f"{BASE}/display/OPS/%E3%83%91%E3%83%B3%E3%81%AE%E7%84%BC%E3%81%8D%E6%96%B9#oven"
    assert hit["updated"].startswith("2026-02-01") and "予熱" in hit["snippet"]
    assert server.asked[0][1]["limit"] == 5
    saved = json.loads(db.with_name("last_wiki.json").read_text(encoding="utf-8"))
    assert saved["terms"] == ["予熱"] and saved["hits"][0]["page_id"] == "11"


@pytest.mark.parametrize(("given", "sent"), [("0", 1), ("-3", 1), ("7", 7), ("500", 20)])
def test_the_pages_read_per_wiki_are_kept_between_1_and_20(db, capsys, monkeypatch, given, sent):
    server = _serve(monkeypatch, {"/rest/api/content/search": _json_response({"results": []})})
    main(["wiki", "add", "a", BASE])
    assert main(["wiki", "search", "パン", "-n", given]) == 0
    assert server.asked[0][1]["limit"] == sent


def test_space_on_the_command_line_overrides_the_wikis_spaces(db, capsys, monkeypatch):
    server = _serve(monkeypatch, {"/rest/api/content/search": _json_response({"results": []})})
    main(["wiki", "add", "a", BASE, "--space", "OPS"])
    main(["wiki", "search", "パン", "--space", "DEV", "--all", "--json"])
    assert server.asked[0][1]["cql"].endswith('AND space in ("DEV")')


def test_wiki_search_prints_no_hits_or_each_hit_with_where_it_is(db, capsys, monkeypatch):
    _serve(monkeypatch, {"/rest/api/content/search": _json_response({"results": []})})
    main(["wiki", "add", "社内", BASE])
    capsys.readouterr()
    assert main(["wiki", "search", "パン"]) == 0
    assert capsys.readouterr().out == "no hits\n"
    _serve(monkeypatch, {"/rest/api/content/search": _json_response({"results": [RECIPE]})})
    assert main(["wiki", "search", "強力粉"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == " 1. パンの焼き方 > 生地  [社内 OPS]  2026-02-01"
    assert "強力粉" in lines[1] and lines[2].strip().endswith("#dough")


def test_hits_of_several_wikis_are_numbered_together_best_first(db, capsys, monkeypatch):
    weak = _item("21", "雑記", "<p>パン</p>", space="")
    answers = iter([_json_response({"results": [weak]}), _json_response({"results": [RECIPE]})])
    _serve(monkeypatch, {"/rest/api/content/search": lambda params: next(answers)})
    main(["wiki", "add", "a", BASE])
    main(["wiki", "add", "b", BASE])
    capsys.readouterr()
    out = json.loads((main(["wiki", "search", "パン", "--json"]), capsys.readouterr().out)[1])
    assert [h["n"] for h in out["hits"]] == list(range(1, len(out["hits"]) + 1))
    assert {h["wiki"] for h in out["hits"]} == {"a", "b"}
    scores = [h["score"] for h in out["hits"]]
    assert scores == sorted(scores, reverse=True)


def test_a_wiki_search_error_is_one_line_and_exit_2(db, capsys, monkeypatch):
    _serve(monkeypatch, {"/rest/api/content/search": _html_response("oops", 500)})
    main(["wiki", "add", "a", BASE])
    assert main(["wiki", "search", "パン"]) == 2
    assert capsys.readouterr().err == "docwhere: the wiki's search failed (HTTP 500)\n"


# ---- spaces and check ----------------------------------------------------------------------------------------


def test_wiki_spaces_prints_each_wikis_count_and_keys(db, capsys, monkeypatch):
    _serve(monkeypatch, {"/rest/api/space": _json_response({"results": [{"key": "OPS", "name": "運用"}, {"key": "PAN", "name": "製パン"}]})})
    main(["wiki", "add", "社内", BASE])
    capsys.readouterr()
    assert main(["wiki", "spaces"]) == 0
    assert capsys.readouterr().out.splitlines() == ["# 社内: 2 space(s)", "OPS\t運用", "PAN\t製パン"]


def test_spaces_are_read_page_by_page_until_a_short_page(monkeypatch):
    def page(params):
        start = params["start"]
        count = module.SPACE_PAGE if start < 2 * module.SPACE_PAGE else 3
        return _json_response({"results": [{"key": f"K{start + i}", "name": f"n{start + i}"} for i in range(count)]})

    server = _serve(monkeypatch, {"/rest/api/space": page})
    spaces = Confluence(BASE, []).space_list()
    assert len(spaces) == 2 * module.SPACE_PAGE + 3 and len(server.asked) == 3


def test_without_any_space_list_the_wiki_is_said_to_have_none_readable(monkeypatch):
    _serve(monkeypatch, {"/rest/api/space": _html_response("no", 404), "/spacedirectory/view.action": _html_response("gone", 410)})
    with pytest.raises(WikiError, match=r"no space list .* \(HTTP 410\)"):
        Confluence(BASE, []).space_list()


def test_a_space_directory_behind_a_login_is_refused(monkeypatch):
    _serve(monkeypatch, {"/rest/api/space": _html_response("no", 404),
                         "/spacedirectory/view.action": _html_response("login", 200, url=BASE + "/login.action?x")})
    with pytest.raises(WikiError, match="asks to log in"):
        Confluence(BASE, []).space_list()


def test_wiki_check_fails_on_a_wiki_that_asks_to_log_in(db, capsys, monkeypatch):
    _serve(monkeypatch, {"/": _html_response("", 401)})
    main(["wiki", "add", "a", BASE])
    capsys.readouterr()
    assert main(["wiki", "check", "a"]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "# a (confluence)" and out[1].startswith("FAIL the wiki asks to log in")


def test_wiki_check_without_a_term_suggests_one_and_checks_the_spaces(db, capsys, monkeypatch):
    _serve(monkeypatch, {
        "/": _html_response("<meta name='ajs-version-number' content='7.4.0'>"),
        "/rest/api/space": _json_response({"results": []}),
        "/rest/api/space/OPS": _json_response({"key": "OPS", "name": ""}),
        "/rest/api/space/NONE": _json_response({}, 404),
    })
    main(["wiki", "add", "a", BASE, "--space", "OPS", "--space", "NONE"])
    capsys.readouterr()
    assert main(["wiki", "check"]) == 1
    out = capsys.readouterr().out
    assert f"ok   reached {BASE} (HTTP 200), Confluence 7.4.0" in out
    assert "ok   space OPS: found" in out and "FAIL space NONE: not found (HTTP 404)" in out
    assert "--   add --term WORD to try a search" in out


def test_without_the_rest_api_spaces_cannot_be_checked(monkeypatch):
    _serve(monkeypatch, {"/": _html_response("home", 500), "/rest/api/space": _html_response("no", 404)})
    lines = Confluence(BASE, ["OPS"]).check()
    assert lines[0] == (False, f"reached {BASE} (HTTP 500)")
    assert (None, "space OPS: cannot check without the REST API") in lines


def test_an_english_term_that_finds_nothing_gets_no_japanese_advice(monkeypatch):
    _serve(monkeypatch, {"/": _html_response("home"), "/rest/api/space": _json_response({"results": []}),
                         "/rest/api/content/search": _json_response({"results": []})})
    lines = Confluence(BASE, []).check("bread")
    assert lines[-1] == (False, "search for 'bread': 0 page(s): none")


# ---- the Confluence client ---------------------------------------------------------------------------------


def test_a_search_without_terms_still_makes_a_valid_query():
    assert Confluence(BASE, []).cql(["  "], False) == 'type = page AND (text ~ "")'
    assert Confluence(BASE, []).cql(["a", "b"], False) == 'type = page AND (text ~ "a" OR text ~ "b")'
    assert Confluence(BASE, []).cql([r"C:\パン"], False) == r'type = page AND (text ~ "C:\\パン")'


@pytest.mark.parametrize("answer", [_html_response("<h1>Not Found</h1>", 404), _json_response({"no": "results"}),
                                    _html_response("oops", 501), _html_response("login", 200, url=BASE + "/login.action")])
def test_a_search_the_rest_api_cannot_answer_goes_to_the_site_search(monkeypatch, answer):
    server = _serve(monkeypatch, {"/rest/api/content/search": answer, "/dosearchsite.action": _html_response("")})
    assert Confluence(BASE, ["OPS"]).search(["パン"], True) == []
    path, params = server.asked[-1]
    assert path == "/dosearchsite.action" and params == {"queryString": "パン", "contentType": "page", "where": "OPS"}


def test_the_site_search_joins_terms_and_searches_every_space_when_several_are_set(monkeypatch):
    server = _serve(monkeypatch, {"/dosearchsite.action": _html_response("")})
    Confluence(BASE, ["A", "B"])._site_search(["パン", "米"], True, 5)
    assert server.asked[0][1] == {"queryString": "パン AND 米", "contentType": "page", "where": "conf_all"}


def test_a_site_search_page_that_fails_is_said(monkeypatch):
    _serve(monkeypatch, {"/dosearchsite.action": _html_response("", 500)})
    with pytest.raises(WikiError, match=r"no search this version of docwhere can read \(HTTP 500\)"):
        Confluence(BASE, [])._site_search(["x"], False, 5)


def test_the_site_search_reads_only_page_links_up_to_the_limit_and_in_the_spaces_asked(monkeypatch):
    links = "".join(f"<a href='/pages/viewpage.action?pageId={i}'>p</a>" for i in range(1, 6))
    links += "<a href='/display/OPS/Home'>h</a><a href='/spaces/viewspace.action?key=OPS'>s</a>"
    _serve(monkeypatch, {"/dosearchsite.action": _html_response(links)})
    wiki = Confluence(BASE, ["OPS"])
    read = []

    def page(ref):
        read.append(ref)
        page_id = ref.rsplit("=", 1)[1] if "=" in ref else "0"
        return Page(page_id, "t", ref, space="DEV" if page_id == "2" else "" if page_id == "3" else "OPS")

    monkeypatch.setattr(wiki, "page", page)
    pages = wiki._site_search(["x"], False, 3)
    assert [p.id for p in pages] == ["1", "3", "4"]  # 2 is in another space; a page without one is kept
    assert all(r.startswith(BASE) for r in read)


def test_a_result_behind_a_login_stops_the_site_search(monkeypatch):
    _serve(monkeypatch, {"/dosearchsite.action": _html_response("<a href='/display/OPS/A'>a</a>")})
    wiki = Confluence(BASE, [])

    def page(ref):
        raise WikiError("the wiki asks to log in for this")

    monkeypatch.setattr(wiki, "page", page)
    with pytest.raises(WikiError, match="log in"):
        wiki._site_search(["x"], False, 5)


def test_when_every_result_fails_the_first_failure_is_said(monkeypatch):
    _serve(monkeypatch, {"/dosearchsite.action": _html_response("<a href='/display/OPS/A'>a</a><a href='/display/OPS/B'>b</a>")})
    wiki = Confluence(BASE, [])

    def page(ref):
        raise WikiError(f"page not found on the wiki (HTTP 404): {ref[-1]}")

    monkeypatch.setattr(wiki, "page", page)
    with pytest.raises(WikiError, match="HTTP 404.: A"):
        wiki._site_search(["x"], False, 5)


def test_a_wiki_served_below_a_path_finds_its_pages_by_address(monkeypatch):
    base = BASE + "/confluence"
    server = _serve(monkeypatch, {"/rest/api/content/42": _json_response(_item("42", "米の炊き方", "<p>水加減</p>"))})
    wiki = Confluence(base, [])
    page = wiki.page(base + "/pages/viewpage.action?pageId=42")
    assert page.id == "42" and page.title == "米の炊き方" and server.asked[0][0] == "/rest/api/content/42"
    assert page.url == base + "/display/OPS/米の炊き方".replace("米の炊き方", "%E7%B1%B3%E3%81%AE%E7%82%8A%E3%81%8D%E6%96%B9")


def test_a_page_by_its_display_address_is_read_through_the_rest_api(monkeypatch):
    server = _serve(monkeypatch, {"/rest/api/content": _json_response({"results": [RECIPE]})})
    page = Confluence(BASE, []).page("/display/OPS/%E3%83%91%E3%83%B3+%E5%85%A5%E9%96%80")
    assert page.id == "11"
    assert server.asked[0][1]["spaceKey"] == "OPS" and server.asked[0][1]["title"] == "パン 入門"


def test_a_page_the_rest_api_does_not_give_is_read_from_its_html(monkeypatch):
    html = ("<html><head><title>米の炊き方 - 料理 - Confluence</title><meta name='ajs-space-key' content='COOK'>"
            "</head><body><div id='main-content'><p>水加減</p></div></body></html>")
    _serve(monkeypatch, {"/rest/api/content": _json_response({"results": []}), "/display/COOK/Rice": _html_response(html)})
    page = Confluence(BASE, []).page(BASE + "/display/COOK/Rice?focused=1")
    assert page.title == "米の炊き方" and page.space == "COOK" and page.url == BASE + "/display/COOK/Rice"
    assert page.root == module.ROOT_ID and "水加減" in page.html


def test_a_page_by_id_falls_back_to_its_html_with_the_id_kept(monkeypatch):
    _serve(monkeypatch, {"/rest/api/content/7": _json_response({}, 404), "/pages/viewpage.action": _html_response("<p>本文</p>")})
    page = Confluence(BASE, []).page("7")
    assert page.id == "7" and page.title == "/pages/viewpage.action" and page.url == f"{BASE}/pages/viewpage.action?pageId=7"


def test_a_page_that_is_not_there_is_said_with_its_status(monkeypatch):
    _serve(monkeypatch, {"/display/OPS/X": _html_response("", 404), "/rest/api/content": _json_response({}, 404)})
    with pytest.raises(WikiError, match=r"page not found on the wiki \(HTTP 404\): /display/OPS/X"):
        Confluence(BASE, []).page("/display/OPS/X")


@pytest.mark.parametrize("ref", ["パン", "/pages/other.action", ""])
def test_what_is_neither_a_page_address_nor_an_id_is_refused(ref):
    with pytest.raises(WikiError, match="not a page address or id"):
        Confluence(BASE, []).page(ref)


def test_a_rest_page_without_a_web_address_is_given_its_view_address():
    page = Confluence(BASE, [])._rest_page({"id": 5, "title": "t"})
    assert page.url == f"{BASE}/pages/viewpage.action?pageId=5" and page.space == "" and page.html == ""


# ---- show, view and open ------------------------------------------------------------------------------------


def _searched(db, capsys, monkeypatch, item=RECIPE):
    _serve(monkeypatch, {"/rest/api/content/search": _json_response({"results": [item]}),
                         f"/rest/api/content/{item['id']}": _json_response(item)})
    main(["wiki", "add", "社内", BASE])
    assert main(["wiki", "search", "強力粉", "--json"]) == 0
    capsys.readouterr()


def test_wiki_show_prints_the_hit_and_its_neighbours_marked(db, capsys, monkeypatch):
    _searched(db, capsys, monkeypatch)
    assert main(["wiki", "show", "1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"# パンの焼き方\n# {BASE}/display/OPS/")
    assert "# updated 2026-02-01" in out
    assert "## パンの焼き方 > 生地 ◀ hit  #dough" in out and "## パンの焼き方 > オーブン  #oven" in out


def test_wiki_show_with_a_term_marks_its_sections_and_skips_far_ones(db, capsys, monkeypatch):
    body = "".join(f"<h2 id='s{i}'>工程 {i}</h2><p>{'発酵させる' if i == 1 else '待つ'}</p>" for i in range(6))
    _searched(db, capsys, monkeypatch, _item("31", "長い手順", body))
    assert main(["wiki", "show", "31", "--wiki", "社内", "--term", "発酵", "-C", "0"]) == 0
    out = capsys.readouterr().out
    assert "工程 1 ◀ hit" in out and "工程 4" not in out
    assert main(["wiki", "show", "31", "--wiki", "社内", "--term", "発酵", "--whole"]) == 0
    assert "工程 5" in capsys.readouterr().out


def test_wiki_show_stops_at_its_character_limit(db, capsys, monkeypatch):
    from docwhere.wiki import cli as wiki_cli

    body = "".join(f"<h2>節 {i}</h2><p>{'粉' * 100}</p>" for i in range(5))
    _searched(db, capsys, monkeypatch, _item("41", "大きなページ", body))
    monkeypatch.setattr(wiki_cli, "MAX_WIKI_SHOW_CHARS", 250)
    assert main(["wiki", "show", "41", "--wiki", "社内", "--whole"]) == 0
    out = capsys.readouterr().out
    assert "stopped at 250 characters; the rest is on the page" in out and "節 4" not in out


def test_wiki_show_by_id_needs_a_wiki_named_when_several_are_added(db, capsys, monkeypatch):
    main(["wiki", "add", "a", BASE])
    main(["wiki", "add", "b", BASE])
    assert main(["wiki", "show", "123456"]) == 2
    assert "several wikis are added; say which with --wiki NAME" in capsys.readouterr().err


def test_a_hit_number_not_in_the_last_search_is_said(db, capsys, monkeypatch):
    _searched(db, capsys, monkeypatch)
    assert main(["wiki", "show", "9"]) == 2
    assert "no hit 9 in the last wiki search" in capsys.readouterr().err


def test_wiki_open_opens_a_hit_or_an_address_of_an_added_wiki(db, capsys, monkeypatch):
    import webbrowser

    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    _searched(db, capsys, monkeypatch)
    assert main(["wiki", "open", "1"]) == 0
    assert main(["wiki", "open", BASE.upper().replace("HTTP", "http") + "/display/X"]) == 0  # the host's case does not matter
    assert main(["wiki", "open", "https://wiki.example.invalid/x"]) == 2  # another scheme is another site
    assert len(opened) == 2 and opened[0].endswith("#dough")
    assert capsys.readouterr().out.splitlines()[0] == f"opened {opened[0]}"


def test_wiki_view_reads_each_page_shown_once_and_only_the_hits_asked(db, capsys, monkeypatch):
    _searched(db, capsys, monkeypatch)
    server = _serve(monkeypatch, {"/rest/api/content/11": _json_response(RECIPE)})
    assert main(["wiki", "view", "--no-open", "1", "--title", "強力粉は何g？"]) == 0
    page = Path(capsys.readouterr().out.strip())
    assert page.is_file() and "強力粉は何g？" in page.read_text(encoding="utf-8")
    assert [p for p, _ in server.asked] == ["/rest/api/content/11"]
    assert main(["wiki", "view", "--no-open", "5"]) == 0  # no such hit: an empty page, nothing read
    assert len(server.asked) == 1


# ---- HTTP ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("type_", "body", "text"), [
    ("text/html; charset=shift_jis", "パン".encode("shift_jis"), "パン"),
    ("text/html; charset=\"\"; x", "パン".encode(), "パン"),
    ("text/html; charset=no-such-codec", "パン".encode(), "パン"),
    ("text/html", b"\xff\xfe", "\ufffd\ufffd"),
])
def test_a_response_is_decoded_by_its_charset_falling_back_to_utf8(type_, body, text):
    assert Response(200, BASE, body, type_).text() == text


def test_a_response_that_is_not_json_reads_as_none():
    assert Response(200, BASE, b"<html>", "text/html").json() is None
    assert Response(200, BASE, b'{"a": 1}', "application/json").json() == {"a": 1}


class FakeHTTP(io.BytesIO):
    def __init__(self, body=b"", status=200, url=BASE, type_="text/html"):
        super().__init__(body)
        self.status, self._url, self.headers = status, url, {"Content-Type": type_}

    def geturl(self):
        return self._url


def _opener(monkeypatch, answer):
    built = []

    class Opener:
        def open(self, request, timeout):
            built.append((request.full_url, request.get_header("Accept"), timeout))
            if isinstance(answer, BaseException):
                raise answer
            return answer

    def build_opener(*handlers):
        built.append(handlers)
        return Opener()

    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    monkeypatch.setattr(net, "_check_reachable", lambda url: None)
    return built


def test_get_sends_the_query_and_returns_the_answer(monkeypatch):
    built = _opener(monkeypatch, FakeHTTP(b"ok", url=BASE + "/x?q=%E3%83%91%E3%83%B3"))
    r = net.get(BASE, "/x", {"q": "パン"})
    assert (r.status, r.body, r.type, r.url) == (200, b"ok", "text/html", BASE + "/x?q=%E3%83%91%E3%83%B3")
    assert isinstance(built[0][0], net._SameOrigin) and built[0][0].allowed == BASE
    assert built[1] == (BASE + "/x?q=%E3%83%91%E3%83%B3", "application/json, text/html;q=0.9", net.TIMEOUT)


def test_an_http_error_is_returned_not_raised(monkeypatch):
    error = urllib.error.HTTPError(BASE + "/rest", 404, "Not Found", {"Content-Type": "text/html"}, io.BytesIO(b"nf"))
    _opener(monkeypatch, error)
    r = net.get(BASE, "/rest")
    assert (r.status, r.body, r.type) == (404, b"nf", "text/html")


def test_an_unreachable_server_is_a_wiki_error(monkeypatch):
    _opener(monkeypatch, urllib.error.URLError("timed out"))
    with pytest.raises(WikiError, match=f"cannot reach the wiki at {BASE}: timed out"):
        net.get(BASE, "/")


def test_a_path_that_leaves_the_wiki_is_refused_before_any_request(monkeypatch):
    built = _opener(monkeypatch, FakeHTTP())
    with pytest.raises(WikiError, match="not a page of the wiki"):
        net.get(BASE, "@elsewhere.invalid/x")
    assert built == []


def test_a_response_too_large_is_not_read(monkeypatch):
    monkeypatch.setattr(net, "MAX_RESPONSE", 4)
    _opener(monkeypatch, FakeHTTP(b"12345"))
    with pytest.raises(WikiError, match="sent more than"):
        net.get(BASE, "/")
    _opener(monkeypatch, FakeHTTP(b"1234"))
    assert net.get(BASE, "/").body == b"1234"


def test_a_redirect_is_followed_only_within_the_wiki():
    handler = net._SameOrigin(BASE)
    request = urllib.request.Request(BASE + "/a")
    followed = handler.redirect_request(request, None, 302, "Found", {}, BASE + "/b")
    assert followed.full_url == BASE + "/b"
    with pytest.raises(WikiError, match="redirected to another site"):
        handler.redirect_request(request, None, 302, "Found", {}, "http://elsewhere.invalid/\x1b[2Jx")


def test_reaching_the_server_is_tried_once_per_wiki_with_a_short_timeout(monkeypatch):
    tried = []

    def connect(address, timeout):
        tried.append((address, timeout))
        return types.SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(net, "_reachable", set())
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(socket, "create_connection", connect)
    net._check_reachable("https://secure.example.invalid/x")
    net._check_reachable("https://secure.example.invalid/y")
    net._check_reachable("http://plain.example.invalid:8090/")
    assert tried == [(("secure.example.invalid", 443), net.REACH_TIMEOUT), (("plain.example.invalid", 8090), net.REACH_TIMEOUT)]


def test_an_unreachable_server_is_said_at_once(monkeypatch):
    def refuse(address, timeout):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(net, "_reachable", set())
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(socket, "create_connection", refuse)
    with pytest.raises(WikiError, match=r"cannot reach the wiki at http://wiki.example.invalid \(is this PC on its network\?\)"):
        net._check_reachable(BASE + "/")
    assert net._reachable == set()


def test_behind_a_proxy_the_server_is_not_tried_directly(monkeypatch):
    monkeypatch.setattr(net, "_reachable", set())
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": "http://proxy.invalid:8080"})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    net._check_reachable(BASE)  # the autouse guard would fail a direct connection

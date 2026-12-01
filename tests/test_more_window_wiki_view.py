"""The reading page for wiki hits: quotes found whole, in part or not at all, and pages that
could not be read."""

from __future__ import annotations

import re

from docwhere.viewer import STATIC_CSP
from docwhere.wiki.core import Page
from docwhere.wiki.hits import hits
from docwhere.wiki.view import build_wiki_html

HTML = ('<h1 id="mat">材料</h1><p>強力粉と水を混ぜる。</p><p>塩をひとつまみ加える。</p>'
        '<h2 id="bake">焼成</h2><p>200度で25分焼く。</p><p>焼き上がったら型から出す。</p>')


def _page(page_id: str = "1", title: str = "食パンの作り方", html: str = HTML, **extra) -> Page:
    return Page(page_id, title, f"https://wiki.example.com/pages/{page_id}", extra.get("space", "BAKE"),
                extra.get("updated", "2026-03-04T10:00:00Z"), html)


def _build(pages: list[Page], terms: list[str], **options) -> tuple[str, list[dict]]:
    found = [h.to_dict() for h in hits("社内", pages, terms)]
    return build_wiki_html(found, {("社内", p.id): p for p in pages}, terms, **options), found


def _answer(page: str) -> str:
    return page.split('id="answer"', 1)[1].split('<h2 class="region">', 1)[0] if 'id="answer"' in page else ""


def test_a_quote_found_whole_is_framed_with_its_section_and_a_citation(tmp_path):
    page, _ = _build([_page()], ["焼く"], quotes=["200度で25分焼く。"], answer="25 分")
    answer = _answer(page)
    assert "200度で25分焼く。" in answer and 'data-cite="「200度で25分焼く。」（社内 wiki「食パンの作り方」、材料 &gt; 焼成）"' in answer
    assert 'data-open-url="https://wiki.example.com/pages/1#bake"' in answer  # opened at the section
    assert "途中まで一致" not in page and "見つかりません" not in page


def test_a_quote_that_goes_on_otherwise_is_shown_beside_the_page_text_and_not_as_evidence():
    page, _ = _build([_page()], ["焼く"], quotes=["強力粉と水を混ぜる。塩をひとつまみ加える。そのあと一晩冷凍する。"],
                     answer="冷凍する")
    assert "途中まで一致" in page
    # copied, it says it departs from the page
    assert 'data-cite="「強力粉と水を混ぜる。塩をひとつまみ加える。そのあと一晩冷凍する。」（社内 wiki「食パンの作り方」' in _answer(page)
    assert "資料の文と途中まで一致）" in _answer(page)
    assert "一晩冷凍する" in _answer(page)


def test_a_quote_on_no_page_read_is_said_to_be_missing_in_the_answer_and_the_list():
    page, _ = _build([_page()], ["焼く"], quotes=["ライ麦を使う"])
    assert "読んだページの中で位置を特定できませんでした" in page
    rail = page.split('class="rail"', 1)[1]
    assert "見つかりません" in rail and "ライ麦を使う" in rail


def test_without_quotes_or_a_second_page_there_is_no_side_list():
    page, _ = _build([_page()], ["焼く"])
    assert 'class="rail"' not in page and 'id="answer"' not in page


def test_several_pages_are_listed_on_the_side():
    page, found = _build([_page(), _page("2", "バゲットの作り方", '<h1 id="b">焼成</h1><p>230度で焼く。</p>')], ["焼く"])
    rail = page.split('class="rail"', 1)[1]
    assert "ページ 2 件" in rail and all(f'href="#hit{h["n"]}"' in rail for h in found)


def test_no_hits_say_so():
    page = build_wiki_html([], {}, ["焼く"])
    assert "一致するページはありませんでした" in page


def test_a_hit_whose_page_could_not_be_read_says_so():
    found = [h.to_dict() for h in hits("社内", [_page()], ["焼く"])]
    page = build_wiki_html(found, {}, ["焼く"], quotes=["200度で25分焼く。"])
    assert "このページを読めませんでした" in page and "読んだページの中で位置を特定できませんでした" in page


def test_the_page_facts_name_the_space_and_the_day_it_was_updated():
    page, _ = _build([_page()], ["焼く"])
    assert "スペース BAKE" in page and "更新 2026-03-04" in page and "T10:00" not in page
    bare, _ = _build([_page(space="", updated="")], ["焼く"])
    assert "スペース" not in bare and "更新" not in bare


def test_text_from_the_wiki_and_the_quote_cannot_add_markup():
    evil = '<h1 id="x">手順</h1><p>&lt;img src=x onerror=alert(1)&gt; 生地を焼く。</p>'
    page, _ = _build([_page(html=evil)], ["焼く"], quotes=["<script>alert(1)</script>"],
                     title='<b onmouseover="x">質問</b>')
    assert "<script>alert(1)" not in page and "<img src=x" not in page and '<b onmouseover' not in page
    assert STATIC_CSP in page


def test_a_hit_whose_line_is_no_longer_on_the_page_falls_back_to_its_section():
    found = [h.to_dict() for h in hits("社内", [_page()], ["焼く"])]
    found[0]["anchor"]["text"] = "a line the page no longer holds"
    page = build_wiki_html(found, {("社内", "1"): _page()}, ["焼く"])
    own = re.search(r'<section class="own" id="w1-s(\d+)"><h3>([^<]*)</h3>', page)
    assert own and own.group(2) == "食パンの作り方 &gt; 材料 &gt; 焼成"


def test_the_address_shown_is_readable_and_the_link_stays_encoded():
    page = _page(page_id="3", html='<h1 id="発酵">発酵</h1><p>40分おく。</p>')
    page.url = "https://wiki.example.com/display/BAKE/%E7%99%BA%E9%85%B5"
    html, _ = _build([page], ["おく"])
    assert "https://wiki.example.com/display/BAKE/発酵" in html  # shown for copying as people read it
    assert 'href="https://wiki.example.com/display/BAKE/%E7%99%BA%E9%85%B5#%E7%99%BA%E9%85%B5"' in html


def test_notes_turn_the_quotes_into_steps_in_their_order():
    steps = [("quote", "強力粉と水を混ぜる。", "まず生地を作る"), ("figure", "p.1#1", "図は使わない"),
             ("quote", "200度で25分焼く。", "最後に焼く")]
    page, _ = _build([_page()], ["焼く"], steps=steps, answer="混ぜて焼く")
    answer = _answer(page)
    assert answer.index("まず生地を作る") < answer.index("最後に焼く") and "図は使わない" not in page

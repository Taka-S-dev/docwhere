"""What a typed query means, how width and wording variants meet, and that the order of the hits
is the same every time."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from docwhere.index import Index
from docwhere.search import (
    PatternError,
    compile_patterns,
    expand_variants,
    load_variant_groups,
    location_label,
    pages_label,
    parse_query,
    required_literal,
    search,
    search_names,
    section_hit,
    suggest_parts,
    term_groups,
)

FILES = {
    "bread/食パン.md": "# 食パンの焼き方\nオーブンを220度に予熱する。\n強力粉 250g と水を混ぜる。\n",
    "bread/バゲット.md": "# バゲット\nクープを入れて焼く。\nサーバーに保存した写真を参照。\n",
    "cake/スポンジ.md": "# スポンジケーキ\n卵を泡立てる。\nオーブン 180度。\nタイムアウト設定: 30秒\n",
    "cake/old/スポンジ_旧版.md": "# スポンジケーキ\n卵を泡立てる (古い手順)。\n",
    "notes/memo.txt": "ｵｰﾌﾞﾝ の掃除は月に一度。\nWi‐Fi の設定は管理者へ。\n400〜499 番は予約済み。\n",
    "notes/prices.csv": "品名,価格\nあんパン,150\nメロンパン,180\n",
    "notes/codes.txt": "E1001 温度センサー異常\nE2002 扉が開いている\nW300 予熱中\n",
}


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    root = tmp_path_factory.mktemp("shop") / "店 の 資料"
    for rel, text in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    index = Index(root.parent / "index" / "index.db")
    index.sync(root, workers=1)
    yield root, index
    index.close()


def _names(hits) -> list[str]:
    return [Path(h.path).name for h in hits]


# ---- the query typed in a box --------------------------------------------------------------------

@pytest.mark.parametrize("typed, terms, exclude", [
    ("", [], []),
    ("   ", [], []),
    ("オーブン 予熱", ["オーブン", "予熱"], []),
    ('"強力粉 250g" 水', ["強力粉 250g", "水"], []),
    ("ケーキ -旧版", ["ケーキ"], ["旧版"]),
    ('ケーキ -"古い 手順"', ["ケーキ"], ["古い 手順"]),
    ("- 単独", ["-", "単独"], []),  # a minus alone is a word, not an exclusion
    ('"" ""', [], []),
    ('"  spaced  "', ["spaced"], []),
    ('"unclosed phrase', ['"unclosed', "phrase"], []),
    ("a OR b", ["a", "OR", "b"], []),  # no operators: OR is a word like any other
    ("--force", [], ["-force"]),
    ("tab\tand\nnewline", ["tab", "and", "newline"], []),
])
def test_a_typed_query_splits_into_words_phrases_and_left_out_words(typed, terms, exclude):
    assert parse_query(typed) == (terms, exclude)


# ---- regular expressions -------------------------------------------------------------------------

@pytest.mark.parametrize("pattern", ["(unclosed", "[a-", "*start", "a{2,1}", "(?P<x>a)(?P<x>b)"])
def test_a_pattern_that_does_not_compile_is_refused_with_the_pattern_named(pattern):
    with pytest.raises(PatternError, match="not a valid regular expression") as raised:
        compile_patterns([pattern])
    assert pattern in str(raised.value)


def test_a_pattern_is_folded_like_the_text_and_ignores_case():
    [compiled] = compile_patterns(["ＥＲＲＯＲ\\d+"])
    assert compiled.search("error42") and compiled.search("Error7")


@pytest.mark.parametrize("pattern, literal", [
    ("timeout", "timeout"),
    (r"E\d{4}", "E"),
    (r"config\.yaml", "config.yaml"),
    ("colou?r", "colo"),
    ("ab*c", "a"),
    ("abc{2}def", "def"),
    ("(foo|bar)baz", ""),  # alternatives anywhere: nothing is relied on
    ("foo|bar", ""),
    (r"foo\|bar", "foo|bar"),
    ("[abc]def", "def"),
    (r"x[\]]yz", "yz"),
    ("^start.end$", "start"),
    ("a+bcd", "bcd"),
    ("", ""),
])
def test_the_plain_run_every_match_must_contain_is_found(pattern, literal):
    assert required_literal(pattern) == literal


def test_a_regular_expression_search_with_a_bad_pattern_raises_before_anything_runs(shop):
    root, index = shop
    with pytest.raises(PatternError):
        search(index, [root], ["(E"], regex=True)


def test_an_empty_pattern_list_finds_nothing(shop):
    root, index = shop
    assert search(index, [root], ["", ""], regex=True) == []


def test_a_short_pattern_looks_through_every_section_and_requires_all_when_asked(shop):
    root, index = shop
    hits = search(index, [root], [r"E\d+", r"W\d+"], regex=True, require_all=True)
    assert _names(hits) == ["codes.txt"]
    assert {"E1001", "W300"} <= set(hits[0].terms)


def test_a_regular_expression_respects_exclusions_and_extensions(shop):
    root, index = shop
    assert search(index, [root], ["オーブン"], regex=True, exts=["csv"]) == []
    hits = search(index, [root], ["卵を泡立てる"], regex=True, exclude=["旧版"])
    assert _names(hits) == ["スポンジ.md"]


# ---- folding and short terms --------------------------------------------------------------------

def test_half_width_katakana_in_a_file_is_found_by_full_width_and_back(shop):
    root, index = shop
    full = _names(search(index, [root], ["オーブン"], limit=20))
    half = _names(search(index, [root], ["ｵｰﾌﾞﾝ"], limit=20))
    assert "memo.txt" in full and full == half


def test_typed_dashes_and_wave_dashes_find_the_printed_ones(shop):
    root, index = shop
    assert _names(search(index, [root], ["Wi-Fi"])) == ["memo.txt"]
    assert _names(search(index, [root], ["400~499"])) == ["memo.txt"]
    assert _names(search(index, [root], ["４００〜４９９"])) == ["memo.txt"]


def test_one_and_two_letter_terms_are_found_without_the_trigram_index(shop):
    root, index = shop
    assert "スポンジ.md" in _names(search(index, [root], ["卵"], limit=20))
    assert "prices.csv" in _names(search(index, [root], ["15"], limit=20))
    assert search(index, [root], ["%"]) == []  # a LIKE wildcard is a character like any other
    assert search(index, [root], ["_"]) == []


def test_terms_that_fold_to_nothing_find_nothing(shop):
    root, index = shop
    assert search(index, [root], ["  ", "​"]) == []


def test_a_term_with_a_double_quote_is_matched_as_written(shop):
    root, index = shop
    assert search(index, [root], ['say "hi" there']) == []


# ---- wordings of one thing -----------------------------------------------------------------------

def test_a_katakana_word_finds_its_spelling_with_and_without_the_long_vowel():
    assert expand_variants(["サーバ"]) == ["サーバー"]
    assert expand_variants(["サーバー"]) == ["サーバ"]
    assert expand_variants(["ケーキ"]) == []  # キ is not an ending that drops its ー
    assert expand_variants(["ﾕｰｻﾞ"]) == ["ユーザー"]  # half-width typed, folded first


def test_a_built_in_or_own_group_brings_its_other_members_once():
    assert expand_variants(["既定値", "default"]) == ["デフォルト", "初期値"]
    assert expand_variants(["発酵"], [("発酵", "醗酵", "ferment")]) == ["醗酵", "ferment"]
    assert expand_variants(["CONFIG"]) == ["設定", "コンフィグ"]


def test_the_users_own_wordings_are_read_from_their_file(tmp_path):
    path = tmp_path / "synonyms.csv"
    path.write_bytes("﻿# 自分の言い換え\n発酵, 醗酵 ,ferment\nひとつだけ\n\n ＡＢＣ,abc\n".encode("utf-8"))
    assert load_variant_groups(path) == [("発酵", "醗酵", "ferment"), ("ABC", "abc")]


def test_a_missing_or_unreadable_wordings_file_gives_no_groups(tmp_path):
    assert load_variant_groups(tmp_path / "none.csv") == []
    (tmp_path / "bad.csv").write_bytes(b"\xff\xfe\x00broken")
    assert load_variant_groups(tmp_path / "bad.csv") == []


def test_wordings_of_one_thing_share_a_group_and_other_words_do_not():
    groups = term_groups(["既定値", "デフォルト", "サーバ", "サーバー", "卵"])
    assert groups[0] == groups[1] and groups[2] == groups[3]
    assert len(set(groups)) == 3
    assert term_groups(["粉", "粉"]) == [0, 0]
    assert term_groups(["発酵", "醗酵"], [("醗酵", "発酵")]) == [0, 0]


def test_an_own_wording_finds_the_document_that_uses_it(shop):
    root, index = shop
    hits = search(index, [root], ["サーバ", *expand_variants(["サーバ"])], must=["サーバ"])
    assert _names(hits) == ["バゲット.md"]


# ---- scope and exclusions ------------------------------------------------------------------------

def test_a_word_left_out_by_minus_drops_the_older_copy_by_its_folder_name(shop):
    root, index = shop
    both = _names(search(index, [root], ["泡立てる"], limit=20))
    assert sorted(both) == ["スポンジ.md", "スポンジ_旧版.md"]
    assert _names(search(index, [root], ["泡立てる"], exclude=["old"])) == ["スポンジ.md"]
    assert _names(search(index, [root], ["泡立てる"], exclude=["ＯＬＤ"])) == ["スポンジ.md"]


def test_an_exclusion_word_with_like_wildcards_is_taken_literally(shop):
    root, index = shop
    assert len(search(index, [root], ["泡立てる"], exclude=["%"], limit=20)) == 2
    assert len(search(index, [root], ["泡立てる"], exclude=["_"], limit=20)) == 1  # the 旧版 file's name has one


def test_a_search_can_be_scoped_to_one_file_or_one_subfolder(shop):
    root, index = shop
    assert _names(search(index, [root / "cake"], ["オーブン"], limit=20)) == ["スポンジ.md"]
    assert _names(search(index, [root / "bread" / "食パン.md"], ["オーブン"])) == ["食パン.md"]
    assert search(index, [root / "nowhere"], ["オーブン"]) == []


def test_extensions_are_given_with_or_without_the_dot_in_any_case(shop):
    root, index = shop
    assert _names(search(index, [root], ["パン"], exts=[".CSV"])) == ["prices.csv"]
    assert _names(search(index, [root], ["パン"], exts=["csv"])) == ["prices.csv"]


# ---- the order of the hits -----------------------------------------------------------------------

def test_the_same_search_gives_the_same_hits_in_the_same_order_every_time(shop):
    root, index = shop
    runs = [[(h.path, h.chunk_id, h.score) for h in search(index, [root], ["オーブン", "度"], limit=20)]
            for _ in range(5)]
    assert all(run == runs[0] for run in runs) and runs[0]


def test_the_order_of_the_terms_does_not_change_the_order_of_the_hits(shop):
    root, index = shop
    a = [h.chunk_id for h in search(index, [root], ["オーブン", "予熱"], limit=20)]
    b = [h.chunk_id for h in search(index, [root], ["予熱", "オーブン"], limit=20)]
    assert a == b


def test_a_term_repeated_or_written_twice_in_other_widths_counts_once(shop):
    root, index = shop
    once = [(h.chunk_id, h.score) for h in search(index, [root], ["オーブン"], limit=20)]
    twice = [(h.chunk_id, h.score) for h in search(index, [root], ["オーブン", "ｵｰﾌﾞﾝ", "オーブン"], limit=20)]
    assert once == twice


def test_hits_are_numbered_from_one_and_limited(shop):
    root, index = shop
    hits = search(index, [root], ["パン"], limit=2, per_file=1)
    assert [h.n for h in hits] == [1, 2]


# ---- file names, parts of terms, section hits, labels --------------------------------------------

def test_file_names_are_found_by_word_and_by_pattern_and_shorter_names_first(shop):
    root, index = shop
    assert _names(search_names(index, [root], ["スポンジ"])) == ["スポンジ.md", "スポンジ_旧版.md"]
    assert _names(search_names(index, [root], ["cake", "旧版"])) == ["スポンジ_旧版.md"]  # a folder word counts
    assert _names(search_names(index, [root], ["スポンジ"], exclude=["old"])) == ["スポンジ.md"]
    assert _names(search_names(index, [root], [r"^memo\.txt$"], regex=True)) == ["memo.txt"]
    assert search_names(index, [root], []) == []


def test_a_file_name_search_lists_a_file_not_read_yet(shop, tmp_path):
    root, index = shop
    unread = str(root / "notes" / "新しいメモ.txt")
    [hit] = search_names(index, [root], ["新しい"], unread=[(unread, 1_700_000_000 * 10**9)])
    assert hit.snippet.endswith("(not read yet)") and hit.chunk_id == 0


def test_the_parts_of_a_term_found_nowhere_are_suggested(shop):
    root, index = shop
    [part] = suggest_parts(index, [root], ["オーブンレンジ"])
    assert part["term"] == "オーブンレンジ" and part["part"] == "オーブン" and part["sections"] >= 2
    assert suggest_parts(index, [root], ["オーブン", "ab"]) == []  # found, or too short to split


def test_a_section_named_by_its_id_is_a_hit_with_its_heading_as_the_term(shop):
    root, index = shop
    [first] = search(index, [root], ["クープ"])
    [row] = index.chunk_with_neighbors(first.chunk_id)
    hit = section_hit(row, [], 7)
    assert hit.n == 7 and hit.terms == ["バゲット"] and hit.location.startswith("L")
    gone = dict(row)
    gone["path"] = str(root / "missing.md")
    assert section_hit(gone, ["クープ"], 1).modified == ""


@pytest.mark.parametrize("anchor, label", [
    ({"page": 4}, "p.4"),
    ({"slide": 2}, "slide 2"),
    ({"sheet": "在庫", "cell": "B7"}, "在庫!B7"),
    ({"sheet": "在庫", "row": 3, "cols": ["A", "D"]}, "在庫!A3:D3"),
    ({"line": 12}, "L12"),
    ({"fragment": "top"}, ""),
    ({}, ""),
])
def test_every_kind_of_place_has_its_label(anchor, label):
    assert location_label(anchor) == label


def test_pages_are_runs_and_a_part_without_a_page_gives_no_label():
    assert pages_label([{"location": f"p.{n}"} for n in (9, 3, 4, 5, 11)]) == "p.3-5, p.9, p.11"
    assert pages_label([{"location": "p.2"}, {"location": "L4"}]) == ""
    assert pages_label([]) == ""


def test_a_spreadsheet_hit_names_the_cell_and_its_header(tmp_path):
    from openpyxl import Workbook

    root = tmp_path / "xl"
    root.mkdir()
    wb = Workbook()
    ws = wb.active
    ws.title = "価格"
    ws.append(["品名", "価格", "備考"])
    ws.append(["クロワッサン", 220, "バター多め"])
    wb.save(root / "p.xlsx")
    index = Index(tmp_path / "index.db")
    try:
        index.sync(root, workers=1)
        [hit] = search(index, [root], ["バター"])
        assert hit.location == "価格!C2"
        assert hit.snippet == "品名: クロワッサン / 価格: 220 / 備考: バター多め"
    finally:
        index.close()


def test_a_search_over_a_folder_never_indexed_finds_nothing(tmp_path):
    index = Index(tmp_path / "index.db")
    try:
        assert search(index, [tmp_path], ["anything"]) == []
        assert search_names(index, [tmp_path], ["anything"]) == []
    finally:
        index.close()
    assert os.path.exists(tmp_path / "index.db")

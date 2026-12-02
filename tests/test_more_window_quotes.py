"""How a quote is held against the document: widths, case, marks, line wraps, length, and where
a quote that only starts as the document does parts from it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from docwhere import viewer
from docwhere.index import Index
from docwhere.viewer import (
    PARTIAL_MIN_CHARS,
    _like,
    _start_of,
    divergence,
    is_row,
    quote_in,
    quote_match,
    quote_probe,
    shared_start,
)

DOUGH = "強力粉と水と塩を量っておき、ボウルに入れて混ぜ合わせる。"


# ---- whole quotes -----------------------------------------------------------------------------


@pytest.mark.parametrize("quote, body", [
    ("ＣＯＮＦＩＧ　１２３で設定する", "config 123 で設定する"),  # full-width letters, digits and space
    ("config 123 で設定する", "ＣＯＮＦＩＧ１２３で設定する"),
    ("ｶﾞｽｵｰﾌﾞﾝ", "ガスオーブン"),  # half-width katakana with a voiced mark
    ("焼成は10〜20分", "焼成は10～20分"),  # wave dash against full-width tilde
    ("温度は−5度", "温度は-5度"),  # minus sign against hyphen
    ("強力粉を 250g 入れる", "強力粉を\n250g\t入れる"),  # wrapped and spaced otherwise
    ("BREAD", "bread"),
    ("①", "1"),  # NFKC folds circled numbers too
])
def test_a_quote_is_held_whatever_width_case_marks_or_wrapping_either_uses(quote, body):
    assert quote_match(quote, body)[0] == "exact" and quote_in(quote, body)


def test_a_quote_of_punctuation_only_is_held_only_where_that_punctuation_stands():
    assert quote_match("。。。", "待つ。。。焼く")[0] == "exact"
    assert quote_match("！？", "焼けた？！")[0] == ""
    assert quote_match("……", "焼く。")[0] == ""


def test_a_very_long_quote_is_held_whole_or_found_to_depart():
    body = (DOUGH * 200) + "最後に焼く。"
    assert quote_match(DOUGH * 200, body) == ("exact", len(DOUGH) * 200)
    state, shared = quote_match(DOUGH * 200 + "そして冷凍する。", body)
    assert state == "partial" and shared == len(DOUGH) * 200


def test_a_quote_longer_than_the_whole_section_shares_only_what_the_section_holds():
    assert quote_match(DOUGH + "パンを焼く" * 500, DOUGH) == ("partial", len(DOUGH))


def test_a_shared_start_shorter_than_the_threshold_is_chance_not_a_partial_match():
    start = "あいうえおかきくけこさしすせそ"
    body = start + "たちつてと"
    just_enough = start[:PARTIAL_MIN_CHARS] + "ABC"
    one_short = start[:PARTIAL_MIN_CHARS - 1] + "ABC"
    assert quote_match(just_enough, body) == ("partial", PARTIAL_MIN_CHARS)
    assert quote_match(one_short, body)[0] == ""


def test_a_short_quote_not_in_the_text_is_simply_missing():
    assert quote_match("ライ麦", "強力粉と水") == ("", 0)


def test_a_table_row_is_held_by_its_cells_in_any_order_of_layout():
    row = "材料: 強力粉 / 分量: 250g"
    assert is_row(row) and quote_match(row, "強力粉\t250g\n塩\t5g")[0] == "exact"
    assert quote_match(row, "強力粉\t300g") == ("", 0)  # a row has no start to share
    assert not is_row("比率は 1 / 2 にする") and not is_row("時間: 30分")


@pytest.mark.parametrize("quote, probe", [
    ("材料: 強力粉 / 分量: 250g", "強力粉"),
    ("あ" * 100, "あ" * viewer.QUOTE_PROBE_CHARS),
    ("短い", "短い"),
])
def test_the_index_is_asked_for_the_start_of_a_quote_or_the_first_cell_of_a_row(quote, probe):
    assert quote_probe(quote) == probe


# ---- where a quote departs --------------------------------------------------------------------


def test_a_word_changed_in_the_middle_is_shown_as_that_word():
    quote = "生地を一次発酵させて30分休ませてから成形する"
    text = "生地を一次発酵させて40分休ませてから成形する。"
    parts = divergence(quote, text)
    assert parts["quote"] == ("生地を一次発酵させて", "3", "0分休ませてから成形する")
    assert parts["text"][:2] == ("生地を一次発酵させて", "4")


def test_an_invented_ending_is_shown_as_the_ending():
    quote = "オーブンを200度に予熱しておき、天板ごと冷凍する"
    text = "オーブンを200度に予熱しておき、"
    parts = divergence(quote, text)
    assert parts["quote"][0] == text and "".join(parts["quote"]) == quote
    assert parts["text"] == (text, "", "")


def test_spaces_and_line_breaks_in_the_parts_shown_are_one_space():
    parts = divergence("強力粉と   水を混ぜて寝かせる", "強力粉と\n\n水を混ぜて焼く")
    assert parts["text"][0] == "強力粉と 水を混ぜて" and parts["quote"][0] == "強力粉と 水を混ぜて"


def test_there_is_no_departure_when_the_text_holds_all_or_none_of_the_quote():
    assert divergence("水を混ぜる", "粉と水を混ぜる。") is None
    assert divergence("ライ麦", "強力粉と水") is None


def test_the_document_text_shown_beside_a_departing_quote_is_bounded():
    text = "強力粉と水を混ぜる" + "。生地をこねる" * 200
    parts = divergence("強力粉と水を混ぜてから焼く", text)
    assert len("".join(parts["text"])) <= viewer.PARTIAL_SHOWN_CHARS + 1


def test_the_start_of_a_quote_is_given_back_in_its_own_letters():
    assert _start_of("ＡＢＣ　ｄｅｆ", 4) == "ＡＢＣ　ｄ"  # four folded letters, the space between kept
    assert _start_of("強力粉 と水", 3) == "強力粉"
    assert _start_of("強力粉", 0) == "" and _start_of("", 3) == ""
    assert _start_of("強力粉", 99) == "強力粉"


def test_the_shared_start_is_the_longest_run_from_the_beginning():
    assert shared_start("abcdef", "xxabcdzz") == 4
    assert shared_start("abc", "abc") == 3
    assert shared_start("abc", "zzz") == 0
    assert shared_start("", "abc") == 0


# ---- asking the index -------------------------------------------------------------------------


def test_a_like_pattern_takes_wildcards_in_the_quote_literally_and_either_look_alike():
    assert _like("100%_全粒粉") == "%100\\%\\_全粒粉%"
    assert _like("a\\b") == "%a\\\\b%"
    assert _like("10〜20") == "%10_20%" and _like("10~20") == "%10_20%"


@pytest.fixture
def recipes(tmp_path):
    folder = tmp_path / "recipes"
    folder.mkdir()
    (folder / "食パン.md").write_text(
        "# 材料\n" + DOUGH + "\n\n"
        "# こね\n生地がなめらかになるまで十分にこねる。\n全粒粉を100%使うと重くなる。\n\n"
        "# 焼成\nÄPFELKUCHEN wird bei 180 Grad gebacken.\n"
        "オーブンを200度に予熱し、\n天板を入れて25分焼く。\n",
        encoding="utf-8")
    (folder / "別の店.md").write_text("# 別\n全粒粉を100X使うと重くなる。\n全粒粉を100%使うと重くなる。\n", encoding="utf-8")
    index = Index(tmp_path / "index" / "index.db")
    index.sync(folder, workers=1)
    yield index, folder
    index.close()


def _file_id(index: Index, path: Path) -> int:
    return index.db.execute("SELECT id FROM files WHERE path = ?", (str(path),)).fetchone()["id"]


def test_a_quote_running_from_one_section_into_the_next_is_found_only_partly(recipes):
    index, folder = recipes
    quote = "ボウルに入れて混ぜ合わせる。生地がなめらかになるまで十分にこねる。"
    found = viewer.quote_in_file(index, _file_id(index, folder / "食パン.md"), quote)
    assert [(row["title"], state, shared) for row, state, shared, _ in found] == [("材料", "partial", len("ボウルに入れて混ぜ合わせる。"))]


def test_a_quote_with_a_percent_sign_matches_the_percent_sign_only(recipes):
    index, folder = recipes
    found = viewer.quote_in_file(index, _file_id(index, folder / "別の店.md"), "全粒粉を100%使うと重くなる。")
    assert len(found) == 1 and found[0][1] == "exact"


def test_a_quote_of_white_space_only_finds_nothing(recipes):
    index, folder = recipes
    assert viewer.quote_in_file(index, _file_id(index, folder / "食パン.md"), " \n\t　") == []


def test_a_quote_differing_only_in_the_case_of_letters_beyond_ascii_is_found(recipes):
    index, folder = recipes
    path = str(folder / "食パン.md")
    found = viewer._sections_holding(index, "äpfelkuchen wird bei 180 grad gebacken.", [path], {})
    assert found is not None and found[1] == "exact" and found[0]["title"] == "焼成"


def test_no_files_or_an_empty_quote_hold_nothing(recipes):
    index, folder = recipes
    assert viewer._sections_holding(index, "こねる", [], {}) is None
    assert viewer._sections_holding(index, "   ", [str(folder / "食パン.md")], {}) is None


def test_the_place_of_a_wrapped_quote_is_the_line_it_starts_on(recipes):
    index, folder = recipes
    (row, state, _, anchor), = viewer.quote_in_file(index, _file_id(index, folder / "食パン.md"), "予熱し、天板を入れて25分焼く。")
    lines = row["body"].split("\n")
    start = next(i for i, line in enumerate(lines) if "予熱し" in line)
    assert state == "exact" and anchor == json.loads(row["anchors"])[start]


def test_the_place_of_a_quote_not_in_the_section_is_none():
    row = {"anchors": json.dumps([{"line": 1}, {"line": 2}]), "body": "強力粉\n水"}
    assert viewer.quote_anchor(row, "ライ麦") == {}
    assert viewer.quote_anchor(row, "水") == {"line": 2}
    single = {"anchors": json.dumps([{"page": 4}]), "body": "強力粉\n水"}
    assert viewer.quote_anchor(single, "水") == {"page": 4}  # one place for the whole section


def test_the_place_of_a_row_is_the_line_holding_every_cell_else_the_first_cell():
    row = {"anchors": json.dumps([{"row": 1}, {"row": 2}, {"row": 3}]), "body": "材料\t分量\n強力粉\t300g\n強力粉\t250g"}
    assert viewer.quote_anchor(row, "材料: 強力粉 / 分量: 250g") == {"row": 3}
    assert viewer.quote_anchor(row, "材料: 強力粉 / 分量: 999g") == {"row": 2}

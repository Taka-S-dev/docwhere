"""Text folding, sections, version names, exclusion patterns and the time-left estimate at their
edges."""

from __future__ import annotations

import pytest

from docwhere.eta import DEFAULT_CONVERSION, DEFAULT_SECONDS, MIN_WEIGHT, Estimate
from docwhere.excludes import Matcher, normalize
from docwhere.model import MAX_CHUNK_CHARS, SectionBuilder, display_lines, norm, table_lines
from docwhere.versions import family, marked, newer_versions


# ---- norm ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, folded", [
    ("ＡＢＣ１２３", "ABC123"),
    ("ﾊﾟﾝｹｰｷ", "パンケーキ"),
    ("ｶﾞｷﾞｸﾞ", "ガギグ"),
    ("㈱パン工房", "(株)パン工房"),
    ("①", "1"),
    ("ﬁne", "fine"),
    ("a　　b", "a b"),
    ("  lead\r\ntrail\t ", "lead trail"),
    ("ソフト­ウェア", "ソフトウェア"),  # a soft hyphen does not split the word
    ("pan​cake", "pancake"),
    ("﻿start", "start"),
    ("a\x1b[31mred", "a [31mred"),  # the escape is gone, so nothing colours the terminal
    ("x‮evil", "xevil"),
    ("ー長音", "ー長音"),  # the long vowel mark is a letter, not a dash
    ("－", "-"),  # full-width hyphen-minus through NFKC
    ("", ""),
])
def test_text_is_folded_for_width_controls_and_lookalike_signs(raw, folded):
    assert norm(raw) == folded


def test_folding_twice_changes_nothing():
    for text in ("ﾊﾟﾝ　ＡＢＣ–〜", "a\x00b\x7fc", "第１章"):
        assert norm(norm(text)) == norm(text)


# ---- sections ------------------------------------------------------------------------------------

def test_a_heading_of_only_spaces_is_no_heading():
    b = SectionBuilder()
    b.heading(1, "  ", {})
    b.add("text", {})
    [chunk] = b.finish()
    assert chunk.title == "" and chunk.crumb == ""


def test_a_heading_two_levels_below_leaves_no_empty_step_in_the_crumb():
    b = SectionBuilder()
    b.heading(1, "本", {})
    b.heading(3, "深い", {})
    b.add("x", {})
    b.heading(0, "level zero is one", {})
    assert [c.crumb for c in b.finish()] == ["本", "本 > 深い", "level zero is one"]


def test_a_long_section_continues_under_the_same_heading():
    b = SectionBuilder()
    b.heading(2, "長い", {"line": 1})
    for i in range(200):
        b.add("y" * 50, {"line": i + 2})
    chunks = b.finish()
    assert len(chunks) > 1 and {c.title for c in chunks} == {"長い"}
    assert all(sum(len(line) + 1 for line in c.lines) <= MAX_CHUNK_CHARS + 51 for c in chunks)


def test_a_table_of_one_column_or_one_row_is_its_cells():
    assert table_lines([["a"], ["b"], [""]]) == ["a", "b"]
    assert table_lines([["x", "y"]]) == ["x", "y"]
    assert table_lines([]) == []


def test_a_table_with_a_header_too_long_to_be_labels_is_joined():
    long = "h" * 40
    assert table_lines([[long, "b"], ["1", "2"]]) == [f"{long} / b", "1 / 2"]
    assert table_lines([["a", ""], ["1", "2"]]) == ["a", "1 / 2"]


def test_short_lines_are_put_back_into_one_but_numbered_steps_are_not():
    assert display_lines(["料", "理", "編", "本文の行"]) == [(0, "料理編"), (3, "本文の行")]
    assert display_lines(["1.", "2.", "3."]) == [(0, "1."), (1, "2."), (2, "3.")]
    assert display_lines(["a", "b", "long line"]) == [(0, "a"), (1, "b"), (2, "long line")]
    assert display_lines([]) == []


# ---- versions ------------------------------------------------------------------------------------

@pytest.mark.parametrize("name, key, version", [
    ("レシピ_ver.2.1.docx", "レシピ", (2, 1)),
    ("レシピ rev3.pdf", "レシピ", (3,)),
    ("レシピ(2).docx", "レシピ", ()),
    ("レシピ - コピー.docx", "レシピ", ()),
    ("レシピ改訂2.docx", "レシピ", (2,)),
    ("Recipe_FINAL_draft.docx", "recipe", ()),
    ("ｖ２.docx", "v2", (2,)),  # nothing left but the version: the name is the key
    ("server_v.docx", "serverv", ()),
    ("drive_r2.5.pdf", "drive", (2, 5)),
    ("a_v1.md", "a_v1", (1,)),  # a key of one letter is too short to group by: the whole name
])
def test_a_names_family_and_version_are_read_from_its_marks(name, key, version):
    assert family(name) == (key, version)


def test_a_name_without_marks_is_not_a_version():
    assert not marked("パン作り.docx")
    assert marked("パン作り_最新.docx") and marked("パン作り (2).docx")


def test_a_single_file_or_unrelated_names_have_no_newer_version():
    assert newer_versions([]) == {}
    assert newer_versions([("a/ケーキ.md", 1)]) == {}
    assert newer_versions([("a/ケーキ.md", 1), ("a/タルト.md", 2)]) == {}


def test_unmarked_copies_in_one_folder_are_versions_by_date():
    assert newer_versions([("d/ケーキ.md", 5), ("d/ケーキ_コピー.md", 9)]) == {"d/ケーキ.md": "d/ケーキ_コピー.md"}


def test_a_marked_file_in_another_folder_joins_the_group_of_its_marked_family():
    files = [("a/仕様_v1.md", 9), ("b/仕様_v3.md", 1), ("c/仕様.md", 50)]
    # the unmarked one stands alone in its folder: a different document of the same name
    assert newer_versions(files) == {"a/仕様_v1.md": "b/仕様_v3.md"}


def test_equal_versions_go_by_date():
    assert newer_versions([("x/cake_v2.md", 1), ("x/cake_rev2.md", 7)]) == {"x/cake_v2.md": "x/cake_rev2.md"}


# ---- exclusion patterns --------------------------------------------------------------------------

@pytest.mark.parametrize("pattern", ["", "  ", "/", "./", "a//b", "../up", "a/./b", "a/.."])
def test_a_pattern_that_names_nothing_usable_is_refused(pattern):
    with pytest.raises(ValueError, match="not a usable pattern"):
        normalize(pattern)


@pytest.mark.parametrize("pattern, stored", [
    ("./././old", "old"),
    ("\\specs\\draft\\", "specs/draft"),
    (" *.bak ", "*.bak"),
])
def test_a_pattern_is_stored_in_one_form(pattern, stored):
    assert normalize(pattern) == stored


def test_a_folder_pattern_does_not_leave_out_the_folder_it_is_set_on_or_its_siblings(tmp_path):
    import os

    base = str(tmp_path / "Root")
    matcher = Matcher([(base, "Old")])
    assert matcher.match(base) is None
    assert matcher.match(base + os.sep + "OLD" + os.sep + "x.md") == (base, "Old")
    assert matcher.match(str(tmp_path / "Root2" / "old")) is None  # a sibling sharing the prefix
    assert matcher.match(base + os.sep + "older.md") is None
    assert not Matcher([]) and Matcher([(base, "x")]).sources() == [(base, "x")]


# ---- the time left -------------------------------------------------------------------------------

class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_with_nothing_to_read_no_time_is_left():
    assert Estimate([], lambda p: False, 4, {}).seconds_left() == 0.0


def test_kinds_never_read_take_their_defaults_and_a_zero_history_still_counts():
    est = Estimate(["a.pdf", "b.doc", "c.txt"], lambda p: str(p).endswith(".doc"), 1, {".txt": 0.0})
    assert est.left["a.pdf"] == (False, DEFAULT_SECONDS)
    assert est.left["b.doc"] == (True, DEFAULT_CONVERSION)
    assert est.left["c.txt"] == (False, MIN_WEIGHT)


def test_a_file_reported_twice_or_never_listed_changes_nothing():
    clock = _Clock()
    est = Estimate(["a.txt", "b.txt"], lambda p: False, 1, {".txt": 1.0}, clock=clock)
    est.done("a.txt")
    est.done("a.txt")
    est.done("unknown.txt")
    assert est.seconds_left() == pytest.approx(1.0)


def test_files_read_long_ago_give_no_pace():
    clock = _Clock()
    est = Estimate([f"{i}.txt" for i in range(10)], lambda p: False, 1, {".txt": 1.0}, clock=clock)
    for i in range(5):
        est.done(f"{i}.txt")
        clock.now += 1
    assert est.pace(False, clock.now) is not None
    clock.now += 60
    assert est.pace(False, clock.now) is None
    assert est.seconds_left() == pytest.approx(5.0)  # back to the weights alone


def test_a_pace_measured_in_no_time_is_no_pace():
    clock = _Clock()
    est = Estimate([f"{i}.txt" for i in range(5)], lambda p: False, 1, {".txt": 1.0}, clock=clock)
    for i in range(3):
        est.done(f"{i}.txt")
    assert est.pace(False, clock.now) is None

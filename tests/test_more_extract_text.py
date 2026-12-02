"""Plain text, Markdown, CSV and HTML: the encodings Windows tools write, the newlines they use,
and the parts of a web page that are not its text."""

from __future__ import annotations

from pathlib import Path

import pytest

from docwhere.extractors import extract, notes
from docwhere.extractors.html import html_chunks
from docwhere.extractors.text import _decode

RECIPE = "パン生地をこねる\n発酵は一晩\n"


@pytest.mark.parametrize("encoding, bom", [
    ("utf-8", b""),
    ("utf-8", b"\xef\xbb\xbf"),
    ("cp932", b""),
    ("euc_jp", b""),
    ("utf-16-le", b"\xff\xfe"),
    ("utf-16-be", b"\xfe\xff"),
])
def test_japanese_text_is_read_whatever_encoding_windows_saved_it_in(tmp_path, encoding, bom):
    path = tmp_path / "レシピ.txt"
    path.write_bytes(bom + RECIPE.encode(encoding))
    [chunk] = extract(path)
    assert chunk.lines == ["パン生地をこねる", "発酵は一晩"]
    assert chunk.anchors == [{"line": 1}, {"line": 2}]
    assert notes() == []


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_utf16_without_a_byte_order_mark_is_told_by_its_zero_bytes(tmp_path, encoding):
    path = tmp_path / "log.log"
    path.write_bytes("oven temperature 220 degrees\nbake 30 minutes\n".encode(encoding))
    assert extract(path)[0].lines == ["oven temperature 220 degrees", "bake 30 minutes"]


def test_a_short_text_with_a_zero_byte_is_not_taken_for_utf16():
    assert _decode(b"a\x00b") == "a\x00b"


def test_the_byte_order_mark_does_not_stick_to_the_first_heading(tmp_path):
    path = tmp_path / "notes.md"
    path.write_bytes(b"\xef\xbb\xbf# Intro\nbody\n")
    [chunk] = extract(path)
    assert chunk.title == "Intro"


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_lines_are_numbered_the_same_whatever_the_newlines(tmp_path, newline):
    path = tmp_path / "steps.txt"
    path.write_bytes(newline.join(["mix", "", "knead", "rest"]).encode())
    [chunk] = extract(path)
    assert list(zip(chunk.lines, chunk.anchors)) == [("mix", {"line": 1}), ("knead", {"line": 3}), ("rest", {"line": 4})]


def test_mixed_newlines_in_one_file_keep_every_line(tmp_path):
    path = tmp_path / "mixed.txt"
    path.write_bytes(b"one\r\ntwo\nthree\rfour")
    assert extract(path)[0].lines == ["one", "two", "three", "four"]


def test_a_file_in_an_unknown_encoding_is_noted_as_partly_unreadable(tmp_path):
    path = tmp_path / "garbled.txt"
    path.write_bytes(bytes(range(0x80, 0x100)) * 8)  # neither UTF-8, Shift_JIS nor EUC-JP
    extract(path)
    assert any("encoding" in n for n in notes())


def test_an_empty_or_blank_text_file_has_no_sections(tmp_path):
    (tmp_path / "empty.txt").write_bytes(b"")
    (tmp_path / "blank.md").write_text("\n   \n\t\n", encoding="utf-8")
    assert extract(tmp_path / "empty.txt") == []
    assert extract(tmp_path / "blank.md") == []


def test_a_very_long_line_stays_one_line_and_the_next_starts_a_new_part(tmp_path):
    path = tmp_path / "long.txt"
    path.write_text("x" * 9000 + "\nshort\n", encoding="utf-8")
    first, second = extract(path)
    assert first.lines == ["x" * 9000]
    assert second.lines == ["short"] and second.anchors == [{"line": 2}]


def test_a_heading_inside_a_markdown_code_fence_is_not_a_heading(tmp_path):
    path = tmp_path / "guide.md"
    path.write_text("# 手順\n```sh\n# not a heading\n```\n~~~\n## nor this\n~~~\n## 焼成\n200度\n", encoding="utf-8")
    chunks = extract(path)
    assert [c.crumb for c in chunks] == ["手順", "手順 > 焼成"]
    assert "# not a heading" in chunks[0].lines and "## nor this" in chunks[0].lines


def test_markdown_closing_hashes_and_skipped_levels_make_a_clean_crumb(tmp_path):
    path = tmp_path / "levels.md"
    path.write_text("# 本 #\n### 深い ###\ntext\n#nospace\n", encoding="utf-8")
    chunks = extract(path)
    assert chunks[-1].crumb == "本 > 深い"
    assert "#nospace" in chunks[-1].lines  # a hash without a space is text


def test_a_txt_file_is_never_sectioned_by_hashes(tmp_path):
    path = tmp_path / "plain.txt"
    path.write_text("# not a heading here\nbody\n", encoding="utf-8")
    [chunk] = extract(path)
    assert chunk.title == "" and chunk.lines[0] == "# not a heading here"


def test_a_tsv_row_is_labelled_by_its_header(tmp_path):
    path = tmp_path / "temps.tsv"
    path.write_text("品名\t温度\t時間\nバゲット\t240\t25分\n", encoding="utf-8")
    [chunk] = extract(path)
    assert chunk.lines == ["品名: バゲット / 温度: 240 / 時間: 25分"]
    assert chunk.anchors == [{"line": 2}]


def test_a_csv_with_quoted_commas_and_newlines_keeps_each_row_whole(tmp_path):
    path = tmp_path / "items.csv"
    path.write_text('name,note\n"scone, plain","line one\nline two"\nbun,soft\n', encoding="utf-8")
    [chunk] = extract(path)
    assert chunk.lines == ["name: scone, plain / note: line one line two", "name: bun / note: soft"]
    assert chunk.anchors == [{"line": 3}, {"line": 4}]  # the line the row ends on


def test_a_csv_whose_header_repeats_a_name_is_read_unlabelled(tmp_path):
    path = tmp_path / "dup.csv"
    path.write_text("a,a\n1,2\n", encoding="utf-8")
    assert extract(path)[0].lines == ["a / a", "1 / 2"]


def test_a_csv_row_short_of_the_header_is_joined_without_labels(tmp_path):
    path = tmp_path / "ragged.csv"
    path.write_text("item,qty,unit\nflour,500\n,,\nsugar,30,g\n", encoding="utf-8")
    [chunk] = extract(path)
    assert chunk.lines == ["flour / 500", "item: sugar / qty: 30 / unit: g"]


def test_a_csv_of_one_row_is_that_row(tmp_path):
    path = tmp_path / "one.csv"
    path.write_text("only,row\n", encoding="utf-8")
    assert extract(path)[0].lines == ["only / row"]


def test_a_csv_the_csv_module_refuses_is_read_as_lines(tmp_path):
    path = tmp_path / "huge-field.csv"
    path.write_text('a,b\n"' + "z" * 200_000 + '\nlast,line\n', encoding="utf-8")  # past csv's field limit
    lines = [line for c in extract(path) for line in c.lines]
    assert lines[0] == "a,b" and lines[-1] == "last,line"


def test_an_empty_csv_has_no_sections(tmp_path):
    (tmp_path / "empty.csv").write_text(",,\n\n", encoding="utf-8")
    assert extract(tmp_path / "empty.csv") == []


def test_a_huge_csv_is_cut_into_parts_that_each_stay_under_the_section_size(tmp_path):
    from docwhere.model import MAX_CHUNK_CHARS

    path = tmp_path / "big.csv"
    path.write_text("id,value\n" + "".join(f"{i},{'v' * 40}\n" for i in range(3000)), encoding="utf-8")
    chunks = extract(path)
    assert len(chunks) > 10
    assert all(sum(len(line) + 1 for line in c.lines) <= MAX_CHUNK_CHARS + 1 for c in chunks)
    assert chunks[-1].anchors[-1] == {"line": 3001}


# ---- HTML ----------------------------------------------------------------------------------------

def test_scripts_styles_and_hidden_parts_of_a_page_are_not_text():
    page = """<html><head><title>パンの店</title><style>p { color: red }</style>
    <script>var secret = "do not index";</script></head>
    <body><noscript>enable scripts</noscript><template><p>template text</p></template>
    <svg><text>svg label</text></svg><select><option>choice</option></select><button>押す</button>
    <p>ようこそ</p><script src="x.js"/><p>営業時間 9-18</p></body></html>"""
    [chunk] = html_chunks(page)
    assert chunk.lines == ["ようこそ", "営業時間 9-18"]
    assert chunk.crumb == "パンの店" and chunk.title == "パンの店"


def test_entities_and_character_references_become_the_characters():
    [chunk] = html_chunks("<p>Salt &amp; pepper &lt;to taste&gt; &#x2192; &#12497;&#12531; &nbsp;done</p>")
    assert chunk.lines == ["Salt & pepper <to taste> → パン done"]


def test_full_width_letters_in_a_page_are_folded_for_search():
    [chunk] = html_chunks("<p>ＡＢＣ　ﾊﾟﾝ</p>")
    assert chunk.lines == ["ABC パン"]


def test_headings_section_a_page_and_their_ids_are_kept_as_anchors():
    page = '<h1 id="top">メニュー</h1><p>一覧</p><h2 id="bread list">パン</h2><p>食パン</p><h2>ケーキ</h2><p>苺</p>'
    chunks = html_chunks(page)
    assert [c.crumb for c in chunks] == ["メニュー", "メニュー > パン", "メニュー > ケーキ"]
    assert chunks[1].anchors[-1] == {"fragment": "breadlist"}  # spaces cannot be in a fragment
    assert chunks[2].anchors[-1] == {"fragment": "breadlist"}  # a heading without an id keeps the last one


def test_a_page_table_is_read_row_by_row_and_an_inner_table_inside_its_cell():
    page = """<table><tr><th>品名</th><th>価格</th></tr>
    <tr><td>あんパン</td><td>150円</td></tr>
    <tr><td>セット</td><td><table><tr><td>a</td></tr><tr><td>b</td></tr></table></td></tr></table>"""
    [chunk] = html_chunks(page)
    assert chunk.lines == ["品名: あんパン / 価格: 150円", "品名: セット / 価格: a b"]


def test_a_cell_opened_without_a_row_and_text_between_cells_are_handled():
    [chunk] = html_chunks("<table>stray<td>x</td><td>y</td></table>")
    assert chunk.lines == ["x", "y"]


def test_a_heading_inside_a_table_does_not_cut_the_table():
    [chunk] = html_chunks("<table><tr><td><h2>見出し</h2></td><td>値</td></tr></table>")
    assert chunk.lines == ["見出し", "値"]


def test_only_the_element_with_the_root_id_is_read_and_without_it_the_whole_page():
    page = '<div id="menu">menu link</div><div id="main"><div><p>本文</p></div><p>続き</p></div><p>footer</p>'
    assert html_chunks(page, root_id="main")[0].lines == ["本文", "続き"]
    assert [line for c in html_chunks(page, root_id="nowhere") for line in c.lines] == ["menu link", "本文", "続き", "footer"]


def test_a_wiki_page_name_heads_its_sections():
    chunks = html_chunks("<p>intro</p><h1>使い方</h1><p>手順</p>", title="オーブン")
    assert [c.crumb for c in chunks] == ["オーブン", "オーブン > 使い方"]


def test_unclosed_and_stray_tags_do_not_lose_text():
    [chunk] = html_chunks("<div><p>first<p>second</span></div></div><li>third")
    assert chunk.lines == ["first", "second", "third"]


def test_self_closed_non_void_skip_tags_do_not_hide_the_rest():
    [chunk] = html_chunks('<iframe src="x"/><p>見える</p>')
    assert chunk.lines == ["見える"]


def test_a_page_past_the_text_limit_is_cut_not_read_forever(monkeypatch):
    from docwhere.extractors import html as html_module

    monkeypatch.setattr(html_module, "MAX_HTML_CHARS", 30)
    chunks = html_chunks("".join(f"<p>paragraph number {i}</p>" for i in range(50)))
    assert 1 <= sum(len(c.lines) for c in chunks) < 5


def test_an_html_file_in_shift_jis_is_read(tmp_path):
    path = tmp_path / "page.htm"
    path.write_bytes("<html><body><p>天然酵母のパン</p></body></html>".encode("cp932"))
    assert extract(path)[0].lines == ["天然酵母のパン"]


def test_an_empty_page_has_no_sections(tmp_path):
    (tmp_path / "empty.html").write_text("<html><head><title>空</title></head><body></body></html>", encoding="utf-8")
    assert extract(Path(tmp_path / "empty.html")) == []

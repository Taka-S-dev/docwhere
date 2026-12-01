"""The index window's folders tab, map tab and settings dialog, as a person uses them: the
wording, what a keyboard and a screen reader reach, and the actions behind the buttons.

The page's script is a string in Python; as in the other tests of the window, what it does is
checked in its text and in the bridge methods it calls."""

from __future__ import annotations

from docwhere import manage

JS = manage.MANAGE_JS
BODY = manage.BODY
STYLE = manage.STYLE


def _between(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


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

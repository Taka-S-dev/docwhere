"""Opening a hit in its application, with Office, Acrobat and the shell stood in for."""

from __future__ import annotations

import os
import re
import sys
import types

import pytest

from docwhere import opener

# ---- stand-ins -----------------------------------------------------------------------------------


@pytest.fixture
def launched(monkeypatch):
    calls = []
    monkeypatch.setattr(opener.subprocess, "Popen", lambda args: calls.append(list(args)))
    monkeypatch.setattr(opener, "start_file", lambda path: calls.append(["default", path]))
    return calls


class ComError(Exception):
    """What a COM call raises when the application refuses (busy, a dialog open)."""


class FakeWordDoc:
    """Enough of a Word document for finding a hit: its text, paragraphs ending in \\r, table
    cells ending in \\r\\x07, and tables of contents given as (start, end) places."""

    def __init__(self, text: str, contents=(), tables=(), full_name="", offset=0):
        self.text = text
        self.FullName = full_name
        self.contents = [types.SimpleNamespace(Range=types.SimpleNamespace(Start=s, End=e)) for s, e in contents]
        self.tables = list(tables)
        self.offset = offset  # places a field's code takes that its shown text does not
        self.activated = False
        self.selected = None

    @property
    def TablesOfContents(self):
        return self.contents

    @property
    def Content(self):
        return FakeRange(self, 0, len(self.text))

    def Range(self, start, end):
        return FakeRange(self, start + self.offset, end + self.offset)

    def Paragraphs(self, n):
        start = 0
        for i, piece in enumerate(self.text.split("\r"), 1):
            if i == n:
                return types.SimpleNamespace(Range=FakeRange(self, start, start + len(piece) + 1))
            start += len(piece) + 1
        raise IndexError(n)

    def Activate(self):
        self.activated = True


class FakeRange:
    def __init__(self, doc, start, end):
        self.doc, self.Start, self.End = doc, start, end

    @property
    def Text(self):
        return self.doc.text[self.Start:self.End]

    @property
    def Find(self):
        return FakeFind(self)

    @property
    def Duplicate(self):
        return FakeRange(self.doc, self.Start, self.End)

    def Paragraphs(self, n):
        start = self.doc.text.rfind("\r", 0, self.Start) + 1
        end = self.doc.text.find("\r", self.Start)
        return types.SimpleNamespace(Range=FakeRange(self.doc, start, len(self.doc.text) if end < 0 else end + 1))

    def Information(self, what):
        assert what == opener.WD_WITH_IN_TABLE
        return any(s <= self.Start < e for s, e in self.doc.tables)

    def Select(self):
        self.doc.selected = self.Text


class FakeFind:
    """Word's Find on a range: searches from the range on, and on success the range becomes the
    found text; ^w is any whitespace and ^^ a caret."""

    executed = 0

    def __init__(self, rng):
        self.rng, self.at, self.end = rng, rng.Start, rng.End

    def ClearFormatting(self):
        pass

    def Execute(self):
        FakeFind.executed += 1
        pattern = r"\s+".join(re.escape(p.replace("^^", "^")) for p in self.Text.split("^w"))
        m = re.compile(pattern, re.IGNORECASE).search(self.rng.doc.text, self.at, self.end)
        if not m:
            return False
        self.rng.Start, self.rng.End = m.start(), m.end()
        self.at = m.end()
        return True


class FakeApp:
    def __init__(self, **collections):
        self.Visible = False
        self.activated = False
        self.Hwnd = 4242
        for name, value in collections.items():
            setattr(self, name, value)

    def Activate(self):
        self.activated = True


class Collection(list):
    def __init__(self, items=(), opened=None):
        super().__init__(items)
        self.opened = []
        self._open = opened

    def Open(self, path, **options):
        self.opened.append((path, options))
        return self._open(path)


# ---- open_at: what is opened for each kind of file -------------------------------------------------


def test_a_missing_file_is_said_rather_than_opened(tmp_path, launched):
    with pytest.raises(FileNotFoundError):
        opener.open_at(str(tmp_path / "ない.pdf"), {"page": 1})
    assert launched == []


@pytest.mark.parametrize(("name", "handler"), [
    ("手順書.PDF", "_pdf"), ("a.docx", "_word"), ("a.docm", "_word"), ("a.doc", "_word"),
    ("a.xlsx", "_excel"), ("a.xlsm", "_excel"), ("a.xls", "_excel"),
    ("a.pptx", "_powerpoint"), ("a.pptm", "_powerpoint"), ("a.ppt", "_powerpoint"),
    ("a.md", "_text"), ("a.html", "_text"), ("noext", "_text"),
])
def test_each_kind_of_file_goes_to_its_own_application(tmp_path, monkeypatch, name, handler):
    path = tmp_path / "レシピ 集" / name  # a folder with a space and Japanese
    path.parent.mkdir()
    path.write_bytes(b"")
    seen = []
    for h in ("_word", "_excel", "_powerpoint", "_text"):
        monkeypatch.setattr(opener, h, lambda p, a, h=h: seen.append((h, p)) or "ok")
    monkeypatch.setattr(opener, "_pdf", lambda p, a, app=None: seen.append(("_pdf", p)) or "ok")
    assert opener.open_at(str(path), {}) == "ok"
    assert seen == [(handler, os.path.abspath(path))]


def test_a_relative_path_is_handed_on_whole(tmp_path, monkeypatch):
    (tmp_path / "a.md").write_text("x", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    seen = []
    monkeypatch.setattr(opener, "_text", lambda p, a: seen.append(p) or "ok")
    opener.open_at("a.md", {"line": 1})
    assert seen == [str(tmp_path / "a.md")]


def test_the_pdf_app_setting_reaches_the_pdf_opener(tmp_path, monkeypatch):
    pdf = tmp_path / "m.pdf"
    pdf.write_bytes(b"%PDF")
    seen = []
    monkeypatch.setattr(opener, "_pdf", lambda p, a, app=None: seen.append(app) or "ok")
    opener.open_at(str(pdf), {"page": 3}, {"command": ["x.exe"]})
    assert seen == [{"command": ["x.exe"]}]


@pytest.mark.parametrize(("name", "handler", "error"), [
    ("ノート.docx", "_word", ComError("Word が見つかりません")),
    ("表.xlsx", "_excel", ComError("Excel はほかの処理中です")),
    ("説明.pptx", "_powerpoint", ComError("スライド番号が範囲外です")),
    ("m.pdf", "_pdf", OSError("起動できません")),
])
def test_any_failed_jump_opens_the_file_plainly_and_names_the_error(tmp_path, launched, monkeypatch, name, handler, error):
    path = tmp_path / name
    path.write_bytes(b"")

    def broken(*args):
        raise error

    monkeypatch.setattr(opener, handler, broken)
    message = opener.open_at(str(path), {"page": 1, "slide": 99, "sheet": "S", "cell": "A1"})
    assert launched == [["default", str(path)]]
    assert message == f"該当箇所には移れず、ファイルだけを開きました（{type(error).__name__}: {error}）"


# ---- PDF --------------------------------------------------------------------------------------------


def test_a_pdf_page_given_as_text_or_missing_is_still_a_page_number(launched, monkeypatch):
    monkeypatch.setattr(opener, "_acrobat", lambda: r"C:\Acrobat\Acrobat.exe")
    assert opener._pdf("m.pdf", {"page": "12"}) == "Acrobat で p.12 を開きました"
    assert opener._pdf("m.pdf", {}) == "Acrobat で p.1 を開きました"
    assert launched[1] == [r"C:\Acrobat\Acrobat.exe", "/A", "page=1", "m.pdf"]


def test_a_configured_program_gets_paths_with_spaces_as_one_argument_and_no_shell(launched, tmp_path, monkeypatch):
    exe = tmp_path / "PDF ビューア" / "Viewer.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    monkeypatch.setattr(opener, "_acrobat", lambda: pytest.fail("the configured program comes first"))
    pdf = r"C:\資料 フォルダ\取扱 説明書.pdf"
    message = opener._pdf(pdf, {"page": 4}, {"command": [str(exe), "--page={page}", "{file}"]})
    assert launched == [[str(exe.resolve()), "--page=4", pdf]] and message == "Viewer で p.4 を開きました"


def test_a_command_without_a_file_argument_is_given_the_file_last(launched, tmp_path, monkeypatch):
    exe = tmp_path / "Viewer.exe"
    exe.write_bytes(b"")
    opener._pdf("m.pdf", {"page": 2}, {"command": [str(exe)]})
    assert launched == [[str(exe.resolve()), "m.pdf"]]


@pytest.mark.parametrize("command", [[], None])
def test_an_empty_pdf_app_setting_means_the_automatic_choice(launched, monkeypatch, command):
    monkeypatch.setattr(opener, "_acrobat", lambda: None)
    message = opener._pdf("m.pdf", {"page": 2}, {"command": command})
    assert launched == [["default", "m.pdf"]] and opener.PDF_SETTING_HINT in message


def test_a_script_named_as_the_pdf_app_is_not_run(launched, tmp_path, monkeypatch):
    monkeypatch.setattr(opener, "_acrobat", lambda: r"C:\Acrobat\Acrobat.exe")
    script = tmp_path / "viewer.cmd"
    script.write_bytes(b"")
    message = opener._pdf("m.pdf", {"page": 5}, {"command": [str(script), "{file}"]})
    assert launched == [[r"C:\Acrobat\Acrobat.exe", "/A", "page=5", "m.pdf"]] and message.startswith("Acrobat")


def test_the_command_line_names_its_own_command_and_leaves_other_messages_alone():
    assert opener.for_command_line("開きました") == "開きました"
    said = opener.for_command_line(f"既定の PDF アプリで開きました（{opener.PDF_SETTING_HINT}）")
    assert opener.PDF_COMMAND_HINT in said and opener.PDF_SETTING_HINT not in said


class FakeRegistry(types.SimpleNamespace):
    HKEY_LOCAL_MACHINE = "HKLM"
    HKEY_CURRENT_USER = "HKCU"


def _registry(monkeypatch, values: dict):
    asked = []

    def query(hive, key):
        asked.append((hive, key.rsplit("\\", 1)[1]))
        if (hive, key.rsplit("\\", 1)[1]) in values:
            return values[(hive, key.rsplit("\\", 1)[1])]
        raise OSError("not there")

    monkeypatch.setitem(sys.modules, "winreg", FakeRegistry(QueryValue=query))
    monkeypatch.setattr(opener.sys, "platform", "win32")
    return asked


def test_acrobat_is_found_through_app_paths_with_quotes_stripped(tmp_path, monkeypatch):
    exe = tmp_path / "Adobe Acrobat" / "Acrobat.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    asked = _registry(monkeypatch, {("HKCU", "Acrobat.exe"): f'"{exe}"'})
    assert opener._acrobat() == str(exe)
    assert asked == [("HKLM", "Acrobat.exe"), ("HKCU", "Acrobat.exe")]


def test_the_reader_is_taken_when_acrobat_is_not_installed(tmp_path, monkeypatch):
    reader = tmp_path / "AcroRd32.exe"
    reader.write_bytes(b"")
    _registry(monkeypatch, {("HKLM", "Acrobat.exe"): str(tmp_path / "removed" / "Acrobat.exe"),
                            ("HKLM", "AcroRd32.exe"): str(reader)})
    assert opener._acrobat() == str(reader)


def test_no_acrobat_when_the_registry_names_none_or_only_removed_ones(tmp_path, monkeypatch):
    _registry(monkeypatch, {("HKLM", "Acrobat.exe"): "", ("HKCU", "AcroRd32.exe"): str(tmp_path / "gone.exe")})
    assert opener._acrobat() is None


def test_no_acrobat_is_looked_for_off_windows(monkeypatch):
    monkeypatch.setattr(opener.sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "winreg", None)  # importing it would fail
    assert opener._acrobat() is None


@pytest.mark.parametrize(("platform", "program"), [("darwin", "open"), ("linux", "xdg-open")])
def test_a_file_is_opened_by_the_desktop_off_windows(monkeypatch, platform, program):
    calls = []
    monkeypatch.setattr(opener.sys, "platform", platform)
    monkeypatch.setattr(opener.subprocess, "Popen", calls.append)
    opener.start_file("/tmp/a b.pdf")
    assert calls == [[program, "/tmp/a b.pdf"]]


def test_a_file_is_opened_by_its_windows_association_on_windows(monkeypatch):
    calls = []
    monkeypatch.setattr(opener.sys, "platform", "win32")
    monkeypatch.setattr(opener.os, "startfile", calls.append, raising=False)
    opener.start_file(r"C:\資料\a.pdf")
    assert calls == [r"C:\資料\a.pdf"]


# ---- text ------------------------------------------------------------------------------------------


def test_text_without_vs_code_or_without_a_line_is_opened_plainly(launched, monkeypatch):
    monkeypatch.setattr(opener.shutil, "which", lambda name: None)
    assert opener._text("a.md", {"line": 3}) == "開きました"
    monkeypatch.setattr(opener.shutil, "which", lambda name: r"C:\VS Code\code.cmd")
    assert opener._text("b.md", {}) == "開きました"
    assert launched == [["default", "a.md"], ["default", "b.md"]]


def test_vs_code_is_given_the_path_and_line_as_one_argument(launched, monkeypatch):
    monkeypatch.setattr(opener.shutil, "which", lambda name: r"C:\VS Code\code.cmd")
    opener._text(r"C:\メモ 帳\手順.md", {"line": 40})
    assert launched == [[r"C:\VS Code\code.cmd", "-g", r"C:\メモ 帳\手順.md:40"]]


# ---- Office applications -----------------------------------------------------------------------------


def test_office_is_started_with_macros_left_to_the_trust_center(monkeypatch):
    made = []

    def dispatch(progid):
        made.append(progid)
        return types.SimpleNamespace(AutomationSecurity=1)

    client = types.ModuleType("win32com.client")
    client.Dispatch = dispatch
    package = types.ModuleType("win32com")
    package.client = client
    monkeypatch.setitem(sys.modules, "win32com", package)
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    app = opener._office_app("Word.Application")
    assert made == ["Word.Application"] and app.AutomationSecurity == 2  # msoAutomationSecurityByUI


def test_a_document_already_open_is_found_whatever_the_case_of_its_path(tmp_path):
    path = str(tmp_path / "Doc.docx")
    other = types.SimpleNamespace(FullName=str(tmp_path / "other.docx"))
    same = types.SimpleNamespace(FullName=path.upper())
    assert opener._already_open([other, same], path) is (same if os.name == "nt" else None)
    assert opener._already_open([], path) is None


def _office(monkeypatch, app):
    monkeypatch.setattr(opener, "_office_app", lambda progid: app)


def test_excel_selects_the_hit_cell_on_its_sheet_and_comes_to_the_front(monkeypatch, tmp_path):
    path = str(tmp_path / "在庫 表.xlsx")
    selected, fronted = [], []
    sheet = types.SimpleNamespace(Activate=lambda: selected.append("sheet"),
                                  Range=lambda cell: types.SimpleNamespace(Select=lambda: selected.append(cell)))
    book = types.SimpleNamespace(Activate=lambda: None, Worksheets=lambda name: {"仕入れ": sheet}[name])
    books = Collection(opened=lambda p: book)
    app = FakeApp(Workbooks=books)
    _office(monkeypatch, app)
    monkeypatch.setattr(opener, "_to_front", fronted.append)
    assert opener._excel(path, {"sheet": "仕入れ", "cell": "D5"}) == "仕入れ!D5 を選んで開きました"
    assert app.Visible and selected == ["sheet", "D5"] and fronted == [4242]
    assert books.opened == [(path, {})]


def test_excel_without_a_cell_only_opens_the_book(monkeypatch, tmp_path):
    book = types.SimpleNamespace(Activate=lambda: None, Worksheets=lambda name: pytest.fail("no sheet is chosen"))
    _office(monkeypatch, FakeApp(Workbooks=Collection(opened=lambda p: book)))
    assert opener._excel(str(tmp_path / "a.xlsx"), {"sheet": "S"}) == "開きました"


def test_excel_uses_the_book_already_open_instead_of_opening_it_again(monkeypatch, tmp_path):
    path = str(tmp_path / "a.xlsx")
    book = types.SimpleNamespace(FullName=path, Activate=lambda: None)
    books = Collection([book], opened=lambda p: pytest.fail("opened twice"))
    _office(monkeypatch, FakeApp(Workbooks=books))
    assert opener._excel(path, {}) == "開きました"


def test_a_busy_excel_falls_back_to_opening_the_file(tmp_path, launched, monkeypatch):
    path = tmp_path / "a.xlsx"
    path.write_bytes(b"")

    def busy(p):
        raise ComError("Call was rejected by callee.")

    _office(monkeypatch, FakeApp(Workbooks=Collection(opened=busy)))
    message = opener.open_at(str(path), {"sheet": "S", "cell": "A1"})
    assert launched == [["default", str(path)]] and "Call was rejected by callee." in message


def test_a_sheet_that_is_gone_falls_back_to_opening_the_file(tmp_path, launched, monkeypatch):
    path = tmp_path / "a.xlsx"
    path.write_bytes(b"")

    def no_sheet(name):
        raise ComError(f"no sheet {name}")

    book = types.SimpleNamespace(Activate=lambda: None, Worksheets=no_sheet)
    _office(monkeypatch, FakeApp(Workbooks=Collection(opened=lambda p: book)))
    assert "no sheet 消えた" in opener.open_at(str(path), {"sheet": "消えた", "cell": "A1"})
    assert launched == [["default", str(path)]]


def test_a_window_that_refuses_the_focus_is_left_where_it_is(monkeypatch):
    module = types.ModuleType("win32gui")

    def refuse(hwnd):
        raise ComError("SetForegroundWindow refused")

    module.SetForegroundWindow = refuse
    monkeypatch.setitem(sys.modules, "win32gui", module)
    opener._to_front(1)  # no error


def _deck(slides: int, gone_to: list):
    def goto(n):
        if not 1 <= n <= slides:
            raise ComError("Slide index out of range")
        gone_to.append(n)

    window = types.SimpleNamespace(Activate=lambda: None, View=types.SimpleNamespace(GotoSlide=goto))
    return types.SimpleNamespace(Windows=lambda n: window)


def test_powerpoint_goes_to_the_hit_slide_opening_the_deck_with_a_window(monkeypatch, tmp_path):
    gone_to = []
    decks = Collection(opened=lambda p: _deck(5, gone_to))
    _office(monkeypatch, FakeApp(Presentations=decks))
    path = str(tmp_path / "説明 会.pptx")
    assert opener._powerpoint(path, {"slide": 4}) == "スライド 4 を開きました"
    assert gone_to == [4] and decks.opened == [(path, {"WithWindow": True})]
    assert opener._powerpoint(path, {}) == "スライド 1 を開きました"


def test_a_slide_out_of_range_falls_back_to_opening_the_file(tmp_path, launched, monkeypatch):
    path = tmp_path / "a.pptx"
    path.write_bytes(b"")
    _office(monkeypatch, FakeApp(Presentations=Collection(opened=lambda p: _deck(3, []))))
    message = opener.open_at(str(path), {"slide": 30})
    assert launched == [["default", str(path)]] and "Slide index out of range" in message


def test_word_not_installed_falls_back_to_opening_the_file(tmp_path, launched, monkeypatch):
    path = tmp_path / "a.docx"
    path.write_bytes(b"")

    def missing(progid):
        raise ComError("Invalid class string")

    monkeypatch.setattr(opener, "_office_app", missing)
    assert "Invalid class string" in opener.open_at(str(path), {"term": "x", "text": "x"})
    assert launched == [["default", str(path)]]


def test_word_selects_the_hit_and_says_so(monkeypatch, tmp_path):
    path = str(tmp_path / "a.docx")
    doc = FakeWordDoc("はじめに\r火加減の設定を弱火に戻す\r")
    docs = Collection(opened=lambda p: doc)
    app = FakeApp(Documents=docs)
    _office(monkeypatch, app)
    assert opener._word(path, {"term": "設定", "text": "火加減の設定を弱火に戻す"}) == "該当箇所を選んで開きました"
    assert doc.selected == "設定" and doc.activated and app.Visible and app.activated


def test_word_opens_the_document_even_when_the_hit_is_not_found_in_it(monkeypatch, tmp_path):
    path = str(tmp_path / "a.docx")
    doc = FakeWordDoc("はじめに\r", full_name=path)
    _office(monkeypatch, FakeApp(Documents=Collection([doc], opened=lambda p: pytest.fail("already open"))))
    assert opener._word(path, {"term": "設定", "text": "設定"}) == "開きました（Word の中で該当箇所が見つかりませんでした）"
    assert doc.selected is None
    assert opener._word(path, {}) == "開きました（Word の中で該当箇所が見つかりませんでした）"


# ---- finding the hit inside Word -------------------------------------------------------------------


def _found(doc, term, line):
    rng = opener._find_in_word(doc, term, line)
    return None if rng is None else (rng.Start, rng.Text)


def test_the_term_is_found_inside_the_paragraph_the_hit_came_from_past_earlier_ones():
    text = "".join(f"前置き {i}: 設定の説明。\r" for i in range(30)) + "鍋を洗ってから、火加減の設定を弱火に戻す。\r"
    doc = FakeWordDoc(text)
    start, found = _found(doc, "設定", "鍋を洗ってから、火加減の設定を弱火に戻す。")
    assert found == "設定" and start == text.index("火加減の設定") + 4


def test_line_breaks_and_runs_of_spaces_in_word_match_the_single_space_the_index_keeps():
    doc = FakeWordDoc("前の段落 設定\r塩を   ひとつまみ 入れて設定 を終える\r")
    start, found = _found(doc, "設定", "塩を ひとつまみ 入れて設定 を終える")
    assert found == "設定" and start > doc.text.index("\r")


def test_a_heading_repeated_in_the_table_of_contents_is_found_as_the_heading():
    contents = "1 下ごしらえの設定\t3\r"
    text = contents + "前書き\r1 下ごしらえの設定\r本文\r"
    doc = FakeWordDoc(text, contents=[(0, len(contents))])
    start, found = _found(doc, "設定", "1 下ごしらえの設定")
    assert found == "設定" and start > len(contents)


def test_the_table_of_contents_line_itself_is_found_when_nothing_else_holds_the_words():
    contents = "付録の設定一覧\t9\r"
    doc = FakeWordDoc(contents + "本文には別の設定\r", contents=[(0, len(contents))])
    start, found = _found(doc, "設定", "付録の設定一覧 9")
    assert found == "設定" and start < len(contents)


def test_a_document_without_tables_of_contents_is_searched_as_it_is():
    class Broken(FakeWordDoc):
        @property
        def TablesOfContents(self):
            raise ComError("no such collection")

    broken = Broken("鍋の設定\r")
    assert _found(broken, "設定", "鍋の設定") == (2, "設定")


def test_a_paragraph_word_holds_differently_from_the_index_is_found_from_the_documents_text():
    # the index folds the circled digits to plain ones; Word keeps them, so the words around do not match
    doc = FakeWordDoc("丸数字の前\r手順①の設定は②に続く\r")
    start, found = _found(doc, "設定", "手順1の設定は2に続く")
    assert found == "設定" and start == doc.text.index("の設定") + 1


def test_a_table_cell_is_found_as_part_of_the_row_the_index_wrote():
    text = "見出し\r項目\r\x07設定値\r\x07\r\x07火加減\r\x07中火に設定\r\x07\r\x07"
    doc = FakeWordDoc(text)
    start, found = _found(doc, "設定", "項目: 火加減 / 設定値: 中火に設定")
    assert found == "設定" and start == text.index("中火に設定") + 3


def test_places_that_do_not_line_up_are_left_to_comparing_each_occurrence():
    # a field's code takes places its shown text does not: reading back by place and by
    # paragraph both fail, so each occurrence's own paragraph is compared with the line instead
    doc = FakeWordDoc("最初の設定\r手順①の設定は②に続く\r", offset=3)
    doc.Paragraphs = lambda n: types.SimpleNamespace(Range=FakeRange(doc, 0, 1))
    start, found = _found(doc, "設定", "手順1の設定は2に続く")
    assert found == "設定" and start == doc.text.index("の設定は") + 1


def test_a_hit_line_that_is_nowhere_settles_for_the_first_occurrence():
    doc = FakeWordDoc("甘い設定\r辛い設定\r")
    assert _found(doc, "設定", "まったく別の行") == (2, "設定")


def test_comparing_occurrences_finds_a_table_cell_that_is_part_of_the_line():
    text = "表の前の設定\r設定\r\x07ほかの列\r\x07\r\x07"
    doc = FakeWordDoc(text, tables=[(text.index("設定\r\x07"), len(text))])
    doc.offset = 1  # reading by place never lines up here
    doc.Paragraphs = lambda n: types.SimpleNamespace(Range=FakeRange(doc, 0, 1))
    start, _ = _found(doc, "設定", "列A: 設定 / 列B: ほかの列だけ")
    assert start == text.index("設定\r\x07")


def test_comparing_occurrences_stops_after_its_time(monkeypatch):
    doc = FakeWordDoc("".join("設定\r" for _ in range(50)))
    monkeypatch.setattr(opener, "WORD_FIND_SECONDS", -1)
    FakeFind.executed = 0
    assert _found(doc, "設定", "どこにもない行") == (0, "設定")
    assert FakeFind.executed < 10


def test_no_term_or_a_term_not_in_the_document_finds_nothing():
    doc = FakeWordDoc("砂糖\r")
    assert opener._find_in_word(doc, "", "砂糖") is None
    assert opener._find_in_word(doc, "塩", "塩") is None


def test_words_too_long_for_words_find_are_not_looked_for():
    find = FakeFind(FakeRange(FakeWordDoc("x" * 300), 0, 300))
    assert opener._search(find, "x" * 256) is False
    assert opener._search(find, "x" * 255) is True


def test_carets_and_spaces_are_written_as_words_find_needs_them():
    find = FakeFind(FakeRange(FakeWordDoc("a^b  c"), 0, 6))
    assert opener._search(find, "a^b c") is True
    assert find.Text == "a^^b^wc" and find.Wrap == 0 and find.MatchCase is False and find.MatchWildcards is False


def test_a_word_without_full_and_half_width_matching_still_searches():
    class NoByte(FakeFind):
        def __setattr__(self, name, value):
            if name == "MatchByte":
                raise ComError("not a Japanese Word")
            super().__setattr__(name, value)

    find = NoByte(FakeRange(FakeWordDoc("abc"), 0, 3))
    assert opener._search(find, "b") is True


def test_words_around_a_term_at_the_edges_of_a_line_are_kept_inside_it():
    assert opener._words_around("設定を変える", "設定") == ["設定を変える"]
    assert opener._words_around("A / B: 設定", "設定") == ["B: 設定", "A / B: 設定"]  # not the cell's text alone: the term
    around = opener._words_around("ラベル: 中火に設定 / ラベル: 中火に設定", "設定")
    assert around[0] == "中火に設定" and len(around) == len(set(around))  # a repeated cell is looked for once

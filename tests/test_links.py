import json
import sys
from pathlib import Path

import pytest

from docwhere import links
from docwhere.cli import main
from docwhere.index import Index
from docwhere.links import (
    BadLink,
    NotIndexed,
    find_section,
    hit_for,
    link_for,
    parse_link,
)


@pytest.fixture(autouse=True)
def no_window(monkeypatch):
    """No GUI and no Office in tests: a page handed to the window is only recorded."""
    from docwhere import rendition, window

    shown = []
    monkeypatch.setattr(rendition, "as_pdf", lambda path, cache, export=True: None)
    monkeypatch.setattr(window, "show", lambda db, page: shown.append(Path(page)) or True)
    return shown


@pytest.fixture
def indexed(docs, tmp_path, monkeypatch):
    db = tmp_path / "cli" / "index.db"
    monkeypatch.setenv("DOCWHERE_DB", str(db))
    index = Index(db)
    index.sync(docs, workers=1)
    yield index
    index.close()


def _section(index: Index, path: Path, word: str):
    return index.db.execute(
        "SELECT c.id, c.title, c.crumb, c.body, c.anchors, f.path FROM chunks c JOIN files f ON f.id = c.file_id"
        " WHERE f.path = ? AND c.body LIKE ? ORDER BY c.id LIMIT 1", (str(path), f"%{word}%")).fetchone()


# ---- the link itself ---------------------------------------------------------------------------


def test_a_link_carries_the_file_place_quote_and_title_and_reads_back():
    url = link_for(r"C:\資料\設計書 v2.pdf", {"page": 110, "term": "x", "text": "a line"}, "接続は 30 秒で切れる。",
                   title="タイムアウトは何秒？", heading="2 CLI > 2.1 config", terms=["タイムアウト"])
    assert url.startswith("docwhere://open?path=C%3A%5C")
    assert " " not in url and "(" not in url and ")" not in url  # pasted into Markdown as is
    link = parse_link(url)
    assert link.path == r"C:\資料\設計書 v2.pdf" and link.anchor == {"page": 110}
    assert link.quote == "接続は 30 秒で切れる。" and link.title == "タイムアウトは何秒？"
    assert link.terms == ("タイムアウト",)
    assert link.heading == ""  # a page is the place: the long heading is left out
    word = parse_link(link_for(r"D:\手順書.docx", {"term": "x"}, "", heading="3 コマンド > 3.2 config"))
    assert word.anchor == {} and word.heading == "3 コマンド > 3.2 config"
    sheet = parse_link(link_for(r"\\server\share\一覧.xlsx", {"sheet": "CLI", "row": 2, "cols": ["A", "B"], "cell": "B2"}, ""))
    assert sheet.path == r"\\server\share\一覧.xlsx" and sheet.anchor == {"sheet": "CLI", "cell": "B2"}


def test_a_long_quote_is_cut_at_a_sentence_end_and_still_held_by_the_text():
    from docwhere.viewer import quote_in

    first = "あ" * 100 + "。"
    text = first + "い" * 200
    short = links.short_quote(text)
    assert short == first and quote_in(short, text)  # a cut quote is still found word for word
    assert len(links.short_quote("う" * 500)) == links.QUOTE_CHARS
    assert len(link_for(r"C:\a.pdf", {"page": 1}, "え" * 1000)) < links.MAX_URL


@pytest.mark.parametrize("url", [
    "https://open?path=C%3A%5Ca.pdf",  # another scheme
    "docwhere://run?path=C%3A%5Ca.pdf",  # another host
    "docwhere://open/x?path=C%3A%5Ca.pdf",
    "docwhere://open?path=C%3A%5Ca.pdf#frag",
    "docwhere://open?path=C%3A%5Ca.pdf&cmd=calc",  # a parameter docwhere does not make
    "docwhere://open?path=C%3A%5Ca.pdf&path=C%3A%5Cb.pdf",
    "docwhere://open?path=C%3A%5Ca.pdf&page=1e3",
    "docwhere://open?path=C%3A%5Ca.pdf&page=-1",
    "docwhere://open?path=C%3A%5Ca.xlsx&sheet=S&cell=B2%3BX",
    "docwhere://open?path=C%3A%5Ca.xlsx&row=3",  # a row without its sheet
    "docwhere://open?path=C%3A%5Ca.pdf&quote=a%0Ab",  # a control character
    "docwhere://open?path=C%3A%5Ca.pdf&title=%E2%80%AEfdp.exe",  # one that reverses the text shown
    "docwhere://open?path=a.pdf",  # relative
    "docwhere://open?path=%5Ca.pdf",
    "docwhere://open?path=%5C%5C%3F%5CC%3A%5Ca.pdf",  # a device path
    "docwhere://open?path=C%3A%5Ca.pdf%3Astream",
    "docwhere://open?path=C%3A%5Ca.pdf&quote=" + "a" * 401,
    "docwhere://open?path=C%3A%5Ca.pdf&" + "&".join(["term=a"] * 6),
    "docwhere://open?" + "path=" + "a" * 5000,
    'docwhere://open?path=C%3A%5Ca.pdf" --unregister "',
    "docwhere://open",
    "docwhere://open?quote=x",
])
def test_anything_but_a_link_docwhere_makes_is_refused(url):
    with pytest.raises(BadLink):
        parse_link(url)


def test_a_trailing_slash_after_the_host_is_taken():
    assert parse_link("docwhere://open/?path=C%3A%5Ca.pdf&page=2").anchor == {"page": 2}


# ---- finding the section again -----------------------------------------------------------------


def test_a_link_reaches_only_files_in_the_index(indexed, docs, monkeypatch):
    from docwhere import window

    touched = []
    monkeypatch.setattr(window, "allowed", lambda *a, **k: touched.append(a))
    pdf = docs / "sub" / "設計書.pdf"
    for path in (str(docs / "not-indexed.pdf"), rf"{docs}\sub\..\..\..\Windows\win.ini", r"\\elsewhere\share\設計書.pdf"):
        with pytest.raises(NotIndexed):
            find_section(indexed, parse_link(link_for(path, {"page": 1}, "config")))
    assert touched == []  # refused by the index before the file (or a share) is reached
    found = find_section(indexed, parse_link(link_for(rf"{docs}\sub\..\sub\設計書.pdf", {"page": 2}, "")))
    assert Path(found.row["path"]) == pdf and touched


def test_a_file_gone_since_it_was_read_is_said_to_be_gone(indexed, docs):
    pdf = docs / "sub" / "設計書.pdf"
    url = link_for(str(pdf), {"page": 3}, "config --force skips checks")
    pdf.unlink()
    with pytest.raises(NotIndexed, match="見つかりません"):
        find_section(indexed, parse_link(url))


def test_a_link_finds_its_section_after_the_file_is_read_again(indexed, docs):
    import pymupdf

    pdf = docs / "sub" / "設計書.pdf"
    row = _section(indexed, pdf, "skips checks")
    url = link_for(str(pdf), {"page": 3}, "config --force skips checks")
    # read again with a page put in front: every id and the quote's page change
    doc = pymupdf.open(pdf)
    doc.new_page(0).insert_text((72, 72), "0 Cover")
    data = doc.tobytes()
    doc.close()
    pdf.write_bytes(data)
    indexed.forget(docs, keep_excludes=True)
    indexed.sync(docs, workers=1)
    moved = _section(indexed, pdf, "skips checks")
    assert (moved["id"], json.loads(moved["anchors"])) != (row["id"], json.loads(row["anchors"]))
    found = find_section(indexed, parse_link(url))
    assert "skips checks" in found.row["body"] and found.quoted
    assert hit_for(found, parse_link(url))["anchor"]["page"] == 4  # where the quote is now, not the link's page


def test_without_the_quote_the_place_then_the_heading_is_taken(indexed, docs):
    pdf = docs / "sub" / "設計書.pdf"
    found = find_section(indexed, parse_link(link_for(str(pdf), {"page": 2}, "a sentence the file no longer has")))
    assert not found.quoted and found.anchor == {"page": 2}
    word = docs / "運用マニュアル.docx"
    found = find_section(indexed, parse_link(link_for(str(word), {}, "", heading="コマンド > backup コマンド")))
    assert "backup はデータを退避する" in found.row["body"]
    with pytest.raises(LookupError):
        find_section(indexed, parse_link(link_for(str(word), {}, "", heading="ない見出し")))


def test_a_sheet_link_lands_on_the_quoted_row(indexed, docs):
    book = docs / "コマンド一覧.xlsx"
    link = parse_link(link_for(str(book), {"sheet": "CLI", "cell": "B3"}, "データ退避"))
    hit = hit_for(find_section(indexed, link), link)
    assert hit["anchor"]["row"] == 3 and hit["anchor"]["cell"] == "B3" and hit["location"] == "CLI!B3"


# ---- the command -------------------------------------------------------------------------------


def test_link_prints_a_link_that_opens_the_reading_view_with_the_quote_framed(indexed, docs, capsys, no_window):
    pdf = docs / "sub" / "設計書.pdf"
    row = _section(indexed, pdf, "skips checks")
    assert main(["link", "--id", str(row["id"]), "--quote", "config --force skips checks", "--title", "force とは"]) == 0
    url = capsys.readouterr().out.strip()
    assert parse_link(url).anchor == {"page": 3}
    assert main(["link", "--id", str(row["id"]), "--markdown"]) == 0
    assert capsys.readouterr().out.startswith("[設計書.pdf p.3](docwhere://open?")

    assert main(["link", "--", url]) == 0
    page = no_window[-1].read_text(encoding="utf-8")
    assert "force とは" in page and "config --force skips checks" in page
    # the quote was found word for word, so it is framed as evidence
    assert "特定できませんでした" not in page and "一致しません" not in page


def test_a_link_that_cannot_be_opened_says_why(indexed, docs, capsys, monkeypatch):
    assert main(["link", "--", "docwhere://open?path=C%3A%5Cnowhere%5Ca.pdf"]) == 2
    assert "インデックスにない" in capsys.readouterr().err
    # started by Windows without a console: said in a message box instead
    said = []
    monkeypatch.setattr(links, "message_box", lambda text, title: said.append(text))
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", None)
    assert main(["link", "--", "docwhere://evil?x=1"]) == 2
    assert said and "リンクを開けませんでした" in said[0]


@pytest.mark.skipif(sys.platform != "win32", reason="the registry is Windows'")
def test_registering_writes_a_handler_for_this_user_only(monkeypatch):
    monkeypatch.setattr(links, "CLASSES_KEY", r"Software\docwhere-test-links")  # not the real class
    command = links.register()
    assert command.endswith('link -- "%1"') and "-P -m docwhere" in command
    assert links.registered() == command
    assert links.unregister() and links.registered() is None and not links.unregister()


def test_the_handler_runs_without_a_console_and_takes_one_argument():
    command = links.handler_command(Path("x") / "index.db")
    assert "pythonw.exe" in command.lower() or "python" in command.lower()
    assert "--db" in command and command.endswith('link -- "%1"')
    assert json.dumps(command)  # one line, as the registry holds it


def test_a_quote_running_over_a_line_wrap_is_found_as_the_reading_view_finds_it(indexed, docs):
    text = docs / "wrap.txt"
    text.write_text("前置き\n設定値は起動時に読み込\nまれ、検証される。\n", encoding="utf-8")
    indexed.sync(docs, workers=1)
    found = find_section(indexed, parse_link(link_for(str(text), {"line": 1}, "設定値は起動時に読み込まれ、検証される。")))
    assert found.quoted and "検証" in found.row["body"]
    assert hit_for(found, parse_link(link_for(str(text), {}, "設定値は起動時に読み込まれ、検証される。")))["anchor"]["line"] == 2


def test_the_markdown_copy_of_a_reading_view_links_each_piece_of_evidence(docs):
    from docwhere.viewer import _md_link

    pdf = docs / "sub" / "設計書.pdf"
    hit = {"path": str(pdf), "anchor": {"page": 2, "text": "config"}, "crumb": "2 CLI", "title": "2.1 config", "terms": ["config"]}
    md = _md_link(hit, {"quote": "config command reads settings", "page": 3, "row": None}, "設定の質問")
    url = md[len(" [開く]("):-1]
    link = parse_link(url)
    assert md.startswith(" [開く](docwhere://open") and link.anchor == {"page": 3} and link.quote.startswith("config command")
    # a wiki page is not a file this machine can open
    assert _md_link({**hit, "path": "http://wiki.example/display/OPS/x"}, {"quote": "q", "page": None, "row": None}, "") == ""

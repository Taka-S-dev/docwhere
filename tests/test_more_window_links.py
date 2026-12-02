"""docwhere:// links: every part of a link from outside is checked before anything is looked up,
and a link that passes lands on the section it names."""

from __future__ import annotations

import sys
import types
from urllib.parse import quote as encode

import pytest

from docwhere import links
from docwhere.index import Index
from docwhere.links import BadLink, NotIndexed, find_section, hit_for, link_for, parse_link


def _url(**params) -> str:
    return "docwhere://open?" + "&".join(f"{k}={encode(str(v), safe='')}" for k, v in params.items())


# ---- what a link may hold ---------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "file:///C:/a.pdf",
    "javascript:alert(1)//docwhere://open?path=C%3A%5Ca.pdf",
    "docwhere:open?path=C%3A%5Ca.pdf",  # no host at all
    "docwhere://user@open?path=C%3A%5Ca.pdf",
    "docwhere://open:80?path=C%3A%5Ca.pdf",
    "docwhere:///open?path=C%3A%5Ca.pdf",
    "docwhere://open?path",  # a field without its value
    "docwhere://open?=C%3A%5Ca.pdf",
    "docwhere://open?path=C%3A%5Ca.pdf&&page=1",
    "docwhere://open?path=C%3A%5C%FF.pdf",  # not UTF-8
    "docwhere://open?path=C%3A%5Ca.pdf&page=%EF%BC%91",  # a full-width digit
    "docwhere://open?path=C%3A%5Ca.pdf&page=007",
    "docwhere://open?path=C%3A%5Ca.pdf&page=0",
    "docwhere://open?path=C%3A%5Ca.pdf&page=123456789",
    "docwhere://open?path=C%3A%5Ca.xlsx&sheet=S&cell=b2",
    "docwhere://open?path=C%3A%5Ca.xlsx&sheet=S&cell=AAAA1",
    "docwhere://open?path=C%3A%5Ca.xlsx&sheet=S&cell=A0",
    "docwhere://open?path=C%3A%5Ca.xlsx&cell=B2",  # a cell without its sheet
    "docwhere://open?path=C%3A%5Ca.xlsx&sheet=S",  # a sheet without its row
    "docwhere://open?path=C%3A%5Ca.pdf&quote=a&quote=b",
    "docwhere://open?path=C%3A%5Ca.pdf&Path=C%3A%5Cb.pdf",  # keys are case-sensitive: an unknown one
    "docwhere://open?path=C%3A%5Ca.pdf&title=a%09b",  # a tab
    "docwhere://open?path=C%3A%5Ca.pdf&title=a%7Fb",  # delete
    "docwhere://open?path=C%3A%5Ca.pdf&title=a%C2%85b",  # next line (C1)
    "docwhere://open?path=C%3A%5Ca.pdf%00.txt",
    "docwhere://open?path=C%3A%5Ca.pdf&term=%E2%81%A6x",  # isolate: reorders what is shown
    "docwhere://open?path=C%3A%5Ca.pdf&heading=%E2%80%8Fx",
    "docwhere://open?path=C%3A%5Ca.pdf&heading=%D8%9Cx",
    "docwhere://open?path=C%3A%5Ca.pdf &page=1",  # a raw space
    "docwhere://open?path=C%3Aa.pdf",  # relative to the drive's current folder
    "docwhere://open?path=..%5C..%5Ca.pdf",
    "docwhere://open?path=%2E%5Ca.pdf",
    "docwhere://open?path=C%3A",
    "docwhere://open?path=%5C%5C.%5Cpipe%5Cdocwhere",  # a device: the window's own pipe
    "docwhere://open?path=%2F%2F%3F%2FC%3A%2Fa.pdf",  # a device path written with slashes
    "docwhere://open?path=C%3A%5Ca%3F.pdf",
    "docwhere://open?path=C%3A%5Ca%7C.pdf",
    "docwhere://open?path=C%3A%5Ca.pdf%3AZone.Identifier",
])
def test_a_link_from_outside_is_refused_unless_every_part_is_one_docwhere_makes(url):
    with pytest.raises(BadLink):
        parse_link(url)


@pytest.mark.parametrize("value", [None, b"docwhere://open?path=C%3A%5Ca.pdf", 42, ""])
def test_anything_but_text_is_refused(value):
    with pytest.raises(BadLink):
        parse_link(value)


def test_too_many_fields_are_refused_before_they_are_read():
    url = "docwhere://open?path=C%3A%5Ca.pdf&" + "&".join(f"x{i}=1" for i in range(100))
    with pytest.raises(BadLink):
        parse_link(url)


@pytest.mark.parametrize("key, limit", [("quote", 400), ("title", 200), ("term", 64), ("heading", 300), ("sheet", 64)])
def test_each_part_may_be_as_long_as_its_limit_and_no_longer(key, limit):
    extra = {"sheet": {"row": 2}}.get(key, {})
    parse_link(_url(path=r"C:\a.pdf", **{key: "あ" * limit}, **extra))
    with pytest.raises(BadLink):
        parse_link(_url(path=r"C:\a.pdf", **{key: "あ" * (limit + 1)}, **extra))


def test_a_path_may_be_as_long_as_its_limit_and_no_longer():
    path = "C:\\" + "a" * (links.LIMITS["path"] - 7) + ".pdf"
    assert len(path) == links.LIMITS["path"] and parse_link(_url(path=path)).path == path
    with pytest.raises(BadLink):
        parse_link(_url(path=path[:-4] + "a.pdf"))


def test_a_link_pasted_with_the_line_break_after_it_is_taken():
    assert parse_link("  docwhere://open?path=C%3A%5Ca.pdf&page=3\r\n").anchor == {"page": 3}


def test_scheme_and_host_are_taken_in_any_case():
    assert parse_link("DocWhere://OPEN?path=C%3A%5Ca.pdf").path == r"C:\a.pdf"


@pytest.mark.parametrize("written, read", [
    ("C:/パン/レシピ.pdf", r"C:\パン\レシピ.pdf"),
    (r"C:\パン\..\..\レシピ.pdf", r"C:\レシピ.pdf"),  # folded by its text alone
    (r"c:\a\.\b.pdf", r"c:\a\b.pdf"),
    ("//bakery-nas/share/レシピ.pdf", r"\\bakery-nas\share\レシピ.pdf"),
    (r"\\bakery-nas\share\a\..\b.pdf", r"\\bakery-nas\share\b.pdf"),
])
def test_full_paths_of_drives_and_shares_are_read_as_windows_reads_them(written, read):
    assert parse_link(_url(path=written)).path == read


def test_an_empty_term_is_dropped_and_the_title_is_put_on_one_line():
    link = parse_link(_url(path=r"C:\a.pdf", term="  ", title="  焼き   時間は？  ") + "&term=%E7%84%BC%E6%88%90")
    assert link.terms == ("焼成",) and link.title == "焼き 時間は？"


def test_a_file_name_holding_url_characters_comes_back_as_it_was():
    path = r"C:\パン&ケーキ\#1 =100% + α; 'x'.pdf"
    quote = "a+b=c & 100% #1"
    link = parse_link(link_for(path, {"page": 2}, quote, title="?&=#"))
    assert (link.path, link.quote, link.title, link.anchor) == (path, quote, "?&=#", {"page": 2})


def test_a_link_names_a_relative_file_by_its_full_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert parse_link(link_for("レシピ.pdf", None)).path == str(tmp_path / "レシピ.pdf")


def test_only_the_place_of_a_hit_is_carried_and_only_when_it_is_well_formed():
    assert links.place_of({"page": 0, "slide": -1, "line": "3", "term": "x", "text": "y"}) == {}
    assert links.place_of({"slide": 2, "line": 9}) == {"slide": 2, "line": 9}
    assert links.place_of({"sheet": "原価", "cell": "b2", "row": 2}) == {"sheet": "原価", "row": 2}  # a bad cell: its row
    assert links.place_of({"sheet": "", "row": 2}) == {} and links.place_of({"sheet": "S", "row": 0}) == {}
    assert links.place_of({"row": 2}) == {}


def test_terms_are_carried_cleaned_cut_and_at_most_five():
    link = parse_link(link_for(r"C:\a.pdf", {}, terms=["", "  ", "ｶﾞｽ", "x" * 100, "a", "b", "c", "d", "e"]))
    assert link.terms == ("ガス", "x" * links.LIMITS["term"], "a", "b", "c")


def test_a_long_title_and_heading_are_cut_to_fit():
    link = parse_link(link_for(r"C:\a.docx", {}, title="question " * 200, heading="heading " * 200))
    assert len(link.title) <= links.LIMITS["title"] and len(link.heading) == links.LIMITS["heading"]


def test_a_link_that_would_be_too_long_to_open_drops_what_is_only_shown_and_keeps_the_place():
    path = r"C:\レシピ集\食パン.docx"
    url = link_for(path, {}, "生地を一晩寝かせる。" * 20, title="質問" * 200, heading="見出し" * 50,
                   terms=["発酵" * 30] * 5)
    assert len(url) <= links.MAX_URL
    link = parse_link(url)
    assert link.path == path and link.quote == links.short_quote("生地を一晩寝かせる。" * 20)
    assert link.terms == () and link.title == ""  # dropped before the heading, which is a Word file's only place
    assert link.heading == "見出し" * 50


def test_a_long_quote_with_no_sentence_end_near_the_limit_is_cut_at_the_limit():
    text = "短い。" + "あ" * 300
    assert links.short_quote(text) == text[:links.QUOTE_CHARS]
    assert links.short_quote("あ" * 159 + " " + "い" * 10) == "あ" * 159  # no space left at the end
    assert links.short_quote("  強力粉\n  を量る ") == "強力粉 を量る"


def test_the_longest_link_docwhere_makes_is_one_it_reads_back(tmp_path):
    path = "C:\\" + "\\".join(["フォルダ" * 10] * 6) + "\\レシピ.pdf"
    url = link_for(path, {"page": 9999}, "あ" * 1000, title="い" * 1000, terms=["う" * 100] * 9)
    assert len(url) <= links.MAX_URL
    link = parse_link(url)
    assert link.path == path and link.anchor == {"page": 9999}


# ---- finding the section a link names ---------------------------------------------------------


@pytest.fixture
def bakery(tmp_path, monkeypatch):
    from openpyxl import Workbook

    folder = tmp_path / "bakery"
    folder.mkdir()
    (folder / "手順.md").write_text(
        "# 仕込み\n生地を冷蔵庫で一晩寝かせる。\n粉をふるう。\n\n"
        "# 成形\n丸めてから型に入れる。\n\n"
        "# 翌日\n生地を冷蔵庫で一晩寝かせる。\n朝に焼く。\n",
        encoding="utf-8")
    wb = Workbook()
    ws = wb.active
    ws.title = "100%_原価"
    ws.append(["品名", "原価"])
    ws.append(["食パン", "120"])
    ws.append(["バゲット", "90"])
    other = wb.create_sheet("100X原価")
    other.append(["品名", "原価"])
    other.append(["クロワッサン", "70"])
    other.append(["マフィン", "60"])
    wb.save(folder / "原価表.xlsx")
    db = tmp_path / "index" / "index.db"
    index = Index(db)
    index.sync(folder, workers=1)
    yield index, folder
    index.close()


def test_a_quote_found_in_two_sections_lands_on_the_one_nearest_the_link(bakery):
    index, folder = bakery
    path = str(folder / "手順.md")
    late = find_section(index, parse_link(link_for(path, {"line": 10}, "生地を冷蔵庫で一晩寝かせる。")))
    early = find_section(index, parse_link(link_for(path, {"line": 2}, "生地を冷蔵庫で一晩寝かせる。")))
    assert late.quoted and early.quoted
    assert late.row["title"] == "翌日" and early.row["title"] == "仕込み"


def test_a_section_holding_the_whole_quote_wins_over_one_holding_only_its_start(bakery):
    index, folder = bakery
    path = str(folder / "手順.md")
    found = find_section(index, parse_link(link_for(path, {"line": 2}, "生地を冷蔵庫で一晩寝かせる。朝に焼く。")))
    assert found.quoted and found.row["title"] == "翌日"


def test_a_sheet_whose_name_holds_wildcards_is_found_by_its_own_name(bakery):
    index, folder = bakery
    book = str(folder / "原価表.xlsx")
    link = parse_link(link_for(book, {"sheet": "100%_原価", "row": 3}, ""))
    found = find_section(index, link)
    assert not found.quoted and "バゲット" in found.row["body"]
    hit = hit_for(found, link)
    assert hit["anchor"]["sheet"] == "100%_原価" and hit["anchor"]["row"] == 3
    with pytest.raises(LookupError):
        find_section(index, parse_link(link_for(book, {"sheet": "100%_原価", "row": 99}, "")))


def test_a_cell_named_on_another_row_than_the_quote_is_not_kept(bakery):
    index, folder = bakery
    book = str(folder / "原価表.xlsx")
    link = parse_link(link_for(book, {"sheet": "100X原価", "cell": "B2"}, "マフィン"))
    hit = hit_for(find_section(index, link), link)
    assert hit["anchor"]["row"] == 3 and hit["anchor"]["cell"] == "A3"  # where the quote is, not B2


def test_a_link_to_a_place_of_another_kind_falls_back_to_the_heading(bakery):
    index, folder = bakery
    path = str(folder / "手順.md")
    found = find_section(index, parse_link(_url(path=path, page=1, heading="成形")))
    assert found.row["title"] == "成形" and found.anchor == {}


def test_a_link_to_a_file_not_in_the_index_never_reaches_the_file(bakery, tmp_path, monkeypatch):
    index, folder = bakery
    from docwhere import window

    monkeypatch.setattr(window, "allowed", lambda *a, **k: pytest.fail("the file was looked at"))
    stray = tmp_path / "stray.md"
    stray.write_text("# x\n生地を冷蔵庫で一晩寝かせる。\n", encoding="utf-8")
    for path in (str(stray), str(folder / "未登録.md"), str(folder / ".." / "stray.md"), r"\\bakery-nas\share\手順.md"):
        with pytest.raises(NotIndexed, match="インデックスにない"):
            find_section(index, parse_link(link_for(path, {"line": 2}, "生地を冷蔵庫で一晩寝かせる。")))


def test_a_link_reaches_an_indexed_file_whatever_the_case_of_its_path(bakery):
    index, folder = bakery
    found = find_section(index, parse_link(link_for(str(folder / "手順.md").upper(), {}, "丸めてから型に入れる。")))
    assert found.quoted and found.row["title"] == "成形"


def test_distances_between_places(bakery):
    assert links._distance({"page": 3}, {}) == 0
    assert links._distance({"page": 3}, {"page": 7}) == 4
    assert links._distance({"line": 3}, {"page": 7}) == sys.maxsize
    assert links._distance({"sheet": "A", "row": 2}, {"sheet": "A", "cell": "C9"}) == 7
    assert links._distance({"sheet": "B", "row": 2}, {"sheet": "A", "row": 2}) == sys.maxsize
    assert links._distance({"sheet": "A"}, {"sheet": "A", "row": 2}) == sys.maxsize


# ---- registering with Windows -----------------------------------------------------------------


@pytest.fixture
def registry(monkeypatch):
    """A stand-in for the registry, so the user's own is never touched."""
    keys: dict[str, dict] = {}

    class Key:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def create(root, path, reserved, access):
        parts = path.split("\\")
        for i in range(1, len(parts) + 1):
            keys.setdefault("\\".join(parts[:i]), {})
        return Key(path)

    def open_key(root, path, reserved=0, access=0):
        if path not in keys:
            raise FileNotFoundError(path)
        return Key(path)

    def enum(key, i):
        children = sorted(k for k in keys if k.startswith(key.path + "\\") and "\\" not in k[len(key.path) + 1:])
        if i >= len(children):
            raise OSError("no more")
        return children[i].rsplit("\\", 1)[1]

    def delete(root, path):
        if any(k.startswith(path + "\\") for k in keys):
            raise PermissionError("has subkeys")
        del keys[path]

    def query(root, path):
        if path not in keys:
            raise FileNotFoundError(path)
        return keys[path].get("", "")

    fake = types.SimpleNamespace(
        HKEY_CURRENT_USER="HKCU", KEY_WRITE=2, KEY_READ=1, REG_SZ=1,
        CreateKeyEx=create, OpenKey=open_key, EnumKey=enum, DeleteKey=delete, QueryValue=query,
        SetValueEx=lambda key, name, reserved, kind, value: keys[key.path].__setitem__(name, value),
    )
    monkeypatch.setitem(sys.modules, "winreg", fake)
    return keys


def test_registering_writes_the_url_protocol_and_the_command(registry, tmp_path):
    command = links.register(tmp_path / "my index" / "index.db")
    root = registry[links.CLASSES_KEY]
    assert root == {"": "URL:docwhere", "URL Protocol": ""}
    assert registry[links.CLASSES_KEY + r"\shell\open\command"][""] == command
    assert f'--db "{(tmp_path / "my index" / "index.db").resolve()}"' in command
    assert links.registered() == command


def test_unregistering_removes_every_key_it_wrote(registry):
    registry["Software\\Classes\\other"] = {"": "kept"}
    links.register()
    assert links.unregister() is True
    assert sorted(registry) == ["Software", "Software\\Classes", "Software\\Classes\\other"]
    assert links.registered() is None and links.unregister() is False


def test_the_handler_falls_back_to_python_when_there_is_no_windowless_python(tmp_path, monkeypatch):
    exe = tmp_path / "py env" / "python.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(exe))
    assert links.handler_command().startswith(f'"{exe}" -P -m docwhere link -- "%1"'[:len(str(exe)) + 2])
    (exe.parent / "pythonw.exe").write_bytes(b"")
    assert links.handler_command().startswith(f'"{exe.parent / "pythonw.exe"}"')


def test_a_message_box_is_shown_on_top_with_a_warning(monkeypatch):
    import ctypes

    shown = []
    monkeypatch.setattr(ctypes.windll.user32, "MessageBoxW", lambda owner, text, title, flags: shown.append((text, title, flags)))
    links.message_box("リンクを開けませんでした", "docwhere")
    text, title, flags = shown[0]
    assert (text, title) == ("リンクを開けませんでした", "docwhere") and flags & 0x30 and flags & 0x40000

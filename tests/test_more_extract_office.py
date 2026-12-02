"""Excel, PowerPoint and Word files at their edges, and the legacy binary formats taken apart from
crafted bytes (no Office needed)."""

from __future__ import annotations

import datetime
import struct
from pathlib import Path

import pytest

from docwhere import extractors
from docwhere.extractors import extract, is_serial, msdoc, msppt, notes
from docwhere.extractors.excel import ROWS_PER_CHUNK
from docwhere.extractors.legacy import _XlsSheet


# ---- Excel ---------------------------------------------------------------------------------------

def test_a_sheet_of_many_rows_is_cut_into_parts_each_led_by_the_header(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "在庫"
    ws.append(["品名", "数量"])
    for i in range(ROWS_PER_CHUNK * 2 + 5):
        ws.append([f"パン{i}", i])
    wb.save(tmp_path / "big.xlsx")
    chunks = extract(tmp_path / "big.xlsx")
    assert len(chunks) == 3
    assert all(c.lines[0] == "品名\t数量" and c.anchors[0]["header"] for c in chunks)
    assert chunks[-1].lines[-1] == f"パン{ROWS_PER_CHUNK * 2 + 4}\t{ROWS_PER_CHUNK * 2 + 4}"
    assert sum(len(c.lines) - 1 for c in chunks) == ROWS_PER_CHUNK * 2 + 5  # every row once


def test_a_very_wide_row_keeps_every_cell_and_names_each_column(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append([f"c{i}" for i in range(300)])
    wb.save(tmp_path / "wide.xlsx")
    [chunk] = extract(tmp_path / "wide.xlsx")
    assert chunk.lines[0].split("\t")[-1] == "c299"
    assert chunk.anchors[0]["cols"][-1] == "KN"


def test_empty_sheets_and_blank_cells_give_no_lines(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    wb.active["B3"] = "   "
    wb.create_sheet("空")
    wb.create_sheet("値")["C7"] = 42
    wb.save(tmp_path / "sparse.xlsx")
    [chunk] = extract(tmp_path / "sparse.xlsx")
    assert (chunk.title, chunk.lines, chunk.anchors) == ("値", ["42"], [{"sheet": "値", "row": 7, "cols": ["C"]}])


def test_no_header_is_looked_for_past_the_first_rows_of_single_cells(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    for i in range(12):
        ws.append([f"note {i}"])
    ws.append(["late", "pair"])
    wb.save(tmp_path / "notes.xlsx")
    [chunk] = extract(tmp_path / "notes.xlsx")
    assert not any(a.get("header") for a in chunk.anchors)
    assert chunk.lines[-1] == "late\tpair"


def test_a_row_of_numbers_first_means_the_sheet_has_no_header(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append([2024, 2025])
    wb.active.append(["a", "b"])
    wb.save(tmp_path / "nums.xlsx")
    [chunk] = extract(tmp_path / "nums.xlsx")
    assert chunk.lines == ["2024\t2025", "a\tb"] and not any(a.get("header") for a in chunk.anchors)


# ---- .xls cells as xlrd gives them ---------------------------------------------------------------

class _FakeBook:
    def __init__(self, rows):
        import xlrd

        self.name = "古い表"
        self._rows = [[xlrd.sheet.Cell(kind, value) for kind, value in row] for row in rows]
        self.nrows = len(rows)
        self.ncols = max(map(len, rows))

    def row(self, r):
        return self._rows[r]


def test_xls_cells_are_given_as_openpyxl_gives_xlsx_cells():
    import xlrd

    sheet = _FakeBook([[
        (xlrd.XL_CELL_TEXT, "温度"), (xlrd.XL_CELL_NUMBER, 30.0), (xlrd.XL_CELL_NUMBER, 0.5),
        (xlrd.XL_CELL_BOOLEAN, 1), (xlrd.XL_CELL_ERROR, 0x07), (xlrd.XL_CELL_ERROR, 0x99),
        (xlrd.XL_CELL_EMPTY, ""), (xlrd.XL_CELL_BLANK, ""),
        (xlrd.XL_CELL_DATE, 45383.0), (xlrd.XL_CELL_DATE, 0.375), (xlrd.XL_CELL_DATE, -5.0),
    ]])
    cells = next(_XlsSheet(sheet, 0).iter_rows())
    assert [c.value for c in cells] == [
        "温度", 30, 0.5, True, "#DIV/0!", "#VALUE!", None, None,
        datetime.datetime(2024, 4, 1), datetime.time(9, 0), -5.0,
    ]
    assert [c.column_letter for c in cells[:3]] == ["A", "B", "C"] and cells[0].row == 1


def test_an_xls_is_read_in_a_pooled_reader_and_never_alone():
    assert not is_serial(Path("a.xls"))


# ---- PowerPoint ----------------------------------------------------------------------------------

def test_slide_text_in_groups_tables_and_untitled_slides_is_read(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    blank = prs.slides.add_slide(prs.slide_layouts[6])
    group = blank.shapes.add_group_shape()
    group.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1)).text_frame.text = "グループ内"
    table = blank.shapes.add_table(2, 2, Inches(1), Inches(3), Inches(4), Inches(1)).table
    for (r, c), text in {(0, 0): "品名", (0, 1): "価格", (1, 0): "食パン", (1, 1): "300円"}.items():
        table.cell(r, c).text = text
    prs.slides.add_slide(prs.slide_layouts[6])  # an empty slide gives no section
    prs.save(tmp_path / "deck.pptx")
    [chunk] = extract(tmp_path / "deck.pptx")
    assert chunk.title == "" and chunk.anchors == [{"slide": 1}]
    assert chunk.lines == ["グループ内", "品名: 食パン / 価格: 300円"]


# ---- Word ----------------------------------------------------------------------------------------

def test_numbered_headings_are_counted_and_an_empty_heading_is_no_section(tmp_path):
    from docx import Document

    doc = Document()
    doc.add_heading("", 1)
    doc.add_heading("材料", 1)
    doc.add_paragraph("粉")
    doc.add_heading("手順", 1)
    doc.add_heading("こねる", 2)
    doc.add_paragraph("十分")
    doc.save(tmp_path / "plain.docx")
    assert [c.crumb for c in extract(tmp_path / "plain.docx")] == ["材料", "手順", "手順 > こねる"]


def test_a_word_document_with_nothing_in_it_has_no_sections(tmp_path):
    from docx import Document

    Document().save(tmp_path / "empty.docx")
    assert extract(tmp_path / "empty.docx") == []
    assert notes() == []


# ---- the compound file of .doc and .ppt, crafted ----------------------------------------------

_END, _FREE, _FATSECT, _NONE = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD, 0xFFFFFFFF


def _compound(streams: dict[str, bytes], shift: int = 9) -> bytes:
    """A compound file of 512-byte sectors holding ``streams`` at its top level. The mini stream
    cutoff is 0, so every stream lies in ordinary sectors."""
    size = 1 << shift
    data_sectors, chains, at = [], [], 2  # sector 0: the FAT, sector 1: the directory
    for body in streams.values():
        n = max(1, -(-len(body) // size))
        chains.append((at, len(body)))
        padded = body + b"\0" * (n * size - len(body))
        data_sectors += [padded[i * size:(i + 1) * size] for i in range(n)]
        at += n
    fat = [_FATSECT, _END]
    for start, length in chains:
        n = max(1, -(-length // size))
        fat += [start + k + 1 for k in range(n - 1)] + [_END]
    fat += [_FREE] * (size // 4 - len(fat))
    assert len(streams) <= 3 and len(fat) == size // 4

    def entry(name: str, kind: int, child: int, right: int, start: int, length: int) -> bytes:
        raw = name.encode("utf-16-le") + b"\0\0"
        e = bytearray(128)
        e[: len(raw)] = raw
        struct.pack_into("<H", e, 0x40, len(raw))
        e[0x42] = kind
        struct.pack_into("<III", e, 0x44, _NONE, right, child)
        struct.pack_into("<II", e, 0x74, start, length)
        return bytes(e)

    names = list(streams)
    directory = entry("Root Entry", 5, 1 if names else _NONE, _NONE, _END, 0)
    for i, (name, (start, length)) in enumerate(zip(names, chains), 1):
        directory += entry(name, 2, _NONE, i + 1 if i < len(names) else _NONE, start, length)
    directory += b"\0" * (size - len(directory))

    header = bytearray(512)
    header[:8] = bytes.fromhex("D0CF11E0A1B11AE1")
    struct.pack_into("<HHHHH", header, 0x18, 0x3E, 3, 0xFFFE, shift, 6)
    struct.pack_into("<III", header, 0x2C, 1, 1, 0)  # FAT sectors, first directory sector, transaction
    struct.pack_into("<IIIII", header, 0x38, 0, _END, 0, _END, 0)  # cutoff, minifat, count, difat, count
    struct.pack_into("<I", header, 0x4C, 0)
    header[0x50:] = b"\xff" * (512 - 0x50)
    return bytes(header) + struct.pack(f"<{size // 4}I", *fat) + directory + b"".join(data_sectors)


def _fib(n_fib: int = 0xC1, flags: int = 0, csw: int = 14, cslw: int = 22) -> bytes:
    word = bytearray(1024)
    struct.pack_into("<HH", word, 0, 0xA5EC, n_fib)
    struct.pack_into("<H", word, 0x0A, flags)
    struct.pack_into("<H", word, 0x20, csw)
    struct.pack_into("<H", word, 0x22 + 2 * csw, cslw)
    return bytes(word)


def test_the_compound_file_builder_is_read_back_by_the_reader():
    cfb = msdoc._Compound(_compound({"WordDocument": b"abc" * 300, "1Table": b"t"}))
    assert cfb.stream("WordDocument") == b"abc" * 300
    assert cfb.stream("1Table") == b"t"
    assert cfb.stream("Data") is None


@pytest.mark.parametrize("streams, reason", [
    ({"Other": b"x"}, "no WordDocument stream"),
    ({"WordDocument": b"\0" * 64}, "not a Word document"),
    ({"WordDocument": _fib(n_fib=0x65)}, "Word 95 or older"),
    ({"WordDocument": _fib(flags=0x0100), "1Table": b"\0"}, "password protected"),
    ({"WordDocument": _fib(flags=0x8000)}, "obfuscated"),
    ({"WordDocument": _fib(flags=0x0200), "0Table": b"\0"}, "no table stream"),
    ({"WordDocument": _fib(cslw=4), "0Table": b"\0"}, "short file information block"),
])
def test_a_doc_that_cannot_be_read_as_word_reads_it_says_why(tmp_path, streams, reason):
    path = tmp_path / "crafted.doc"
    path.write_bytes(_compound(streams))
    with pytest.raises(msdoc.Unsupported, match=reason):
        msdoc.extract(path)


def test_a_compound_file_with_a_sector_size_of_its_own_is_refused():
    data = bytearray(_compound({"WordDocument": b"x"}))
    struct.pack_into("<H", data, 0x1E, 10)
    with pytest.raises(msdoc.Unsupported, match="sector size"):
        msdoc._Compound(bytes(data))


def test_a_stream_whose_chain_loops_is_refused():
    data = bytearray(_compound({"WordDocument": b"x" * 1500}))
    struct.pack_into("<I", data, 512 + 4 * 3, 2)  # sector 3 leads back to sector 2
    with pytest.raises(msdoc.Unsupported, match="chain is broken"):
        msdoc._Compound(bytes(data)).stream("WordDocument")


def test_a_stream_longer_than_its_sectors_is_refused():
    data = bytearray(_compound({"WordDocument": b"x" * 100}))
    struct.pack_into("<I", data, 512 + 512 + 128 + 0x78, 5000)  # the entry says 5000 bytes
    with pytest.raises(msdoc.Unsupported, match="shorter than it says"):
        msdoc._Compound(bytes(data)).stream("WordDocument")


def test_a_directory_pointing_past_its_entries_is_refused():
    data = bytearray(_compound({"WordDocument": b"x"}))
    struct.pack_into("<I", data, 512 + 512 + 128 + 0x48, 40)  # a right sibling that is not there
    with pytest.raises(msdoc.Unsupported, match="directory is broken"):
        msdoc._Compound(bytes(data))


def _current_user(token: int = 0xE391C05F, offset: int = 0) -> bytes:
    return struct.pack("<IIIII", 20, 0, 0, token, offset) + b"\0" * 12


@pytest.mark.parametrize("streams, reason", [
    ({"Current User": _current_user()}, "not a PowerPoint 97-2003"),
    ({"Current User": _current_user(), "PowerPoint Document": b"\0" * 16, "EncryptedSummary": b"x"},
     "password protected"),
    ({"Current User": b"\0" * 8, "PowerPoint Document": b"\0" * 16}, "short Current User"),
    ({"Current User": _current_user(0xF3D1C4DF), "PowerPoint Document": b"\0" * 16}, "password protected"),
    ({"Current User": _current_user(0x12345678), "PowerPoint Document": b"\0" * 16}, "PowerPoint 95 or older"),
    ({"Current User": _current_user(offset=4), "PowerPoint Document": b"\0" * 16}, "list of saves is broken"),
    ({"Current User": _current_user(offset=0), "PowerPoint Document": b"\0" * 64}, "IndexError|does not hold together"),
    ({"Current User": _current_user(offset=8), "PowerPoint Document": b"\0" * 64}, "not where it is said to be"),
])
def test_a_ppt_that_cannot_be_read_as_powerpoint_reads_it_says_why(tmp_path, streams, reason):
    path = tmp_path / "crafted.ppt"
    path.write_bytes(_compound(streams))
    with pytest.raises(msppt.Unsupported, match=reason):
        msppt.extract(path)


def test_a_legacy_file_over_the_size_limit_is_refused_before_it_is_read(tmp_path, monkeypatch):
    import docwhere.index as index_module

    monkeypatch.setattr(index_module, "MAX_FILE_BYTES", 10)
    for ext, reader in ((".doc", msdoc), (".ppt", msppt)):
        path = tmp_path / f"big{ext}"
        path.write_bytes(b"\0" * 100)
        with pytest.raises(ValueError, match="limit on files read"):
            reader.extract(path)


def test_a_crafted_doc_in_a_pooled_reader_is_handed_to_word_with_its_reason_kept(tmp_path, monkeypatch):
    monkeypatch.setenv(extractors.DOC_READER_ENV, "fast")
    path = tmp_path / "locked.doc"
    path.write_bytes(_compound({"WordDocument": _fib(flags=0x0100), "1Table": b"\0"}))
    extractors.set_worker("pooled")
    try:
        with pytest.raises(extractors.NeedsApplication) as raised:
            extract(path)
    finally:
        extractors.set_worker(None)
    assert raised.value.__cause__ is None  # handed on, not reported as this reader's failure

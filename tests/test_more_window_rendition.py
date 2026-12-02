"""PDF exports of Word and PowerPoint files (Office stood in for), their cache, and excerpts."""

from __future__ import annotations

import os
import time
import types
from pathlib import Path

import pymupdf
import pytest

from docwhere import rendition, workers
from docwhere.extractors import legacy


def _office_file(path: Path, data: bytes = b"word file") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def exports(monkeypatch):
    """An export that writes a small PDF instead of starting Office; ``ok`` says how it ends."""
    made = {"calls": [], "ok": True, "write": True}

    def export(src, out, ext):
        made["calls"].append((src, out, ext))
        if made["write"]:
            out.write_bytes(b"%PDF-1.7 partial")
        return made["ok"]

    monkeypatch.setattr(rendition, "_export_apart", export)
    return made


# ---- the cache --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["手順.pdf", "原価.xlsx", "メモ.txt", "noext"])
def test_only_word_and_powerpoint_files_are_exported(tmp_path, exports, name):
    assert rendition.as_pdf(str(_office_file(tmp_path / name)), tmp_path / "cache") is None
    assert exports["calls"] == []


@pytest.mark.parametrize("name", ["手順.DOCX", "手順.docm", "古い手順.doc", "説明会.PPTX", "説明会.pptm", "古い説明会.ppt"])
def test_every_word_and_powerpoint_kind_is_exported_whatever_the_case_of_its_extension(tmp_path, exports, name):
    out = rendition.as_pdf(str(_office_file(tmp_path / name)), tmp_path / "cache")
    assert out is not None and out.parent == tmp_path / "cache" and out.suffix == ".pdf"
    assert exports["calls"][0][2] == Path(name).suffix.lower()


def test_a_file_that_is_gone_has_no_export(tmp_path, exports):
    assert rendition.as_pdf(str(tmp_path / "gone.docx"), tmp_path / "cache") is None
    assert exports["calls"] == []


def test_without_exporting_only_an_earlier_export_is_given(tmp_path, exports):
    doc = str(_office_file(tmp_path / "手順.docx"))
    cache = tmp_path / "cache"
    assert rendition.as_pdf(doc, cache, export=False) is None and exports["calls"] == []
    made = rendition.as_pdf(doc, cache)
    assert rendition.as_pdf(doc, cache, export=False) == made and len(exports["calls"]) == 1


def test_a_failed_export_leaves_nothing_behind(tmp_path, exports):
    exports["ok"] = False  # Office wrote half a file, then failed
    cache = tmp_path / "cache"
    assert rendition.as_pdf(str(_office_file(tmp_path / "手順.docx")), cache) is None
    assert list(cache.iterdir()) == []


def test_an_export_said_to_succeed_without_a_file_is_no_export(tmp_path, exports):
    exports["write"] = False
    assert rendition.as_pdf(str(_office_file(tmp_path / "手順.docx")), tmp_path / "cache") is None


def test_a_file_changed_since_its_export_is_exported_again(tmp_path, exports):
    doc = _office_file(tmp_path / "手順.docx")
    cache = tmp_path / "cache"
    first = rendition.as_pdf(str(doc), cache)
    doc.write_bytes(b"word file, edited")
    second = rendition.as_pdf(str(doc), cache)
    assert second != first and len(exports["calls"]) == 2
    later = time.time() + 60
    os.utime(doc, (later, later))  # saved again with the same size
    assert rendition.as_pdf(str(doc), cache) not in (first, second)


def test_files_of_the_same_name_in_other_folders_get_their_own_export(tmp_path, exports):
    cache = tmp_path / "cache"
    a = rendition.as_pdf(str(_office_file(tmp_path / "a" / "手順.docx")), cache)
    b = rendition.as_pdf(str(_office_file(tmp_path / "b" / "手順.docx")), cache)
    assert a != b


def test_exports_made_by_an_older_version_are_not_reused(tmp_path, exports, monkeypatch):
    doc = str(_office_file(tmp_path / "手順.docx"))
    cache = tmp_path / "cache"
    old = rendition.as_pdf(doc, cache)
    monkeypatch.setattr(rendition, "EXPORT_VERSION", rendition.EXPORT_VERSION + 1)
    assert rendition.as_pdf(doc, cache) != old and len(exports["calls"]) == 2


def test_old_exports_are_pruned_when_a_new_one_is_made_but_excerpts_are_not(tmp_path, exports, monkeypatch):
    monkeypatch.setattr(rendition, "RENDITION_RETENTION", {"min_keep": 1, "max_keep": 2, "max_age": 10**9, "max_bytes": 10**9})
    cache = tmp_path / "cache"
    excerpt = cache / "excerpts" / "x-0123456789abcdef0123.pdf"
    excerpt.parent.mkdir(parents=True)
    excerpt.write_bytes(b"%PDF")
    stale = time.time() - 3600
    made = []
    for i in range(4):
        out = rendition.as_pdf(str(_office_file(tmp_path / f"{i}.docx", f"doc {i}".encode())), cache)
        os.utime(out, (stale + i, stale + i))
        made.append(out)
    assert [p.exists() for p in made] == [False, False, True, True]
    assert excerpt.exists()


# ---- the export itself ------------------------------------------------------------------------


@pytest.mark.parametrize("failure, result, ok", [(None, True, True), (None, False, False), ("timed out", None, False),
                                                  ("worker died", True, False)])
def test_an_export_counts_only_when_its_worker_finished_and_said_so(tmp_path, monkeypatch, failure, result, ok):
    seen = []

    def run(tasks, job, count, timeout):
        seen.append((tasks, job, count, timeout))
        yield workers.Outcome(tasks[0], result=result, failure=failure)

    monkeypatch.setattr(workers, "run", run)
    src, out = tmp_path / "手順.docx", tmp_path / "out.pdf"
    assert rendition._export_apart(src, out, ".docx") is ok
    tasks, job, count, timeout = seen[0]
    assert tasks[0].args == (str(out), ".docx") and tasks[0].serial and job is rendition._export_job
    assert count == 1 and timeout == rendition.EXPORT_TIMEOUT


def test_an_export_whose_worker_gave_nothing_back_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "run", lambda *a, **k: iter(()))
    assert rendition._export_apart(tmp_path / "a.docx", tmp_path / "a.pdf", ".docx") is False


def test_the_worker_removes_a_half_written_export_when_office_fails(tmp_path, monkeypatch):
    out = tmp_path / "out.pdf"

    def broken(src, out_path, ext):
        out_path.write_bytes(b"%PDF half")
        raise OSError("Word stopped answering")

    monkeypatch.setattr(rendition, "_export", broken)
    assert rendition._export_job(str(tmp_path / "a.docx"), str(out), ".docx") is False
    assert not out.exists()
    monkeypatch.setattr(rendition, "_export", lambda src, out_path, ext: None)
    assert rendition._export_job(str(tmp_path / "a.docx"), str(out), ".docx") is True


class _Document:
    def __init__(self, fail: bool = False):
        self.calls, self.fail = [], fail

    def ExportAsFixedFormat(self, *args, **kwargs):
        self.calls.append(("export", args, kwargs))
        if self.fail:
            raise RuntimeError("export failed")

    def SaveAs(self, *args):
        self.calls.append(("save", args))
        if self.fail:
            raise RuntimeError("save failed")

    def Close(self, **kwargs):
        self.calls.append(("close", kwargs))


@pytest.mark.parametrize("fail", [False, True])
def test_word_exports_with_heading_bookmarks_and_closes_without_saving(tmp_path, monkeypatch, fail):
    doc = _Document(fail)
    opened = []
    monkeypatch.setattr(legacy, "open_word_document", lambda path: opened.append(path) or doc)
    monkeypatch.setattr(legacy, "_app", lambda progid: pytest.fail("PowerPoint was started for a Word file"))
    src, out = tmp_path / "手順.docx", tmp_path / "out.pdf"
    if fail:
        with pytest.raises(RuntimeError):
            rendition._export(src, out, ".docx")
    else:
        rendition._export(src, out, ".docx")
    assert opened == [src]
    assert doc.calls == [("export", (str(out), 17), {"CreateBookmarks": 1}), ("close", {"SaveChanges": 0})]


@pytest.mark.parametrize("fail", [False, True])
def test_powerpoint_opens_read_only_without_a_window_and_always_closes(tmp_path, monkeypatch, fail):
    pres = _Document(fail)
    opened, kept = [], []
    app = types.SimpleNamespace(Presentations=types.SimpleNamespace(
        Open=lambda path, **options: opened.append((path, options)) or pres))
    monkeypatch.setattr(legacy, "_app", lambda progid: app if progid == "PowerPoint.Application" else pytest.fail(progid))
    monkeypatch.setattr(legacy, "keep_personal_information", kept.append)
    src, out = tmp_path / "説明会.pptx", tmp_path / "out.pdf"
    if fail:
        with pytest.raises(RuntimeError):
            rendition._export(src, out, ".pptx")
    else:
        rendition._export(src, out, ".pptx")
    assert opened == [(str(src.resolve()), {"ReadOnly": True, "Untitled": False, "WithWindow": False})]
    assert kept == [pres]  # no question about personal information can stop the export
    assert pres.calls == [("save", (str(out), 32)), ("close", {})]


# ---- excerpts ---------------------------------------------------------------------------------


def _manual(path: Path, pages: int = 40) -> Path:
    doc = pymupdf.open()
    for i in range(1, pages + 1):
        doc.new_page().insert_text((72, 72), f"page {i} of the bakery manual")
    doc.save(path)
    doc.close()
    return path


def test_an_excerpt_keeps_the_page_numbers_of_the_whole_file(tmp_path):
    pdf = _manual(tmp_path / "manual.pdf")
    excerpts = rendition.Excerpts(tmp_path / "renditions")
    path, at = excerpts.link(str(pdf), 25)
    excerpts.close()
    with pymupdf.open(path) as part:
        assert part.page_count == 2 * rendition.EXCERPT_SPAN + 1
        assert part[at - 1].get_label() == "25" and "page 25 " in part[at - 1].get_text()


def test_an_excerpt_near_either_end_is_cut_short_there(tmp_path):
    pdf = _manual(tmp_path / "manual.pdf", pages=12)
    excerpts = rendition.Excerpts(tmp_path / "renditions")
    start, at_start = excerpts.link(str(pdf), 1)
    end, at_end = excerpts.link(str(pdf), 12)
    excerpts.close()
    assert at_start == 1 and at_end == 12 - max(1, 12 - rendition.EXCERPT_SPAN) + 1
    with pymupdf.open(start) as part:
        assert part.page_count == 1 + rendition.EXCERPT_SPAN


def test_no_excerpt_for_a_page_the_file_does_not_have_or_a_file_that_will_not_open(tmp_path):
    pdf = _manual(tmp_path / "manual.pdf", pages=5)
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"not a pdf")
    excerpts = rendition.Excerpts(tmp_path / "renditions")
    assert excerpts.link(str(pdf), 6) is None and excerpts.link(str(pdf), 0) is None
    assert excerpts.link(str(broken), 1) is None and excerpts.link(str(tmp_path / "gone.pdf"), 1) is None
    excerpts.close()


def test_the_same_excerpt_is_cut_once_and_reused_later(tmp_path, monkeypatch):
    pdf = _manual(tmp_path / "manual.pdf")
    renditions = tmp_path / "renditions"
    excerpts = rendition.Excerpts(renditions)
    first = excerpts.link(str(pdf), 20)
    assert excerpts.link(str(pdf), 20) == first
    excerpts.close()
    stale = time.time() - 3 * 86400
    os.utime(first[0], (stale, stale))
    again = rendition.Excerpts(renditions)
    monkeypatch.setattr(pymupdf.Document, "save", lambda *a, **k: pytest.fail("cut again"))
    assert again.link(str(pdf), 20) == first
    again.close()
    assert time.time() - first[0].stat().st_mtime < 60  # its age starts again from this use


def test_an_excerpt_that_cannot_be_written_leaves_no_file(tmp_path, monkeypatch):
    pdf = _manual(tmp_path / "manual.pdf")

    def full(self, *args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(pymupdf.Document, "save", full)
    excerpts = rendition.Excerpts(tmp_path / "renditions")
    assert excerpts.link(str(pdf), 3) is None
    excerpts.close()
    assert list((tmp_path / "renditions" / "excerpts").glob("*.pdf")) == []


def test_links_out_of_an_excerpt_open_the_whole_file_at_their_page(tmp_path):
    pdf = tmp_path / "manual.pdf"
    _manual(pdf)
    with pymupdf.open(pdf) as doc:
        page = doc[19]
        page.insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(72, 100, 200, 120), "page": 21})  # inside
        page.insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(72, 130, 200, 150), "page": 2})  # outside
        page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(72, 160, 200, 180), "uri": "https://example.com/pan"})
        doc.saveIncr()
    excerpts = rendition.Excerpts(tmp_path / "renditions")
    path, at = excerpts.link(str(pdf), 20)
    excerpts.close()
    with pymupdf.open(path) as part:
        found = {link["kind"]: link for link in part[at - 1].get_links()}
    first = 20 - rendition.EXCERPT_SPAN
    assert set(found) == {pymupdf.LINK_GOTO, pymupdf.LINK_GOTOR, pymupdf.LINK_URI}
    assert found[pymupdf.LINK_GOTO]["page"] == 21 - (first - 1)  # the same page, counted in the excerpt
    # a page outside: the whole file at that page, which a reader takes as a link into another file
    assert found[pymupdf.LINK_GOTOR]["page"] == 2 and Path(found[pymupdf.LINK_GOTOR]["file"]).name == "manual.pdf"
    assert found[pymupdf.LINK_URI]["uri"] == "https://example.com/pan"


# ---- finding a page in an export --------------------------------------------------------------


def test_a_page_is_found_by_the_start_of_its_text_however_wrapped_or_wide(tmp_path):
    pdf = tmp_path / "export.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "cover")
    doc.new_page().insert_text((72, 72), "Proof the dough\nfor forty minutes")
    doc.save(pdf)
    doc.close()
    assert rendition.page_with(pdf, "ＰＲＯＯＦ the dough for forty minutes, then shape") == 2
    assert rendition.page_with(pdf, "rye flour") is None
    assert rendition.page_with(pdf, "   ") is None and rendition.page_with(pdf, "") is None

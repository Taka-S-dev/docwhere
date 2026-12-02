"""The legacy files the Office checks make, with Word, Excel and PowerPoint stood in for."""

from __future__ import annotations

import types

import pytest

from docwhere import doctor
from docwhere.extractors import legacy


class Saved:
    """A document an Office application opened: saving writes the file, closing is recorded."""

    def __init__(self, log, fail=False):
        self.log, self.fail = log, fail

    def _save(self, path, fmt):
        if self.fail:
            raise OSError("ディスクがいっぱいです")
        self.log.append(("saved", path, fmt))
        open(path, "wb").close()

    def SaveAs2(self, path, FileFormat):
        self._save(path, FileFormat)

    def SaveAs(self, path, FileFormat=None):
        self._save(path, FileFormat)

    def Close(self, SaveChanges=None):
        self.log.append(("closed",))


def _apps(monkeypatch, log, fail=False):
    opened = []

    def open_word(source):
        opened.append(("word", source.name))
        return Saved(log, fail)

    def app(progid):
        def open_(path, *args, **options):
            opened.append((progid, path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1], options))
            return Saved(log, fail)

        collection = types.SimpleNamespace(Open=open_)
        return types.SimpleNamespace(Workbooks=collection, Presentations=collection)

    monkeypatch.setattr(legacy, "open_word_document", open_word)
    monkeypatch.setattr(legacy, "_app", app)
    return opened


@pytest.mark.parametrize(("kind", "name", "fmt"), [("word", "probe.doc", 0), ("excel", "probe.xls", 56),
                                                   ("powerpoint", "probe.ppt", 1)])
def test_each_probe_is_made_from_a_new_file_saved_in_the_old_format_and_closed(tmp_path, monkeypatch, kind, name, fmt):
    log = []
    opened = _apps(monkeypatch, log)
    out = doctor._make_legacy(kind, tmp_path)
    assert out == tmp_path / name and out.exists()
    assert log == [("saved", str(out), fmt), ("closed",)]
    source = {"word": "probe.docx", "excel": "probe.xlsx", "powerpoint": "probe.pptx"}[kind]
    assert opened[0][1] == source and (tmp_path / source).exists()


def test_excel_and_powerpoint_open_the_source_read_only_and_out_of_sight(tmp_path, monkeypatch):
    opened = _apps(monkeypatch, [])
    doctor._make_legacy("excel", tmp_path)
    doctor._make_legacy("powerpoint", tmp_path)
    assert opened[0][2] == {"ReadOnly": True, "AddToMru": False}
    assert opened[1][2] == {"ReadOnly": True, "WithWindow": False}


@pytest.mark.parametrize("kind", ["word", "excel", "powerpoint"])
def test_a_document_that_cannot_be_saved_is_still_closed(tmp_path, monkeypatch, kind):
    log = []
    _apps(monkeypatch, log, fail=True)
    with pytest.raises(OSError):
        doctor._make_legacy(kind, tmp_path)
    assert log == [("closed",)]


def test_the_word_source_carries_the_token_and_a_link(tmp_path, monkeypatch):
    import docx

    _apps(monkeypatch, [])
    doctor._make_legacy("word", tmp_path)
    source = docx.Document(tmp_path / "probe.docx")
    assert doctor.TOKEN in [p.text for p in source.paragraphs] and "INCLUDETEXT" in source.element.xml

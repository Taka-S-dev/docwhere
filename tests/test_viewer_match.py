"""Whether a quote is really in the document: found however the document wraps or writes it,
held against the whole of it, and shown as found only where it is framed."""

from __future__ import annotations

import json
from pathlib import Path

import pymupdf
import pytest

from docwhere.cli import main


@pytest.fixture(autouse=True)
def no_window(monkeypatch):
    from docwhere import rendition, window

    monkeypatch.setattr(rendition, "as_pdf", lambda path, cache, export=True: None)
    monkeypatch.setattr(window, "show", lambda db, page: True)


def _manual(tmp_path: Path, pages: dict[int, str], count: int = 6, toc: bool = False) -> Path:
    """A PDF whose page 1 is the search hit and whose other pages hold ``pages`` (page -> text)."""
    folder = tmp_path / "manual"
    folder.mkdir()
    doc = pymupdf.open()
    for i in range(1, count + 1):
        page = doc.new_page()
        page.insert_text((72, 72), "timeout overview" if i == 1 else f"page {i} body")
        if i in pages:
            page.insert_text((60, 120), pages[i], fontname="japan", fontsize=9)
    if toc:
        doc.set_toc([[1, f"chapter {i}", i] for i in range(1, count + 1)])
    doc.save(folder / "m.pdf")
    return folder


def _view(folder: Path, tmp_path: Path, capsys, monkeypatch, *args) -> tuple[str, str]:
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "cli" / "index.db"))
    assert main(["search", "timeout", "--in", str(folder), "--json"]) == 0
    capsys.readouterr()
    assert main(["view", "--no-open", "1", *args]) == 0
    out = capsys.readouterr()
    return Path(out.out.strip()).read_text(encoding="utf-8"), out.err


def _hero(html: str) -> str:
    return html[html.index('<section class="answer"') : html.index("</section>")]


def test_a_quote_whose_start_wraps_onto_the_next_line_is_found(tmp_path, capsys, monkeypatch):
    # the document breaks the line inside the first 24 characters of the quote
    folder = _manual(tmp_path, {5: "再試行の回数は\n設定ファイルの retry_count で変える。"})
    html, err = _view(folder, tmp_path, capsys, monkeypatch, "--quote", "再試行の回数は設定ファイルの retry_count で変える。")
    assert "quotes found: 1/1" in err
    hero = _hero(html)
    assert '<span class="status ok">原文と一致</span>' in hero
    assert '<a class="closeup" href="#ev1-spot" ' in hero
    assert '<figure class="page has-evidence" id="hit1-p5"' in html


def test_a_quote_written_in_full_width_letters_is_found(tmp_path, capsys, monkeypatch):
    folder = _manual(tmp_path, {4: "最大ＲＥＴＲＹ回数は５回までとする。"})
    html, err = _view(folder, tmp_path, capsys, monkeypatch, "--quote", "最大retry回数は5回までとする。")
    assert "quotes found: 1/1" in err and 'id="ev1-spot"' in html


def test_the_whole_quote_is_found_past_the_first_few_sections_that_start_like_it(tmp_path, capsys, monkeypatch):
    # seven sections start as the quote does; only the last one says all of it
    pages = {i: f"アップロードに失敗したときの再試行の上限回数は、設定によらず {i - 1} 回で、それを超えると止まる。" for i in range(2, 9)}
    pages[8] = "アップロードに失敗したときの再試行の上限回数は、設定によらず 9 回で、そのあとは管理者に知らせる。"
    folder = _manual(tmp_path, pages, count=9, toc=True)
    quote = "アップロードに失敗したときの再試行の上限回数は、設定によらず 9 回で、そのあとは管理者に知らせる。"
    html, err = _view(folder, tmp_path, capsys, monkeypatch, "--quote", quote)
    assert "quotes found: 1/1" in err and "partly" not in err
    assert '<a href="#ev1-spot">p.8</a>' in _hero(html)


def test_a_quote_with_an_invented_ending_shows_where_it_parts_from_the_document(tmp_path, capsys, monkeypatch):
    folder = _manual(tmp_path, {5: "ログの保存期間は 30 日で、過ぎたものは自動で消える。"})
    html, err = _view(folder, tmp_path, capsys, monkeypatch, "--quote", "ログの保存期間は 30 日で、管理者が手で消す。")
    assert "partly found" in err
    hero = _hero(html)
    assert '<span class="status part">途中まで一致</span>' in hero
    # the shared start and the first part that differs are marked, in the quote and in the document
    assert '<mark class="same">ログの保存期間は 30 日で、</mark><mark class="diff">管理者が手で消す。</mark>' in hero
    assert '<mark class="same">ログの保存期間は 30 日で、</mark><mark class="diff">過ぎたものは自動で</mark>' in hero
    # its page is shown, framed dashed and tagged as such, never as evidence
    assert '<figure class="page has-partial" id="hit1-p5"' in html and 'class="page has-evidence' not in html
    assert "引用をコピー" not in hero


def test_a_page_is_not_marked_as_evidence_when_the_frame_could_not_be_drawn(tmp_path, capsys, monkeypatch):
    from docwhere import viewer

    folder = _manual(tmp_path, {5: "最大の同時接続数は 200 とする。"})
    monkeypatch.setattr(viewer, "_closeup", lambda *args, **kwargs: {})  # the quote is not found on the page
    html, err = _view(folder, tmp_path, capsys, monkeypatch, "--quote", "最大の同時接続数は 200 とする。")
    assert "quotes found: 1/1" in err  # the section holds it
    hero = _hero(html)
    assert "この節に書かれていますが、ページの上の位置は示せませんでした。" in hero
    assert 'id="hit1-p5"' in html and 'class="page has-evidence' not in html and 'class="tag ev-tag"' not in html


def test_a_short_quote_found_several_times_is_shown_nearest_the_hit_and_counted(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "manual"
    folder.mkdir()
    doc = pymupdf.open()
    page = doc.new_page()
    for y in (100, 300, 500):
        page.insert_text((72, y), "set the value to 30")
    page.insert_text((72, 520), "timeout overview")
    doc.save(folder / "m.pdf")
    html, _ = _view(folder, tmp_path, capsys, monkeypatch, "--quote", "set the value to 30")
    hero = _hero(html)
    assert "この文はこのページに 3 か所あります" in hero
    spot = html[html.index('id="ev1-spot"') : html.index('id="ev1-spot"') + 300]
    top = float(spot.split("top:", 1)[1].split("%", 1)[0])
    assert top > 50  # the one beside the hit line, low on the page


def test_evidence_is_numbered_alike_in_the_answer_the_list_and_on_the_page(tmp_path, capsys, monkeypatch):
    folder = _manual(tmp_path, {2: "ログの保存期間は 30 日とする。", 3: "最大の同時接続数は 200 とする。"})
    html, _ = _view(folder, tmp_path, capsys, monkeypatch, "--quote", "ログの保存期間は 30 日とする。",
                    "--quote", "最大の同時接続数は 200 とする。", "--quote", "どこにもない文", "--answer", "30 日")
    hero = _hero(html)
    assert '<p class="answer-label">AI の回答（資料とは照合していません）</p>' in hero
    for no in (1, 2):
        assert f'id="ev{no}" data-ev="{no}" data-target="ev{no}-spot"' in hero
        assert f'<span class="spot-no">{no}</span>' in html
    assert '<span class="status none">資料に見つかりません</span>' in hero
    # one button copies the answer and the numbered evidence with their sources, as Markdown
    md = json.loads(json.dumps(hero.split('data-copy-md="', 1)[1].split('"', 1)[0]))
    assert "30 日" in md and "1. 「ログの保存期間は 30 日とする。」（" in md and "m.pdf、p.2）" in md and "3. 「どこにもない文」（資料に見つかりません）" in md


def test_the_quote_is_marked_in_the_text_across_lines_and_widths():
    from docwhere.viewer import _mark

    quote = "再試行の回数の上限は設定ファイルの retry_count で変える。"
    first, marked = _mark("前の文。再試行の回数の上限は", [], [quote])
    assert marked and first == '前の文。<mark class="ans">再試行の回数の上限は</mark>'
    last, marked = _mark("設定ファイルの retry_count で変える。次の文", [], [quote])
    assert marked and last.startswith('<mark class="ans">設定ファイルの retry_count で変える。</mark>')
    wide, _ = _mark("ＣＯＮＦＩＧ は", ["config"], [])
    assert wide == "<mark>ＣＯＮＦＩＧ</mark> は"


def test_a_page_two_hits_of_one_file_share_is_drawn_once(tmp_path, capsys, monkeypatch):
    folder = tmp_path / "manual"
    folder.mkdir()
    doc = pymupdf.open()
    for i in range(1, 5):
        doc.new_page().insert_text((72, 100), f"timeout rule {i}" if i in (2, 3) else f"page {i} body")
    doc.set_toc([[1, f"chapter {i}", i] for i in range(1, 5)])
    doc.save(folder / "m.pdf")
    monkeypatch.setenv("DOCWHERE_DB", str(tmp_path / "cli" / "index.db"))
    assert main(["search", "timeout", "--in", str(folder), "--json", "--per-file", "5"]) == 0
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert len(hits) == 2
    assert main(["view", "--no-open", "-P", "1"]) == 0
    html = Path(capsys.readouterr().out.strip()).read_text(encoding="utf-8")
    # p.2 and p.3 are in both hits' ranges: each of the four pages is drawn once
    assert html.count('src="data:image/jpeg;base64,') == 4
    assert "同じ資料のページは上に表示しています" in html
    assert "資料 1 件（該当 2 か所）" in html


def test_wiki_quotes_are_held_against_the_whole_text():
    from docwhere.wiki.view import _locate

    hits = [{"n": 1, "wiki": "w", "page_id": "1", "title": "運用", "crumb": "運用 > 再試行"}]
    sections = {("w", "1"): [{"id": 0, "crumb": "運用 > 再試行", "title": "再試行",
                              "body": "失敗したら 3 回まで\n再試行する。そのあとは止まる。", "anchors": "[]", "fragment": ""}]}
    exact = _locate("失敗したら 3 回まで再試行する。", hits, sections, {1: 0})
    assert exact["hit"] is not None and exact["match"] == "exact"
    invented = _locate("失敗したら 3 回まで再試行する。そのあとは管理者を呼ぶ。", hits, sections, {1: 0})
    assert invented["hit"] is not None and invented["match"] == "partial" and invented["parts"]
    assert _locate("どこにも書いていない文です。", hits, sections, {1: 0})["hit"] is None

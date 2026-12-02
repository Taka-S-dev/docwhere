"""Hits as one local HTML page, and PDF pages as images with the terms and the answer marked.

The page is a single self-contained file: document text is escaped, images are inlined as
data: URIs and a Content-Security-Policy forbids scripts and every network request, so
nothing from the documents can run or leave the machine when the page is opened.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import time
import unicodedata
from contextvars import ContextVar
from pathlib import Path

from docwhere.index import Index
from docwhere.model import display_lines, norm
from docwhere.search import CELL_SEP, location_label

STATIC_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"  # no page script ever runs; see window.py
VIEW_DPI = 140  # the image fills about half the window; lower blurs 8pt table text on 150% displays
SNAP_DPI = 150  # sharp enough for small table text when the image is read back
JPEG_QUALITY = 75
MAX_PAGE_IMAGES = 20  # each page is ~150-300 KB inlined
DAY = 24 * 3600
MB = 1024 * 1024
# Saved pages and snapshots are pruned whenever a new one is written. The newest few always
# stay, so a page open in a browser tab is not deleted from under it; beyond those a file
# goes once there are too many, it is too old, or the folder has grown too heavy.
VIEW_RETENTION = {"min_keep": 10, "max_keep": 50, "max_age": 14 * DAY, "max_bytes": 200 * MB}
SNAP_RETENTION = {"min_keep": 5, "max_keep": 30, "max_age": 1 * DAY, "max_bytes": 100 * MB}
VIEW_PATTERN = "[0-9]*.html"  # result pages; index.html is the history page
TERM_COLOR = (0.74, 0.85, 1.0)  # pale blue wash when no answer is marked
TERM_UNDERLINE = (0.12, 0.31, 0.55)  # manual blue, once the answer is marked
QUOTE_COLOR = (1.0, 0.76, 0.1)  # highlighter
QUOTE_BORDER = (0.75, 0.42, 0.0)
PARTIAL_COLOR = (1.0, 0.9, 0.62)  # the start of a quote that goes on otherwise: a fainter highlighter
MIN_QUOTE_LINE = 8  # a line this long that lies inside a multi-line quote is part of it
CLOSEUP_DPI = 220  # the close-up is a narrow strip, so it can be sharp and still small
CLOSEUP_MARGIN = 26  # points shown above and below the answer: a strip of a few lines, not a page


def render_page(
    path: str,
    page_no: int,
    terms: list[str],
    dpi: int,
    fmt: str = "png",
    quotes: list[str] = (),
    closeup: bool = False,
    source=None,
    circles: list = (),
    around: list = (),
    partial: list[str] = (),
    occurrence: int | None = None,
) -> bytes:
    """Page ``page_no`` (1-based) of a PDF with ``terms`` marked and each ``quotes`` highlighted.
    Each of ``circles`` (a figure's rectangle) is ringed; with ``closeup`` and no quotes the
    close-up is the ringed figure and ``around`` (its caption).

    A quote is the sentence that answers the question, chosen by whoever read the hit; the
    terms only show why the page matched. With ``closeup`` only a strip of the page around
    the quotes is rendered (LookupError when none is on the page). The marks are added to
    an in-memory copy only; the file is never written. ``source`` is the PDF already open,
    for callers that keep it open: the page is copied out of it so it stays unmarked.

    ``partial`` are the starts of quotes that go on otherwise than the document: marked more
    faintly and framed with a dashed line, so they are not taken for evidence. ``occurrence``
    picks which of several places a quote is found the close-up is cut around.
    """
    import pymupdf

    if source is not None:
        if not 1 <= page_no <= source.page_count:
            raise LookupError(f"{Path(path).name} に {page_no} ページ目はありません")
        doc = pymupdf.open()
        doc.insert_pdf(source, from_page=page_no - 1, to_page=page_no - 1, links=False)
        page_no = 1
    else:
        doc = pymupdf.open(path)
    with doc:
        if not 1 <= page_no <= doc.page_count:
            raise LookupError(f"{Path(path).name} に {page_no} ページ目はありません")
        page = doc[page_no - 1]
        quote_rects = _find(page, quotes)
        partial_rects = _find(page, partial)
        if closeup and not quote_rects and not partial_rects and not circles:
            raise LookupError(f"the quote is not on p.{page_no}")
        for rects in _find(page, terms):
            for rect in rects:
                # once the answer is marked, terms are only underlined so the answer stands out
                mark = page.add_underline_annot(rect) if quotes else page.add_highlight_annot(rect)
                mark.set_colors(stroke=TERM_UNDERLINE if quotes else TERM_COLOR)
                mark.update()
        for rects in quote_rects:
            for rect in rects:
                mark = page.add_highlight_annot(rect)
                mark.set_colors(stroke=QUOTE_COLOR)
                mark.update()
            frame = page.add_rect_annot(_union(rects) + (-3, -3, 3, 3))
            frame.set_colors(stroke=QUOTE_BORDER)
            frame.set_border(width=1.2)
            frame.update()
        for rects in partial_rects:
            for rect in rects:
                mark = page.add_highlight_annot(rect)
                mark.set_colors(stroke=PARTIAL_COLOR)
                mark.update()
            frame = page.add_rect_annot(_union(rects) + (-3, -3, 3, 3))
            frame.set_colors(stroke=QUOTE_BORDER)
            frame.set_border(width=1.2, dashes=[3, 2])
            frame.update()
        rings = [_ring(pymupdf.Rect(r)) & page.rect for r in circles]
        for rect in rings:
            ring = page.add_circle_annot(rect)
            ring.set_colors(stroke=QUOTE_BORDER)
            ring.set_border(width=2.5)
            ring.update()
        clip = None
        if closeup:
            if chosen := quote_rects or partial_rects:
                if occurrence is not None and 0 <= occurrence < len(chosen):
                    chosen = [chosen[occurrence]]
                around, margin = _union([r for rects in chosen for r in rects]), CLOSEUP_MARGIN
            else:  # a figure: the ring and the caption
                around, margin = _union(rings + [pymupdf.Rect(r) for r in around]), 10
            # the full width of the text column (or of the ring, when wider), so no line is cut short
            text = [pymupdf.Rect(b[:4]) for b in page.get_text("blocks")]
            left = min([r.x0 for r in text] + [around.x0], default=page.rect.x0)
            right = max([r.x1 for r in text] + [around.x1], default=page.rect.x1)
            top, bottom = around.y0 - margin, around.y1 + margin
            # move each edge out to the line it would cut through, so no line is sliced in half
            for block in page.get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    y0, y1 = line["bbox"][1], line["bbox"][3]
                    if y0 < top < y1:
                        top = y0 - 4
                    if y0 < bottom < y1:
                        bottom = y1 + 4
            clip = pymupdf.Rect(left - 12, top, right + 12, bottom) & page.rect
        pix = page.get_pixmap(dpi=dpi, annots=True, clip=clip)
        return pix.tobytes("jpeg", jpg_quality=JPEG_QUALITY) if fmt == "jpeg" else pix.tobytes("png")


def _find(page, needles: list[str]) -> list[list]:
    """Every occurrence of each needle on the page, as one rectangle per text line it covers.

    Matching runs on NFKC-folded, lower-cased text without whitespace, the same folding the
    index applies, so a needle copied from a snippet is found even where the PDF itself
    holds full-width characters or breaks the sentence across lines.
    """
    import pymupdf

    chars, boxes, lines = [], [], []
    for block in page.get_text("rawdict")["blocks"]:
        for li, line in enumerate(block.get("lines", [])):
            for span in line["spans"]:
                for ch in span["chars"]:
                    for c in fold_marks(unicodedata.normalize("NFKC", ch["c"]).lower()):
                        if not c.isspace():
                            chars.append(c)
                            boxes.append(ch["bbox"])
                            lines.append((block["number"], li))
    hay = "".join(chars)
    found = []
    for needle in needles:
        needle = "".join(fold_marks(unicodedata.normalize("NFKC", needle).lower()).split())
        start = 0
        while needle and (i := hay.find(needle, start)) >= 0:
            per_line: dict[tuple, pymupdf.Rect] = {}
            for j in range(i, i + len(needle)):
                per_line[lines[j]] = per_line.get(lines[j], pymupdf.Rect(boxes[j])) | pymupdf.Rect(boxes[j])
            found.append(list(per_line.values()))
            start = i + len(needle)
    return found


# Marks Japanese text writes with either of two code points that look alike (Windows and other
# systems map the same Shift_JIS character differently): a quote typed with one must still find
# the page that holds the other. NFKC already folds the full-width forms (～ to ~, － to -).
_LOOKALIKES = {"〜": "~", "−": "-", "―": "—", "∥": "‖"}
_FOLD_MARKS = str.maketrans(_LOOKALIKES)
_AMBIGUOUS = set(_LOOKALIKES) | set(_LOOKALIKES.values())


def fold_marks(text: str) -> str:
    """``text`` with each look-alike mark replaced by one form, for comparing quotes with text."""
    return text.translate(_FOLD_MARKS)


def _union(rects: list):
    out = rects[0]
    for r in rects[1:]:
        out = out | r
    return out


# what opening or rendering a PDF that moved or changed since indexing raises (PyMuPDF's
# FileDataError is a RuntimeError; a page past the end is a LookupError from render_page)
UNREADABLE_PDF = (OSError, RuntimeError, ValueError, LookupError)
FIGURE_RING = 4  # points between a figure's corners and the ring drawn around it


def _ring(rect):
    """The ellipse box whose ellipse passes just outside the corners of ``rect``: an ellipse
    drawn in ``rect`` itself would cut them off."""
    import pymupdf

    rx, ry = rect.width / 2 * 2**0.5 + FIGURE_RING, rect.height / 2 * 2**0.5 + FIGURE_RING
    c = (rect.tl + rect.br) / 2
    return pymupdf.Rect(c.x - rx, c.y - ry, c.x + rx, c.y + ry)
FIGURE_MIN = (40, 30)  # smaller images and drawings (icons, rules, bullets) are not figures
FIGURE_NEAR = 144  # a caption further than this (2 inches) from every figure names none of them


def figures_on(page) -> list:
    """The figures of a page, top to bottom then left to right: embedded images and clusters of
    vector drawings (diagrams, charts), merged where they overlap. Found from the page's layout,
    not its text, so a figure that is only a picture is found too; a full-page image (a scan)
    is not taken for a figure."""
    import pymupdf

    rects = [pymupdf.Rect(i["bbox"]) for i in page.get_image_info()]
    try:
        rects += [pymupdf.Rect(r) for r in page.cluster_drawings()]
    except (AttributeError, ValueError, RuntimeError):
        pass  # an older PyMuPDF, or drawings it cannot group
    whole = page.rect.get_area()
    rects = [r & page.rect for r in rects]
    rects = [r for r in rects if r.width >= FIGURE_MIN[0] and r.height >= FIGURE_MIN[1] and r.get_area() < 0.9 * whole]
    merged: list = []
    for r in rects:
        r = pymupdf.Rect(r)
        while (other := next((m for m in merged if m.intersects(r)), None)) is not None:
            merged.remove(other)
            r |= other
        merged.append(r)
    return sorted(merged, key=lambda r: (round(r.y0 / 20), r.x0))


def figure_near(page, label: str):
    """(figure, the label's rectangle) for the figure that ``label`` (its caption, or a label
    inside it) names on ``page``, or None."""
    found = _find(page, [label])
    figures = figures_on(page)
    if not (found and figures):
        return None
    text = _union(found[0])

    def gap(fig) -> float:
        dx = max(fig.x0 - text.x1, text.x0 - fig.x1, 0)
        dy = max(fig.y0 - text.y1, text.y0 - fig.y1, 0)
        return (dx * dx + dy * dy) ** 0.5

    best = min(figures, key=gap)
    return (best, text) if gap(best) <= FIGURE_NEAR else None


def page_range(page: int, pages: int) -> range:
    """The hit page with ``pages`` pages either side (pages past either end are skipped later)."""
    return range(max(1, page - pages), page + pages + 1)


def build_html(
    index: Index,
    terms: list[str],
    hits: list[dict],
    context: int = 1,
    pages: int = 0,
    quotes: list[str] = (),
    answer: str = "",
    title: str = "",
    cut_excerpts: bool = True,
    reading: dict | None = None,
    steps: list[tuple[str, str, str]] | None = None,
    found: list | None = None,
) -> str:
    """``found``, when given, is filled with (kind, text, whether it was found) for each piece of
    evidence, so the caller can say which quotes or figures are not on the page.

    With ``cut_excerpts`` off (the page will be read in the docwhere window, which turns pages
    itself) PDF links point at the whole file and no excerpt is cut.

    ``quotes`` are the sentences that answer the question and ``answer`` a one-line summary,
    both from whoever read the hits. The page opens with the answer and, for each quote, where
    it is written with a close-up of it; the hits follow, each with its pages in page order.
    Every page that holds a quote is shown, so each piece of evidence links to its page."""
    # the evidence in the order given: ("quote", sentence, note) or ("figure", caption or p.N#K, note)
    given = steps if steps is not None else [("quote", q, "") for q in quotes]
    steps = []
    for kind, text, note in given:
        text = norm(text) if kind == "quote" else text.strip()
        if text:
            steps.append((kind, text, note))
    quotes = [t for k, t, _ in steps if k == "quote"]
    # a quoted table row is looked for on the page by its cells too, as the page shows it
    page_quotes = list(dict.fromkeys(v for q in quotes for v in ((q, _plain(q)) if is_row(q) else (q,))))
    images_left = MAX_PAGE_IMAGES
    rendered: dict[tuple[str, int], tuple | None] = {}  # (pdf, page) -> (data URI, width, height)
    failed: set[tuple[str, int]] = set()  # pages that could not be drawn: the file moved or changed
    circles: dict[tuple[str, int], list] = {}  # (pdf, page) -> the figures given as evidence there
    starts: list[str] = []  # the starts of quotes that go on otherwise, framed dashed on their pages

    def page_image(path: str, p: int, hit_terms: list[str]) -> tuple | None:
        nonlocal images_left
        key = (path, p)
        if key not in rendered and images_left > 0:
            images_left -= 1
            try:
                data = render_page(path, p, hit_terms, VIEW_DPI, "jpeg", page_quotes, circles=circles.get(key, ()), partial=starts)
                rendered[key] = (_data_uri(data), *_jpeg_size(data))
            except LookupError:
                rendered[key] = None  # past the last page
            except Exception:
                rendered[key] = None
                failed.add(key)  # the file moved or changed since indexing
        return rendered.get(key)

    from docwhere.rendition import Excerpts

    renditions = index.path.with_name("renditions")
    excerpts = Excerpts(renditions) if cut_excerpts else None
    hits = _paged_all(hits, renditions)
    cards_by_path: dict[str, dict] = {}  # each file is shown once, in the card of its first hit
    for hit in hits:
        cards_by_path.setdefault(hit["path"], hit)
    evidence = []
    for no, (kind, text, note) in enumerate(steps, 1):
        ev = _locate(index, text, hits, cards_by_path) if kind == "quote" else _locate_figure(text, hits, cards_by_path)
        ev["note"], ev["no"] = note, no
        evidence.append(ev)
        if found is not None:
            found.append((kind, text, "missing" if ev["hit"] is None else "partly" if ev["match"] == "partial" else "found"))
        if ev.get("rect") and ev["hit"] is not None:
            circles.setdefault((ev["hit"]["pdf"], ev["page"]), []).append(ev["rect"])
    starts += [ev["start"] for ev in evidence if ev["match"] == "partial" and ev["start"]]
    # the pages each piece of evidence adds to its card: framed as evidence, framed dashed as a
    # quote that departs from the document, or shown without a frame (the section holds the
    # quote, but where on the page could not be found)
    page_kinds: dict[int, dict[int, str]] = {}
    evidence_rows: dict[int, set[tuple[str, int]]] = {}
    for ev in evidence:
        if ev["hit"] is None:
            continue
        n = ev["hit"]["n"]
        if ev["row"] and ev["match"] != "partial":
            evidence_rows.setdefault(n, set()).add(ev["row"])
        if ev["page"]:
            kind = "partial" if ev["match"] == "partial" else "evidence" if ev["drawn"] else "plain"
            kinds = page_kinds.setdefault(n, {})
            if KIND_RANK[kind] > KIND_RANK.get(kinds.get(ev["page"], ""), -1):
                kinds[ev["page"]] = kind

    # Only MAX_PAGE_IMAGES pages are drawn. They go to the pages holding the evidence first, then
    # to each hit's own page, and what is left to the pages either side: taken in the order of
    # the hits, the neighbours of the first hits used them up and a later hit's evidence had none.
    paged = [h for h in hits if h["anchor"].get("page") and h.get("pdf")]
    for hit in paged:
        for p in sorted(page_kinds.get(hit["n"], ())):
            page_image(hit["pdf"], p, hit["terms"])
    for hit in paged:
        page_image(hit["pdf"], hit["anchor"]["page"], hit["terms"])
    undrawn = 0

    spots: dict[tuple[str, int], list[dict]] = {}  # (pdf, page) -> the evidence framed there
    for ev in evidence:
        if ev["hit"] is not None and ev["page"] and ev.get("spot") and ev["hit"].get("pdf"):
            spots.setdefault((ev["hit"]["pdf"], ev["page"]), []).append(ev)
    figure_of: dict[tuple[str, int], str] = {}  # (pdf, page) -> id of the one figure that shows it
    targets: dict[int, str] = {}  # hit number -> id of its hit page (or row) in this document
    shown_rows: dict[int, set] = {}
    cards = []
    for hit in hits:
        page, n = hit["anchor"].get("page"), hit["n"]
        wanted = set()
        if page and hit.get("pdf"):
            wanted = set(page_range(page, pages)) | set(page_kinds.get(n, {}))
        page_images, elsewhere = [], []
        for p in sorted(wanted):
            if (hit["pdf"], p) in figure_of:  # a page another hit of the same file already shows
                elsewhere.append((p, figure_of[(hit["pdf"], p)]))
            elif image := page_image(hit["pdf"], p, hit["terms"]):
                page_images.append((p, image))
                figure_of[(hit["pdf"], p)] = _page_id(hit, p)
        undrawn += sum(1 for p in wanted if (hit["pdf"], p) not in rendered)
        targets[n] = figure_of.get((hit.get("pdf"), page), f"hit{n}") if page else f"hit{n}"
        sheet = ""
        if _is_sheet(hit) and "row" in hit["anchor"]:
            rows = {(hit["anchor"]["sheet"], hit["anchor"]["row"])} | evidence_rows.get(n, set())
            sheet = _sheet_excerpt(index, hit, rows, quotes)
            shown_rows[n] = rows
            targets[n] = _row_id(hit, hit["anchor"]["sheet"], hit["anchor"]["row"])
        reason = "" if page_images or elsewhere else _text_only_reason(hit, wanted, rendered, failed)
        cards.append(_card(index, hit, page_images, context, quotes, sheet, page_kinds.get(n, {}), excerpts,
                           page_quotes=page_quotes, starts=starts, spots=spots, elsewhere=elsewhere, reason=reason,
                           circles=circles))
    for ev in evidence:
        if ev["hit"] is None:
            continue
        n = ev["hit"]["n"]
        figure = figure_of.get((ev["hit"].get("pdf"), ev["page"])) if ev["page"] else None
        if ev["row"] and ev["row"] in shown_rows.get(n, ()):
            ev["target"] = _row_id(ev["hit"], *ev["row"])
        elif figure:
            # straight to the frame on the page, not to the top of the page
            ev["target"] = f"ev{ev['no']}-spot" if ev.get("spot") else figure
        else:
            ev["target"] = f"hit{n}"

    from docwhere.settings import cite_mode

    cite = (cite_mode(index.path), index.root_paths())  # how a source names its file
    shown_title = title or " ".join(terms)
    answer_html = _answer_html(answer, evidence, excerpts, cite, shown_title)
    files = len(cards_by_path)
    rail = _rail_html(bool(answer_html), evidence, hits, targets, files)
    body = RESULT_BODY.format(
        layout="layout has-rail" if rail else "layout",
        rail=rail,
        title=esc(shown_title),
        query=f'<span class="terms" data-terms="{esc(" ".join(terms))}">検索語 {esc(" ".join(terms))}</span>'
              f'<span>{esc(time.strftime("%Y-%m-%d %H:%M"))}</span>',
        answer=_reading_html(reading) + _undrawn_html(undrawn) + answer_html,
        cards=(f'<h2 class="region">{_files_label(files, len(hits))}</h2>' + "".join(cards)) if cards
        else '<p class="empty">一致する箇所はありませんでした。言い方を変えて検索し直してください。</p>',
    )
    if excerpts is not None:
        excerpts.close()
    return PAGE_TEMPLATE.format(csp=STATIC_CSP, title=esc(shown_title), style=STYLE, body=body)


KIND_RANK = {"plain": 0, "partial": 1, "evidence": 2}  # one page holding several pieces is shown as the strongest


def _files_label(files: int, places: int) -> str:
    """「資料 3 件」, or with the places counted too when some file has more than one."""
    return f"資料 {files} 件" if files == places else f"資料 {files} 件（該当 {places} か所）"


def _text_only_reason(hit: dict, wanted: set, rendered: dict, failed: set) -> str:
    """Why a hit that has pages is shown as its text only, so the missing picture is not taken
    for a page without one."""
    from docwhere.rendition import SLIDE_EXTS, WORD_EXTS

    ext = Path(hit["path"]).suffix.lower()
    if ext in WORD_EXTS | SLIDE_EXTS and not hit.get("pdf"):
        return "この資料は PDF にできなかったので、ページの画像はありません。文字だけを表示しています。"
    if not (hit.get("pdf") and wanted):
        return ""
    keys = {(hit["pdf"], p) for p in wanted}
    if keys & failed:
        return "PDF を読めませんでした（検索のあとで移動・変更された可能性があります）。文字だけを表示しています。"
    if any(key not in rendered for key in keys):
        return f"ページの画像は {MAX_PAGE_IMAGES} 枚までのため、この資料は文字だけを表示しています。"
    return "このページは今の PDF にありません（検索のあとで更新された可能性があります）。文字だけを表示しています。"


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """The width and height of a JPEG, read from its frame header; (0, 0) when it has none."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01, 0xFF) or 0xD0 <= marker <= 0xD7:
            i += 1 if marker == 0xFF else 2
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return 0, 0


HISTORY_SOURCES = {"files": "手元の資料", "wiki": "wiki"}  # where a question's answer was looked for, as the history names it


def save_view(folder: Path, page: str, title: str, answer: str, sign=None, listed: bool = True, source: str = "") -> Path:
    """Write ``page`` as a new file in ``folder`` and add it to the history page there.
    ``source`` (a key of HISTORY_SOURCES) is where the answer was looked for.

    ``sign(path)``, when given, signs each page written (see window.sign_page) so the
    docwhere window will run its reader on it; signatures go with their pages when pruned.
    A page not ``listed`` (one written only for its path, never shown) is kept out of the history.

    Every view gets its own file, so an earlier question's page stays open in its browser tab
    while the next one opens in a new tab. Older pages are pruned per VIEW_RETENTION.
    """
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out, i = folder / f"{stamp}.html", 2
    while out.exists():
        out, i = folder / f"{stamp}-{i}.html", i + 1
    out.write_text(page, encoding="utf-8")
    history = _read_history(folder)
    prune(folder, VIEW_PATTERN, **VIEW_RETENTION, keep={h["file"] for h in history if h.get("kept")})

    if not listed:
        if sign is not None:
            sign(out)
        _drop_orphan_signatures(folder)
        return out
    # The same question shown again (a quote reworded, a page added, the answer put otherwise)
    # takes the place of its earlier showing: listed again and again, it pushes the other
    # questions out of the history. One the user chose to keep stays kept.
    kept = any(h.get("kept") for h in history if h.get("title") == title)
    history = [h for h in history if h.get("title") != title]
    entry = {"file": out.name, "title": title, "answer": answer, "when": time.strftime("%Y-%m-%d %H:%M"), **page_facts(page)}
    if source in HISTORY_SOURCES:
        entry["source"] = source
    if kept:
        entry["kept"] = True
    history.insert(0, entry)
    _write_history(folder, history)
    if sign is not None:
        sign(out)
        sign(folder / "index.html")
    _drop_orphan_signatures(folder)
    return out


def _read_history(folder: Path) -> list[dict]:
    """The history's entries, newest first; entries that are not well formed are skipped."""
    try:
        history = json.loads((folder / "history.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(history, list):
        return []
    out = []
    for h in history:
        if isinstance(h, dict) and isinstance(h.get("file"), str):
            out.append({**h, "file": Path(h["file"]).name, "title": str(h.get("title", "")),
                        "answer": str(h.get("answer", "")), "when": str(h.get("when", ""))})
    return out


def _write_history(folder: Path, history: list[dict]) -> None:
    """Save the history (entries whose page is gone dropped) and write the history page from it."""
    history = [h for h in history if (folder / h["file"]).exists()]
    (folder / "history.json").write_text(json.dumps(history, ensure_ascii=False, indent=1), encoding="utf-8")
    items = "".join(_history_item(h) for h in history)
    body = _HISTORY_BODY.format(min_keep=VIEW_RETENTION["min_keep"], keep=VIEW_RETENTION["max_keep"],
                                days=VIEW_RETENTION["max_age"] // DAY, mb=VIEW_RETENTION["max_bytes"] // MB,
                                items=items or '<li class="empty">まだ質問はありません。</li>')
    (folder / "index.html").write_text(PAGE_TEMPLATE.format(csp=STATIC_CSP, title="質問の履歴", style=STYLE, body=body), encoding="utf-8")


HISTORY_FILES = 3  # file names shown on a history row; the rest are counted


def _history_item(h: dict) -> str:
    name = esc(h["file"])
    facts = []
    if isinstance(h.get("evidence"), int) and h["evidence"]:
        facts.append(f"根拠 {h['evidence']} 件")
    files = [str(f) for f in h.get("files") or () if f][:50]
    if files:
        shown = "、".join(files[:HISTORY_FILES]) + (f" ほか {len(files) - HISTORY_FILES} 件" if len(files) > HISTORY_FILES else "")
        facts.append(shown)
    if h.get("source") in HISTORY_SOURCES:  # older entries did not keep it
        facts.append(HISTORY_SOURCES[h["source"]])
    kept = bool(h.get("kept"))
    tag = '<span class="tag kept-tag">残す</span>' if kept else ""
    return (f'<li data-file="{name}"{" data-kept" if kept else ""}>'
            f'<a href="{name}"><span class="q">{esc(h["title"])}</span>'
            + (f'<span class="a"><span>{esc(h["answer"])}</span></span>' if h["answer"] else "")
            + (f'<span class="facts-line">{esc(" ・ ".join(facts))}</span>' if facts else "")
            + f'<small>{esc(h["when"])}</small>{tag}</a>'
            f'<span class="row-ops" data-live hidden>'
            f'<button type="button" class="quiet" data-keep="{name}" aria-pressed="{str(kept).lower()}"'
            f' title="古くなっても自動では削除しません">残す</button>'
            f'<button type="button" class="quiet" data-forget="{name}" title="この質問の読み取り画面を削除します">削除</button></span></li>')


def page_facts(page: str) -> dict:
    """What a history row says about a reading view besides its question: how many pieces of
    evidence it shows and the names of its documents, read back from the page itself."""
    import re

    evidence = len(re.findall(r'<div class="evidence st-\w+" id="ev\d+"', page))
    files = list(dict.fromkeys(html.unescape(m) for m in re.findall(r'<article class="hit[^"]*" id="hit\d+"[^>]*>\s*<header>\s*<h2>([^<]*)</h2>', page)))
    facts: dict = {"evidence": evidence, "files": files}
    if "<span>社内 wiki</span>" in page:
        facts["source"] = "wiki"
    return facts


def set_kept(folder: Path, file: str, on: bool) -> bool:
    """Keep the reading view ``file`` however old it gets (``on``), or let it be pruned again;
    rewrites the history page. False when ``file`` is not in the history."""
    history = _read_history(folder)
    entry = next((h for h in history if h["file"] == file), None)
    if entry is None:
        return False
    if on:
        entry["kept"] = True
    else:
        entry.pop("kept", None)
    _write_history(folder, history)
    return True


def forget_view(folder: Path, file: str) -> bool:
    """Delete the reading view ``file`` and its entry in the history; rewrites the history page.
    False when ``file`` is not a reading view in the history."""
    import re

    history = _read_history(folder)
    if not re.fullmatch(r"[0-9][0-9-]*\.html", file) or not any(h["file"] == file for h in history):
        return False
    (folder / file).unlink(missing_ok=True)
    Path(str(folder / file) + ".sig").unlink(missing_ok=True)
    _write_history(folder, [h for h in history if h["file"] != file])
    _drop_orphan_signatures(folder)
    return True


def _drop_orphan_signatures(folder: Path) -> None:
    for signature in folder.glob("*.sig"):
        if not signature.with_suffix("").exists():
            signature.unlink(missing_ok=True)


def prune(folder: Path, pattern: str, min_keep: int, max_keep: int, max_age: float, max_bytes: int,
          keep: set[str] = frozenset()) -> int:
    """Delete files matching ``pattern`` in ``folder``, newest first kept; return bytes freed.

    The newest ``min_keep`` always stay. After those, a file goes when it is past the
    ``max_keep``-th, older than ``max_age`` seconds, or would push the running total of the
    newer files past ``max_bytes``. Files named in ``keep`` (pages the user chose to keep)
    always stay and count toward none of the limits.
    """
    files = []
    for f in folder.glob(pattern):
        if f.name in keep:
            continue
        try:
            files.append((f, f.stat()))
        except OSError:
            continue
    files.sort(key=lambda fs: fs[1].st_mtime, reverse=True)
    now, total, freed = time.time(), 0, 0
    for i, (f, st) in enumerate(files):
        total += st.st_size
        if i < min_keep:
            continue
        if i >= max_keep or now - st.st_mtime > max_age or total > max_bytes:
            try:
                f.unlink()
                freed += st.st_size
                total -= st.st_size
            except OSError:
                pass  # open in another program; try again next time
    return freed


def _page_text(hit: dict, page: int) -> str:
    """"p.120（印刷 118）" when the PDF's printed numbers differ from its page index."""
    from docwhere.folio import offset_of, page_label, printed

    pdf = hit.get("pdf")
    if not pdf or hit.get("rendered_from"):
        return f"p.{page}"
    return page_label(page, printed(offset_of(pdf), page))


def _page_id(hit: dict, page: int) -> str:
    return f"hit{hit['n']}-p{page}"


def _row_id(hit: dict, sheet: str, row: int) -> str:
    digest = hashlib.sha1(sheet.encode()).hexdigest()[:6]  # sheet names may hold any character
    return f"hit{hit['n']}-s{digest}-r{row}"


def _data_uri(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()


def _is_sheet(hit: dict) -> bool:
    return Path(hit["path"]).suffix.lower() in (".xlsx", ".xlsm")


def _paged(hit: dict, renditions: Path, export: bool = True) -> dict:
    """``hit`` with ``pdf`` set to the PDF its pages are drawn from, and a page in its anchor.

    A PDF is its own; Word and PowerPoint files get an exported PDF (see rendition), in which
    the hit's page is where its text appears, or its slide number. Others are returned as is.
    """
    from docwhere.rendition import SLIDE_EXTS, WORD_EXTS, as_pdf, page_with

    ext = Path(hit["path"]).suffix.lower()
    if ext == ".pdf":
        return {**hit, "pdf": hit["path"]} if hit["anchor"].get("page") else hit
    if ext not in WORD_EXTS | SLIDE_EXTS:
        return hit
    pdf = as_pdf(hit["path"], renditions) if export else as_pdf(hit["path"], renditions, export=False)
    if pdf is None:
        return hit
    if ext in SLIDE_EXTS:
        page = hit["anchor"].get("slide") or 1
    else:
        page = page_with(pdf, _plain(hit["anchor"].get("text", ""))) or page_with(pdf, hit["title"]) or 1
    return {**hit, "pdf": str(pdf), "rendered_from": ext, "anchor": {**hit["anchor"], "page": page},
            "location": hit["location"] or f"p.{page}"}


# Called with a sentence for the user while a page is made, when a step of it is slow (Office
# exporting a file); set by whoever shows the page (see present.show_page), None otherwise.
EXPORT_NOTICE: ContextVar = ContextVar("export_notice", default=None)
EXPORT_APPS = {".doc": "Word", ".docx": "Word", ".docm": "Word", ".ppt": "PowerPoint", ".pptx": "PowerPoint", ".pptm": "PowerPoint"}


def _paged_all(hits: list[dict], renditions: Path) -> list[dict]:
    """``_paged`` for each hit, saying before each file Office must export first that it is
    exported (see EXPORT_NOTICE): that takes seconds a file, and the page on screen would
    otherwise sit there as if nothing had been asked."""
    from docwhere.rendition import SLIDE_EXTS, WORD_EXTS, as_pdf

    notice = EXPORT_NOTICE.get()
    waiting: list[str] = []
    if notice is not None:
        for path in dict.fromkeys(h["path"] for h in hits):
            if Path(path).suffix.lower() in WORD_EXTS | SLIDE_EXTS and as_pdf(path, renditions, export=False) is None \
                    and Path(path).is_file():
                waiting.append(path)
    out = []
    for hit in hits:
        if hit["path"] in waiting:
            at = waiting.index(hit["path"]) + 1
            waiting[at - 1] = ""  # said once
            app = EXPORT_APPS.get(Path(hit["path"]).suffix.lower(), "Office")
            try:
                notice(f"{app} を PDF にしています…（{len(waiting)} 件中 {at} 件）" if len(waiting) > 1 else f"{app} を PDF にしています…")
            except Exception:
                pass  # saying it is a courtesy: the page is made all the same
        out.append(_paged(hit, renditions))
    return out


def _plain(line: str) -> str:
    """A table row as indexed ("項目: 接続タイムアウト / 既定値: 30秒") back to its cell text, which
    is what the page itself shows; other lines are returned unchanged."""
    if " / " not in line and ": " not in line:
        return line
    return "".join(part.split(": ", 1)[-1] for part in line.split(" / "))


def _open_link(hit: dict, excerpts) -> str:
    """Links that open the page in the browser's PDF viewer, when there is a PDF to open.

    The main link opens an excerpt of the pages around it (see rendition.Excerpts), which
    loads at once; the whole file stays one click away for reading further. Word and Excel
    files get no link: a browser cannot hand a file:// link to Office, so it downloads a copy
    on every click. Their path is shown for copying instead (see _card).
    """
    page = hit["anchor"].get("page")
    if not (hit.get("pdf") and page):
        return ""
    label = "PDF にしたものをこのページで開く" if hit.get("rendered_from") else "PDF をこのページで開く"
    whole = f'{esc(Path(hit["pdf"]).as_uri())}#page={page}'
    part = excerpts.link(hit["pdf"], page) if excerpts is not None else None
    # static-only: a served page turns pages and opens the PDF application itself
    if part is None:
        return f'<a class="static-only" href="{whole}">{label}</a>'
    path, at = part
    return (
        f'<a class="static-only" href="{esc(path.as_uri())}#page={at}" title="前後のページだけを抜き出した PDF">{label}</a>'
        f'<a class="whole static-only" href="{whole}">全体を開く（重い）</a>'
    )


def _locate(index: Index, quote: str, hits: list[dict], cards_by_path: dict[str, dict]) -> dict:
    """Where ``quote`` is written: the card that shows it, its page (or sheet row) and section,
    and a close-up.

    Pages of the hits and the pages either side are tried first, since the answer usually
    sits there; then every section of the hit files, so evidence on a distant page, in a
    spreadsheet row or in a file without a rendition is found too. ``hit`` is None when the
    quote is in none of them.
    """
    for hit in hits:
        page = hit["anchor"].get("page")
        if not (page and hit.get("pdf")):
            continue
        for p in (page, page + 1, page - 1):
            if shot := _closeup(hit, p, quote, near=hit["anchor"].get("text", "") if p == page else ""):
                return _evidence(quote, cards_by_path[hit["path"]], p, _section_on(hits, hit, p), shot)
    near: dict[str, list[int]] = {}
    for hit in hits:
        near.setdefault(hit["path"], []).append(hit.get("chunk_id"))
    # Every section that starts as the quote does is held against the whole of it: a quote that
    # starts as the document does and goes on otherwise is not what the document says.
    found = _sections_holding(index, quote, list(cards_by_path), near)
    if found is None:
        return _evidence(quote, None, None, "", {})
    row, state, shared = found
    whole = state == "exact"
    card = cards_by_path[row["path"]]
    crumb = row["crumb"] or row["title"]
    anchor = _anchor_at(row, quote, None if whole else shared)
    if _is_sheet(card) and "row" in anchor:
        where = (anchor["sheet"], anchor["row"])
        ev = _evidence(quote, card, None, crumb, {}, where)
        ev["table"] = _sheet_table(card, {where}, _header_rows(json.loads(row["anchors"])), [quote], context=0, ids=False)
        return ev if whole else _partly(ev, row, quote)
    start = quote if whole else _start_of(quote, shared)
    page = anchor.get("page")
    if page is None and card.get("rendered_from"):
        from docwhere.rendition import page_with

        page = page_with(Path(card["pdf"]), _plain(start))
    shot = _closeup(card, page, start, partial=not whole) if page and card.get("pdf") else {}
    ev = _evidence(quote, card, page, crumb, shot)
    if whole:
        return ev
    ev = _partly(ev, row, quote)
    ev["start"] = start
    return ev


def _start_of(quote: str, shared: int) -> str:
    """The first ``shared`` characters of ``quote`` as compared (folded), in its own letters."""
    folded, at = _fold_map(quote)
    return quote[: at[min(shared, len(at)) - 1] + 1] if shared and at else ""


def _partly(ev: dict, row, quote: str) -> dict:
    """``ev`` as a quote only the start of which is in the document: shown beside the
    document's own text, with where the two part marked in both, and not as evidence."""
    ev["match"] = "partial"
    ev["parts"] = divergence(quote, row["body"])
    ev["actual"] = "".join(ev["parts"]["text"]) if ev["parts"] else ""
    return ev


def _section_on(hits: list[dict], hit: dict, page: int) -> str:
    """The heading of a hit of the same file on ``page``; empty when no hit is on that page
    (a neighbouring page may already belong to another section)."""
    same = [h for h in hits if h["path"] == hit["path"] and h["anchor"].get("page") == page]
    return (same[0]["crumb"] or same[0]["title"]) if same else ""


def _evidence(quote: str, hit: dict | None, page: int | None, crumb: str, shot: dict, row: tuple | None = None) -> dict:
    """One piece of evidence. ``shot`` is its close-up (see _closeup): when there is one, it was
    found on the page and is framed there (``drawn``) at ``spot``."""
    # the section's own heading is enough here; the card below carries the full path
    return {"quote": quote, "hit": hit, "page": page, "row": row, "section": crumb.split(" > ")[-1],
            "image": shot.get("image", ""), "spot": shot.get("rect"), "count": shot.get("count", 0),
            "drawn": bool(shot.get("image")), "size": shot.get("size"), "table": "", "target": "", "kind": "quote", "rect": None, "note": "",
            # "partial": only the start of the quote is in the document (see _partly)
            "match": "exact", "actual": "", "parts": None, "start": "", "estimated": False, "no": 0}


def _locate_figure(spec: str, hits: list[dict], cards_by_path: dict[str, dict]) -> dict:
    """The figure ``spec`` names, ringed in a close-up: ``p.12#2`` (the second figure on page 12
    of the first hit with pages; ``3:p.12#2`` of hit 3), or the text of its caption or of a label
    inside it, looked for on the hit pages first and then on every page of the hit files."""
    import re

    import pymupdf

    def found(card: dict, page: int, rect, caption=None) -> dict:
        if caption is not None:
            rect = rect | caption  # ring the caption with its figure, rather than cut across it
        ev = _evidence(shown, card, page, _section_on(hits, card, page), {})
        # a figure named by its caption is the one nearest that caption: a guess, and said to be one
        ev.update(kind="figure", rect=tuple(rect), drawn=True, estimated=caption is not None)
        try:
            with pymupdf.open(card["pdf"]) as doc:
                box = doc[page - 1].rect
                ev["spot"] = tuple(round(min(1.0, max(0.0, v)), 4) for v in
                                   (rect.x0 / box.width, rect.y0 / box.height, rect.x1 / box.width, rect.y1 / box.height))
                data = render_page(card["pdf"], page, [], CLOSEUP_DPI, "jpeg", closeup=True, circles=[rect],
                                   around=[caption] if caption is not None else [], source=doc)
                ev["image"], ev["size"] = _data_uri(data), _jpeg_size(data)
        except UNREADABLE_PDF:
            pass  # the file changed since indexing: the ring still shows on the page below
        return ev

    paged = [h for h in hits if h.get("pdf")]
    if m := re.fullmatch(r"(?:(\d+):)?p\.?\s*(\d+)(?:#(\d+))?", spec.strip(), re.IGNORECASE):
        n, page, k = int(m[1] or 0), int(m[2]), int(m[3] or 1)
        shown = f"p.{page} の{k}番目の図"
        card = next((h for h in paged if h["n"] == n), None) if n else (paged[0] if paged else None)
        if card is not None:
            card = cards_by_path[card["path"]]
            try:
                with pymupdf.open(card["pdf"]) as doc:
                    figures = figures_on(doc[page - 1]) if 1 <= page <= doc.page_count else []
            except UNREADABLE_PDF:
                figures = []  # moved or changed since indexing
            if 1 <= k <= len(figures):
                return found(card, page, figures[k - 1])
        return {**_evidence(shown, None, None, "", {}), "kind": "figure"}
    shown = spec.strip()
    for card in dict.fromkeys(cards_by_path[h["path"]]["path"] for h in paged):
        card = cards_by_path[card]
        first = [h["anchor"]["page"] for h in paged if h["path"] == card["path"] and h["anchor"].get("page")]
        try:
            with pymupdf.open(card["pdf"]) as doc:
                order = list(dict.fromkeys([p + d for p in first for d in (0, 1, -1)] + list(range(1, doc.page_count + 1))))
                for page in (p for p in order if 1 <= p <= doc.page_count):
                    if (near := figure_near(doc[page - 1], shown)) is not None:
                        return found(card, page, *near)
        except UNREADABLE_PDF:
            continue  # moved or changed since indexing: try the next file
    return {**_evidence(shown, None, None, "", {}), "kind": "figure"}


SHEET_CONTEXT_ROWS = 3  # rows shown above and below a hit row
SHEET_MAX_COLS = 12


def _header_rows(anchors: list[dict]) -> dict[str, int]:
    """Sheet name -> row number of its header row, from a sheet chunk's anchors."""
    return {a["sheet"]: a["row"] for a in anchors if a.get("header")}


def _sheet_excerpt(index: Index, hit: dict, rows: set[tuple[str, int]], quotes: list[str]) -> str:
    own = [r for r in index.chunk_with_neighbors(hit["chunk_id"]) if r["id"] == hit["chunk_id"]]
    headers = _header_rows(json.loads(own[0]["anchors"])) if own else {}
    return _sheet_table(hit, rows, headers, quotes, SHEET_CONTEXT_ROWS)


def _sheet_table(
    hit: dict, rows: set[tuple[str, int]], headers: dict[str, int], quotes: list[str], context: int, ids: bool = True
) -> str:
    """The rows of a workbook around ``rows``, read from the file, as HTML tables (one per
    sheet) with the header row on top; each of ``rows`` is marked, and with ``ids`` it is also
    a jump target (the copy shown as evidence must not repeat the card's ids)."""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(hit["path"], read_only=True, data_only=True)
    except Exception:
        return ""  # moved or changed since indexing; the extracted text still shows
    tables = []
    try:
        for sheet in sorted({s for s, _ in rows}):
            if sheet not in wb.sheetnames:
                continue
            ws = wb[sheet]
            marked = sorted(r for s, r in rows if s == sheet)
            wanted = sorted({n for r in marked for n in range(max(1, r - context), r + context + 1)})
            header = headers.get(sheet)
            if header is not None and header not in wanted:
                wanted = [header, *wanted]
            values: dict[int, dict[int, str]] = {}
            for lo, hi in _runs(wanted):
                for r, cells in enumerate(ws.iter_rows(min_row=lo, max_row=hi, values_only=True), lo):
                    values[r] = {c: norm(str(v)) for c, v in enumerate(cells, 1) if v is not None and norm(str(v))}
            every = sorted({c for cells in values.values() for c in cells})
            if not every:
                continue
            # the columns the marked rows match in are always shown, however far to the right
            wanted_text = [_folded(t) for t in hit["terms"]] + [_folded(c) for q in quotes for c in (_cells(q) if is_row(q) else [q])]
            hit_cols = {c for r in marked for c, v in values.get(r, {}).items()
                        if any(w and (w in _folded(v) or _folded(v) in w) for w in wanted_text)}
            matched = sorted(hit_cols - set(every[:SHEET_MAX_COLS]))[:SHEET_MAX_COLS // 2]
            cols = sorted(every[:SHEET_MAX_COLS - len(matched)] + matched)
            hidden = len(every) - len(cols)
            # a column shown after columns left out is set apart, so J next to Q is not read as J next to K
            skips = {c for i, c in enumerate(cols) if i and c != cols[i - 1] + 1}

            def col_class(c: int) -> str:
                names = [n for n, on in (("hit-col", c in hit_cols), ("after-gap", c in skips)) if on]
                return f' class="{" ".join(names)}"' if names else ""

            gap_attr = ' class="after-gap"'
            body, previous = [], None
            for r in wanted:
                if previous is not None and r != previous + 1:
                    body.append(f'<tr class="gap"><td colspan="{len(cols) + 1 + bool(hidden)}">…</td></tr>')
                previous = r
                cells = values.get(r, {})
                attrs = ' class="header-row"' if r == header else ""
                if r in marked:
                    attrs = f' class="hit-row" id="{_row_id(hit, sheet, r)}"' if ids else ' class="hit-row"'
                tds = "".join(f'<td{gap_attr if c in skips else ""}>{_mark(cells.get(c, ""), hit["terms"], quotes)[0]}</td>'
                              for c in cols)
                more = '<td class="more"></td>' if hidden else ""
                body.append(f'<tr{attrs}><th scope="row">{r}</th>{tds}{more}</tr>')
            letters = "".join(
                f'<th{col_class(c)}' + (f' title="{_column_letter(cols[i - 1])} 列から {_column_letter(c)} 列の間は省略しています"' if c in skips else "")
                + f">{_column_letter(c)}</th>" for i, c in enumerate(cols))
            if hidden:
                letters += f'<th class="more">… 他 {hidden} 列</th>'
            tables.append(
                f'<figure class="sheet"><figcaption>{esc(sheet)}</figcaption><div class="sheet-scroll">'
                f'<table><thead><tr><th></th>{letters}</tr></thead><tbody>{"".join(body)}</tbody></table></div></figure>'
            )
    finally:
        wb.close()
    return "".join(tables)


def _runs(numbers: list[int]) -> list[tuple[int, int]]:
    """Consecutive runs in sorted ``numbers`` as (first, last) pairs."""
    runs: list[tuple[int, int]] = []
    for n in sorted(numbers):
        if runs and n == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], n)
        else:
            runs.append((n, n))
    return runs


def _column_letter(index: int) -> str:
    from openpyxl.utils import get_column_letter

    return get_column_letter(index)


def _closeup(hit: dict, page: int, quote: str, near: str = "", partial: bool = False) -> dict:
    """The close-up of ``quote`` on ``page`` of the hit's PDF as {"image", "rect", "count"}:
    ``rect`` is where it is on the page (fractions of the page's width and height) and
    ``count`` how many times the page holds it; {} when it is not on the page.

    A quote found more than once is shown at the place nearest the line ``near`` (the hit's
    own line), so a short phrase repeated down the page points at the one that was found.
    With ``partial`` the quote is the start of one that goes on otherwise: framed dashed.
    """
    import pymupdf

    try:
        with pymupdf.open(hit["pdf"]) as doc:
            if not 1 <= page <= doc.page_count:
                return {}
            pg = doc[page - 1]
            # a quoted table row reads "項目: 値 / ..." in the index but only as its cells on the page
            for needle in dict.fromkeys((quote, _plain(quote) if is_row(quote) else quote)):
                if found := _find(pg, [needle]):
                    break
            else:
                return {}
            k = _nearest(found, _find(pg, [near]) if near else [])
            box, width, height = _union(found[k]), pg.rect.width or 1, pg.rect.height or 1
            data = render_page(hit["pdf"], page, hit["terms"], CLOSEUP_DPI, "jpeg", [] if partial else [needle],
                               closeup=True, source=doc, partial=[needle] if partial else (), occurrence=k)
    except Exception:
        return {}  # not on this page, past either end, or the file changed
    rect = (box.x0 / width, box.y0 / height, box.x1 / width, box.y1 / height)
    return {"image": _data_uri(data), "rect": tuple(round(min(1.0, max(0.0, v)), 4) for v in rect), "count": len(found),
            "size": _jpeg_size(data)}


def _nearest(found: list[list], near: list[list]) -> int:
    """Which of ``found`` (each a list of line rectangles) is nearest the first of ``near``."""
    if len(found) < 2 or not near:
        return 0
    line = _union(near[0])
    middle = (line.y0 + line.y1) / 2
    return min(range(len(found)), key=lambda i: abs((_union(found[i]).y0 + _union(found[i]).y1) / 2 - middle))


PARTIAL_SHOWN_CHARS = 240  # of the document's own text, beside a quote that departs from it
QUOTE_PROBE_CHARS = 24  # enough of a quote to find its section; the rest may wrap onto the next line
# A quote is "partly found" when the document holds at least this many of its characters from its
# start (folded, as compared) and then goes on otherwise; a shorter shared start is chance.
PARTIAL_MIN_CHARS = 12
MAX_SCAN_SECTIONS = 20000  # sections of the hit files read in Python when the index cannot be asked


def quote_probe(quote: str) -> str:
    """What to look for in the index: the start of the quote, or for a table row quoted as
    "コード: E2041 / 対処: ..." its first cell, since a sheet stores the cells tab-separated."""
    if is_row(quote):
        return quote.split(" / ", 1)[0].split(": ", 1)[1][:QUOTE_PROBE_CHARS]
    return quote[:QUOTE_PROBE_CHARS]


def is_row(quote: str) -> bool:
    """Whether ``quote`` is a table row as indexed: "コード: E2041 / 対処: ..."."""
    return " / " in quote and ": " in quote.split(" / ", 1)[0]


def _cells(quote: str) -> list[str]:
    return [part.split(": ", 1)[-1] for part in quote.split(" / ")]


def _folded(text: str) -> str:
    """``text`` as quotes are compared: NFKC, lower case, look-alike marks as one, no white space
    (a sentence wraps differently in the document than in the quote)."""
    return "".join(fold_marks(unicodedata.normalize("NFKC", text).lower()).split())


def _fold_map(text: str) -> tuple[str, list[int]]:
    """``text`` folded as _folded does it, character by character, with the position in ``text``
    each folded character comes from: to point at a place found in the folded text."""
    out, at = [], []
    for i, ch in enumerate(text):
        for c in fold_marks(unicodedata.normalize("NFKC", ch).lower()):
            if not c.isspace():
                out.append(c)
                at.append(i)
    return "".join(out), at


def quote_in(quote: str, body: str) -> bool:
    """Whether ``body`` holds the whole quote, not only the start a section is found by. A table
    row quoted as "コード: E2041 / 対処: ..." is held when each of its cells is."""
    return _held(quote, _folded(body))


def _held(quote: str, hay: str) -> bool:
    if is_row(quote):
        return all(_folded(cell) in hay for cell in _cells(quote))
    return _folded(quote) in hay


def shared_start(needle: str, hay: str) -> int:
    """How many characters of ``needle``, from its start, ``hay`` holds in one run (both folded)."""
    if needle in hay:
        return len(needle)
    lo, hi = 0, len(needle) - 1  # a start held means every shorter start is held too
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if needle[:mid] in hay:
            lo = mid
        else:
            hi = mid - 1
    return lo


def quote_match(quote: str, body: str) -> tuple[str, int]:
    """("exact", n) when ``body`` holds the whole quote, ("partial", n) when it holds only its
    first n characters (folded) and then goes on otherwise, ("", n) when not even that."""
    hay = _folded(body)
    if _held(quote, hay):
        return "exact", len(_folded(quote))
    if is_row(quote):
        return "", 0  # a row's cells are each looked for; there is no start to share
    needle = _folded(quote)
    k = shared_start(needle, hay) if needle[:PARTIAL_MIN_CHARS] in hay else 0
    return ("partial", k) if PARTIAL_MIN_CHARS <= k < len(needle) else ("", k)


def _like(text: str) -> str:
    """A LIKE pattern for ``text`` anywhere, either look-alike mark matching."""
    like = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + "".join("_" if c in _AMBIGUOUS else c for c in like) + "%"


# The body as the probe is compared with it: no line breaks, cell separators or spaces, since the
# document wraps (and spaces) a sentence wherever its layout put it.
_BODY_UNSPACED = "REPLACE(REPLACE(REPLACE(c.body, char(10), ''), char(9), ''), ' ', '')"


def _sections_holding(index: Index, quote: str, paths: list[str], near: dict[str, list[int]]) -> tuple | None:
    """The section of the files ``paths`` that best holds ``quote``, as (row, "exact" | "partial",
    characters shared); None when no section holds even the start of it.

    Candidates are the sections holding the quote's first characters with the white space
    taken out of both, so a quote whose start wraps onto the next line in the document is
    found; every candidate is then held against the whole quote. Sections of the hits (``near``:
    path -> their section ids) are preferred, then the nearest to them. Case is folded by the
    index only for ASCII: a quote with other letters that differ only in case is looked for
    in Python, over at most MAX_SCAN_SECTIONS sections.
    """
    if not paths:
        return None
    probe = "".join(norm(_cells(quote)[0] if is_row(quote) else quote).split())[:PARTIAL_MIN_CHARS]
    if not probe:
        return None
    marks = ",".join("?" * len(paths))
    select = ("SELECT c.id, c.crumb, c.title, c.body, c.anchors, f.path FROM chunks c JOIN files f ON f.id = c.file_id"
              f" WHERE f.path IN ({marks})")
    rows = index.db.execute(f"{select} AND {_BODY_UNSPACED} LIKE ? ESCAPE '\\' ORDER BY c.id", [*paths, _like(probe)]).fetchall()
    best = _best_of(rows, quote, paths, near)
    if (best is None or best[1] != "exact") and any(not c.isascii() and c.lower() != c.upper() for c in probe):
        seen = {row["id"] for row in rows}
        cursor = index.db.execute(f"{select} ORDER BY c.id", paths)
        scanned: list = []
        while len(scanned) < MAX_SCAN_SECTIONS and (batch := cursor.fetchmany(500)):
            scanned += [row for row in batch if row["id"] not in seen]
        found = _best_of(scanned, quote, paths, near)
        if found is not None and (best is None or (found[1] == "exact", found[2]) > (best[1] == "exact", best[2])):
            best = found
    return best


def quote_in_file(index: Index, file_id: int, quote: str, limit: int = 2000) -> list[tuple]:
    """The sections of one file holding at least the start of ``quote``, as (row, "exact" |
    "partial", characters shared, anchor of the line it starts on), white space and line wraps
    ignored as in a reading view. Rows carry c.id, crumb, title, body, anchors and path."""
    probe = "".join(norm(_cells(quote)[0] if is_row(quote) else quote).split())[:PARTIAL_MIN_CHARS]
    if not probe:
        return []
    rows = index.db.execute(
        "SELECT c.id, c.crumb, c.title, c.body, c.anchors, f.path FROM chunks c JOIN files f ON f.id = c.file_id"
        f" WHERE c.file_id = ? AND {_BODY_UNSPACED} LIKE ? ESCAPE '\\' ORDER BY c.id LIMIT ?",
        (file_id, _like(probe), limit),
    ).fetchall()
    found = []
    for row in rows:
        state, shared = quote_match(quote, row["body"])
        if state:
            found.append((row, state, shared, quote_anchor(row, quote, shared if state == "partial" else None)))
    return found


def quote_anchor(row, quote: str, shared: int | None = None) -> dict:
    """The anchor of the line in ``row`` where ``quote`` (or its first ``shared`` characters)
    starts, found across line wraps; {} when it is not there."""
    return _anchor_at(row, quote, shared)


def _best_of(rows: list, quote: str, paths: list[str], near: dict[str, list[int]]) -> tuple | None:
    order = {path: i for i, path in enumerate(paths)}

    def closeness(row) -> tuple:
        ids = [i for i in near.get(row["path"], ()) if i is not None]
        return (row["id"] not in ids, order.get(row["path"], len(order)), min((abs(row["id"] - i) for i in ids), default=0))

    exact, partial = [], []
    for row in rows:
        state, k = quote_match(quote, row["body"])
        if state == "exact":
            exact.append(row)
        elif state == "partial":
            partial.append((k, row))
    if exact:
        return min(exact, key=closeness), "exact", len(_folded(quote))
    if partial:
        k = max(k for k, _ in partial)
        return min((row for n, row in partial if n == k), key=closeness), "partial", k
    return None


def _anchor_at(row, quote: str, shared: int | None = None) -> dict:
    """The anchor (page, or sheet and row) of the line where ``quote`` starts in ``row``, found by
    its place in the folded text of the section, so a quote running over several lines is found
    too. With ``shared`` only that many characters of its start are looked for."""
    anchors = json.loads(row["anchors"])
    lines = row["body"].split("\n")
    folded = [_folded(line) for line in lines]
    at = None
    if is_row(quote):  # the line holding every cell, else the first holding the first one
        cells = [_folded(c) for c in _cells(quote)]
        at = next((i for i, line in enumerate(folded) if all(c in line for c in cells)), None)
        if at is None:
            at = next((i for i, line in enumerate(folded) if cells[0] in line), None)
    else:
        needle = _folded(quote)[:shared] if shared else _folded(quote)
        start = "".join(folded).find(needle)
        if start >= 0:
            for i, line in enumerate(folded):
                if start < len(line):
                    at = i
                    break
                start -= len(line)
    if at is None:
        return {}
    return anchors[at] if len(anchors) > 1 and at < len(anchors) else (anchors[0] if anchors else {})


def divergence(quote: str, text: str) -> dict | None:
    """Where ``quote`` departs from ``text``, which holds its start: {"quote": (same, differs,
    rest), "text": (same, differs, rest)}, each part with white space as one space. The part
    that differs runs up to where the two agree again (three characters in a row), so a word
    changed in the middle is shown as that word, and a different ending as the ending."""
    import difflib
    import re

    fq, qat = _fold_map(quote)
    ft, tat = _fold_map(text)
    k = shared_start(fq, ft)
    if not k or k >= len(fq):
        return None
    pos = ft.find(fq[:k])
    rest_q, rest_t = fq[k:k + 160], ft[pos + k:pos + k + 200]
    blocks = difflib.SequenceMatcher(None, rest_q, rest_t, autojunk=False).get_matching_blocks()
    block = next(b for b in blocks if b.size >= 3 or b.size == 0)
    a = block.a
    b = block.b if block.size else min(len(rest_t), max(block.a, 1), 60)

    def cut(source: str, at: list[int], start: int, same: int, differs: int, end: int) -> tuple:
        same_end = at[start + same - 1] + 1
        differs_end = at[start + same + differs - 1] + 1 if differs else same_end
        return tuple(re.sub(r"\s+", " ", part) for part in
                     (source[at[start]:same_end], source[same_end:differs_end], source[differs_end:max(differs_end, end)]))

    text_end = min(len(text), tat[pos] + PARTIAL_SHOWN_CHARS)
    return {"quote": cut(quote, qat, 0, k, a, len(quote)), "text": cut(text, tat, pos, k, b, text_end)}


def _undrawn_html(pages: int) -> str:
    """A band saying that some pages are shown as text only, so their missing pictures are not
    taken for pages without any."""
    if not pages:
        return ""
    return (f'<p class="partial" role="note">ページの画像は {MAX_PAGE_IMAGES} 枚までです。残りの {pages} ページは文字だけで表示しています。'
            '画像で見るには、見たい資料の番号だけを指定して開き直してください。</p>')


def _reading_html(reading: dict | None) -> str:
    """A band saying the search ran before every file was read, so the user does not take a
    missing answer for an absent one."""
    if not reading or reading.get("complete") is not False:
        return ""
    kinds = "・".join(list(reading.get("remaining_types", {}))[:3])
    minutes = max(1, round(reading.get("about_seconds_left", 0) / 60))
    return (
        '<p class="partial" role="note">まだ読み終えていないファイルがあります。この結果は'
        f' {reading["files"]} 件中 {reading["read"]} 件を読んだ時点のものです（残り {reading["remaining"]} 件は主に'
        f' {esc(kinds)}、目安あと {minutes} 分）。すべてのファイルから探すには、読み終わってからもう一度検索してください。</p>'
    )


# How each piece of evidence was checked against the document, said beside it everywhere it is listed.
STATUS = {
    "exact": ("ok", "原文と一致"),
    "partial": ("part", "途中まで一致"),
    "missing": ("none", "資料に見つかりません"),
    "figure": ("ok", "指定の図"),
    "near": ("guess", "近くの図（推定）"),
}


def status_of(ev: dict) -> str:
    if ev["hit"] is None:
        return "missing"
    if ev.get("kind") == "figure":
        return "near" if ev.get("estimated") else "figure"
    return "partial" if ev.get("match") == "partial" else "exact"


def status_badge(ev: dict) -> str:
    cls, label = STATUS[status_of(ev)]
    return f'<span class="status {cls}">{label}</span>'


def number_html(ev: dict, cls: str = "ev-no") -> str:
    """The piece's number: a link to where it is framed on its page, when it is shown. A screen
    reader hears what the number stands for, not only the digit."""
    no, tip = ev.get("no") or 0, esc(ev["quote"])
    cls_name, said = STATUS[status_of(ev)]
    cls = f"{cls} st-{cls_name}"
    if ev.get("target"):
        return (f'<a class="{cls}" href="#{ev["target"]}" title="{tip}" data-ev="{no}"'
                f' aria-label="根拠 {no}（{said}）へ移動">{no}</a>')
    return f'<span class="{cls}" title="{tip}" data-ev="{no}" aria-label="根拠 {no}（{said}）">{no}</span>'


PARTIAL_NOTE = "資料の文と途中まで一致"  # said with a quote copied that departs from the document


def cite_ops(text: str, markdown: str = "") -> str:
    """The buttons (window only) that copy one piece of evidence with its source; with
    ``markdown`` a second choice copies it as Markdown with a link that opens it again."""
    more = ""
    if markdown and markdown != text:
        more = (f'<button type="button" class="cite-more" data-cite-md="{esc(markdown)}" aria-haspopup="menu"'
                ' aria-expanded="false" aria-label="コピーの形式を選ぶ" title="リンクつき（Markdown）でもコピーできます">▾</button>')
    return (f'<span class="cite-ops" data-live hidden><button type="button" class="cite" data-cite="{esc(text)}"'
            f' title="引用と出典（ファイル・節・ページ）をコピーします">根拠をコピー（出典つき）</button>{more}</span>')


def diffed_html(parts: tuple) -> str:
    """(same, differs, rest) with the shared start and the first part that differs marked."""
    same, differs, rest = (esc(p) for p in parts)
    return (f'<mark class="same">{same}</mark>' + (f'<mark class="diff">{differs}</mark>' if differs else '<mark class="diff gap"></mark>')
            + rest)


def partial_html(ev: dict) -> str:
    """A quote that starts as the document does and goes on otherwise: both texts, with where
    they part marked in each."""
    parts = ev.get("parts")
    quote = diffed_html(parts["quote"]) if parts else esc(ev["quote"])
    text = diffed_html(parts["text"]) if parts else esc(ev.get("actual", ""))
    actual = (f'<p class="compare">資料の文</p><a class="quote" href="#{ev["target"]}"><blockquote>{text}</blockquote></a>'
              if (parts or ev.get("actual")) else "")
    legend = ('<p class="legend"><mark class="same">一致した部分</mark><mark class="diff">食い違う最初の部分</mark></p>'
              if parts else "")
    return ('<p class="missing">書き出しは資料にありますが、続きが資料の文と一致しません。引用が原文と違っている可能性があります。</p>'
            f'<p class="compare">回答の引用</p><blockquote>{quote}</blockquote>{actual}{legend}')


def _where_text(hit: dict, ev: dict) -> str:
    """Where the piece is, as one line: for the pop-up over its number."""
    where = [Path(hit["path"]).name]
    if ev["section"]:
        where.append(ev["section"])
    if ev["page"]:
        where.append(_page_text(hit, ev["page"]))
    if ev["row"]:
        where.append(f"{ev['row'][0]} {ev['row'][1]}行目")
    return "、".join(where)


def evidence_attrs(ev: dict, where: str) -> str:
    """What the window's pop-up and keys read from a piece of evidence."""
    status = STATUS[status_of(ev)]
    return (f' id="ev{ev["no"]}" data-ev="{ev["no"]}" data-target="{esc(ev.get("target") or "")}"'
            f' data-quote="{esc(ev["quote"])}" data-where="{esc(where)}" data-status="{status[1]}"')


def _answer_html(answer: str, evidence: list[dict], excerpts=None, cite: tuple = ("name", []), title: str = "") -> str:
    """The answer, then each piece of evidence: its number, how it matched the document, where
    it is written and a close-up, each jumping to where it is framed on its page further down."""
    if not (answer or evidence):
        return ""
    flow = any(ev.get("note") for ev in evidence)
    items, cited = [], []
    for ev in evidence:
        hit = ev["hit"]
        lead = _note_html(ev, ev["no"]) if flow else ""
        head = f'{number_html(ev)}{status_badge(ev)}'
        if hit is None:
            what = "図" if ev.get("kind") == "figure" else "位置"
            entry = f"「{ev['quote']}」（資料に見つかりません）"
            items.append(
                f'<div class="evidence st-none"{evidence_attrs(ev, "")}><p class="source">{head}{cite_ops(entry)}</p>'
                f'<div>{lead}<p class="missing">資料の中で{what}を特定できませんでした。'
                f'{"" if what == "図" else "引用が原文と違っている可能性があります。"}</p>'
                f'<blockquote>{esc(ev["quote"])}</blockquote></div></div>'
            )
            cited.append(entry)
            continue
        at_page = {**hit, "anchor": {**hit["anchor"], "page": ev["page"]}} if ev["page"] else hit
        parts = [_place(hit["path"])]
        if ev["section"]:
            parts.append(f"<span>{esc(ev['section'])}</span>")
        if ev["page"]:
            parts.append(f'<a href="#{ev["target"]}">{esc(_page_text(hit, ev["page"]))}</a>')
        if ev["row"]:
            parts.append(f'<a href="#{ev["target"]}">{esc(ev["row"][0])} {ev["row"][1]}行目</a>')
        citation = _citation(hit, ev, *cite)
        cls = STATUS[status_of(ev)][0]
        attrs = evidence_attrs(ev, _where_text(hit, ev))
        link = _md_link(hit, ev, title)
        if ev["match"] == "partial":
            entry = _citation(hit, ev, *cite, note=PARTIAL_NOTE)
            source = f'<p class="source">{head}{"".join(parts)}{_open_link(at_page, excerpts)}{cite_ops(entry, entry + link)}</p>'
            shown = partial_html(ev)
            if ev["image"]:
                shown += _closeup_link(ev, "資料の書き出しの箇所（点線の枠）")
            items.append(f'<div class="evidence st-{cls}"{attrs}>{source}<div>{lead}{shown}</div></div>')
            actual = f"資料の文: 「{ev['actual']}」" if ev.get("actual") else ""
            cited.append((f"{entry}（{actual}）" if actual else entry) + link)
            continue
        if ev["image"]:
            what = "根拠の図（丸で囲んだもの）" if ev.get("kind") == "figure" else "根拠の箇所"
            shown = _closeup_link(ev, what)
            if ev.get("kind") == "figure":
                if ev.get("estimated"):
                    shown += ('<p class="note-line">図の番号ではなく、この見出し（キャプション）にいちばん近い図を選んでいます。'
                              '違う図のことがあります。</p>')
            else:
                shown += f'<blockquote class="under">{esc(ev["quote"])}</blockquote>'
                if ev.get("count", 0) > 1:
                    shown += (f'<p class="note-line">この文はこのページに {ev["count"]} か所あります。'
                              '検索語の行にいちばん近いものを示しています。</p>')
        elif ev["table"]:
            shown = ev["table"]
        else:
            shown = f'<a class="quote" href="#{ev["target"]}"><blockquote>{esc(ev["quote"])}</blockquote></a>'
            if ev["page"] and hit.get("pdf") and ev.get("kind") != "figure":
                shown += '<p class="note-line">この節に書かれていますが、ページの上の位置は示せませんでした。</p>'
        entry = citation if ev.get("kind") != "figure" else f"{citation}（{STATUS[status_of(ev)][1]}）"
        source = f'<p class="source">{head}{"".join(parts)}{_open_link(at_page, excerpts)}{cite_ops(entry, entry + link)}</p>'
        items.append(f'<div class="evidence st-{cls}"{attrs}>{source}<div>{lead}{shown}</div></div>')
        cited.append(entry + link)
    text = answer or evidence[0]["quote"]
    return answer_section(text, evidence, items, flow and bool(answer), is_answer=bool(answer),
                          markdown=_markdown(title, answer, cited))


def _closeup_link(ev: dict, what: str) -> str:
    width, height = ev.get("size") or (0, 0)
    size = f' width="{width}" height="{height}"' if width and height else ""
    return (f'<a class="closeup" href="#{ev["target"]}" title="ページの上のこの位置へ移動">'
            f'<img src="{ev["image"]}"{size} decoding="async" alt="{what}の拡大。クリックするとページの上のこの位置へ移動します"></a>')


def _md_link(hit: dict, ev: dict, title: str) -> str:
    """" [開く](docwhere://...)" after a piece of evidence in the Markdown copy, so a pasted report
    opens this reading view again at the quote; nothing for a page that is not a local file."""
    path = hit.get("path") or ""
    if not Path(path).is_absolute() or "://" in path:
        return ""
    from docwhere.links import link_for

    anchor = dict(hit.get("anchor") or {})
    if ev.get("page"):
        anchor["page"] = ev["page"]
    if ev.get("row"):
        anchor = {"sheet": ev["row"][0], "row": ev["row"][1]}
    quote = ev["quote"] if ev.get("kind") != "figure" else ""
    url = link_for(path, anchor, quote, title=title or None, heading=hit.get("crumb") or hit.get("title"),
                   terms=hit.get("terms") or ())
    return f" [開く]({url})"


def _markdown(title: str, answer: str, cited: list[str]) -> str:
    """The answer and its evidence as Markdown, numbered as on the page, to paste into a report."""
    lines = [f"**{title}**", ""] if title else []
    if answer:
        lines += [answer, ""]
    if cited:
        lines += ["根拠:", ""] + [f"{i}. {c}" for i, c in enumerate(cited, 1)]
    return "\n".join(lines).strip() + "\n"


def _note_html(ev: dict, step: int) -> str:
    """The step's number and what this piece of evidence says, in the reader's words."""
    note = f'<span class="says">{esc(ev["note"])}</span>' if ev.get("note") else ""
    return f'<p class="step"><span class="no">{step}</span>{note}</p>'


# How the evidence matched, counted in this order under the answer
SUMMARY_LABELS = {"exact": "原文と一致", "figure": "指定の図", "near": "近くの図（推定）",
                  "partial": "途中まで一致", "missing": "資料に見つからない"}


def summary_html(evidence: list[dict]) -> str:
    """「根拠 3 件：原文と一致 2・途中まで一致 1」 when some piece is not confirmed by the
    documents; nothing when every piece is. A kind none of the pieces is is left out."""
    counts: dict[str, int] = {}
    for ev in evidence:
        counts[status_of(ev)] = counts.get(status_of(ev), 0) + 1
    if not (counts.get("partial") or counts.get("missing")):
        return ""
    parts = "・".join(f"{label} {counts[kind]}" for kind, label in SUMMARY_LABELS.items() if counts.get(kind))
    return f'<p class="missing unverified" role="note">根拠 {len(evidence)} 件：{parts}</p>'


ANSWER_SIZES = ((40, ""), (100, " mid"))  # characters -> size class; a longer answer is set smaller still


def answer_section(text: str, evidence: list[dict], items: list[str], therefore: bool, is_answer: bool = True,
                   markdown: str = "") -> str:
    """The answer, then its evidence. When the evidence carries notes it reads as a line of
    reasoning: numbered steps, each saying what that place shows, closing with the conclusion.

    The answer is the reader's own wording and is not checked against the documents (only the
    quotes are), so it is labelled as such and set quieter than the evidence."""
    if any(ev.get("note") for ev in evidence):
        head = '<h2 class="evidence-head">根拠の流れ</h2>'
    else:
        head = f'<h2 class="evidence-head">根拠 {len(evidence)} 件</h2>' if len(evidence) > 1 else ""
    end = f'<p class="therefore"><span class="so">つまり</span><span>{esc(text)}</span></p>' if therefore else ""
    # said right under the answer: it reads as settled otherwise, however little of it was found
    warn = summary_html(evidence)
    size = next((cls for limit, cls in ANSWER_SIZES if len(text) <= limit), " long")
    label = ('<p class="answer-label">AI の回答（資料とは照合していません）</p>' if is_answer
             else '<p class="answer-label">引用</p>')
    numbers = "".join(number_html(ev, "ev-no ref") for ev in evidence)
    refs = f'<span class="refs" aria-label="根拠の番号">{numbers}</span>' if numbers else ""
    copy = (f'<p class="answer-ops" data-live hidden><button type="button" data-copy-md="{esc(markdown)}"'
            ' title="回答と、番号つきの根拠（出典つき）を Markdown でコピーします">回答と根拠をコピー（Markdown）</button></p>'
            if markdown else "")
    return (
        f'<section class="answer" id="answer" aria-label="回答">{label}<p class="answer-text{size}"><span>{esc(text)}</span>{refs}</p>'
        f'{warn}{copy}{head}{"".join(items)}{end}</section>'
    )


def rail_label(ev: dict) -> str:
    """What the side list shows for a piece of evidence: its note when there is one."""
    text = ev.get("note") or ev["quote"]
    return text if len(text) <= RAIL_QUOTE_CHARS else text[:RAIL_QUOTE_CHARS] + "…"


RAIL_QUOTE_CHARS = 36


def _rail_html(has_answer: bool, evidence: list[dict], hits: list[dict], targets: dict[int, str], files: int | None = None) -> str:
    """A list that stays in view while scrolling: each piece of evidence and each candidate
    jumps to its page, so the reader can go back and forth without returning to the top.
    Wide screens get it as a column on the left, narrow ones as a bar across the top."""
    if not evidence and len(hits) < 2:
        return ""
    parts = ['<a class="to-answer" href="#answer">回答へ戻る</a>'] if has_answer else []
    if evidence:
        groups: dict[str, list[str]] = {}  # file -> its pieces, files in the order first cited
        for ev in evidence:
            quote = rail_label(ev)
            no = f'<span class="no">{ev.get("no") or ""}</span>'
            cls = STATUS[status_of(ev)][0]
            if ev["hit"] is None:
                groups.setdefault("", []).append(
                    f'<li style="order:{ev.get("no") or 0}"><span class="item unplaced st-{cls}" data-ev="{ev.get("no") or 0}">'
                    f'<span class="pg">{no}見つかりません</span><span class="q">{esc(quote)}</span></span></li>')
                continue
            if ev.get("match") == "partial":
                where = "途中まで一致"
            elif ev["page"]:
                where = _page_text(ev["hit"], ev["page"])
            elif ev["row"]:
                where = f"{ev['row'][0]} {ev['row'][1]}行目"
            else:
                where = Path(ev["hit"]["path"]).name  # no page or row: the file is the place
            groups.setdefault(ev["hit"]["path"], []).append(
                f'<li style="order:{ev.get("no") or 0}"><a class="item st-{cls}" href="#{ev["target"]}" title="{esc(ev["hit"]["path"])}" data-ev="{ev.get("no") or 0}">'
                f'<span class="pg">{no}{esc(where)}</span>'
                f'<span class="q">{esc(quote)}</span>'
                f'<span class="sec">{esc(ev["section"])}</span></a></li>'
            )
        parts.append(f'<h2>根拠</h2><ol class="evidence-list">{rail_groups(groups, lambda path: Path(path).name)}</ol>')
    if len(hits) > 1:
        items = "".join(
            f'<li><a class="item" href="#{targets[h["n"]]}" title="{esc(h["path"])}"><span class="pg">{esc(h["location"] or "")}</span>'
            f'{_place(h["path"], "q")}<span class="sec">{esc((h["crumb"] or h["title"]).split(" > ")[-1])}</span></a></li>'
            for h in hits
        )
        parts.append(f'<h2>{_files_label(files if files is not None else len(hits), len(hits))}</h2><ol class="candidate-list">{items}</ol>')
    return f'<nav class="rail" aria-label="根拠と候補">{"".join(parts)}</nav>'


def rail_groups(groups: dict[str, list[str]], heading) -> str:
    """The side list's evidence under one heading per document (``heading(key)`` names it, the
    key itself is its title), so the document is named once and not under every piece; the
    pieces not found anywhere ("" key) come last, under none."""
    out = []
    for key, items in groups.items():
        if key:
            out.append(f'<li class="group"><p class="group-head" title="{esc(key)}">{esc(heading(key))}</p>'
                       f'<ol>{"".join(items)}</ol></li>')
    if "" in groups:
        out.append(f'<li class="group"><ol>{"".join(groups[""])}</ol></li>')
    return "".join(out)


def _place(path: str, cls: str = "file") -> str:
    """Which document it is and where it lives: the file name, then its folder."""
    p = Path(path)
    return (f'<span class="{cls} place"><span class="name">{esc(p.name)}</span>'
            f'<span class="dir" title="{esc(str(p.parent))}">{esc(str(p.parent))}</span></span>')


def _card(
    index: Index,
    hit: dict,
    page_images: list[tuple[int, tuple]],
    context: int,
    quotes: list[str],
    sheet: str = "",
    page_kinds: dict[int, str] | None = None,
    excerpts=None,
    page_quotes: list[str] | None = None,
    starts: list[str] = (),
    spots: dict | None = None,
    elsewhere: list[tuple[int, str]] = (),
    reason: str = "",
    circles: dict | None = None,
) -> str:
    """One hit: its file, its pages (``page_images``: (page, (data URI, width, height))) with the
    evidence framed and numbered on them, and its section's text. ``page_kinds`` says which
    pages hold evidence ("evidence"), the start of a quote that goes on otherwise ("partial") or
    a quote whose place on the page could not be found ("plain"); ``elsewhere`` are pages an
    earlier hit of the same file already shows, as (page, id of that figure)."""
    page_kinds = page_kinds or {}
    rows = index.chunk_with_neighbors(hit["chunk_id"], context)
    sections = []
    for row in rows:
        own = row["id"] == hit["chunk_id"]
        body = section_html(row, hit["terms"], hit["anchor"].get("text") if own else None, quotes)
        heading = esc(row["crumb"] or row["title"] or "見出しなし")
        if own:
            sections.append(f'<section class="own"><h3>{heading}</h3>{body}</section>')
        else:
            if row["crumb"] and row["crumb"] == hit["crumb"]:  # a long section split into parts
                heading = "同じ節（前の部分）" if row["id"] < hit["chunk_id"] else "同じ節（続き）"
            sections.append(f'<details class="section"><summary>{heading}</summary>{body}</details>')
    if not rows:
        sections.append('<p class="empty">この検索のあとでインデックスが更新されました。検索し直してください。</p>')

    path = Path(hit["path"])
    facts = [f"<span>{esc(hit['location'])}</span>"] if hit["location"] else []
    facts.append(f"<span>更新 {esc(hit['modified'])}</span>")
    if hit.get("query"):  # collected from several searches: the words this one was found by
        facts.append(f"<span>検索語 {esc(hit['query'])}</span>")
    newer = f'<p class="warn">新しい版かもしれません: {esc(Path(hit["newer_version"]).name)}</p>' if hit.get("newer_version") else ""
    # all the words were asked for, and some are further on in the same section: where
    newer += "".join(
        f'<p class="elsewhere"><span>{esc("同じ節の " + e["location"] if e.get("location") else "同じ節の別の箇所")}：</span>'
        f'{esc(e.get("snippet", ""))}</p>'
        for e in hit.get("elsewhere") or ())
    newer += _more_in_section(hit)
    if hit.get("rendered_from") in (".docx", ".docm", ".doc"):
        newer += '<p class="note">ページは Word で PDF にしたときの番号です。印刷設定によってずれることがあります。</p>'
    if reason:
        newer += f'<p class="note text-only">{esc(reason)}</p>'
    if elsewhere:
        links = "".join(f'<a href="#{target}">{esc(_page_text(hit, p))}</a>' for p, target in elsewhere)
        newer += f'<p class="note shown-above">同じ資料のページは上に表示しています：{links}</p>'

    extract = "このページの文字" if page_images else "このシートの文字"
    if sheet:
        content = f'{sheet}<details class="extract"><summary>{extract}</summary>{"".join(sections)}</details>'
    elif page_images:
        # pages in page order, each with its number; the hit page is marked
        page = hit["anchor"]["page"]
        reader = {"data-pdf": hit["pdf"], "data-source": hit["path"], "data-terms": json.dumps(hit["terms"], ensure_ascii=False),
                  "data-quotes": json.dumps(page_quotes if page_quotes is not None else quotes, ensure_ascii=False),
                  "data-partial": json.dumps(list(starts), ensure_ascii=False)}
        attrs = "".join(f' {k}="{esc(v)}"' for k, v in reader.items())
        figures = []
        for p, (src, width, height) in page_images:
            kind = page_kinds.get(p, "")
            size = f' width="{width}" height="{height}"' if width and height else ""
            here = (spots or {}).get((hit["pdf"], p), ())
            # numbers of pieces framed near each other are set side by side, not on one another
            # (the window places them again from their size on the screen, see placeBadges)
            marks = "".join(_spot_html(ev, sum(1 for other in here[:k] if _near(other["spot"], ev["spot"])))
                            for k, ev in enumerate(here))
            # the figures ringed on this page, for the window to ring again when it draws the page anew
            ringed = (circles or {}).get((hit["pdf"], p))
            ring_attr = f' data-circles="{esc(json.dumps([list(r) for r in ringed]))}"' if ringed else ""
            alt = f"{path.name} p.{p}"
            if here:
                alt += f"。根拠 {'・'.join(str(ev['no']) for ev in here)} を枠で示しています"
            figures.append(
                f'<figure class="{_page_classes(p == page, kind)}" id="{_page_id(hit, p)}"{attrs}{ring_attr} data-page="{p}">'
                f'<figcaption><span class="cap-text">{esc(_page_text(hit, p))}</span>{_page_tags(p == page, kind)}</figcaption>'
                f'{_pager(hit, p)}<div class="page-scroll"><div class="page-img"><img src="{src}"{size} loading="lazy" decoding="async"'
                f' alt="{esc(alt)}">{marks}</div></div></figure>'
            )
        content = f'{"".join(figures)}<details class="extract"><summary>{extract}</summary>{"".join(sections)}</details>'
    else:
        content = f'<div class="extract">{"".join(sections)}</div>'
    classes = "hit cited" if any(k in ("evidence", "partial") for k in page_kinds.values()) else "hit"
    return f"""
<article class="{classes}" id="hit{hit['n']}"{_dated(hit['path'])}>
  <header>
    <h2>{esc(path.name)}</h2>
    <p class="crumb">{esc(hit['crumb'] or hit['title'])}</p>
    <p class="facts">{''.join(facts)}{_open_link(hit, excerpts)}</p>
    {_open_button(hit, "actions")}
    {_path_line(str(path))}
    {newer}
  </header>
  {content}
</article>"""


def _dated(path: str) -> str:
    """The file and its modification time as the page was made, for the window to say when the
    file has changed since (see window.Api.changed_files)."""
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        return ""
    return f' data-file="{esc(path)}" data-mtime="{mtime!r}"'


def _near(a: tuple, b: tuple) -> bool:
    return abs(a[0] - b[0]) < 0.06 and abs(a[1] - b[1]) < 0.015


SPOT_EDGE = 0.05  # a frame this near the page's left edge has no room for its number outside it


def _spot_html(ev: dict, beside: int = 0) -> str:
    """Where a piece of evidence is framed on its page: its number just outside the frame's left
    edge (inside it, it would hide the start of the quote), and the place the evidence's links
    scroll to (the frame, not the top of the page). ``beside``: how many numbers of nearby frames
    come before this one, so it is set left of them rather than on them."""
    x0, y0, x1, y1 = ev["spot"]
    cls, said = STATUS[status_of(ev)]
    style = f"left:{x0 * 100:.2f}%;top:{y0 * 100:.2f}%;width:{max(x1 - x0, 0.01) * 100:.2f}%;height:{max(y1 - y0, 0.01) * 100:.2f}%"
    shift = f' style="right:calc(100% + {5 + beside * 25}px)"' if beside else ""
    edge = " edge" if x0 < SPOT_EDGE else ""
    return (f'<a class="spot st-{cls}{edge}" id="ev{ev["no"]}-spot" href="#ev{ev["no"]}" style="{style}" data-ev="{ev["no"]}"'
            f' title="{esc(ev["quote"])}" aria-label="根拠 {ev["no"]}（{said}）の説明へ移動"><span class="spot-no"{shift}>{ev["no"]}</span></a>')


TEXT_EXTS = {".md", ".txt", ".csv", ".tsv", ".log", ".json", ".xml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".rst"}
OPEN_LABELS = {".pdf": "PDF アプリで開く", ".docx": "Word で開く", ".docm": "Word で開く", ".doc": "Word で開く",
               ".xlsx": "Excel で開く", ".xlsm": "Excel で開く", ".xls": "Excel で開く",
               ".pptx": "PowerPoint で開く", ".pptm": "PowerPoint で開く", ".ppt": "PowerPoint で開く"}


def _open_spec(path: str, anchor: dict) -> str:
    return json.dumps({"path": path, "anchor": anchor}, ensure_ascii=False)


def _open_button(hit: dict, cls: str) -> str:
    """A button (live pages only) that opens the file in its application at the hit."""
    ext = Path(hit["path"]).suffix.lower()
    label = OPEN_LABELS.get(ext, "エディタで開く" if ext in TEXT_EXTS else "既定のアプリで開く")
    anchor = {k: v for k, v in hit["anchor"].items() if k != "page" or not hit.get("rendered_from")}
    return (f'<p class="{cls}" data-live hidden><button type="button" data-open="{esc(_open_spec(hit["path"], anchor))}">'
            f"{label}</button></p>")


MORE_BUTTONS = 12  # the section's other pages named as buttons; the rest are counted


def _more_in_section(hit: dict) -> str:
    """The section's other pages that match too, folded into the hit: in the window, a button
    each that opens the file there; in a browser, where buttons cannot run, the pages named."""
    from docwhere.search import pages_label

    places = hit.get("more_in_section") or []
    if not places:
        return ""
    label = pages_label(places) or f"ほかに {len(places)} か所"
    buttons = "".join(
        f'<button type="button" class="quiet" data-open="{esc(_open_spec(hit["path"], p["anchor"]))}"'
        f' title="このページでファイルを開く">{esc(p["location"] or f"別の箇所 {k + 1}")}</button>'
        for k, p in enumerate(places[:MORE_BUTTONS]))
    rest = f"<span>ほか {len(places) - MORE_BUTTONS}</span>" if len(places) > MORE_BUTTONS else ""
    return (f'<p class="more-pages"><span>同じ節のほかのページ：</span>'
            f'<span class="static-only">{esc(label)}</span>'
            f'<span class="more-ops" data-live hidden>{buttons}{rest}</span></p>')


def _path_line(path: str) -> str:
    """The file's path, with what acts on it beside it: in the window, buttons that show it in
    its folder and copy it; in a browser, where they cannot run, how to copy it by hand."""
    p = esc(path)
    return (f'<p class="path"><span class="copy" title="クリックで全体を選択">{p}</span>'
            '<span class="hint static-only">クリックで選択して Ctrl+C でコピー</span>'
            '<span class="path-ops" data-live hidden>'
            f'<button type="button" class="quiet" data-reveal="{p}" title="エクスプローラーでこのファイルを選んで開く">フォルダを開く</button>'
            f'<button type="button" class="quiet" data-copy-path="{p}">パスをコピー</button></span></p>')


def _pager(hit: dict, page: int) -> str:
    """Page controls for the live reader: turn pages, go back after following a reference, open."""
    if hit.get("rendered_from"):
        label = OPEN_LABELS[hit["rendered_from"]]
        spec = _open_spec(hit["path"], {k: v for k, v in hit["anchor"].items() if k != "page"})
        opener = f'<button type="button" data-open="{esc(spec)}">{label}</button>'
    else:
        spec = _open_spec(hit["pdf"], {"page": page})
        opener = f'<button type="button" data-open-page data-open="{esc(spec)}" title="このページを PDF アプリで開く">PDF アプリ</button>'
    return (
        '<div class="pager" data-live hidden>'
        '<button type="button" data-go="-1" aria-label="前のページ">‹ 前</button>'
        f'<span class="pg-now">p.{page}</span>'
        '<button type="button" data-go="1" aria-label="次のページ">次 ›</button>'
        '<button type="button" data-back hidden>参照元に戻る</button>'
        f'<button type="button" data-home hidden>p.{page} に戻る</button>'
        '<button type="button" data-toc>目次</button>'
        '<span class="zoom" role="group" aria-label="表示の大きさ">'
        '<button type="button" data-zoom="fit" aria-pressed="false" title="ページ全体を画面に収める">全体</button>'
        '<button type="button" data-zoom="-1" aria-label="縮小">−</button>'
        '<span class="zoom-now">100%</span>'
        '<button type="button" data-zoom="1" aria-label="拡大">＋</button></span>'
        '<form class="jump" data-jump><input type="text" inputmode="numeric" placeholder="印刷ページ" aria-label="印刷されたページ番号で移動" size="6">'
        '<button type="submit">移動</button></form>'
        '<button type="button" data-copy aria-haspopup="menu" aria-expanded="false" title="このページを画像でコピーします（検索語の印つき）。Excel などに貼れます">コピー ▾</button>'
        f'<span class="spacer"></span>{opener}</div>'
        '<nav class="trail" data-live hidden aria-label="この位置の見出し"></nav>'
    )


def _citation(hit: dict, ev: dict, mode: str = "name", roots: list[str] = (), note: str = "") -> str:
    from docwhere.settings import cite_name

    where = [cite_name(hit["path"], mode, roots)]
    if ev["section"]:
        where.append(ev["section"])
    if ev["page"]:
        where.append(_page_text(hit, ev["page"]))  # with the printed number, as the page is labelled
    if ev["row"]:
        where.append(f"{ev['row'][0]} {ev['row'][1]}行目")
    if note:
        where.append(note)
    return f"「{ev['quote']}」（{'、'.join(where)}）"


def _page_classes(is_hit: bool, kind: str) -> str:
    extra = {"evidence": ["has-evidence"], "partial": ["has-partial"]}.get(kind, [])
    return " ".join(["page", *(["is-hit"] if is_hit else []), *extra])


def _page_tags(is_hit: bool, kind: str) -> str:
    # yellow is the answer and its evidence, blue the search hit; the tags carry both
    tags = {"evidence": ['<span class="tag ev-tag">根拠</span>'],
            "partial": ['<span class="tag part-tag">途中まで一致</span>']}.get(kind, [])
    if is_hit:
        tags.append('<span class="tag hit-tag">検索語のあるページ</span>')
    return "".join(tags)


def section_html(row, terms: list[str], hit_line: str | None, quotes: list[str]) -> str:
    anchors = json.loads(row["anchors"])
    out, previous = [], None
    for i, line in display_lines(row["body"].split("\n")):  # a side tab cut a character a line, put together
        anchor = anchors[i] if len(anchors) > 1 and i < len(anchors) else (anchors[0] if anchors else {})
        label = location_label(anchor) if len(anchors) > 1 else ""
        prefix = f'<span class="loc">{esc(label)}</span>' if label and label != previous else ""
        previous = label
        text = line.replace(CELL_SEP, " | ")
        marked, has_answer = _mark(text, terms, quotes)
        classes = [c for c, on in (("hit-line", hit_line is not None and line == hit_line), ("answer-line", has_answer)) if on]
        cls = f' class="{" ".join(classes)}"' if classes else ""
        out.append(f"<p{cls}>{prefix}{marked}</p>")
    return "".join(out)


def _mark(text: str, terms: list[str], quotes: list[str]) -> tuple[str, bool]:
    """``text`` escaped, terms in <mark> and quoted answer text in <mark class=ans>.

    Both are matched folded, as quotes are compared with the documents (width, case, look-alike
    marks, white space), so what the frame on the page shows is marked in the text too. A quote
    running over several lines is marked in each: the line it starts in from where it starts,
    the lines inside it whole, and the line it ends in up to where it ends."""
    folded, at = _fold_map(text)
    level = [0] * len(text)  # 1 = term, 2 = answer

    def paint(i: int, j: int, lv: int) -> None:  # the folded characters i..j-1
        for x in range(at[i], at[j - 1] + 1):
            level[x] = max(level[x], lv)

    for t in (_folded(t) for t in terms):
        start = 0
        while t and (i := folded.find(t, start)) >= 0:
            paint(i, i + len(t), 1)
            start = i + 1
    for q in quotes:
        if is_row(q):  # a table row: its cells, where the line holds every one of them
            cells = [c for c in (_folded(c) for c in _cells(q)) if c]
            if cells and all(c in folded for c in cells):
                for c in cells:
                    i = folded.find(c)
                    paint(i, i + len(c), 2)
            continue
        q = _folded(q)
        if not q or not folded:
            continue
        if len(folded) >= MIN_QUOTE_LINE and folded in q:
            paint(0, len(folded), 2)  # one line of a quote that spans several
            continue
        start = 0
        while (i := folded.find(q, start)) >= 0:
            paint(i, i + len(q), 2)
            start = i + len(q)
        # the quote starts at the end of this line and goes on in the next
        i = folded.find(q[0])
        while 0 <= i <= len(folded) - MIN_QUOTE_LINE:
            if q.startswith(folded[i:]):
                paint(i, len(folded), 2)
                break
            i = folded.find(q[0], i + 1)
        # the quote began on an earlier line and ends in this one
        for j in range(len(folded), MIN_QUOTE_LINE - 1, -1):
            if folded[j - 1] == q[-1] and q.endswith(folded[:j]):
                paint(0, j, 2)
                break
    tags = {0: ("", ""), 1: ("<mark>", "</mark>"), 2: ('<mark class="ans">', "</mark>")}
    out, run, current = [], [], 0
    for ch, lv in zip(text, level):
        if lv != current:
            out.append(tags[current][0] + esc("".join(run)) + tags[current][1])
            run, current = [], lv
        run.append(ch)
    out.append(tags[current][0] + esc("".join(run)) + tags[current][1])
    return "".join(out), 2 in level


def esc(text: str) -> str:
    return html.escape(text or "", quote=True)


# The colours every docwhere page shares (the viewer, the history, the index manager).
THEME = """
:root {
  color-scheme: light dark;  /* native scrollbars and controls follow the theme */
  --bg: #eef1f4; --surface: #ffffff; --ink: #1b2430; --muted: #5b6675; --rule: #d5dbe3;
  --blue: #1f4e8c; --marker: #ffb000; --marker-soft: #ffe39a; --term: #dbe6f5; --warn: #a8431a;
  --marker-line: #b86e00;  /* the marker as a bar, frame or dot: 3:1 against the page, which #ffb000 is not */
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #12161c; --surface: #1a2028; --ink: #e4e8ee; --muted: #98a3b3; --rule: #2c3542;
    --blue: #8db4ea; --marker: #ffb000; --marker-soft: #5a4512; --term: #23364f; --warn: #f0a07a;
    --marker-line: #ffb000;
  }
}
/* one focus ring for everything that takes the keyboard */
:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
@media (forced-colors: active) {
  :focus-visible { outline-color: Highlight; }
}
"""

STYLE = THEME + """* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink);
  font: 15px/1.75 "BIZ UDPGothic", "Yu Gothic UI", "Meiryo", sans-serif; }
.wrap { max-width: 1480px; margin: 0 auto; padding: 28px 24px 96px; }
/* text is kept to a readable measure however wide the window; page images may use the width */
.top, .answer, .wrap > .partial, .region, .hit > header, .extract, .empty, .history > * { max-width: 60em; }
a { color: var(--blue); }
a:focus-visible, summary:focus-visible { border-radius: 2px; }

.top-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 0; }
.top .back { font-size: 13px; text-decoration: none; }
[data-pin][aria-pressed="true"] { border-color: var(--marker-line); background: var(--marker-soft); }
.top-actions { display: flex; gap: 6px; }
dialog#settings { width: min(600px, 92vw); padding: 0; color: var(--ink); background: var(--surface);
  border: 1px solid var(--rule); border-radius: 8px; }
dialog#settings::backdrop { background: rgba(0, 0, 0, .45); }
.settings { padding: 20px 24px; }
.settings h2 { margin: 0 0 12px; font-size: 18px; }
.settings fieldset { margin: 0 0 16px; padding: 10px 14px 12px; border: 1px solid var(--rule); border-radius: 6px; }
.settings legend { padding: 0 6px; font-weight: 700; font-size: 14px; }
.settings label { display: block; margin: 6px 0; font-size: 14px; }
.settings input[type=text] { width: 100%; margin-top: 2px; padding: 5px 8px; font: inherit; font-size: 13px;
  color: var(--ink); background: var(--bg); border: 1px solid var(--rule); border-radius: 4px; }
.settings .row { display: flex; gap: 6px; }
.settings .row button { flex: none; white-space: nowrap; }
.settings .custom[aria-disabled="true"] { opacity: .45; pointer-events: none; }
.settings .hint { margin: 4px 0 8px; color: var(--muted); font-size: 12px; }
.settings .error { margin: 0 0 10px; color: var(--warn); font-size: 13px; }
.settings .buttons { display: flex; justify-content: flex-end; gap: 8px; }
.settings .primary { border-color: var(--blue); background: var(--blue); color: var(--surface); }
.top .back::before { content: "‹ "; }
.top h1 { margin: 6px 0 2px; font-size: 26px; line-height: 1.4; font-weight: 700; }
.top .query { margin: 0; display: flex; flex-wrap: wrap; gap: 4px 18px; color: var(--muted); font-size: 13px; }

.answer { margin: 24px 0 0; padding: 22px 26px 26px; background: var(--surface);
  border-left: 6px solid var(--marker-line); border-radius: 0 6px 6px 0; }
/* the answer is the reader's wording, not checked against the documents: set quieter than the
   evidence, which is what is checked; a long answer is set smaller */
.answer-label { margin: 0 0 4px; color: var(--muted); font-size: 12px; }
.answer-text { margin: 0; font-size: 22px; line-height: 1.55; font-weight: 600; }
.answer-text.mid { font-size: 18px; }
.answer-text.long { font-size: 16px; font-weight: 500; line-height: 1.75; }
.answer-text .refs { display: inline-flex; gap: 4px; margin-left: 8px; vertical-align: 2px; }
.answer-ops { margin: 10px 0 0; }
/* each piece of evidence: its number, and how it matched the document */
.ev-no { display: inline-grid; place-items: center; min-width: 22px; height: 22px; padding: 0 5px; border-radius: 11px;
  background: var(--marker); color: #1b2430; font-size: 12px; font-weight: 700; line-height: 1; text-decoration: none; }
.ev-no.ref { min-width: 20px; height: 20px; font-size: 11px; }
.st-part .ev-no, .ev-no.st-part { background: var(--surface); color: var(--ink); border: 2px dashed var(--marker-line); }
.st-none .ev-no, .ev-no.st-none { background: var(--rule); color: var(--ink); }
a.ev-no:hover { outline: 2px solid var(--blue); outline-offset: 1px; }
.status { display: inline-block; padding: 0 8px; border-radius: 3px; font-size: 12px; font-weight: 700; line-height: 1.7; }
.status.ok { background: var(--marker-soft); color: var(--ink); }
.status.part { border: 1px dashed var(--warn); color: var(--warn); }
.status.none { background: var(--warn); color: var(--surface); }
.status.guess { border: 1px dotted var(--muted); color: var(--muted); }
.evidence .source .ev-no, .evidence .source .status { align-self: flex-start; }
mark.same { background: var(--marker-soft); }
mark.diff { background: transparent; color: var(--warn); font-weight: 700; text-decoration: underline wavy var(--warn); text-underline-offset: 3px; }
mark.diff.gap::after { content: "▲"; font-size: 10px; }
.legend { margin: 6px 0 12px; display: flex; gap: 12px; color: var(--muted); font-size: 12px; }
.note-line { margin: 6px 0 0; color: var(--muted); font-size: 12px; }
blockquote.under { margin: 8px 0 0; color: var(--ink); font-size: 14px; }
.flash { animation: flash 1.2s ease-out; }
@keyframes flash { 0%, 40% { box-shadow: 0 0 0 4px var(--blue); } 100% { box-shadow: 0 0 0 0 transparent; } }
.source, .facts { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 16px; margin: 10px 0 0;
  color: var(--muted); font-size: 13px; }
.source .file { color: var(--ink); font-weight: 700; }
a.whole { color: var(--muted); font-size: 12px; }
.closeup img { display: block; width: 100%; height: auto; background: #fff; border-left: 5px solid var(--marker-line); border-radius: 0 3px 3px 0; }
.st-part .closeup img { border-left-style: dashed; }
blockquote { margin: 14px 0 0; padding: 2px 0 2px 14px; border-left: 3px solid var(--marker-line); color: var(--muted);
  overflow-wrap: anywhere; }

.layout.has-rail { display: grid; grid-template-columns: 260px minmax(0, 1fr); max-width: 1780px; margin: 0 auto; }
.layout.has-rail .wrap { margin: 0; }
.rail { position: sticky; top: 0; align-self: start; max-height: 100vh; overflow-y: auto; padding: 28px 8px 28px 20px;
  scrollbar-width: thin; scrollbar-color: var(--rule) transparent; scrollbar-gutter: stable; }
.rail:hover { scrollbar-color: var(--muted) transparent; }
.rail .to-answer { display: inline-block; font-size: 13px; text-decoration: none; }
.rail .to-answer::before { content: "↑ "; }
.rail h2 { margin: 20px 0 6px; font-size: 13px; color: var(--muted); font-weight: 700; }
.rail ol { list-style: none; margin: 0; padding: 0; }
.rail .item { display: block; padding: 8px 10px; margin: 0 0 4px; border-left: 3px solid var(--rule);
  border-radius: 0 4px 4px 0; color: inherit; text-decoration: none; overflow-wrap: anywhere; }
.rail .group-head { margin: 12px 0 4px; font-size: 12px; font-weight: 700; line-height: 1.45; overflow-wrap: anywhere; }
.rail .group:first-child .group-head { margin-top: 0; }
.rail .evidence-list .item { border-left-color: var(--marker-line); }
.rail a.item:hover, .rail a.item:focus-visible { background: var(--surface); }
.rail a.item:focus-visible { outline-offset: -2px; }
.rail .pg { display: block; color: var(--blue); font-weight: 700; font-size: 13px; }
.rail .q { display: block; font-size: 13px; line-height: 1.55; }
.rail .sec { display: block; color: var(--muted); font-size: 12px; line-height: 1.5; }
.rail .unplaced { border-left-color: var(--warn); }
/* a document: its name, then the folder it is in */
.place { display: block; overflow-wrap: anywhere; }
.place .name { display: block; color: var(--ink); font-weight: 600; }
.place .dir { display: block; color: var(--muted); font-size: 11px; line-height: 1.45; }
.rail .place { font-size: 12px; line-height: 1.5; }
.evidence .place .dir { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
.rail .place .dir { display: none; }  /* the folder is in the item's title; under each item it buried the list */
.rail .q.place { font-size: 13px; }  /* a candidate is named by its file */
.rail .unplaced .pg { color: var(--warn); }
.rail .no { display: inline-grid; place-items: center; min-width: 18px; height: 18px; margin-right: 6px; padding: 0 4px;
  border-radius: 9px; background: var(--marker); color: #1b2430; font-size: 11px; }
.rail .st-part { border-left-style: dashed; }
.rail .st-part .pg { color: var(--warn); }
.rail .st-none .no { background: var(--rule); color: var(--ink); }
.rail a.item.reading { background: var(--surface); box-shadow: inset 4px 0 0 var(--blue); }

.region { margin: 56px 0 0; font-size: 20px; }
.hit { margin: 28px 0 0; padding: 18px 0 8px; border-top: 3px solid var(--blue); scroll-margin-top: 16px; }
.region + .hit { margin-top: 12px; }
.hit h2 { margin: 0; font-size: 18px; line-height: 1.5; overflow-wrap: anywhere; }
.hit .crumb { margin: 2px 0 0; font-weight: 700; color: var(--blue); }
.hit .path { margin: 4px 0 0; display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 10px; font-size: 12px; }
.hit .path .copy { -webkit-user-select: all; user-select: all; cursor: text; padding: 1px 6px; color: var(--ink);
  background: var(--bg); border: 1px solid var(--rule); border-radius: 3px; overflow-wrap: anywhere; }
.hit .path .copy:hover { border-color: var(--blue); }
.hit .path .hint { color: var(--muted); }
.hit .path-ops { display: inline-flex; gap: 2px; }
.hit .path-ops[hidden] { display: none; }
.hit .path-ops .quiet { min-height: 24px; padding: 2px 6px; font-size: 12px; color: var(--blue); background: transparent; border-color: transparent; }
.hit .path-ops .quiet:hover { border-color: var(--rule); }
.warn { margin: 8px 0 0; color: var(--warn); font-size: 14px; }
.hit .elsewhere { margin: 4px 0 0; color: var(--muted); font-size: 13px; overflow-wrap: anywhere; }
.hit .elsewhere span { color: var(--ink); }
.hit .more-pages { margin: 4px 0 0; display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 2px; color: var(--muted); font-size: 13px; }
.hit .more-ops { display: inline-flex; flex-wrap: wrap; gap: 2px; }
.hit .more-ops[hidden] { display: none; }
.hit .more-ops .quiet { min-height: 24px; padding: 2px 6px; font-size: 12px; color: var(--blue); background: transparent; border-color: transparent; }
.hit .more-ops .quiet:hover { border-color: var(--rule); }
.hit .note { margin: 6px 0 0; color: var(--muted); font-size: 12px; }
.sheet { margin: 18px 0 0; scroll-margin-top: 12px; }
.sheet figcaption { margin: 0 0 6px; color: var(--muted); font-size: 13px; }
.sheet-scroll { overflow-x: auto; border: 1px solid var(--rule); border-radius: 3px; }
.sheet table { border-collapse: collapse; font-size: 13px; line-height: 1.55; min-width: 100%; }
.sheet th, .sheet td { padding: 5px 10px; border-bottom: 1px solid var(--rule); text-align: left; vertical-align: top; }
.sheet thead th, .sheet tbody th { color: var(--muted); font-weight: 400; background: var(--bg); }
.sheet tbody th { text-align: right; width: 1%; white-space: nowrap; }
.sheet td { min-width: 6em; max-width: 28em; white-space: pre-wrap; word-break: break-word; }
.sheet tr.header-row td { font-weight: 700; background: var(--term); }
.sheet tr.hit-row td { background: var(--marker-soft); }
.sheet tr.hit-row th { border-left: 4px solid var(--marker-line); color: var(--ink); font-weight: 700; scroll-margin-top: 12px; }
/* the columns the row was found by, and a column shown after columns left out */
.sheet thead th.hit-col { color: var(--ink); font-weight: 700; box-shadow: inset 0 -3px 0 var(--marker-line); }
.sheet .after-gap { border-left: 2px dashed var(--rule); }
.sheet tr.gap td { color: var(--muted); text-align: center; padding: 0; }
.sheet .more { color: var(--muted); font-size: 12px; white-space: nowrap; min-width: 0; }
.evidence .sheet { margin-top: 12px; }
.page { margin: 22px 0 0; max-width: min(1400px, 100%); scroll-margin-top: 12px; }
.page figcaption { margin: 0 0 6px; color: var(--muted); font-size: 13px; }
/* a region of the page being chosen to copy: drawn over the page, links included */
.select-layer { position: absolute; inset: 0; z-index: 5; cursor: crosshair; background: rgba(0, 0, 0, .06); touch-action: none; }
.select-box { position: absolute; border: 2px dashed #2563eb; background: rgba(37, 99, 235, .12); pointer-events: none; }
/* what a copied picture carries under it, chosen beside the copy buttons */
.copy-menu { position: fixed; z-index: 20; width: min(360px, 92vw); padding: 12px 14px; color: var(--ink);
  background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; box-shadow: 0 8px 28px rgba(0, 0, 0, .3); font-size: 13px; }
.copy-menu fieldset { margin: 8px 0 0; padding: 4px 10px 6px; border: 1px solid var(--rule); border-radius: 6px; }
.copy-menu legend { padding: 0 4px; font-weight: 700; }
.copy-menu label { display: block; margin: 3px 0; }
.copy-menu fieldset:disabled { opacity: .5; }
.copy-actions { position: fixed; z-index: 20; display: flex; flex-direction: column; min-width: 200px; padding: 4px;
  background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; box-shadow: 0 8px 28px rgba(0, 0, 0, .3); }
.copy-actions[hidden] { display: none; }
.copy-actions button { border: 0; border-radius: 4px; padding: 7px 12px; text-align: left; background: none; }
.copy-actions button:hover, .copy-actions button:focus-visible { background: color-mix(in srgb, var(--blue) 18%, transparent); }
.copy-actions button:focus-visible { outline-offset: -2px; }
.copy-actions small { display: block; color: var(--muted); font-size: 12px; }
.page.is-hit figcaption, .page.has-evidence figcaption { color: var(--ink); font-weight: 700; }
.tag { margin-left: 8px; padding: 0 8px; border-radius: 3px; font-weight: 400; font-size: 12px; }
.hit-tag { background: var(--term); }
.ev-tag { background: var(--marker-soft); }
.part-tag { border: 1px dashed var(--warn); color: var(--warn); }
.page img { display: block; width: 100%; height: auto; background: #fff; border: 1px solid var(--rule); border-radius: 3px; }
.page.has-partial img { border: 3px dashed var(--marker-line); }
/* where a piece of evidence is framed on its page: its number at the frame's corner */
.spot { position: absolute; z-index: 2; display: block; pointer-events: none; scroll-margin-top: calc(var(--pager-h, 52px) + 60px);
  scroll-margin-bottom: 80px; border-radius: 3px; }
.spot-no { position: absolute; right: calc(100% + 5px); top: -2px; pointer-events: auto; display: inline-grid; place-items: center;
  min-width: 22px; height: 22px; padding: 0 5px; border-radius: 11px; background: var(--marker); color: #1b2430;
  font-size: 12px; font-weight: 700; line-height: 1; box-shadow: 0 1px 3px rgba(0, 0, 0, .35); }
.spot.edge .spot-no { right: auto; left: -2px; top: -26px; }  /* no room left of the frame: above it */
.spot.st-part .spot-no { background: #fff; border: 2px dashed #b06a00; }
.spot:target .spot-no, .spot.flash .spot-no { outline: 3px solid var(--blue); }
.page.moved .spot, .page.moved .tag { display: none; }
.page.is-hit img { border: 2px solid var(--blue); }
.page.has-evidence img { border: 3px solid var(--marker-line); }
.page:target figcaption { color: var(--blue); }
details { margin: 12px 0 0; }
summary { cursor: pointer; color: var(--blue); font-size: 14px; }
a.closeup { display: block; }
a.closeup:hover img { border-left-color: var(--blue); }
.evidence-head { margin: 22px 0 0; font-size: 15px; }
/* each piece of evidence: where it is on the left, the excerpt strip on the right */
.evidence { display: grid; grid-template-columns: 220px minmax(0, 1fr); gap: 18px; align-items: start; margin: 16px 0 0; }
.evidence + .evidence { padding-top: 16px; border-top: 1px solid var(--rule); }
.evidence .source { margin: 0; flex-direction: column; align-items: flex-start; gap: 2px; }
.evidence .source .file { overflow-wrap: anywhere; }
.evidence .sheet, .evidence blockquote, .evidence .missing { margin-top: 0; }
.evidence .sheet figcaption { display: none; }
/* the line of reasoning: each step says what its place shows, then the conclusion */
.step { display: flex; gap: 10px; align-items: baseline; margin: 0 0 10px; font-size: 16px; line-height: 1.6; }
.step .no { flex: none; display: inline-grid; place-items: center; width: 26px; height: 26px; border-radius: 50%;
  background: var(--marker); color: #1b2430; font-size: 14px; font-weight: 700; }
.step .says { font-weight: 600; }
.therefore { display: flex; gap: 12px; align-items: baseline; margin: 20px 0 0; padding-top: 16px;
  border-top: 2px solid var(--marker-line); font-size: 19px; font-weight: 700; line-height: 1.5; }
.therefore .so { flex: none; color: var(--muted); font-size: 15px; }  /* the sheet is already named in the source */
a.quote { color: inherit; text-decoration: none; }
a.quote:hover blockquote { border-left-color: var(--blue); }
.missing { margin: 6px 0 0; color: var(--warn); font-size: 13px; }
.unverified { margin: 10px 0 0; font-size: 14px; font-weight: 600; }
.compare { margin: 10px 0 2px; color: var(--muted); font-size: 12px; }

.extract { margin-top: 14px; }
.extract .own { margin-top: 10px; }
.extract h3 { margin: 0 0 6px; font-size: 14px; color: var(--muted); }
.extract p { margin: 0; padding: 2px 10px; white-space: pre-wrap; overflow-wrap: anywhere; }
.extract p.hit-line { border-left: 3px solid var(--blue); }
.extract p.answer-line { border-left: 3px solid var(--marker-line); }
.extract .section { color: var(--muted); }
.extract .section[open] { color: var(--ink); }
mark { background: var(--term); color: inherit; border-radius: 2px; }
mark.ans { background: var(--marker-soft); font-weight: 700; }
.loc { display: inline-block; margin-right: 8px; color: var(--muted); font-size: 12px; }
.empty { color: var(--muted); }
.partial { margin: 20px 0 0; padding: 12px 16px; border-left: 4px solid var(--warn); background: var(--surface);
  color: var(--ink); font-size: 14px; line-height: 1.7; }

.history h1 { margin: 0; font-size: 24px; }
.history .note { margin: 2px 0 0; color: var(--muted); font-size: 13px; }
.history ol { list-style: none; margin: 20px 0 0; padding: 0; }
.history li a { display: block; padding: 14px 18px; margin: 0 0 10px; background: var(--surface);
  border-left: 4px solid var(--rule); border-radius: 0 6px 6px 0; color: inherit; text-decoration: none; }
.history li a:hover, .history li a:focus-visible { border-left-color: var(--marker); }
.history .q { display: block; font-weight: 700; }
.history .a { display: block; }
.history .a span { background: linear-gradient(transparent 60%, var(--marker-soft) 60%); }
.history small { color: var(--muted); font-size: 12px; }
.history .facts-line { display: block; margin: 2px 0 0; color: var(--muted); font-size: 12px; overflow-wrap: anywhere; }
.history-list li { position: relative; }
.history-list li.empty { color: var(--muted); }
.history .row-ops { position: absolute; top: 10px; right: 10px; display: inline-flex; gap: 2px; }
.history .row-ops[hidden] { display: none; }
.history .row-ops button { padding: 1px 8px; font-size: 12px; }
.history .row-ops [aria-pressed="true"] { border-color: var(--marker-line); background: var(--marker-soft); }
.history li:has(.row-ops:not([hidden])) a { padding-right: 130px; }
.history .kept-tag { margin-left: 8px; background: var(--marker-soft); }
.history li[data-kept] a { border-left-color: var(--marker-line); }
.history-find { display: flex; align-items: center; gap: 10px; margin: 16px 0 0; }
.history-find[hidden] { display: none; }
.history-find input { flex: 1; max-width: 26em; padding: 5px 10px; font: inherit; font-size: 14px; color: var(--ink);
  background: var(--surface); border: 1px solid var(--rule); border-radius: 4px; }
#history-count { color: var(--muted); font-size: 12px; }

/* one piece of evidence copied with its source; the ▾ offers it as Markdown with a link */
.cite-ops { display: inline-flex; gap: 2px; margin-top: 6px; }
.cite-ops[hidden] { display: none; }
.cite-ops button { line-height: 1.6; }
.cite-ops .cite { margin-top: 0; }
.cite-ops .cite-more { padding: 3px 7px; }
/* find in this view: the matches marked without touching the page's own markup */
.find { position: fixed; top: 10px; right: 16px; z-index: 35; display: flex; align-items: center; gap: 6px; padding: 6px 8px;
  background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; box-shadow: 0 6px 22px rgba(0, 0, 0, .25); }
.find[hidden] { display: none; }
.find input { width: min(260px, 50vw); padding: 4px 8px; font: inherit; font-size: 14px; color: var(--ink); background: var(--bg);
  border: 1px solid var(--rule); border-radius: 4px; }
.find .find-count { min-width: 5.5em; color: var(--muted); font-size: 12px; text-align: center; font-variant-numeric: tabular-nums; }
.find .find-count.none { color: var(--warn); }
::highlight(find-all) { background-color: #b7d3ff; color: #111; }
::highlight(find-now) { background-color: #ff9632; color: #111; }
/* a way past a document's page toolbars, seen only when Tab reaches it */
.skip { position: absolute; left: -9999px; }
.skip:focus { position: static; display: inline-block; margin: 0 0 6px; padding: 2px 10px; background: var(--surface);
  border: 1px solid var(--blue); border-radius: 4px; }
/* live reader (served pages only) */
button { font: inherit; font-size: 13px; color: var(--ink); background: var(--surface); border: 1px solid var(--rule);
  border-radius: 4px; padding: 3px 10px; cursor: pointer; }
button:hover { border-color: var(--blue); }
.actions { margin: 8px 0 0; }
.cite { margin-top: 6px; }
/* one row that stays at the top of the window while its page is being read */
/* wrapped onto a second line when the page is narrower than its buttons, never scrolled sideways:
   a button out of sight is one no one finds (its height is measured again, see measureBars) */
.pager { position: sticky; top: 0; z-index: 4; display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
  margin: 0 0 8px; padding: 6px 0; background: var(--bg); }
.pager > * { flex: none; }

.page-scroll { scroll-margin-top: var(--pager-h, 52px); }
.pager .pg-now { min-width: 7em; text-align: center; color: var(--muted); font-size: 13px; font-variant-numeric: tabular-nums; }
.pager .spacer { flex: 1; }
.page-scroll { overflow: auto; }
.page-img { position: relative; width: calc(var(--zoom, 1) * 100%); }
body.zoom-fit .page { max-width: none; }
body.zoom-fit .page-scroll { text-align: center; }
body.zoom-fit .page-img { display: inline-block; width: auto; height: calc(100vh - var(--pager-h, 52px) - var(--qnav-h, 0px) - 24px); }
body.zoom-fit .page-img img { width: auto; height: 100%; }
.zoom { display: inline-flex; align-items: center; gap: 4px; }
.zoom-now { min-width: 3.4em; text-align: center; color: var(--muted); font-size: 12px; font-variant-numeric: tabular-nums; }
[data-zoom="fit"][aria-pressed="true"] { border-color: var(--blue); background: var(--term); }
.page-img.loading img { opacity: .45; }
.xref { position: absolute; border-radius: 2px; }
.xref:hover, .xref:focus-visible { background: rgba(31, 78, 140, .14); outline: 2px solid var(--blue); }
.page.moved figcaption { opacity: .5; }
.trail { margin: 0 0 8px; font-size: 13px; color: var(--muted); line-height: 1.9; }
.trail .crumb-link { border: 0; background: none; padding: 0 2px; color: var(--blue); font-size: 13px; }
.trail .crumb-link:hover { text-decoration: underline; }
.jump { display: inline-flex; gap: 4px; margin: 0; }
.jump input { width: 8em; padding: 3px 6px; font: inherit; font-size: 13px; color: var(--ink); background: var(--bg);
  border: 1px solid var(--rule); border-radius: 4px; }
dialog#toc { width: min(720px, 94vw); height: min(80vh, 900px); padding: 0; color: var(--ink); background: var(--surface);
  border: 1px solid var(--rule); border-radius: 8px; }
dialog#toc[open] { display: flex; flex-direction: column; }
dialog#toc::backdrop { background: rgba(0, 0, 0, .45); }
.toc-head { display: flex; gap: 8px; padding: 12px 14px; border-bottom: 1px solid var(--rule); }
.toc-head input { flex: 1; padding: 5px 8px; font: inherit; font-size: 14px; color: var(--ink); background: var(--bg);
  border: 1px solid var(--rule); border-radius: 4px; }
.toc-list { list-style: none; margin: 0; padding: 6px 0; overflow-y: auto; flex: 1; }
.toc-list button { display: flex; justify-content: space-between; gap: 12px; width: 100%; text-align: left; border: 0;
  border-radius: 0; background: none; padding: 4px 12px; font-size: 13px; }
.toc-list button:hover { background: var(--bg); }
.toc-list .here > button { background: var(--marker-soft); font-weight: 700; }
.toc-page { color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
#toast { position: fixed; left: 50%; bottom: 64px; transform: translateX(-50%); max-width: min(560px, 90vw);
  padding: 10px 16px; border-radius: 6px; background: var(--ink); color: var(--bg); font-size: 14px; z-index: 30; }
#toast.sticky { display: flex; gap: 12px; align-items: center; border-left: 5px solid var(--warn); }
#toast.sticky[hidden] { display: none; }
#toast button { flex: none; color: var(--bg); background: transparent; border-color: var(--muted); }
/* the questions, the history and the settings, reachable however far down the page is read */
.qnav { position: fixed; right: 12px; bottom: 12px; z-index: 25; display: flex; flex-wrap: wrap; gap: 4px; padding: 5px;
  max-width: calc(100vw - 24px); background: var(--surface); border: 1px solid var(--rule); border-radius: 8px;
  box-shadow: 0 4px 16px rgba(0, 0, 0, .18); }
/* the bar's height is measured into --qnav-h (0 once it sits in the side list), so neither the
   end of the page nor what a jump or Tab brings into view is left under it */
body { padding-bottom: calc(var(--qnav-h, 44px) + 12px); }
html { scroll-padding-bottom: calc(var(--qnav-h, 44px) + 20px); }
.rail .qnav.in-rail { position: sticky; top: 0; right: auto; bottom: auto; z-index: 1; max-width: none; margin: 0 0 14px;
  padding: 6px 0 10px; box-shadow: none; background: var(--bg); border: 0; border-bottom: 1px solid var(--rule); border-radius: 0; }
.qnav button { padding: 2px 8px; font-size: 12px; }
.qnav button:disabled { opacity: .4; cursor: default; }
.ev-pop { position: fixed; z-index: 40; width: min(420px, 92vw); padding: 10px 12px; color: var(--ink); background: var(--surface);
  border: 1px solid var(--rule); border-radius: 8px; box-shadow: 0 8px 28px rgba(0, 0, 0, .3); font-size: 13px; pointer-events: none; }
.ev-pop[hidden] { display: none; }
.ev-pop .pop-head { margin: 0; display: flex; gap: 8px; align-items: center; }
.ev-pop .pop-no { display: inline-grid; place-items: center; min-width: 20px; height: 20px; border-radius: 10px;
  background: var(--marker); color: #1b2430; font-weight: 700; font-size: 11px; }
.ev-pop .pop-status { color: var(--muted); font-weight: 700; }
.ev-pop blockquote { margin: 6px 0 0; color: var(--ink); }
.ev-pop .pop-where { margin: 6px 0 0; color: var(--muted); font-size: 12px; overflow-wrap: anywhere; }
.ev-pop img { display: block; width: 100%; margin-top: 8px; background: #fff; }
dialog#keys { padding: 16px 22px; color: var(--ink); background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; }
dialog#keys::backdrop { background: rgba(0, 0, 0, .45); }
dialog#keys h2 { margin: 0 0 8px; font-size: 16px; }
dialog#keys dl { display: grid; grid-template-columns: auto 1fr; gap: 4px 16px; margin: 0 0 12px; font-size: 13px; }
dialog#keys dt { font-weight: 700; white-space: nowrap; }
dialog#keys dd { margin: 0; }
@media (prefers-color-scheme: dark) {
  /* a white page is dimmed a little, so it does not glare in a dark window */
  .page img, .closeup img, .ev-pop img { filter: brightness(.86) contrast(1.05); }
}
@media print {
  /* the answer, its evidence and the pages that hold it: nothing to press, nothing else */
  body { background: #fff; color: #000; }
  .rail, .pager, .trail, .qnav, #toast, .top-bar, [data-live], button, .static-only, .extract, details, .hit .path,
  .hit .facts a, .page:not(.has-evidence):not(.has-partial), .hit:not(.cited), .region, .ev-pop, .find, .skip,
  .cite-ops, .copy-actions, .copy-menu { display: none !important; }
  .layout.has-rail { display: block; }
  .wrap { max-width: none; padding: 0; }
  .answer { border-left-width: 3px; }
  .evidence, .page { break-inside: avoid; }
  .page-img { width: 100% !important; }
  .page img, .closeup img { filter: none; }
  a { color: inherit; text-decoration: none; }
}
@media (forced-colors: active) {
  .ev-no, .spot-no, .rail .no, .step .no, .ev-pop .pop-no { border: 1px solid CanvasText; }
  .status, .tag { border: 1px solid CanvasText; }
  mark, mark.ans, mark.same { forced-color-adjust: none; background: Highlight; color: HighlightText; }
  mark.diff { forced-color-adjust: none; color: LinkText; }
  .rail a.item.reading { outline: 2px solid Highlight; outline-offset: -2px; }
  [aria-pressed="true"] { outline: 2px solid Highlight; outline-offset: 1px; }
  .toc-list .here > button { outline: 2px solid Highlight; outline-offset: -2px; }
  .sheet tr.hit-row td { outline: 1px solid Highlight; }
  .extract p.hit-line, .extract p.answer-line { border-left-color: Highlight; }
  .qnav, .find, .copy-actions, .copy-menu, .ev-pop { border: 1px solid CanvasText; }
  ::highlight(find-all) { background-color: Highlight; color: HighlightText; }
  ::highlight(find-now) { background-color: Mark; color: MarkText; }
}
@media (max-width: 1100px) {
  /* the list becomes a bar of page buttons pinned to the top */
  .layout.has-rail { display: block; }
  .rail { z-index: 5; max-height: none; display: flex; align-items: center; gap: 6px; overflow-x: auto;
    padding: 8px 16px; background: var(--bg); border-bottom: 1px solid var(--rule); }
  .rail h2, .rail .q, .rail .sec { display: none; }
  .rail ol { display: flex; gap: 6px; }
  .rail .item { margin: 0; padding: 4px 10px; white-space: nowrap; border-left-width: 0; border-bottom: 3px solid var(--rule);
    border-radius: 4px 4px 0 0; background: var(--surface); }
  .rail .evidence-list .item { border-bottom-color: var(--marker); }
  .rail .candidate-list .pg:empty::before { content: "候補"; }
  .rail .group, .rail .group > ol { display: contents; }
  .rail .group-head { display: none; }  /* a band across the top: the items are enough */
  .rail .to-answer { white-space: nowrap; margin-right: 6px; }
  .layout.has-rail .page, .layout.has-rail .hit, .layout.has-rail .answer { scroll-margin-top: 56px; }
  .layout.has-rail .pager { top: var(--rail-h, 46px); }
}
@media (max-width: 640px) {
  .wrap { padding: 20px 16px 64px; }
  .top h1 { font-size: 21px; }
  .answer { padding: 18px 18px 20px; }
  .evidence { grid-template-columns: minmax(0, 1fr); gap: 8px; }
  .answer-text { font-size: 19px; }
  .answer-text.mid, .answer-text.long { font-size: 16px; }
  .hit { padding: 16px; }
}
"""

PAGE_TEMPLATE = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<title>{title}</title>
<style>
{style}</style>
</head>
<body>
{body}
<div id="toast" role="status" hidden></div>
</body>
</html>
"""

RESULT_BODY = """<div class="{layout}">
{rail}
<div class="wrap">
<header class="top"><p class="top-bar"><a class="back" href="index.html">質問の履歴</a><span class="top-actions"><button type="button" data-pin data-live hidden aria-pressed="false">常に手前に表示</button><button type="button" data-settings data-live hidden>設定</button></span></p><h1>{title}</h1><p class="query">{query}</p></header>
{answer}
<main>{cards}</main>
</div>
</div>"""

_HISTORY_BODY = """<div class="wrap history">
<h1>質問の履歴</h1><p class="note">新しい {min_keep} 件は必ず残ります。それより古いものは、{keep} 件・{days} 日・{mb} MB のどれかを超えると古い順に自動で削除されます。「残す」にしたものは削除されません。</p>
<p class="history-find" data-live hidden><input type="search" id="history-filter" placeholder="質問を絞り込む" aria-label="質問を絞り込む" autocomplete="off"><span id="history-count" role="status"></span></p>
<ol class="history-list">{items}</ol>
</div>"""


# Injected by the docwhere window (see window.py) after each page load; the page's own CSP
# forbids scripts, so nothing in a document can run. Plain DOM, no libraries; every call goes
# to Python through pywebview's bridge (window.pywebview.api), never over the network.
APP_JS = r"""(() => {
  "use strict";
  if (window.__docwhere) return;
  window.__docwhere = true;
  const loadedAt = Date.now();
  const all = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const toastBox = document.getElementById("toast");
  let toastTimer = 0;
  const hideToast = () => { if (toastBox) toastBox.hidden = true; };
  // a message fades after a few seconds; an error stays until it is closed, so it is not missed
  const toast = (message, sticky = false) => {
    if (!toastBox) return;
    const text = document.createElement("span");
    text.textContent = message;
    toastBox.replaceChildren(text);
    toastBox.classList.toggle("sticky", sticky);
    if (sticky) {
      const close = document.createElement("button");
      close.type = "button";
      close.textContent = "閉じる";
      close.addEventListener("click", hideToast);
      toastBox.append(close);
    }
    toastBox.hidden = false;
    clearTimeout(toastTimer);
    if (!sticky) toastTimer = setTimeout(hideToast, 3000);
  };
  const bridge = async () => {
    for (let i = 0; i < 100; i++) {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.page) return window.pywebview.api;
      await new Promise((r) => setTimeout(r, 50));
    }
    throw new Error("この画面からは操作できません（ウィンドウを開き直してください）");
  };
  // what: the whole sentence, e.g. "ファイルを開けませんでした"
  const failed = (what) => (e) => toast(`${what}: ${(e && e.message) || e}`, true);
  const PAGE_TIMEOUT = 20000;
  const withTimeout = (promise, ms) => Promise.race([
    promise,
    new Promise((_, reject) => setTimeout(() => reject(new Error("応答がありません。もう一度押してください")), ms)),
  ]);

  all("[data-live]").forEach((el) => { el.hidden = false; });
  all("[data-static]").forEach((el) => { el.hidden = true; });  // links for the script-less browser copy
  all(".static-only").forEach((el) => { el.hidden = true; });

  // another page of the history, unless it has been deleted since this one was opened (older
  // pages go as new ones are saved): the window would show its own error page, not docwhere's
  const GONE = "この質問の読み取り画面は古くなったため削除されました";
  const openView = async (file) => {
    let there = true;
    try { there = await (await bridge()).has_page(file); } catch (e) { /* the window can still try */ }
    if (there) location.href = file;
    else toast(GONE, true);
    return there;
  };

  // stay inside the viewer: only other docwhere pages and in-page anchors navigate
  document.addEventListener("click", (event) => {
    const a = event.target.closest("a[href]");
    if (!a || a.classList.contains("xref")) return;
    const href = a.getAttribute("href");
    if (href.startsWith("#")) return;
    event.preventDefault();
    if (/^[0-9][0-9-]*\.html$|^index\.html$/.test(href)) openView(href);
  }, true);

  document.addEventListener("click", async (event) => {
    const wiki = event.target.closest("[data-open-url]");
    if (wiki) {
      event.preventDefault();
      try { toast(await (await bridge()).open_url(wiki.dataset.openUrl)); } catch (e) { failed("ページを開けませんでした")(e); }
      return;
    }
    const open = event.target.closest("[data-open]");
    if (open) {
      event.preventDefault();
      toast("開いています…");
      try { toast(await (await bridge()).open(open.dataset.open)); } catch (e) { failed("ファイルを開けませんでした")(e); }
      return;
    }
    const reveal = event.target.closest("[data-reveal]");
    if (reveal) {
      event.preventDefault();
      toast("エクスプローラーで開いています…");  // a network folder can take a while to answer
      try { toast(await (await bridge()).reveal(reveal.dataset.reveal)); } catch (e) { failed("フォルダを開けませんでした")(e); }
      return;
    }
    const copyPath = event.target.closest("[data-copy-path]");
    if (copyPath) {
      event.preventDefault();
      try { await (await bridge()).copy(copyPath.dataset.copyPath); toast("パスをコピーしました"); } catch (e) { failed("パスをコピーできませんでした")(e); }
      return;
    }
    const cite = event.target.closest("[data-cite]");
    if (cite) {
      event.preventDefault();
      copyCite(cite.closest("[data-ev]"), false);
      return;
    }
    const citeMore = event.target.closest("[data-cite-md]");
    if (citeMore) {
      event.preventDefault();
      openCiteMenu(citeMore);
      return;
    }
    const md = event.target.closest("[data-copy-md]");
    if (md) {
      event.preventDefault();
      try { await (await bridge()).copy(md.dataset.copyMd); toast("回答と根拠を Markdown でコピーしました"); } catch (e) { failed("コピーできませんでした")(e); }
      return;
    }
    if (event.target.closest("[data-print]")) { event.preventDefault(); window.print(); return; }
    const pin = event.target.closest("[data-pin]");
    if (pin) {
      event.preventDefault();
      const api = await bridge();
      const on = await api.pin(pin.getAttribute("aria-pressed") !== "true");
      showPin(on);
    }
  });

  // one piece of evidence with its source: as a sentence, or as Markdown with a link that opens it again
  const copyCite = async (ev, markdown) => {
    if (!ev) return;
    const plain = ev.querySelector("[data-cite]");
    const md = ev.querySelector("[data-cite-md]");
    const text = markdown && md ? md.dataset.citeMd : plain ? plain.dataset.cite : `「${ev.dataset.quote}」（${ev.dataset.status}）`;
    try {
      await (await bridge()).copy(text);
      toast(`根拠 ${ev.dataset.ev} をコピーしました（${markdown && md ? "リンクつき Markdown" : "出典つき"}）`);
    } catch (e) { failed("根拠をコピーできませんでした")(e); }
  };
  let citeMenu = null;
  let citeMenuFor = null;
  const closeCiteMenu = (refocus) => {
    if (!citeMenu || citeMenu.hidden) return;
    citeMenu.hidden = true;
    citeMenuFor.setAttribute("aria-expanded", "false");
    if (refocus) citeMenuFor.focus();
  };
  const openCiteMenu = (button) => {
    if (citeMenu && !citeMenu.hidden && citeMenuFor === button) { closeCiteMenu(true); return; }
    if (!citeMenu) {
      citeMenu = document.createElement("div");
      citeMenu.className = "copy-actions";
      citeMenu.setAttribute("role", "menu");
      citeMenu.setAttribute("aria-label", "根拠のコピー");
      const item = (label, hint, markdown) => {
        const b = document.createElement("button");
        b.type = "button";
        b.setAttribute("role", "menuitem");
        b.textContent = label;
        const small = document.createElement("small");
        small.textContent = hint;
        b.appendChild(small);
        b.addEventListener("click", () => { const ev = citeMenuFor.closest("[data-ev]"); closeCiteMenu(true); copyCite(ev, markdown); });
        return b;
      };
      citeMenu.append(
        item("根拠をコピー（出典つき）", "引用と、ファイル・節・ページ", false),
        item("リンクつき（Markdown）でコピー", "貼った先から、この画面のこの根拠を開けます", true),
      );
      citeMenu.addEventListener("keydown", (event) => {
        event.stopPropagation();
        const items = all("button", citeMenu);
        const at = items.indexOf(document.activeElement);
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          items[(at + (event.key === "ArrowDown" ? 1 : items.length - 1)) % items.length].focus();
        } else if (event.key === "Escape" || event.key === "Tab") {
          event.preventDefault();
          closeCiteMenu(true);
        }
      });
      document.addEventListener("pointerdown", (event) => {
        if (!citeMenu.hidden && !citeMenu.contains(event.target) && !event.target.closest("[data-cite-md]")) closeCiteMenu(false);
      });
      document.body.appendChild(citeMenu);
    }
    if (citeMenuFor) citeMenuFor.setAttribute("aria-expanded", "false");
    citeMenuFor = button;
    button.setAttribute("aria-expanded", "true");
    citeMenu.hidden = false;
    const box = button.getBoundingClientRect();
    citeMenu.style.top = `${Math.min(box.bottom + 4, innerHeight - citeMenu.offsetHeight - 8)}px`;
    citeMenu.style.left = `${Math.max(8, Math.min(box.left, innerWidth - citeMenu.offsetWidth - 8))}px`;
    citeMenu.querySelector("button").focus();
  };

  const showPin = (on) => all("[data-pin]").forEach((b) => {
    b.setAttribute("aria-pressed", String(on));
    b.textContent = b.classList.contains("short") ? (on ? "手前に固定中" : "常に手前") : (on ? "手前に固定中" : "常に手前に表示");
  });
  bridge().then((api) => api.pinned()).then(showPin, () => {});

  const readers = [];
  let active = null;
  all("figure.page[data-pdf]").forEach((figure) => {
    const frame = figure.querySelector(".page-img");
    const img = frame.querySelector("img");
    const label = figure.querySelector(".pg-now");
    const back = figure.querySelector("[data-back]");
    const homeButton = figure.querySelector("[data-home]");
    const openPage = figure.querySelector("[data-open-page]");
    const pdf = figure.dataset.pdf;
    const terms = JSON.parse(figure.dataset.terms || "[]");
    const quotes = JSON.parse(figure.dataset.quotes || "[]");
    const partial = JSON.parse(figure.dataset.partial || "[]");
    const circles = JSON.parse(figure.dataset.circles || "[]");  // figures ringed on the first page
    const home = Number(figure.dataset.page);
    const capText = figure.querySelector(".cap-text");
    const caption = capText ? capText.textContent : "";
    const jumpInput = figure.querySelector("[data-jump] input");
    // the picture's text names the evidence framed on it; a page turned to is named by its number only
    const homeAlt = img.alt;
    const altName = homeAlt.slice(0, Math.max(0, homeAlt.lastIndexOf(` p.${home}`)));
    let linked = false;  // the page's links and numbers are asked for once it comes near the window
    const trail = [];
    const outline = figure.querySelector(".trail");
    let page = home;
    let total = 0;
    let offset = 0;  // PDF index minus printed page number, when the pages carry one
    let crumbs = [];  // the headings above the page shown, outer first: for a copied picture's source
    const pageText = (p) => `p.${p}${offset && p - offset >= 1 ? `（印刷 ${p - offset}）` : ""}`;

    async function loadLinks() {
      all(".xref", frame).forEach((a) => a.remove());
      try {
        const shownPage = page;
        const data = await withTimeout((await bridge()).links(pdf, page), PAGE_TIMEOUT);
        if (shownPage !== page) return;
        total = data.pages;
        offset = data.offset || 0;
        label.textContent = `${pageText(page)} / ${total}`;
        if (jumpInput) {
          // the box takes the number printed on the page; a PDF without printed numbers has one kind only
          jumpInput.placeholder = offset ? "印刷ページ" : "ページ";
          jumpInput.setAttribute("aria-label", offset ? "印刷されたページ番号で移動（p を付けると PDF の番号）" : "ページ番号で移動");
          jumpInput.title = offset ? "印刷されたページの番号。p110 のように p を付けると PDF のページ番号で移動します" : "ページ番号";
        }
        crumbs = data.trail.map(([title]) => title);
        outline.replaceChildren();
        data.trail.forEach(([title, start], i) => {
          if (i) outline.append(" › ");
          const b = document.createElement("button");
          b.type = "button";
          b.className = "crumb-link";
          b.textContent = title;
          b.title = `この節の先頭（${pageText(start)}）へ`;
          b.addEventListener("click", () => show(start, true));
          outline.append(b);
        });
        for (const link of data.links) {
          const a = document.createElement("a");
          a.className = "xref";
          a.href = "#";
          a.tabIndex = -1;  // dozens on a contents page: the outline (目次) reaches them by keyboard
          a.title = `p.${link.page} へ移動`;
          a.style.left = link.x * 100 + "%";
          a.style.top = link.y * 100 + "%";
          a.style.width = link.w * 100 + "%";
          a.style.height = link.h * 100 + "%";
          a.addEventListener("click", (event) => { event.preventDefault(); show(link.page, true); });
          frame.appendChild(a);
        }
      } catch (e) {
        label.textContent = `p.${page}`;
      }
    }

    // The newest request wins: an answer that comes back after a later page turn is dropped,
    // and one that never comes back gives up after PAGE_TIMEOUT instead of leaving the page dim.
    let request = 0;
    let wanted = page;  // where the page is heading; quick presses count from here
    async function show(target, remember) {
      if (target < 1 || (total && target > total) || target === wanted) return;
      const previous = page;
      const mine = ++request;
      wanted = target;
      active = reader;
      label.textContent = `${pageText(target)}${total ? " / " + total : ""}…`;
      frame.classList.add("loading");
      try {
        const dpi = wantedDpi(figure, img);
        const src = await withTimeout((await bridge()).page(pdf, target, terms, quotes, dpi, partial, target === home ? circles : []), PAGE_TIMEOUT);
        if (mine !== request) return;
        if (remember) trail.push(previous);
        page = target;
        img.src = src;
        figure.dataset.dpi = String(dpi);
        // the caption names the page now shown; the evidence tags and frames belong to the first one
        if (capText) capText.textContent = page === home ? caption : pageText(page);
        img.alt = page === home ? homeAlt : `${altName} p.${page}`;
        back.hidden = trail.length === 0;
        homeButton.hidden = page === home;
        figure.classList.toggle("moved", page !== home);
        figure.dataset.current = String(page);
        if (openPage) openPage.dataset.open = JSON.stringify({ path: pdf, anchor: { page } });
        loadLinks();
      } catch (e) {
        if (mine !== request) return;
        wanted = page;
        failed(`p.${target} を表示できませんでした`)(e);
      } finally {
        if (mine === request) {
          frame.classList.remove("loading");
          label.textContent = `${pageText(page)}${total ? " / " + total : ""}`;
          if (page === home) placeBadges(frame);  // its numbers show again, placed for the size now
          fixToolbar(figure.querySelector(".pager"));
        }
      }
    }

    async function sharpen() {
      // re-draw the page shown at the resolution its size on this screen needs
      const dpi = wantedDpi(figure, img);
      if (dpi <= Number(figure.dataset.dpi || BASE_DPI) * 1.1) return;
      const shown = page;
      try {
        const src = await withTimeout((await bridge()).page(pdf, page, terms, quotes, dpi, partial, page === home ? circles : []), PAGE_TIMEOUT);
        if (shown !== page) return;  // turned meanwhile: the new page brought its own
        img.src = src;
        figure.dataset.dpi = String(dpi);
      } catch (e) { /* the lower resolution image stays */ }
    }

    const reader = {
      figure,
      pdf,
      sharpen,
      near: false,
      link: () => { if (!linked) { linked = true; loadLinks(); } },
      moved: () => page !== home,
      current: () => page,
      pageText: (p) => pageText(p),
      go: (p) => show(p, true),
      turn: (step) => show(wanted + step, false),
      back: () => { if (trail.length) show(trail.pop(), false); },
      home: () => { trail.length = 0; show(home, false); },
    };
    readers.push(reader);
    figure.addEventListener("pointerdown", () => { active = reader; });
    figure.querySelector("[data-go='-1']").addEventListener("click", () => reader.turn(-1));
    figure.querySelector("[data-go='1']").addEventListener("click", () => reader.turn(1));
    back.addEventListener("click", reader.back);
    homeButton.addEventListener("click", reader.home);
    figure.querySelector("[data-toc]").addEventListener("click", () => openToc(reader));
    // copy the page, or a region of it, as a picture with its source under it, which the
    // window writes from the file, the headings and the page as the copy options say
    const copyPicture = async (region) => {
      toast("画像を作っています…");
      try {
        const printed = offset && page - offset >= 1 ? page - offset : null;
        await (await bridge()).copy_page(pdf, page, terms, quotes, region, figure.dataset.source || pdf, crumbs, printed,
                                         partial, page === home ? circles : []);
        toast("画像をコピーしました。Excel などに貼り付けられます");
      } catch (e) { failed("画像をコピーできませんでした")(e); }
    };
    const copyText = async () => {
      try {
        const text = await withTimeout((await bridge()).page_text(pdf, page), PAGE_TIMEOUT);
        if (!text) { toast("このページには文字がありません（画像だけのページです）"); return; }
        await (await bridge()).copy(text);
        toast(`${pageText(page)} の文字をコピーしました`);
      } catch (e) { failed("ページの文字をコピーできませんでした")(e); }
    };
    const copyRegion = () => {
      if (frame.querySelector(".select-layer")) return;
      const layer = document.createElement("div");
      layer.className = "select-layer";
      layer.title = "コピーする範囲をドラッグで囲みます（Esc でやめる）";
      const box = document.createElement("div");
      box.className = "select-box";
      box.hidden = true;
      layer.appendChild(box);
      frame.appendChild(layer);
      toast("コピーしたい部分を、ページの上でドラッグして囲んでください（Esc でやめる）");
      let start = null;
      const end = () => { layer.remove(); document.removeEventListener("keydown", onKey, true); };
      const onKey = (event) => { if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); end(); } };
      document.addEventListener("keydown", onKey, true);
      const at = (event) => {
        const r = img.getBoundingClientRect();
        return { x: Math.min(1, Math.max(0, (event.clientX - r.left) / r.width)), y: Math.min(1, Math.max(0, (event.clientY - r.top) / r.height)) };
      };
      layer.addEventListener("pointerdown", (event) => {
        event.preventDefault();
        layer.setPointerCapture(event.pointerId);
        start = at(event);
      });
      layer.addEventListener("pointermove", (event) => {
        if (!start) return;
        const now = at(event), r = img.getBoundingClientRect(), f = frame.getBoundingClientRect();
        box.hidden = false;
        box.style.left = `${r.left - f.left + Math.min(start.x, now.x) * r.width}px`;
        box.style.top = `${r.top - f.top + Math.min(start.y, now.y) * r.height}px`;
        box.style.width = `${Math.abs(now.x - start.x) * r.width}px`;
        box.style.height = `${Math.abs(now.y - start.y) * r.height}px`;
      });
      layer.addEventListener("pointerup", (event) => {
        if (!start) return;
        const now = at(event);
        end();
        copyPicture([start.x, start.y, now.x, now.y]);
      });
    };
    figure.querySelector("[data-copy]").addEventListener("click", (event) =>
      openCopyActions(event.currentTarget, { page: () => copyPicture(null), region: copyRegion, text: copyText }));
    figure.querySelector("[data-jump]").addEventListener("submit", (event) => {
      event.preventDefault();
      const input = event.target.querySelector("input");
      const raw = input.value.trim();
      const asPdf = /^p\.?\s*\d+$/i.test(raw) || !offset;  // "p110": the PDF's own number
      const number = parseInt(raw.replace(/[^0-9]/g, ""), 10);
      if (!number) return;
      // the number printed on the page, as the manual cites it, unless the PDF's own was asked for
      const target = asPdf ? number : number + offset;
      if (target < 1 || (total && target > total)) {
        toast(`${asPdf ? "p." + number : "印刷 " + number} はこの PDF にありません（全 ${total} ページ${offset ? `、印刷 1〜${total - offset}` : ""}）`, true);
        return;
      }
      input.value = "";
      input.blur();
      show(target, true);
    });
  });

  // a page is linked and sharpened only once it comes near the window: twenty pages asking at
  // once queue behind one another in the window and stall the page being read
  const queue = new Set();
  let pumping = false;
  const pump = async () => {
    if (pumping) return;
    pumping = true;
    try {
      while (queue.size) {
        const reader = Array.from(queue).find((r) => r.near) || null;
        if (!reader) break;  // the rest went out of sight: done when they come back
        queue.delete(reader);
        await reader.sharpen();
      }
    } finally { pumping = false; }
  };
  const sharpenSoon = (reader) => { queue.add(reader); pump(); };
  const nearby = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      const reader = readers.find((r) => r.figure === entry.target);
      if (!reader) continue;
      reader.near = entry.isIntersecting;
      if (reader.near) { reader.link(); sharpenSoon(reader); } else queue.delete(reader);
    }
  }, { rootMargin: "100% 0px" });
  readers.forEach((r) => nearby.observe(r.figure));

  // page size: "width" fills the column times a scale, "fit" shows the whole page in the window
  const BASE_DPI = 140;
  const STEPS = [0.6, 0.75, 0.9, 1, 1.25, 1.5, 1.75, 2, 2.5];
  const zoom = { mode: "width", scale: 1 };
  // the resolution a page needs at its size on this screen: its width in device pixels over its
  // width in inches (known from the picture shown and the resolution it was drawn at)
  function wantedDpi(figure, img) {
    const drawnAt = Number(figure.dataset.dpi || BASE_DPI);
    if (!img.naturalWidth || !img.clientWidth) return drawnAt;
    const inches = img.naturalWidth / drawnAt;
    const want = Math.ceil((img.clientWidth * (window.devicePixelRatio || 1)) / inches / 10) * 10;
    return Math.max(BASE_DPI, Math.min(300, want));
  }
  let sharpenTimer = 0;
  function applyZoom(save) {
    document.body.classList.toggle("zoom-fit", zoom.mode === "fit");
    document.body.style.setProperty("--zoom", String(zoom.scale));
    all("[data-zoom='fit']").forEach((b) => b.setAttribute("aria-pressed", String(zoom.mode === "fit")));
    all(".zoom-now").forEach((s) => { s.textContent = zoom.mode === "fit" ? "全体" : `${Math.round(zoom.scale * 100)}%`; });
    clearTimeout(sharpenTimer);
    sharpenTimer = setTimeout(() => readers.filter((r) => r.near).forEach(sharpenSoon), 400);
    if (save) bridge().then((api) => api.save_zoom(zoom.mode, zoom.scale)).catch(() => {});
  }
  const nextStep = (scale, direction) => {
    const i = STEPS.findIndex((s) => s >= scale - 0.001);
    return STEPS[Math.max(0, Math.min(STEPS.length - 1, (i < 0 ? STEPS.length - 1 : i) + direction))];
  };
  function stepZoom(direction) {
    zoom.mode = "width";
    zoom.scale = nextStep(zoom.scale, direction);
    applyZoom(true);
  }
  document.addEventListener("click", (event) => {
    const b = event.target.closest("[data-zoom]");
    if (!b) return;
    if (b.dataset.zoom === "fit") {
      zoom.mode = zoom.mode === "fit" ? "width" : "fit";
      applyZoom(true);
      // line the page up just under its toolbar, so the whole of it is in sight
      const scroller = b.closest("figure.page") && b.closest("figure.page").querySelector(".page-scroll");
      if (zoom.mode === "fit" && scroller) {
        // after the page has shrunk; scrolling first would aim at where the large page was
        const align = () => scroller.scrollIntoView({ block: "start" });
        setTimeout(align, 80);
        setTimeout(align, 400);
      }
    } else {
      stepZoom(Number(b.dataset.zoom));
    }
  });
  bridge().then((api) => api.zoom()).then((saved) => { Object.assign(zoom, saved); applyZoom(false); }, () => {});
  const measureBars = () => {
    const pager = document.querySelector(".pager");
    const rail = document.querySelector(".rail");
    const railOnTop = rail && getComputedStyle(rail).position === "sticky" && rail.getBoundingClientRect().width > innerWidth * 0.6;
    const railH = railOnTop ? rail.offsetHeight : 0;
    document.body.style.setProperty("--rail-h", `${railH}px`);
    document.body.style.setProperty("--pager-h", `${(pager ? pager.offsetHeight + 8 : 52) + railH}px`);
  };
  measureBars();
  addEventListener("resize", measureBars);

  // contents: the PDF's outline, filterable; the section holding the current page is marked
  const outlines = new Map();
  async function openToc(reader) {
    let entries = outlines.get(reader.pdf);
    try {
      if (!entries) {
        entries = await withTimeout((await bridge()).toc(reader.pdf), PAGE_TIMEOUT);
        outlines.set(reader.pdf, entries);
      }
    } catch (e) { failed("目次を開けませんでした")(e); return; }
    if (!entries.length) { toast("この PDF には目次（しおり）がありません"); return; }
    let dialog = document.getElementById("toc");
    if (!dialog) {
      dialog = document.createElement("dialog");
      dialog.id = "toc";
      dialog.setAttribute("aria-label", "目次");
      document.body.appendChild(dialog);
    }
    dialog.replaceChildren();
    const head = document.createElement("div");
    head.className = "toc-head";
    const filter = document.createElement("input");
    filter.type = "text";
    filter.placeholder = "見出しを絞り込む";
    filter.setAttribute("aria-label", "見出しを絞り込む");
    const close = document.createElement("button");
    close.type = "button";
    close.textContent = "閉じる";
    close.addEventListener("click", () => dialog.close());
    head.append(filter, close);
    const list = document.createElement("ol");
    list.className = "toc-list";
    const current = reader.current();
    let here = null;
    for (const [level, title, start] of entries) {
      const li = document.createElement("li");
      const b = document.createElement("button");
      b.type = "button";
      b.style.paddingLeft = `${(level - 1) * 16 + 8}px`;
      b.textContent = title;
      const pg = document.createElement("span");
      pg.className = "toc-page";
      pg.textContent = reader.pageText(start);
      b.append(pg);
      b.addEventListener("click", () => { dialog.close(); reader.go(start); });
      li.append(b);
      li.dataset.text = title.toLowerCase();
      list.append(li);
      if (start >= 1 && start <= current) here = li;
    }
    if (here) here.classList.add("here");
    filter.addEventListener("input", () => {
      const q = filter.value.trim().toLowerCase();
      for (const li of list.children) li.hidden = q !== "" && !li.dataset.text.includes(q);
    });
    filter.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      const first = Array.from(list.children).find((li) => !li.hidden);
      if (first) first.querySelector("button").click();
    });
    dialog.append(head, list);
    dialog.showModal();
    if (here) here.scrollIntoView({ block: "center" });
    filter.focus();
  }

  // the copy button's menu: the whole page, a region dragged out, or what goes under the picture.
  // One menu for every page; the page whose button opened it is the one acted on
  let copyActions = null;
  let copyFor = null;  // {button, page, region} of the page whose button opened the menu
  const closeCopyActions = (refocus) => {
    if (!copyActions || copyActions.hidden) return;
    copyActions.hidden = true;
    copyFor.button.setAttribute("aria-expanded", "false");
    if (refocus) copyFor.button.focus();
  };
  const openCopyActions = (button, actions) => {
    if (copyActions && !copyActions.hidden && copyFor && copyFor.button === button) { closeCopyActions(true); return; }
    if (!copyActions) {
      copyActions = document.createElement("div");
      copyActions.className = "copy-actions";
      copyActions.setAttribute("role", "menu");
      copyActions.hidden = true;
      const item = (label, hint, run) => {
        const b = document.createElement("button");
        b.type = "button";
        b.setAttribute("role", "menuitem");
        b.textContent = label;
        const small = document.createElement("small");
        small.textContent = hint;
        b.appendChild(small);
        b.addEventListener("click", () => { const target = copyFor; closeCopyActions(false); run(target); });
        return b;
      };
      copyActions.append(
        item("ページ全体をコピー", "検索語の印つき。Excel などに貼れます", (t) => t.page()),
        item("囲んでコピー", "ページの一部をドラッグで囲みます", (t) => t.region()),
        item("ページの文字をコピー", "画像ではなく文字で。ほかの文書に貼れます", (t) => t.text()),
        item("出典の入れ方…", "画像の下に入れるファイル名・見出し・ページ", (t) => openCopyMenu(t.button)),
      );
      document.body.appendChild(copyActions);
      copyActions.addEventListener("keydown", (event) => {
        event.stopPropagation();  // the arrows, Home and Backspace turn pages outside the menu
        const items = all("button", copyActions);
        const at = items.indexOf(document.activeElement);
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          items[(at + (event.key === "ArrowDown" ? 1 : items.length - 1)) % items.length].focus();
        } else if (event.key === "Escape" || event.key === "Tab") {
          event.preventDefault();
          closeCopyActions(true);
        }
      });
      document.addEventListener("pointerdown", (event) => {
        if (!copyActions.hidden && !copyActions.contains(event.target) && !event.target.closest("[data-copy]")) closeCopyActions(false);
      });
    }
    if (copyFor) copyFor.button.setAttribute("aria-expanded", "false");
    copyFor = { button, ...actions };
    button.setAttribute("aria-expanded", "true");
    const box = button.getBoundingClientRect();
    copyActions.hidden = false;
    copyActions.style.top = `${Math.min(box.bottom + 4, innerHeight - copyActions.offsetHeight - 8)}px`;
    copyActions.style.left = `${Math.max(8, Math.min(box.left, innerWidth - copyActions.offsetWidth - 8))}px`;
    copyActions.querySelector("button").focus();
  };

  // what a copied picture carries under it: one menu, opened under the button pressed; each
  // choice is saved at once (the window's copy options, not the rest of the settings)
  const COPY_MENU = `
    <form class="copy-menu" role="dialog" aria-label="コピーした画像の下に入れる出典">
      <label><input type="checkbox" name="caption"> 下に出典を入れる</label>
      <fieldset data-parts><legend>ファイル</legend>
        <label><input type="radio" name="cite_path" value="name"> ファイル名だけ</label>
        <label><input type="radio" name="cite_path" value="root"> インデックスのフォルダから</label>
        <label><input type="radio" name="cite_path" value="full"> フルパス</label>
      </fieldset>
      <fieldset data-parts><legend>見出し</legend>
        <label><input type="radio" name="cite_heading" value="all"> すべての段</label>
        <label><input type="radio" name="cite_heading" value="last"> いちばん下の段だけ</label>
        <label><input type="radio" name="cite_heading" value="none"> 入れない</label>
      </fieldset>
      <fieldset data-parts><legend>ページ</legend>
        <label><input type="radio" name="cite_page" value="pdf"> PDF のページ</label>
        <label><input type="radio" name="cite_page" value="print"> 印刷されたページ</label>
        <label><input type="radio" name="cite_page" value="both"> 両方</label>
      </fieldset>
    </form>`;
  let copyMenu = null;
  let copyMenuButton = null;
  const closeCopyMenu = () => {
    if (!copyMenu || copyMenu.hidden) return;
    copyMenu.hidden = true;
    if (copyMenuButton) { copyMenuButton.setAttribute("aria-expanded", "false"); copyMenuButton.focus(); }
  };
  async function openCopyMenu(button) {
    if (copyMenu && !copyMenu.hidden && copyMenuButton === button) { closeCopyMenu(); return; }
    let api;
    try { api = await bridge(); } catch (e) { failed("出典の設定を開けませんでした")(e); return; }
    if (!copyMenu) {
      const holder = document.createElement("div");
      holder.innerHTML = COPY_MENU;
      copyMenu = holder.firstElementChild;
      copyMenu.hidden = true;
      document.body.appendChild(copyMenu);
      const caption = () => copyMenu.elements.namedItem("caption");
      const parts = () => all("[data-parts]", copyMenu).forEach((f) => { f.disabled = !caption().checked; });
      const value = (name) => { const on = copyMenu.querySelector(`input[name=${name}]:checked`); return on ? on.value : null; };
      copyMenu.addEventListener("change", async () => {
        parts();
        try {
          await (await bridge()).save_copy_options({ copy_caption: caption().checked, cite_path: value("cite_path"),
            cite_heading: value("cite_heading"), cite_page: value("cite_page") });
        } catch (e) { failed("出典の設定を保存できませんでした")(e); }
      });
      copyMenu.addEventListener("submit", (event) => event.preventDefault());
      document.addEventListener("pointerdown", (event) => {
        if (!copyMenu.hidden && !copyMenu.contains(event.target) && !event.target.closest("[data-copy]") && !(copyActions && copyActions.contains(event.target))) closeCopyMenu();
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !copyMenu.hidden) { event.preventDefault(); closeCopyMenu(); }
      });
      copyMenu.fill = (options) => {
        caption().checked = options.copy_caption !== false;
        for (const name of ["cite_path", "cite_heading", "cite_page"]) {
          const radio = copyMenu.querySelector(`input[name=${name}][value=${options[name]}]`);
          if (radio) radio.checked = true;
        }
        parts();
      };
    }
    try { copyMenu.fill(await api.copy_options()); } catch (e) { failed("出典の設定を読めませんでした")(e); return; }
    if (copyMenuButton) copyMenuButton.setAttribute("aria-expanded", "false");
    copyMenuButton = button;
    button.setAttribute("aria-expanded", "true");
    const box = button.getBoundingClientRect();
    copyMenu.hidden = false;
    copyMenu.style.top = `${Math.min(box.bottom + 6, innerHeight - copyMenu.offsetHeight - 8)}px`;
    copyMenu.style.left = `${Math.max(8, Math.min(box.right - copyMenu.offsetWidth, innerWidth - copyMenu.offsetWidth - 8))}px`;
    copyMenu.querySelector("input").focus();
  }

  // settings: built here, filled through .value / .checked only, never from markup
  const SETTINGS_FORM = `
    <form method="dialog" class="settings">
      <h2>設定</h2>
      <fieldset>
        <legend>PDF を開くアプリ</legend>
        <label><input type="radio" name="pdfmode" value="auto"> 自動（Acrobat があれば Acrobat、なければ Windows の既定のアプリ）</label>
        <label><input type="radio" name="pdfmode" value="custom"> アプリを指定する</label>
        <div class="custom">
          <label>プログラム<span class="row"><input type="text" name="program" spellcheck="false"><button type="button" data-browse>参照…</button></span></label>
          <label>引数<input type="text" name="args" spellcheck="false"></label>
          <p class="hint">{page} にページ番号、{file} に PDF のパスが入ります。SumatraPDF と Acrobat は選ぶと自動で入ります。</p>
          <button type="button" data-try>今のページで試す</button>
        </div>
      </fieldset>
      <label>ウィンドウの名前<input type="text" name="title" spellcheck="false" maxlength="80"></label>
      <label class="check"><input type="checkbox" name="caption"> 画像をコピーするとき、下に出典（ファイル名・見出し・ページ）を入れる</label>
      <fieldset>
        <legend>出典に入れる場所</legend>
        <label><input type="radio" name="cite" value="name"> ファイル名だけ</label>
        <label><input type="radio" name="cite" value="root"> インデックスのフォルダから（例: 資料&#92;第2版&#92;仕様書.pdf）</label>
        <label><input type="radio" name="cite" value="full"> フルパス（PC の中の場所がそのまま写ります）</label>
      </fieldset>
      <fieldset>
        <legend>読み取り画面の開き方</legend>
        <label><input type="radio" name="viewer" value="window"> このウィンドウ</label>
        <label><input type="radio" name="viewer" value="browser"> ブラウザ</label>
      </fieldset>
      <fieldset>
        <legend>新しい回答が届いたとき</legend>
        <label><input type="radio" name="arrival" value="show"> 前に出す（入力は奪わない）</label>
        <label><input type="radio" name="arrival" value="focus"> 前に出して入力も移す</label>
        <label><input type="radio" name="arrival" value="flash"> 点滅だけ</label>
      </fieldset>
      <p class="error" role="alert" hidden></p>
      <div class="buttons"><button value="cancel">やめる</button><button type="button" class="primary" data-save>保存</button></div>
    </form>`;

  async function openSettings() {
    let api;
    try { api = await bridge(); } catch (e) { failed("設定を開けませんでした")(e); return; }
    const current = await api.settings();
    let dialog = document.getElementById("settings");
    if (!dialog) {
      dialog = document.createElement("dialog");
      dialog.id = "settings";
      dialog.setAttribute("aria-label", "設定");
      document.body.appendChild(dialog);
    }
    dialog.innerHTML = SETTINGS_FORM;
    const form = dialog.querySelector("form");
    const field = (name) => form.elements.namedItem(name);
    const custom = form.querySelector(".custom");
    const error = form.querySelector(".error");
    const setMode = (mode) => {
      form.querySelector(`input[name=pdfmode][value=${mode}]`).checked = true;
      custom.setAttribute("aria-disabled", String(mode === "auto"));
    };
    field("program").value = current.pdf_program;
    field("args").value = current.pdf_args;
    field("title").value = current.title;
    field("caption").checked = current.copy_caption !== false;
    form.querySelector(`input[name=cite][value=${["name", "root", "full"].includes(current.cite_path) ? current.cite_path : "root"}]`).checked = true;
    form.querySelector(`input[name=viewer][value=${current.viewer}]`).checked = true;
    form.querySelector(`input[name=arrival][value=${["show", "focus", "flash"].includes(current.arrival) ? current.arrival : "show"}]`).checked = true;
    setMode(current.pdf_program ? "custom" : "auto");
    const showError = (e) => { error.textContent = (e && e.message) || String(e); error.hidden = false; };

    all("input[name=pdfmode]", form).forEach((r) => r.addEventListener("change", () => setMode(r.value)));
    field("program").addEventListener("change", async () => {
      if (!field("args").value.trim()) field("args").value = await api.preset(field("program").value);
    });
    form.querySelector("[data-browse]").addEventListener("click", async () => {
      const chosen = await api.choose_program();
      if (chosen) {
        field("program").value = chosen;
        field("args").value = await api.preset(chosen);
      }
    });
    form.querySelector("[data-try]").addEventListener("click", async () => {
      const figure = (inView() || active || readers[0] || {}).figure;
      if (!figure) { showError("このページには PDF のページがありません"); return; }
      error.hidden = true;
      try {
        toast(await api.try_pdf(field("program").value, field("args").value, figure.dataset.pdf,
                                Number(figure.dataset.current || figure.dataset.page)));
      } catch (e) { showError(e); }
    });
    form.querySelector("[data-save]").addEventListener("click", async () => {
      const auto = form.querySelector("input[name=pdfmode][value=auto]").checked;
      try {
        await api.save_settings({
          pdf_program: auto ? "" : field("program").value,
          pdf_args: auto ? "" : field("args").value,
          title: field("title").value,
          viewer: form.querySelector("input[name=viewer]:checked").value,
          copy_caption: field("caption").checked,
          cite_path: form.querySelector("input[name=cite]:checked").value,
          arrival: form.querySelector("input[name=arrival]:checked").value,
        });
        dialog.close();
        toast("設定を保存しました");
      } catch (e) { showError(e); }
    });
    dialog.showModal();
  }
  all("[data-settings]").forEach((b) => b.addEventListener("click", openSettings));

  // the words this answer was found with: searched again by hand in the index window, to look further
  const termsBox = document.querySelector(".query .terms[data-terms]");
  if (termsBox && termsBox.dataset.terms.trim()) {
    const again = document.createElement("button");
    again.type = "button";
    again.className = "quiet search-again";
    again.textContent = "この語で検索タブを開く";
    again.title = "インデックスのウィンドウの検索タブで、同じ語を探します";
    again.addEventListener("click", () => bridge().then((api) => api.search_in_window(termsBox.dataset.terms))
      .then(() => toast("検索タブを開いています…"), failed("検索タブを開けませんでした")));
    termsBox.after(again);
  }

  // keyboard: arrows turn the page in view (or the last one used), Backspace goes back
  const inView = () => readers.find((r) => {
    const box = r.figure.getBoundingClientRect();
    return box.top < innerHeight * 0.6 && box.bottom > innerHeight * 0.3;
  });
  document.addEventListener("keydown", (event) => {
    const typing = event.target.closest("input, textarea, select, [contenteditable]") || document.querySelector("dialog[open]");
    if (!typing && event.altKey && !event.ctrlKey && !event.metaKey && (event.key === "ArrowLeft" || event.key === "ArrowRight")) {
      event.preventDefault();
      goQuestion(event.key === "ArrowLeft" ? "older" : "newer");
      return;
    }
    if (event.target.closest("input, textarea, select, [contenteditable]") || event.altKey || event.ctrlKey || event.metaKey) return;
    if (document.querySelector("dialog[open]")) return;  // the outline or the settings: their own keys
    // just arrived: a key typed for another program as the page came up is not meant for it
    if (Date.now() - loadedAt < 1000 && ["n", "p", "c", "0", "Backspace"].includes(event.key)) return;
    if (event.key === "Escape" && toastBox && !toastBox.hidden) { hideToast(); return; }
    if (event.key === "?") { event.preventDefault(); showKeys(); return; }
    if (event.key === "n" || event.key === "p") { event.preventDefault(); stepEvidence(event.key === "n" ? 1 : -1); return; }
    if (event.key === "c") { event.preventDefault(); copyEvidence(); return; }
    const reader = inView() || active;
    if (!reader) return;
    if (event.key === "ArrowRight") { event.preventDefault(); reader.turn(1); }
    else if (event.key === "ArrowLeft") { event.preventDefault(); reader.turn(-1); }
    else if (event.key === "Backspace") { event.preventDefault(); reader.back(); }
    else if (event.key === "Home") { event.preventDefault(); reader.home(); }
    else if (event.key === "+" || event.key === ";") { event.preventDefault(); stepZoom(1); }
    else if (event.key === "-") { event.preventDefault(); stepZoom(-1); }
    else if (event.key === "0") { event.preventDefault(); zoom.mode = "width"; zoom.scale = 1; applyZoom(true); }
  });

  // ---- the evidence: numbered alike in the answer, the side list and on the pages
  const evidence = all(".answer .evidence[data-ev]");
  const evidenceOf = (no) => evidence.find((ev) => ev.dataset.ev === String(no));
  let evAt = -1;
  const flash = (el) => { el.classList.add("flash"); setTimeout(() => el.classList.remove("flash"), 1200); };
  const goTo = (ev) => {
    const target = ev.dataset.target && document.getElementById(ev.dataset.target);
    const place = target || ev;
    const figure = place.closest && place.closest("figure.page");
    const reader = figure && readers.find((r) => r.figure === figure);
    const go = () => { place.scrollIntoView({ block: "center" }); flash(place.classList.contains("spot") ? place : ev); };
    if (reader && reader.moved()) { reader.home(); setTimeout(go, 400); } else go();
  };
  // the frame of a page turned to another is hidden, so a plain jump to it would go nowhere
  document.addEventListener("click", (event) => {
    const link = event.target.closest && event.target.closest('a[href^="#ev"]');
    const no = link && /^#ev(\d+)-spot$/.exec(link.getAttribute("href") || "");
    const spot = no && document.getElementById(`ev${no[1]}-spot`);
    const page = spot && spot.closest("figure.page");
    if (!page || !page.classList.contains("moved")) return;
    const ev = evidenceOf(no[1]);
    if (!ev) return;
    event.preventDefault();
    goTo(ev);
  });
  const stepEvidence = (step) => {
    if (!evidence.length) return;
    evAt = evAt < 0 ? (step > 0 ? 0 : evidence.length - 1) : (evAt + step + evidence.length) % evidence.length;
    goTo(evidence[evAt]);
    toast(`根拠 ${evidence[evAt].dataset.ev} / ${evidence.length}（${evidence[evAt].dataset.status}）`);
  };
  // c: the piece stepped to with n / p while it is still on screen, else the one nearest the
  // middle of the window, in the answer or framed on a page
  const onScreen = (el) => { const b = el.getBoundingClientRect(); return b.width > 0 && b.bottom > 0 && b.top < innerHeight; };
  const nearestEvidence = () => {
    let best = null, bestGap = Infinity;
    for (const el of all(".answer .evidence[data-ev], .spot[data-ev]")) {
      if (!onScreen(el)) continue;
      const b = el.getBoundingClientRect();
      const gap = Math.abs((b.top + b.bottom) / 2 - innerHeight / 2);
      if (gap < bestGap) { bestGap = gap; best = el; }
    }
    return best && evidenceOf(best.dataset.ev);
  };
  const copyEvidence = () => {
    const stepped = evidence[evAt];
    const steppedPlace = stepped && ((stepped.dataset.target && document.getElementById(stepped.dataset.target)) || stepped);
    const ev = (stepped && (onScreen(stepped) || onScreen(steppedPlace)) ? stepped : nearestEvidence()) || evidence[0];
    copyCite(ev, false);
  };
  // a number, a frame on a page or an item of the side list: what that evidence is, in a pop-up
  let pop = null;
  let popFor = null;
  const hidePop = () => { if (pop) pop.hidden = true; popFor = null; };
  const showPop = (el) => {
    const ev = evidenceOf(el.dataset.ev);
    if (!ev || el === ev || ev.contains(el) && !el.classList.contains("ev-no")) return;
    if (!pop) {
      pop = document.createElement("div");
      pop.className = "ev-pop";
      pop.setAttribute("role", "tooltip");
      document.body.appendChild(pop);
    }
    pop.replaceChildren();
    const head = document.createElement("p");
    head.className = "pop-head";
    const no = document.createElement("span");
    no.className = "pop-no";
    no.textContent = ev.dataset.ev;
    const status = document.createElement("span");
    status.className = "pop-status";
    status.textContent = ev.dataset.status;
    head.append(no, status);
    const quote = document.createElement("blockquote");
    quote.textContent = ev.dataset.quote;
    pop.append(head, quote);
    if (ev.dataset.where) {
      const where = document.createElement("p");
      where.className = "pop-where";
      where.textContent = ev.dataset.where;
      pop.append(where);
    }
    const shot = ev.querySelector(".closeup img");
    if (shot && !el.classList.contains("spot")) {
      const img = document.createElement("img");
      img.src = shot.src;
      img.alt = "";
      pop.append(img);
    }
    pop.hidden = false;
    popFor = el;
    const box = el.getBoundingClientRect();
    const below = box.bottom + 8 + pop.offsetHeight < innerHeight;
    pop.style.top = `${below ? box.bottom + 8 : Math.max(8, box.top - 8 - pop.offsetHeight)}px`;
    pop.style.left = `${Math.max(8, Math.min(box.left, innerWidth - pop.offsetWidth - 8))}px`;
  };
  const popTarget = (node) => node && node.closest && node.closest(".ev-no, .spot, .rail .item[data-ev]");
  document.addEventListener("mouseover", (event) => { const el = popTarget(event.target); if (el && el !== popFor) showPop(el); else if (!el && popFor) hidePop(); });
  document.addEventListener("focusin", (event) => { const el = popTarget(event.target); if (el) showPop(el); else hidePop(); });
  document.addEventListener("scroll", hidePop, { passive: true, capture: true });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") hidePop(); });

  // the side list marks the evidence (or candidate) being read
  const railItems = all(".rail a.item[href^='#']");
  const watched = new Map();  // element -> rail items it stands for
  for (const item of railItems) {
    let el = document.getElementById(item.getAttribute("href").slice(1));
    if (!el) continue;
    if (el.classList.contains("spot")) el = el.closest("figure.page") || el;
    const items = watched.get(el) || [];
    items.push(item);
    watched.set(el, items);
    const ev = item.dataset.ev && evidenceOf(item.dataset.ev);
    if (ev) watched.set(ev, [...(watched.get(ev) || []), item]);
  }
  const seen = new Set();
  const reading = new IntersectionObserver((entries) => {
    for (const entry of entries) { if (entry.isIntersecting) seen.add(entry.target); else seen.delete(entry.target); }
    const now = railItems.find((item) => Array.from(seen).some((el) => (watched.get(el) || []).includes(item)));
    railItems.forEach((item) => item.classList.toggle("reading", item === now));
    if (now) now.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, { rootMargin: "-30% 0px -60% 0px" });
  watched.forEach((_, el) => reading.observe(el));

  // ---- a file changed after this page was made: its frames may no longer sit on its text
  const dated = all("article.hit[data-mtime]");
  if (dated.length) {
    bridge().then((api) => api.changed_files(dated.map((a) => [a.dataset.file, Number(a.dataset.mtime)]))).then((changed) => {
      dated.filter((a) => changed.includes(a.dataset.file)).forEach((a) => {
        const note = document.createElement("p");
        note.className = "warn changed";
        note.textContent = "この資料は回答を作ったあとで更新されています。枠の位置がずれている可能性があります";
        a.querySelector("header h2").after(note);  // first thing read on the card
      });
    }, () => {});
  }

  // ---- the numbers on the pages: each just left of its frame, where it hides none of the quote;
  // numbers that would overlap are set side by side, judged by where they fall on the screen
  const BADGE_H = 22;
  function placeBadges(frame) {
    const boxes = all(".spot", frame).filter((spot) => spot.offsetParent)
      .map((spot) => ({ badge: spot.querySelector(".spot-no"), x: spot.offsetLeft, y: spot.offsetTop }))
      .sort((a, b) => a.y - b.y || a.x - b.x);
    const placed = [];
    for (const box of boxes) {
      const w = box.badge.offsetWidth || BADGE_H;
      let left, top;
      if (box.x >= w + 6) { left = box.x - w - 5; top = Math.max(0, box.y - 2); }  // left of the frame
      else if (box.y >= BADGE_H + 4) { left = Math.max(0, box.x - 2); top = box.y - BADGE_H - 4; }  // above it
      else { left = box.x + 2; top = box.y + 2; }  // a frame in the page's very corner
      // a clash moves the number further left, so it stays on its own frame's line; with no room
      // left it goes below
      const clash = () => placed.some((p) => Math.abs(p.left - left) < Math.max(p.w, w) + 2 && Math.abs(p.top - top) < BADGE_H - 3);
      while (clash()) {
        if (left - w - 3 >= 0) left -= w + 3;
        else top += BADGE_H + 2;
      }
      placed.push({ left, top, w });
      box.badge.style.right = "auto";
      box.badge.style.left = `${left - box.x}px`;
      box.badge.style.top = `${top - box.y}px`;
    }
  }
  const resized = new ResizeObserver((entries) => entries.forEach((entry) => placeBadges(entry.target)));
  all(".page-img").forEach((frame) => { if (frame.querySelector(".spot")) resized.observe(frame); });

  // ---- each page's buttons are one toolbar: one Tab stop, the arrow keys move inside it. Pressed
  // with the mouse, a button leaves the arrows to turn pages as before.
  let lastInput = "key";
  document.addEventListener("pointerdown", () => { lastInput = "pointer"; }, true);
  document.addEventListener("keydown", (event) => { if (event.key === "Tab") lastInput = "key"; }, true);
  const toolbarStops = (bar) => all("button, input", bar).filter((el) => !el.closest("[hidden]") && !el.disabled);
  function fixToolbar(bar) {
    if (!bar) return;
    const stops = toolbarStops(bar);
    const current = stops.find((el) => el.tabIndex === 0 && el.getAttribute("tabindex") === "0") || stops[0];
    stops.forEach((el) => { el.tabIndex = el === current ? 0 : -1; });
    all("button, input", bar).filter((el) => !stops.includes(el)).forEach((el) => { el.tabIndex = -1; });
  }
  all(".pager").forEach((bar) => {
    const figure = bar.closest("figure.page");
    const cap = figure && figure.querySelector(".cap-text");
    bar.setAttribute("role", "toolbar");
    bar.setAttribute("aria-label", `${cap ? cap.textContent : "ページ"} の操作（← → で移動）`);
    fixToolbar(bar);
    bar.addEventListener("focusin", (event) => {
      bar.dataset.by = lastInput;
      toolbarStops(bar).forEach((el) => { el.tabIndex = el === event.target ? 0 : -1; });
    });
    bar.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key) || event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.target.closest("input") || bar.dataset.by === "pointer") return;
      event.preventDefault();
      event.stopPropagation();
      const stops = toolbarStops(bar);
      const i = stops.indexOf(event.target);
      const to = event.key === "Home" ? 0 : event.key === "End" ? stops.length - 1
        : (i + (event.key === "ArrowRight" ? 1 : stops.length - 1)) % stops.length;
      if (stops[to]) stops[to].focus();
    });
  });

  // ---- past a document's pages in one Tab: 「次の資料へ」, seen when Tab reaches it
  const cards = all("article.hit");
  cards.forEach((card, i) => {
    const next = cards[i + 1];
    const header = card.querySelector(":scope > header");
    if (!next || !header || !card.querySelector(".pager")) return;
    const skip = document.createElement("a");
    skip.className = "skip";
    skip.href = `#${next.id}`;
    skip.textContent = "次の資料へ";
    skip.addEventListener("click", (event) => {
      event.preventDefault();
      next.tabIndex = -1;
      next.scrollIntoView({ block: "start" });
      next.focus({ preventScroll: true });
    });
    header.after(skip);
  });

  // ---- Ctrl+wheel over a page: larger or smaller about the point under the pointer
  let wheelSum = 0;
  let saveZoomTimer = 0;
  document.addEventListener("wheel", (event) => {
    if (!event.ctrlKey) return;
    const frame = event.target.closest && event.target.closest(".page-img");
    const scroller = frame && frame.closest(".page-scroll");
    if (!scroller) return;
    event.preventDefault();
    wheelSum += event.deltaY;
    if (Math.abs(wheelSum) < 50) return;  // a touchpad sends many small steps
    const direction = wheelSum < 0 ? 1 : -1;
    wheelSum = 0;
    const img = frame.querySelector("img");
    const before = img.getBoundingClientRect();
    if (!before.width || !before.height) return;
    const fx = (event.clientX - before.left) / before.width;
    const fy = (event.clientY - before.top) / before.height;
    const from = zoom.mode === "fit" ? before.width / Math.max(1, scroller.clientWidth) : zoom.scale;
    zoom.mode = "width";
    zoom.scale = nextStep(from, direction);
    applyZoom(false);
    const after = img.getBoundingClientRect();
    scroller.scrollLeft += after.left + fx * after.width - event.clientX;
    window.scrollBy(0, after.top + fy * after.height - event.clientY);
    clearTimeout(saveZoomTimer);
    saveZoomTimer = setTimeout(() => bridge().then((api) => api.save_zoom(zoom.mode, zoom.scale)).catch(() => {}), 600);
  }, { passive: false });

  // ---- a table wider than the window starts scrolled to the column its row was found by
  all(".sheet-scroll").forEach((scroller) => {
    const col = scroller.querySelector("thead th.hit-col");
    if (!col || scroller.scrollWidth <= scroller.clientWidth) return;
    const x = col.getBoundingClientRect().left - scroller.getBoundingClientRect().left + scroller.scrollLeft;
    if (x + col.offsetWidth > scroller.clientWidth) scroller.scrollLeft = Math.max(0, x - scroller.clientWidth / 3);
  });

  // ---- find in this view (Ctrl+F or /): the answer, the evidence and the documents' text, closed
  // sections included. The matches are marked as highlights, so the page's own markup is untouched.
  const finder = (() => {
    if (!(window.CSS && CSS.highlights && window.Highlight)) return null;
    const box = document.createElement("div");
    box.className = "find";
    box.setAttribute("role", "search");
    box.hidden = true;
    const input = document.createElement("input");
    input.type = "search";
    input.placeholder = "この画面の中を探す";
    input.setAttribute("aria-label", "この画面の中を探す");
    input.title = "Enter で次、Shift+Enter で前。ページの画像の中の文字は探せません";
    input.autocomplete = "off";
    const count = document.createElement("span");
    count.className = "find-count";
    count.setAttribute("role", "status");
    const button = (text, label, run) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = text;
      b.title = label;
      b.setAttribute("aria-label", label);
      b.addEventListener("click", run);
      return b;
    };
    box.append(input, count, button("↑", "前の一致（Shift+Enter）", () => step(-1)), button("↓", "次の一致（Enter）", () => step(1)),
      button("×", "閉じる（Esc）", () => close()));
    document.body.appendChild(box);
    const SKIP = "button, script, style, .pager, .trail, .find, .static-only, .skip, dialog, [hidden]";
    const MAX = 2000;
    let text = null;  // the view's text, folded, with where each character came from
    let ranges = [];
    let at = -1;
    let back = null;
    let timer = 0;
    let pending = false;  // typed, not yet looked for
    const collect = () => {
      const root = document.querySelector(".wrap") || document.body;
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
        acceptNode: (n) => (n.parentElement && n.parentElement.closest(SKIP) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
      });
      let hay = "";
      const from = [];
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const value = node.nodeValue;
        for (let i = 0; i < value.length;) {
          const size = value.codePointAt(i) > 0xffff ? 2 : 1;
          // folded as quotes are compared: width and case alike, no white space (lines wrap anywhere)
          const folded = value.slice(i, i + size).normalize("NFKC").toLowerCase().replace(/\s+/g, "");
          for (let k = 0; k < folded.length; k++) from.push([node, i, i + size]);
          hay += folded;
          i += size;
        }
      }
      return { hay, from };
    };
    const show = () => {
      CSS.highlights.set("find-all", new Highlight(...ranges));
      if (at < 0 || !ranges[at]) { CSS.highlights.delete("find-now"); return; }
      const range = ranges[at];
      CSS.highlights.set("find-now", new Highlight(range));
      // a match in a closed section opens it
      for (let d = range.startContainer.parentElement.closest("details"); d; d = d.parentElement && d.parentElement.closest("details")) d.open = true;
      const place = range.startContainer.parentElement;
      const r = range.getBoundingClientRect();
      if (r.top < 80 || r.bottom > innerHeight - 80) place.scrollIntoView({ block: "center", inline: "nearest" });
    };
    const search = () => {
      pending = false;
      const needle = input.value.normalize("NFKC").toLowerCase().replace(/\s+/g, "");
      ranges = [];
      at = -1;
      if (needle) {
        text = text || collect();
        for (let i = text.hay.indexOf(needle); i >= 0 && ranges.length < MAX; i = text.hay.indexOf(needle, i + needle.length)) {
          const [startNode, start] = text.from[i];
          const [endNode, , end] = text.from[i + needle.length - 1];
          const range = document.createRange();
          range.setStart(startNode, start);
          range.setEnd(endNode, end);
          ranges.push(range);
        }
        // the first match at or below the top of the window, so the search starts where the reader is
        at = ranges.length ? Math.max(0, ranges.findIndex((r) => r.getBoundingClientRect().bottom > 0)) : -1;
      }
      say();
      show();
    };
    const say = () => {
      count.classList.toggle("none", Boolean(input.value.trim()) && !ranges.length);
      count.textContent = !input.value.trim() ? "" : ranges.length ? `${at + 1} / ${ranges.length}${ranges.length >= MAX ? "+" : ""}` : "見つかりません";
    };
    const step = (direction) => {
      if (!ranges.length) { search(); return; }
      at = (at + direction + ranges.length) % ranges.length;
      say();
      show();
    };
    const open = () => {
      if (box.hidden) {
        back = document.activeElement;
        text = null;  // read again: the page turned or a section opened since
        box.hidden = false;
        if (input.value) search();
      }
      input.focus();
      input.select();
    };
    const close = () => {
      if (box.hidden) return;
      box.hidden = true;
      CSS.highlights.delete("find-all");
      CSS.highlights.delete("find-now");
      if (back && back.focus && document.contains(back)) back.focus();
    };
    input.addEventListener("input", () => { pending = true; clearTimeout(timer); timer = setTimeout(search, 150); });
    input.addEventListener("keydown", (event) => {
      event.stopPropagation();  // letters typed here are not the view's keys
      if (event.key === "Enter" || event.key === "F3") {
        event.preventDefault();
        clearTimeout(timer);
        if (pending) search();  // the first press shows the first match; the next ones step
        else step(event.shiftKey ? -1 : 1);
      }
      else if (event.key === "Escape") { event.preventDefault(); close(); }
    });
    return { open, close, step, active: () => !box.hidden };
  })();
  document.addEventListener("keydown", (event) => {
    if (!finder || document.querySelector("dialog[open]")) return;
    const typing = event.target.closest && event.target.closest("input, textarea, select, [contenteditable]");
    if (event.ctrlKey && !event.altKey && !event.metaKey && (event.key === "f" || event.key === "F")) {
      event.preventDefault();
      finder.open();
    } else if (event.key === "F3" && finder.active()) {
      event.preventDefault();
      finder.step(event.shiftKey ? -1 : 1);
    } else if (event.key === "/" && !typing && !event.ctrlKey && !event.altKey && !event.metaKey) {
      event.preventDefault();
      finder.open();
    }
  }, true);

  // ---- the history page: narrow the list, keep a question from being deleted, delete one
  const historyList = document.querySelector(".history-list");
  if (historyList) {
    const filter = document.getElementById("history-filter");
    const said = document.getElementById("history-count");
    const fold = (t) => t.normalize("NFKC").toLowerCase().replace(/\s+/g, "");
    let rows = all("li[data-file]", historyList);
    rows.forEach((row) => { row.dataset.find = fold(row.querySelector("a").textContent); });
    const narrow = () => {
      const words = filter.value.normalize("NFKC").toLowerCase().split(/\s+/).filter(Boolean);
      let shown = 0;
      for (const row of rows) {
        row.hidden = words.length > 0 && !words.every((w) => row.dataset.find.includes(w));
        if (!row.hidden) shown++;
      }
      said.textContent = words.length ? `${rows.length} 件中 ${shown} 件` : "";
    };
    filter.addEventListener("input", narrow);
    filter.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && filter.value) { event.preventDefault(); event.stopPropagation(); filter.value = ""; narrow(); }
      if (event.key === "Enter") { const first = rows.find((row) => !row.hidden); if (first) first.querySelector("a").click(); }
    });
    historyList.addEventListener("click", async (event) => {
      const keep = event.target.closest("[data-keep]");
      const forget = event.target.closest("[data-forget]");
      if (!keep && !forget) return;
      event.preventDefault();
      const row = (keep || forget).closest("li");
      const title = row.querySelector(".q").textContent;
      try {
        const api = await bridge();
        if (keep) {
          const on = keep.getAttribute("aria-pressed") !== "true";
          if (!(await api.keep_question(keep.dataset.keep, on))) throw new Error("この質問はもう履歴にありません");
          keep.setAttribute("aria-pressed", String(on));
          row.toggleAttribute("data-kept", on);
          const tag = row.querySelector(".kept-tag");
          if (on && !tag) {
            const t = document.createElement("span");
            t.className = "tag kept-tag";
            t.textContent = "残す";
            row.querySelector("a").append(t);
          } else if (!on && tag) tag.remove();
          toast(on ? `「${title}」は古くなっても削除されません` : `「${title}」の「残す」を外しました`);
        } else {
          if (!confirm(`「${title}」の読み取り画面を削除します。元には戻せません。`)) return;
          if (!(await api.forget_question(forget.dataset.forget))) throw new Error("この質問はもう履歴にありません");
          const next = row.nextElementSibling || row.previousElementSibling;
          row.remove();
          rows = rows.filter((r) => r !== row);
          narrow();
          if (next && next.querySelector("a")) next.querySelector("a").focus();
          toast(`「${title}」を削除しました`);
        }
      } catch (e) { failed(keep ? "「残す」を変えられませんでした" : "削除できませんでした")(e); }
    });
  }

  // ---- questions: the one asked before and after this one, from the history
  const name = decodeURIComponent(location.pathname.split("/").pop() || "");
  const isView = /^[0-9][0-9-]*\.html$/.test(name);
  let around = { older: null, newer: null };
  let loadAround = () => {};
  const goQuestion = async (which) => {
    const to = around[which];
    if (!to) { toast(which === "older" ? "これより前の質問はありません" : "これより後の質問はありません"); return; }
    if (!(await openView(to.file))) loadAround();  // the buttons then lead to the questions still kept
  };
  const KEYS = [
    ["n / p", "次 / 前の根拠へ（ページの枠の位置へ移動）"], ["c", "根拠をコピー（出典つき）：n / p で選んだもの、なければ画面の中央の根拠"],
    ["← / →", "画面の中のページをめくる"], ["Backspace", "参照元のページに戻る"], ["Home", "検索で開いたページに戻る"],
    ["+ / − / 0", "拡大 / 縮小 / 100%"], ["Alt+← / Alt+→", "前 / 次の質問"], ["Ctrl+F または /", "この画面の中を探す（Enter で次・Shift+Enter で前）"],
    ["Esc", "メッセージや一覧を閉じる"], ["?", "このキーの一覧"],
  ];
  const showKeys = () => {
    let dialog = document.getElementById("keys");
    if (!dialog) {
      dialog = document.createElement("dialog");
      dialog.id = "keys";
      dialog.setAttribute("aria-label", "キーの一覧");
      const h = document.createElement("h2");
      h.textContent = "キーの一覧";
      const list = document.createElement("dl");
      for (const [key, what] of KEYS) {
        const dt = document.createElement("dt");
        dt.textContent = key;
        const dd = document.createElement("dd");
        dd.textContent = what;
        list.append(dt, dd);
      }
      const close = document.createElement("button");
      close.type = "button";
      close.textContent = "閉じる";
      close.addEventListener("click", () => dialog.close());
      dialog.append(h, list, close);
      document.body.appendChild(dialog);
    }
    dialog.showModal();
  };
  if (!isView) document.body.style.setProperty("--qnav-h", "0px");  // the history page has no bar
  if (isView) {
    // reachable however far down the page is read: the questions, the history and the settings
    const bar = document.createElement("nav");
    bar.className = "qnav";
    bar.setAttribute("aria-label", "質問の移動と操作");
    const button = (text, title, run, attrs = {}) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = text;
      b.title = title;
      Object.entries(attrs).forEach(([k, v]) => b.setAttribute(k, v));
      if (run) b.addEventListener("click", run);
      bar.append(b);
      return b;
    };
    const older = button("‹ 前の質問", "前の質問（Alt+←）", () => goQuestion("older"));
    const newer = button("次の質問 ›", "次の質問（Alt+→）", () => goQuestion("newer"));
    button("質問の履歴", "質問の履歴", () => { location.href = "index.html"; });
    button("印刷 / PDF に保存", "回答と根拠、根拠のページを印刷します", null, { "data-print": "" });
    button("常に手前", "このウィンドウを常に手前に表示します", null, { "data-pin": "", "aria-pressed": "false", class: "short" });
    button("設定", "設定", openSettings);
    button("?", "キーの一覧", showKeys);
    older.disabled = newer.disabled = true;
    document.body.appendChild(bar);
    // On a wide window the bar heads the side list, where it covers nothing; elsewhere it floats
    // and its height is kept free at the end of the page and under what a jump brings into view.
    const rail = document.querySelector(".layout.has-rail > .rail");
    const wide = matchMedia("(min-width: 1101px)");
    const measureBar = () => {
      const inRail = bar.classList.contains("in-rail");
      document.body.style.setProperty("--qnav-h", `${inRail ? 0 : bar.offsetHeight}px`);
      if (rail) rail.style.scrollPaddingTop = inRail ? `${bar.offsetHeight + 8}px` : "";
    };
    const placeBar = () => {
      const inRail = Boolean(rail && wide.matches);
      if (inRail && bar.parentNode !== rail) rail.prepend(bar);
      else if (!inRail && bar.parentNode !== document.body) document.body.appendChild(bar);
      bar.classList.toggle("in-rail", inRail);
      measureBar();
    };
    placeBar();
    wide.addEventListener("change", placeBar);
    new ResizeObserver(measureBar).observe(bar);
    loadAround = (first) => bridge().then((api) => api.questions(name)).then((found) => {
      around = found;
      older.disabled = !found.older;
      newer.disabled = !found.newer;
      older.title = found.older ? `前の質問: ${found.older.title}（Alt+←）` : "前の質問（Alt+←）";
      newer.title = found.newer ? `次の質問: ${found.newer.title}（Alt+→）` : "次の質問（Alt+→）";
      if (first && found.scroll && !location.hash) window.scrollTo(0, found.scroll);  // back where it was left
    }, () => {});
    loadAround(true);
    bridge().then((api) => api.pinned()).then(showPin, () => {});
    let scrollTimer = 0;
    addEventListener("scroll", () => {
      clearTimeout(scrollTimer);
      scrollTimer = setTimeout(() => bridge().then((api) => api.remember_scroll(name, window.scrollY)).catch(() => {}), 400);
    }, { passive: true });
  }
})();
"""

"""Source links: ``docwhere://open?...`` addresses that open the reading view at a piece of
evidence, for a citation pasted into a chat, a report or a note.

A link names the file, the place in it (page, slide, sheet and cell or row, line) and the
quote, never a section id: ids change when a file is read again, the file and the words in it
do not. Opening a link finds the section again from those, the quote first.

A link can come from anywhere (a message, a mail), so everything in it is untrusted: only the
parameters below are taken, each checked for its form and length, and only a file that is in
the index is shown, as the reading view shows it; nothing is run or opened in another program.
The index is asked before the file is touched, so a link naming a file on another machine's
share does not make this one reach out to it.
"""

from __future__ import annotations

import json
import ntpath
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from urllib.parse import quote as encode

from docwhere.model import norm

SCHEME = "docwhere"
HOST = "open"
MAX_URL = 4096  # characters of the whole link, as encoded
QUOTE_CHARS = 160  # of the quote carried; finding it takes its start (see short_quote)
MAX_TERMS = 5
# the longest each parameter may be once decoded; a link holding more is refused, not cut
LIMITS = {"path": 1024, "quote": 400, "heading": 300, "title": 200, "term": 64,
          "page": 7, "slide": 5, "line": 8, "row": 8, "sheet": 64, "cell": 12}
NUMBERS = ("page", "slide", "line", "row")
_CELL = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
_NUMBER = re.compile(r"^[1-9][0-9]{0,7}$")
_SENTENCE_END = "。．.!?！？"
# characters a value may not hold: controls, and the ones that reorder the text shown around them
_BIDI = {chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F, 0x061C)}


class BadLink(ValueError):
    """The link is not one docwhere makes: it is refused without looking anything up."""


@dataclass(frozen=True)
class Link:
    path: str
    anchor: dict = field(default_factory=dict)  # page / slide / line / sheet with cell or row
    quote: str = ""
    heading: str = ""
    title: str = ""
    terms: tuple[str, ...] = ()


def short_quote(text: str) -> str:
    """The quote as a link carries it: at most QUOTE_CHARS, ended at a sentence's end when one
    is near the limit. A cut quote is still found, and framed as far as it goes: the reading
    view looks a quote up by its start and holds it against the section's text, which a quote's
    first part is in as much as the whole is. No ellipsis is added, since it would not be."""
    text = norm(text)
    if len(text) <= QUOTE_CHARS:
        return text
    head = text[:QUOTE_CHARS]
    end = max(head.rfind(mark) for mark in _SENTENCE_END)
    return head[:end + 1] if end >= QUOTE_CHARS // 2 else head.rstrip()


def link_for(path: str, anchor: dict | None, quote: str = "", title: str | None = None,
             heading: str | None = None, terms=()) -> str:
    """The ``docwhere://`` link to ``quote`` at ``anchor`` in ``path``.

    ``anchor`` is a hit's anchor as search gives it; only its place is kept (page, slide, line,
    sheet with cell or row), not the hit's own term and line. ``heading`` is the section's
    heading trail, found again for a Word file, which has no other place; ``title`` the question
    the reading view is headed with; ``terms`` the words to mark."""
    place = place_of(anchor or {})
    params: list[tuple[str, str]] = [("path", os.path.abspath(path))]
    params += [(k, str(v)) for k, v in place.items()]
    if q := short_quote(quote or ""):
        params.append(("quote", q))
    # the heading only where there is no other place (Word, HTML): it is long once encoded
    if not place and (heading := norm(heading or "")[:LIMITS["heading"]]):
        params.append(("heading", heading))
    if title := " ".join((title or "").split())[:LIMITS["title"]]:  # as written: it is only shown
        params.append(("title", title))
    for term in [norm(t)[:LIMITS["term"]] for t in terms if norm(t)][:MAX_TERMS]:
        params.append(("term", term))

    def joined() -> str:
        return f"{SCHEME}://{HOST}?" + "&".join(f"{k}={encode(v, safe='')}" for k, v in params)

    # a link longer than parse_link takes would never open: what is only marked or shown goes first
    for optional in ("term", "title", "heading"):
        while len(joined()) > MAX_URL and any(k == optional for k, _ in params):
            params.pop(max(i for i, (k, _) in enumerate(params) if k == optional))
    return joined()


def place_of(anchor: dict) -> dict:
    """The place in ``anchor`` a link carries, checked: a hit's other keys are left out."""
    out: dict = {}
    for key in ("page", "slide", "line"):
        if isinstance(anchor.get(key), int) and anchor[key] > 0:
            out[key] = anchor[key]
    if isinstance(anchor.get("sheet"), str) and anchor["sheet"]:
        if isinstance(anchor.get("cell"), str) and _CELL.match(anchor["cell"]):
            out.update(sheet=anchor["sheet"], cell=anchor["cell"])
        elif isinstance(anchor.get("row"), int) and anchor["row"] > 0:
            out.update(sheet=anchor["sheet"], row=anchor["row"])
    return out


def parse_link(url: str) -> Link:
    """The parts of a ``docwhere://open?...`` link, each checked; BadLink for anything else."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise BadLink("リンクが長すぎるか空です")
    url = url.strip()
    if any(c.isspace() or ord(c) < 0x20 for c in url):
        raise BadLink("リンクに使えない文字が入っています")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise BadLink("リンクの形が正しくありません") from None
    # a browser or chat may add a slash after the host
    if parts.scheme.lower() != SCHEME or parts.netloc.lower() != HOST or parts.path not in ("", "/") or parts.fragment:
        raise BadLink("docwhere のリンクではありません")
    try:
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, errors="strict",
                          max_num_fields=len(LIMITS) + MAX_TERMS)
    except ValueError:
        raise BadLink("リンクの形が正しくありません") from None
    values: dict[str, str] = {}
    terms: list[str] = []
    for key, value in pairs:
        if key not in LIMITS:
            raise BadLink(f"リンクに知らない項目があります: {key[:20]}")
        if len(value) > LIMITS[key] or not _plain_text(value):
            raise BadLink(f"リンクの {key} が長すぎるか、使えない文字が入っています")
        if key == "term":
            if len(terms) >= MAX_TERMS:
                raise BadLink("リンクの語が多すぎます")
            if value := norm(value):
                terms.append(value)
            continue
        if key in values:
            raise BadLink(f"リンクの {key} が 2 つあります")
        values[key] = value
    path = _checked_path(values.pop("path", ""))
    anchor: dict = {}
    for key in NUMBERS:
        if key in values:
            if not _NUMBER.match(values[key]):
                raise BadLink(f"リンクの {key} が数ではありません")
            anchor[key] = int(values[key])
    if "cell" in values:
        if not _CELL.match(values["cell"]):
            raise BadLink("リンクのセルの形が正しくありません")
        anchor["cell"] = values["cell"]
    if "sheet" in values:
        anchor["sheet"] = values["sheet"]
    if ("sheet" in anchor) != ("cell" in anchor or "row" in anchor) or ("row" in anchor and "sheet" not in anchor):
        raise BadLink("リンクのシートと行（セル）がそろっていません")
    return Link(path=path, anchor=anchor, quote=norm(values.get("quote", "")), heading=norm(values.get("heading", "")),
                title=" ".join(values.get("title", "").split()), terms=tuple(terms))


def _plain_text(value: str) -> bool:
    return not any(unicodedata.category(c) == "Cc" or c in _BIDI for c in value)


def _checked_path(path: str) -> str:
    """A full Windows path (a drive's or a share's) as written, made absolute by its text alone.

    Nothing here touches the disk: the index is asked first (see find_section). A device path
    (\\\\?\\, \\\\.\\) or a relative one is refused; ``..`` is folded by the text, so it can only
    reach a file the index holds anyway."""
    if not path:
        raise BadLink("リンクにファイルがありません")
    path = path.replace("/", "\\")
    if path.startswith(("\\\\?\\", "\\\\.\\")) or any(c in path for c in '<>"|?*'):
        raise BadLink("リンクのファイルの書き方が正しくありません")
    drive, rest = ntpath.splitdrive(path)
    unc = drive.startswith("\\\\")
    if not (unc or re.fullmatch(r"[A-Za-z]:", drive)) or not rest.startswith("\\") or ":" in rest:
        raise BadLink("リンクのファイルがフルパスではありません")
    return ntpath.normpath(path)


# ---- finding the section again -------------------------------------------------------------


class NotIndexed(PermissionError):
    """The file a link names is not in the index (or is gone): it is not shown."""


@dataclass
class Found:
    row: object  # the section, as Index.chunk_with_neighbors gives it
    anchor: dict  # the place of the quote (or of the link) in it
    quoted: bool  # whether the section holds the quote


def find_section(index, link: Link) -> Found:
    """The section ``link`` points at, in the index as it is now.

    The file must be one the index holds, and still be there. Its sections holding the quote
    come first, the one at the link's place (or the nearest page) taken; then the section at
    the place alone, then the one under the heading, so a link still lands when the file was
    edited and the quote is no longer in it."""
    from docwhere.index import path_key
    from docwhere.window import allowed

    file = index.db.execute("SELECT id, path FROM files WHERE key = ?", (path_key(link.path),)).fetchone()
    if file is None:
        raise NotIndexed(f"このファイルはインデックスにないので開けません: {link.path}")
    if not Path(file["path"]).is_file():
        raise NotIndexed(f"ファイルが見つかりません（移動したか削除された可能性があります）: {file['path']}")
    allowed(index.path, file["path"], renditions=False)  # the check the reading window makes, through links too
    if link.quote:
        found = _by_quote(index, file["id"], link)
        if found is not None:
            return found
    row = _by_place(index, file["id"], link.anchor) or _by_heading(index, file["id"], link.heading)
    if row is None:
        raise LookupError(f"リンクの箇所が見つかりません。ファイルが書き換えられた可能性があります: {file['path']}")
    return Found(row, _anchor_at(row, link.anchor), False)


def same_name(index, path: str) -> list[str]:
    """Files in the index with the file name of ``path``, other than ``path`` itself and still
    there, the newest first: where a document a link names may have gone when its folder was
    moved or renamed. Only the index is asked about ``path``; the files found are its own."""
    from docwhere.index import path_key

    own = path_key(path)
    name = ntpath.basename(own)
    if not name:
        return []
    ending = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = index.db.execute(
        "SELECT path, key FROM files WHERE key LIKE ? ESCAPE '\\' AND error IS NULL ORDER BY mtime_ns DESC",
        ("%" + ending,),
    ).fetchall()
    return [r["path"] for r in rows if r["key"] != own and ntpath.basename(r["key"]) == name and Path(r["path"]).is_file()]


_COLUMNS = "c.id, c.title, c.crumb, c.body, c.anchors, f.path FROM chunks c JOIN files f ON f.id = c.file_id"


def _by_quote(index, file_id: int, link: Link) -> Found | None:
    from docwhere.viewer import quote_in_file

    # found the way the reading view finds it: line wraps and white space ignored, the whole
    # quote preferred over sections holding only its start
    best = None
    for row, state, shared, anchor in quote_in_file(index, file_id, link.quote):
        anchor = {k: v for k, v in anchor.items() if k != "header"}
        rank = (state != "exact", -shared, _distance(anchor, link.anchor), row["crumb"] != link.heading)
        if best is None or rank < best[0]:
            best = (rank, row, anchor)
    if best is None:
        return None
    rank, row, anchor = best
    return Found(row, anchor, not rank[0])


def _anchor_at(row, place: dict) -> dict:
    """The stored anchor in ``row`` at ``place``; ``{}`` when none is (the section was found by
    its heading)."""
    if not place:
        return {}
    for anchor in json.loads(row["anchors"]):
        if _distance(anchor, place) == 0 and not anchor.get("header"):
            return dict(anchor)
    return {}


def _row_of(anchor: dict) -> int | None:
    if "row" in anchor:
        return int(anchor["row"])
    if "cell" in anchor:
        return int(re.sub(r"^[A-Z]+", "", anchor["cell"]))
    return None


def _distance(found: dict, wanted: dict) -> float:
    """How far the place found is from the one the link names: 0 the same, then pages (slides,
    lines, rows) apart; a place of another kind or sheet is the farthest."""
    if not wanted:
        return 0
    for key in ("page", "slide", "line"):
        if key in wanted:
            return abs(found[key] - wanted[key]) if key in found else sys.maxsize
    if "sheet" in wanted and found.get("sheet") == wanted["sheet"] and _row_of(found) is not None:
        return abs(_row_of(found) - _row_of(wanted))
    return sys.maxsize


def hit_for(found: Found, link: Link) -> dict:
    """A hit (as search gives one) for the section found, at the place of the quote: the
    reading view shows that page or row, and frames the quote there."""
    from docwhere.search import location_label, section_hit

    hit = section_hit(found.row, list(link.terms), 1).to_dict()
    anchor = dict(hit["anchor"])
    place = found.anchor
    if place:
        for key in ("page", "slide", "line", "sheet", "row", "cols", "cell"):
            anchor.pop(key, None)
        anchor.update(place)
        if "cols" in anchor:
            wanted = link.anchor.get("cell", "")
            same_row = _row_of(link.anchor) == anchor.get("row") and link.anchor.get("sheet") == anchor.get("sheet")
            anchor["cell"] = wanted if wanted and same_row else f"{anchor['cols'][0]}{anchor['row']}"
    hit["anchor"] = anchor
    hit["location"] = location_label(anchor)
    return hit


def _by_place(index, file_id: int, anchor: dict):
    """The first section of the file at ``anchor``'s page, slide, line or sheet row."""
    for key in ("page", "slide", "line"):
        if key in anchor:
            n = int(anchor[key])
            return index.db.execute(
                f"SELECT {_COLUMNS} WHERE c.file_id = ? AND (c.anchors LIKE ? OR c.anchors LIKE ?) ORDER BY c.id LIMIT 1",
                (file_id, f'%"{key}":{n}}}%', f'%"{key}":{n},%'),
            ).fetchone()
    if "sheet" in anchor:
        row = int(anchor["row"]) if "row" in anchor else int(re.sub(r"^[A-Z]+", "", anchor["cell"]))
        sheet = json.dumps(anchor["sheet"], ensure_ascii=False)
        sheet = sheet.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return index.db.execute(
            f"SELECT {_COLUMNS} WHERE c.file_id = ? AND c.anchors LIKE ? ESCAPE '\\' ORDER BY c.id LIMIT 1",
            (file_id, f'%"sheet":{sheet},"row":{row},%'),
        ).fetchone()
    return None


def _by_heading(index, file_id: int, heading: str):
    if not heading:
        return None
    return index.db.execute(
        f"SELECT {_COLUMNS} WHERE c.file_id = ? AND (c.crumb = ? OR c.title = ?) ORDER BY c.id LIMIT 1",
        (file_id, heading, heading.split(" > ")[-1]),
    ).fetchone()


# ---- registering the scheme with Windows ---------------------------------------------------


CLASSES_KEY = rf"Software\Classes\{SCHEME}"


def handler_command(db: Path | None = None) -> str:
    """What Windows runs for a link: this Python without a console window, starting docwhere
    without taking modules from the folder it is started in (see background.spawn_detached)."""
    import subprocess

    exe = Path(sys.executable)
    quiet = exe.with_name("pythonw.exe")
    arguments = [str(quiet if quiet.is_file() else exe), "-P", "-m", "docwhere"]
    if db is not None:
        arguments += ["--db", str(Path(db).resolve())]
    # "%1" is the link, after "--" so that a link holding a quote cannot add an option of its
    # own: anything past the link is refused as an extra argument
    return subprocess.list2cmdline([*arguments, "link", "--"]) + ' "%1"'


def register(db: Path | None = None) -> str:
    """Make ``docwhere://`` links open docwhere, for this user only (no administrator)."""
    import winreg

    command = handler_command(db)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, CLASSES_KEY, 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, f"URL:{SCHEME}")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, rf"{CLASSES_KEY}\shell\open\command", 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)
    return command


def unregister() -> bool:
    """Remove what ``register`` wrote; False when nothing was registered."""
    import winreg

    def remove(path: str) -> None:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                except OSError:
                    break
                remove(rf"{path}\{child}")
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)

    try:
        remove(CLASSES_KEY)
    except FileNotFoundError:
        return False
    return True


def registered() -> str | None:
    """The command registered for links, or None."""
    import winreg

    try:
        return winreg.QueryValue(winreg.HKEY_CURRENT_USER, rf"{CLASSES_KEY}\shell\open\command") or None
    except OSError:
        return None


def message_box(text: str, title: str) -> None:
    """A Windows message, for a link opened without a console to say why nothing opened."""
    import ctypes

    MB_ICONWARNING, MB_SETFOREGROUND, MB_TOPMOST = 0x30, 0x10000, 0x40000
    ctypes.windll.user32.MessageBoxW(None, text, title, MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST)


def ask(text: str, title: str) -> bool:
    """A Windows question with Yes and No; True for Yes."""
    import ctypes

    MB_YESNO, MB_ICONQUESTION, MB_SETFOREGROUND, MB_TOPMOST, IDYES = 0x4, 0x20, 0x10000, 0x40000, 6
    return ctypes.windll.user32.MessageBoxW(None, text, title, MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND | MB_TOPMOST) == IDYES

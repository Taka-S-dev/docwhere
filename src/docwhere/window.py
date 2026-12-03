"""The docwhere window: viewer pages in a dedicated WebView2 window instead of a browser.

A browser exposes the page to its extensions (company-installed ones included), its history
and its sync; a WebView2 window built here loads no extensions and keeps no profile. The page
itself stays the static file with scripts forbidden by its CSP; the reader script (APP_JS)
is injected from outside after each load and talks to Python through pywebview's bridge, so
no port is opened. One window serves every view: a later ``docwhere view`` hands its page to
the running window over a named pipe that only callers holding the key file can use.

What the page may ask of Python is the ``Api`` class: render a page or list its links for a
PDF that is in the index (or one docwhere exported), open an indexed file at a spot or show
it in its folder, copy text, keep the window on top. Nothing else is reachable.
"""

from __future__ import annotations

import functools
import getpass
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from multiprocessing.connection import Client, Listener
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from docwhere import appid
from docwhere.settings import (
    CITE_MODES,
    cite_mode,
    cite_name,
    count_pictures,
    read_without_office,
    load_settings,
    private,
    save_settings,
    trusted_owner,
)

START_TIMEOUT = 15.0
DEFAULT_TITLE = "Reference"  # what others see on screen and in the taskbar: no tool name
DEFAULT_SIZE = (1280, 900)
MAX_TEXT = 2000  # a quote or term handed back by the page; a long quoted sentence must still be framed


# ---- settings ----------------------------------------------------------------------------


def mode(db: Path) -> str:
    """"window" (the default) or "browser": where view pages open."""
    return "browser" if load_settings(db).get("viewer") == "browser" else "window"


def set_mode(db: Path, value: str) -> None:
    save_settings(db, viewer=value)


def title(db: Path) -> str:
    """The window's title, as set with ``viewer title``; the default names no tool."""
    return str(load_settings(db).get("title") or DEFAULT_TITLE)


def set_title(db: Path, value: str) -> None:
    save_settings(db, title=value.strip() or DEFAULT_TITLE)


# How a new answer is made seen: the window comes up over the others without taking the keys
# (what is typed goes on into the program it was typed in), comes up and takes the keys, or
# stays where it is and only blinks in the taskbar.
ARRIVAL_MODES = ("show", "focus", "flash")


def arrival(db: Path) -> str:
    value = load_settings(db).get("arrival")
    return value if value in ARRIVAL_MODES else "show"


def pdf_app(db: Path) -> dict:
    """{"command": [program, arg, ...]} as set with ``viewer pdf``, or {} for the default."""
    setting = load_settings(db).get("pdf_app") or {}
    return setting if isinstance(setting, dict) and isinstance(setting.get("command"), list) else {}


def set_pdf_app(db: Path, command: list[str] | None) -> None:
    """Use ``command`` to open PDFs ({page} and {file} are filled in); None goes back to the
    default (Acrobat if installed, else Windows' default PDF app)."""
    save_settings(db, pdf_app={"command": checked_command(command)} if command else {})


# Programs that run commands or scripts given as arguments: as the "PDF app" they would turn a
# settings change into running anything, so they are refused whatever their folder.
REFUSED_PROGRAMS = {
    "cmd", "powershell", "powershell_ise", "pwsh", "wscript", "cscript", "mshta", "rundll32", "regsvr32",
    "msiexec", "wmic", "bash", "sh", "wsl", "node", "java", "javaw", "certutil", "bitsadmin", "schtasks",
    "reg", "explorer", "conhost", "forfiles", "pcalua", "msbuild", "installutil", "regasm", "regsvcs",
}
REFUSED_PREFIXES = ("python", "py", "perl", "ruby", "php")


def checked_command(command: list[str]) -> list[str]:
    """``command`` with its program verified to be an existing .exe that is not a shell or
    script host, and {file} ensured."""
    program = Path(command[0])
    stem = program.stem.lower()
    if stem in REFUSED_PROGRAMS or stem.startswith(REFUSED_PREFIXES):
        raise PermissionError(f"このプログラムは PDF アプリに指定できません: {program.name}")
    if program.suffix.lower() != ".exe" or not program.is_file():
        raise FileNotFoundError(f"プログラムが見つかりません: {command[0]}")
    args = [str(a) for a in command[1:]] or ["{file}"]
    if not any("{file}" in arg for arg in args):
        args.append("{file}")
    return [str(program.resolve()), *args]


# Arguments that open a page in viewers people commonly use; any other program gets
# "{file}" and its arguments are the user's to write.
PDF_PRESETS = {
    "sumatrapdf": "-reuse-instance -page {page} {file}",
    "acrobat": "/A page={page} {file}",
    "acrord32": "/A page={page} {file}",
}


def preset_args(program: str) -> str:
    """The preset for a program, matched by the start of its file name, so versioned portable
    builds (SumatraPDF-3.5.2-64.exe) are recognised too."""
    stem = Path(program).stem.lower()
    return next((args for name, args in PDF_PRESETS.items() if stem.startswith(name)), "{file}")


def _split_args(args: str) -> list[str]:
    import shlex

    return shlex.split(args.replace("\\", "\\\\"), posix=True)


# A page copied as a picture, to paste into a report: sharp enough to read once pasted, small
# enough that a sheet of them stays a reasonable file.
COPY_DPI = 150
MIN_REGION = 0.01  # a region narrower or lower than this share of the page is a slip, not a choice
CAPTION_PX = 18  # the source written under a copied picture
CAPTION_FONTS = ("meiryo.ttc", "YuGothM.ttc", "msgothic.ttc")


def indexed_roots(db: Path) -> list[str]:
    """The folders of the index, from which a source may be named (see settings.cite_name)."""
    from docwhere.index import Index

    index = Index(db)
    try:
        return index.root_paths()
    finally:
        index.close()


HEADING_MODES = ("all", "last", "none")  # the headings above a copied page: every level, the nearest, none
PAGE_MODES = ("pdf", "print", "both")  # its number as counted in the PDF, as printed on it, or both


def copy_options(db: Path) -> dict:
    """What is written under a copied picture, as last chosen."""
    saved = load_settings(db)
    return {
        "copy_caption": copy_caption(db),
        "cite_path": cite_mode(db),
        "cite_heading": saved.get("cite_heading") if saved.get("cite_heading") in HEADING_MODES else "all",
        "cite_page": saved.get("cite_page") if saved.get("cite_page") in PAGE_MODES else "both",
    }


def save_copy_options(db: Path, values: dict) -> None:
    """Save the copy options given, each only when it is one of its choices."""
    changes = {}
    if "copy_caption" in values:
        changes["copy_caption"] = bool(values["copy_caption"])
    for key, choices in (("cite_path", CITE_MODES), ("cite_heading", HEADING_MODES), ("cite_page", PAGE_MODES)):
        if values.get(key) in choices:
            changes[key] = values[key]
    if changes:
        save_settings(db, **changes)


def picture_caption(name: str, trail: list[str], page: int, printed: int | None, options: dict) -> str:
    """The source under a copied picture: the file, the headings in 「」, then the page."""
    headings = {"all": " > ".join(trail), "last": trail[-1] if trail else "", "none": ""}[options["cite_heading"]]
    printed = int(printed) if printed else None
    number = {"pdf": f"p.{page}", "print": f"p.{printed or page}",
              "both": f"p.{page}（印刷 {printed}）" if printed and printed != page else f"p.{page}"}[options["cite_page"]]
    return f"{name}{f'「{headings}」' if headings else ''} {number}"[:400]


def copy_caption(db: Path) -> bool:
    """Whether a copied page carries its source under it (on unless turned off in the settings)."""
    return load_settings(db).get("copy_caption") is not False


def page_picture(png: bytes, region: list | None, caption: str) -> tuple[bytes, bytes, tuple[int, int]]:
    """(PNG, device-independent bitmap, size) of a rendered page, cut to ``region`` (fractions of
    the page) and with ``caption`` in a band under it."""
    import io

    from PIL import Image, ImageDraw, ImageFont

    picture = Image.open(io.BytesIO(png)).convert("RGB")
    if region:
        x0, y0, x1, y1 = (min(1.0, max(0.0, float(v))) for v in region)
        x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
        if x1 - x0 < MIN_REGION or y1 - y0 < MIN_REGION:
            raise ValueError("範囲が小さすぎます。もう少し大きく囲んでください")
        w, h = picture.size
        picture = picture.crop((round(x0 * w), round(y0 * h), round(x1 * w), round(y1 * h)))
    if caption:
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        font = next((ImageFont.truetype(str(fonts / f), CAPTION_PX) for f in CAPTION_FONTS if (fonts / f).is_file()), None)
        font = font or ImageFont.load_default()
        # wrapped to the picture's width: a narrow region would cut a one-line source short
        lines, line = [], ""
        for ch in caption:
            if line and font.getlength(line + ch) > picture.width - 16:
                lines.append(line)
                line = ""
            line += ch
        lines.append(line)
        step = CAPTION_PX + 6
        framed = Image.new("RGB", (picture.width, picture.height + 8 + step * len(lines)), "white")
        framed.paste(picture, (0, 0))
        draw = ImageDraw.Draw(framed)
        for i, text in enumerate(lines):
            draw.text((8, picture.height + 6 + step * i), text, fill=(60, 60, 60), font=font)
        picture = framed
    out_png, out_bmp = io.BytesIO(), io.BytesIO()
    picture.save(out_png, "PNG")
    picture.save(out_bmp, "BMP")
    return out_png.getvalue(), out_bmp.getvalue()[14:], picture.size  # the bitmap without its file header


def _put_picture(png: bytes, dib: bytes) -> None:
    """The picture on the clipboard as PNG (what Office pastes at full quality) and as a bitmap
    (what every other program takes)."""
    import win32clipboard

    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32clipboard.RegisterClipboardFormat("PNG"), png)
        win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib)
    finally:
        win32clipboard.CloseClipboard()


# The settings dialog's values, shared by the reading window and the index window.

def settings_values(db: Path) -> dict:
    command = pdf_app(db).get("command")
    return {
        "title": title(db),
        "viewer": mode(db),
        "pdf_program": command[0] if command else "",
        "pdf_args": subprocess.list2cmdline(command[1:]) if command else "",
        "copy_caption": copy_caption(db),
        "cite_path": cite_mode(db),
        "count_pictures": count_pictures(db),
        "doc_reader": "fast" if read_without_office(db) else "office",
        "arrival": arrival(db),
    }


def save_settings_values(db: Path, values: dict) -> None:
    """Validate everything first, then save; a bad entry changes nothing."""
    program = str(values.get("pdf_program") or "").strip()
    command = checked_command([program, *_split_args(str(values.get("pdf_args") or ""))]) if program else None
    viewer = "browser" if values.get("viewer") == "browser" else "window"
    set_pdf_app(db, command)
    set_title(db, str(values.get("title") or "")[:80])
    set_mode(db, viewer)
    save_copy_options(db, values)  # a dialog of an older page has none of them: none is changed
    if "count_pictures" in values:
        save_settings(db, count_pictures=bool(values["count_pictures"]))
    if values.get("doc_reader") in ("fast", "office"):
        save_settings(db, doc_reader=values["doc_reader"])
    if values.get("arrival") in ARRIVAL_MODES:
        save_settings(db, arrival=values["arrival"])


def try_pdf_app(pdf: str, page: int, program: str, args: str) -> str:
    """Open ``pdf`` at ``page`` with the program being set up, before it is saved. The caller
    checks that ``pdf`` is one docwhere may open."""
    from docwhere.opener import open_at

    program = str(program or "").strip()
    command = checked_command([program, *_split_args(str(args or ""))]) if program else None
    return f"{Path(pdf).name}: {open_at(pdf, {'page': int(page)}, {'command': command} if command else None)}"


def available() -> bool:
    try:
        import webview  # noqa: F401
    except Exception:
        return False
    return True


# ---- handing pages to the window -----------------------------------------------------------


def pipe_address(db: Path, kind: str = "") -> str:
    """The pipe of the window of ``kind`` ("" the viewer, "manage" the index manager)."""
    digest = hashlib.sha1(str(db.resolve()).lower().encode()).hexdigest()[:16]
    suffix = f"-{kind}" if kind else ""
    return rf"\\.\pipe\docwhere{suffix}-{getpass.getuser()}-{digest}"


KEY_BYTES = 32
MAX_MESSAGE = 4096


def pipe_key(db: Path) -> bytes:
    """The pipe's shared secret, readable by the current user only.

    Created exclusively (a second process racing to create it reads the first one's key) and,
    on Windows, given a DACL that grants the owner alone, so it stays private even when the
    index lives in a shared folder (DOCWHERE_DB).
    """
    path = db.with_name("window.key")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not private(path.parent):
        raise PermissionError(f"{path.parent} can be written by other users; the docwhere window is not used there")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    except FileExistsError:
        # a key someone else put there (a shared DOCWHERE_DB folder) would let them drive the
        # window and forge page signatures: only a key this user owns is used
        if not _owned_by_me(path):
            raise PermissionError(f"{path} belongs to another user; delete it to make a new one") from None
        key = path.read_bytes()
        if len(key) != KEY_BYTES:
            raise PermissionError(f"{path} is not a docwhere key; delete it to make a new one") from None
        _owner_only(path)  # also tightens a key made by an older version
        return key
    key = secrets.token_bytes(KEY_BYTES)
    try:
        _owner_only(path)
        os.write(fd, key)
    finally:
        os.close(fd)
    return key


def _owned_by_me(path: Path) -> bool:
    if sys.platform != "win32":
        return path.stat().st_uid == os.getuid()
    import win32api
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    me = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    owner = win32security.GetFileSecurity(str(path), win32security.OWNER_SECURITY_INFORMATION).GetSecurityDescriptorOwner()
    return trusted_owner(owner, me)


# ---- page signatures -------------------------------------------------------------------------
#
# The window lets a page call into Python, so it must only do that for pages docwhere wrote.
# Each saved page gets a sidecar <page>.sig holding an HMAC of its bytes under a key derived
# from the user's own key file; anyone able to drop a page into the views folder cannot make
# a matching signature, and a page changed after saving no longer matches.


def _signing_key(db: Path) -> bytes:
    return hmac.new(pipe_key(db), b"docwhere page signature", hashlib.sha256).digest()


def _signature_path(page: Path) -> Path:
    return page.with_name(page.name + ".sig")


def sign_page(db: Path, page: Path) -> None:
    digest = hmac.new(_signing_key(db), page.read_bytes(), hashlib.sha256).hexdigest()
    _signature_path(page).write_text(digest, encoding="ascii")


def page_signed(db: Path, page: Path) -> bool:
    try:
        expected = hmac.new(_signing_key(db), page.read_bytes(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, _signature_path(page).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False


def _owner_only(path: Path) -> None:
    """Replace the file's inherited permissions with full control for its owner alone."""
    if sys.platform != "win32":
        return
    import ntsecuritycon
    import win32api
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    dacl = win32security.ACL()
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, user)
    win32security.SetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, dacl, None,
    )


def _pack(message: dict) -> bytes:
    # JSON bytes, never pickle: even a caller holding the key can only name a page to show
    return json.dumps(message).encode()


def unpack(data: bytes) -> dict:
    message = json.loads(data.decode())
    if not isinstance(message, dict):
        raise ValueError("bad message")
    return message


def send(db: Path, message: dict, kind: str = "") -> bool:
    try:
        conn = Client(pipe_address(db, kind), family="AF_PIPE", authkey=pipe_key(db))
    except Exception:
        return False  # no window running
    try:
        conn.send_bytes(_pack(message))
        return conn.recv_bytes(MAX_MESSAGE) == b"ok"
    except Exception:
        return False
    finally:
        conn.close()


def show(db: Path, page: Path) -> bool:
    """Show ``page`` in the docwhere window, starting the window if none is running.
    False when the window cannot be used (no pywebview, or an index folder others can write
    to); the caller then opens the page in the browser."""
    if not private(db.parent):
        return False
    allow_foreground()
    if send(db, {"page": str(page)}):
        return True
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    subprocess.Popen(
        [sys.executable, "-P", "-m", "docwhere", "--db", str(db), "window", str(page)],  # -P: see spawn_detached
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags, close_fds=True,
    )
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(0.3)
        if send(db, {"ping": True}):
            return True
    return False


# ---- what the page may ask -------------------------------------------------------------------


OPEN_PDFS = 4
MIN_DPI, MAX_DPI = 72, 300
MIN_ZOOM, MAX_ZOOM = 0.6, 2.5
SLOW_CALL = 3.0  # seconds; slower bridge calls are logged
MTIME_SLACK = 1.0  # seconds: a file's time as some network shares report it may move by less than this
_log = logging.getLogger("docwhere.window")


def setup_log(db: Path) -> None:
    """Bridge errors and slow calls go to window.log next to the index, for diagnosing a window
    that stops responding; the log is small and rotated."""
    from logging.handlers import RotatingFileHandler

    handler = RotatingFileHandler(db.with_name("window.log"), maxBytes=200_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(threadName)s %(message)s"))
    _log.addHandler(handler)
    _log.setLevel(logging.INFO)


def bridge_method(method):
    """A bridge method: refused unless the page showing is one docwhere signed, and logged
    when it fails or is slow."""

    @functools.wraps(method)
    def call(self, *args):
        if not self._trusted:
            _log.warning("%s refused: the page showing is not a signed docwhere page", method.__name__)
            raise PermissionError("このページからは操作できません")
        started = time.monotonic()
        try:
            return method(self, *args)
        except Exception:
            _log.exception("%s failed", method.__name__)
            raise
        finally:
            if (elapsed := time.monotonic() - started) > SLOW_CALL:
                _log.warning("%s took %.1fs", method.__name__, elapsed)

    return call


class Api:
    """Methods the reader script may call. Attributes are private so pywebview exposes only these."""

    def __init__(self, db: Path) -> None:
        self._db = db
        self._window = None
        self._pinned = False
        self._trusted = False  # set while a signed docwhere page is showing
        # PyMuPDF is not safe to use from several threads at once, and the bridge calls each
        # method on its own thread: every PDF access goes through this lock. Open documents
        # are kept, so a manual of thousands of pages is not reopened for every page turn.
        self._pdf_lock = threading.Lock()
        self._docs: dict[str, tuple[float, object]] = {}
        self._facts: dict[str, dict] = {}  # per open PDF: printed-page offset and outline
        self._scroll: dict[str, float] = {}  # page file name -> where it was last scrolled to

    def _open_pdf(self, pdf: str):
        import pymupdf

        mtime = Path(pdf).stat().st_mtime
        cached = self._docs.get(pdf)
        if cached and cached[0] == mtime:
            return cached[1]
        if cached:
            cached[1].close()
            self._facts.pop(pdf, None)
        if len(self._docs) >= OPEN_PDFS:
            oldest = next(iter(self._docs))
            self._docs.pop(oldest)[1].close()
            self._facts.pop(oldest, None)
        doc = pymupdf.open(pdf)
        self._docs[pdf] = (mtime, doc)
        return doc

    @bridge_method
    def page(self, pdf: str, page: int, terms: list, quotes: list, dpi: int = 0, partial: list | None = None,
             circles: list | None = None) -> str:
        """The page as an image; ``dpi`` follows the zoom (and the screen's scale) so enlarged text
        stays sharp. ``partial``: starts of quotes that go on otherwise, framed dashed;
        ``circles``: the figures given as evidence on it, ringed as the page first showed them."""
        from docwhere.viewer import VIEW_DPI, _data_uri, render_page

        allowed(self._db, pdf, renditions=True, pdf_only=True)
        dpi = max(MIN_DPI, min(MAX_DPI, int(dpi or VIEW_DPI)))
        with self._pdf_lock:
            doc = self._open_pdf(pdf)
            data = render_page(pdf, int(page), _texts(terms), dpi, "jpeg", _texts(quotes), source=doc,
                               partial=_texts(partial), circles=_rects(circles))
        return _data_uri(data)

    @bridge_method
    def has_page(self, name: str) -> bool:
        """Whether the page ``name`` of the history is still there: older pages are deleted as
        new ones are saved, while a page opened before still names them."""
        name = str(name)
        return bool(VIEW_NAME.fullmatch(name) or name == "index.html") and (self._db.with_name("views") / name).is_file()

    @bridge_method
    def changed_files(self, files: list) -> list:
        """Which of ``files`` ([path, modification time when the page was made] pairs) have
        changed since: the frames on their pages may no longer sit on the text. Files not in
        the index, or gone, are not said to have changed."""
        from docwhere.index import Index, path_key

        pairs = [(str(f[0]), f[1]) for f in files[:100] if isinstance(f, list) and len(f) == 2
                 and isinstance(f[0], str) and isinstance(f[1], (int, float))] if isinstance(files, list) else []
        if not pairs:
            return []
        index = Index(self._db)
        try:
            known = [(path, then) for path, then in pairs
                     if index.db.execute("SELECT 1 FROM files WHERE key = ?", (path_key(Path(path).resolve()),)).fetchone()]
        finally:
            index.close()
        changed = []
        for path, then in known:
            try:
                if abs(Path(path).stat().st_mtime - float(then)) > MTIME_SLACK:
                    changed.append(path)
            except OSError:
                continue
        return changed

    @bridge_method
    def questions(self, name: str) -> dict:
        """The questions asked before and after the page ``name`` (from the history), and where
        the page was last scrolled to while open in this window."""
        older, newer = history_neighbours(self._db.with_name("views"), str(name))
        return {"older": older, "newer": newer, "scroll": self._scroll.get(str(name), 0)}

    @bridge_method
    def search_in_window(self, terms: str) -> bool:
        """Open the index window's search tab with ``terms`` typed in and searched, to look further
        with the words of this answer. The window may take seconds to start: not waited for."""
        from docwhere import manage

        text = " ".join(str(terms or "").split())[:500]
        if not text:
            raise ValueError("検索語がありません")
        threading.Thread(target=manage.open_manager, args=(self._db, "search", {"text": text, "scope": ""}),
                         daemon=True).start()
        return True

    @bridge_method
    def remember_scroll(self, name: str, y: float) -> bool:
        """Where the page ``name`` is scrolled to, so going back to it returns there."""
        name = str(name)
        if VIEW_NAME.fullmatch(name):
            self._scroll[name] = max(0.0, float(y))
            while len(self._scroll) > 200:
                self._scroll.pop(next(iter(self._scroll)))
        return True

    @bridge_method
    def keep_question(self, name: str, on: bool) -> bool:
        """Keep the reading view ``name`` however old it gets, or let it be pruned again."""
        from docwhere.viewer import set_kept

        views = self._db.with_name("views")
        done = set_kept(views, str(name), bool(on))
        if done:
            sign_page(self._db, views / "index.html")
        return done

    @bridge_method
    def forget_question(self, name: str) -> bool:
        """Delete the reading view ``name`` and its row in the history."""
        from docwhere.viewer import forget_view

        views = self._db.with_name("views")
        done = forget_view(views, str(name))
        if done:
            sign_page(self._db, views / "index.html")
        return done

    @bridge_method
    def page_text(self, pdf: str, page: int) -> str:
        """The text of one page of an indexed PDF, in reading order."""
        allowed(self._db, pdf, renditions=True, pdf_only=True)
        with self._pdf_lock:
            doc = self._open_pdf(pdf)
            page = int(page)
            if not 1 <= page <= doc.page_count:
                raise LookupError(f"この PDF に {page} ページ目はありません")
            return doc[page - 1].get_text("text", sort=True).strip()

    @bridge_method
    def copy_page(self, pdf: str, page: int, terms: list, quotes: list, region: list | None, source: str,
                  trail: list, printed: int | None, partial: list | None = None, circles: list | None = None) -> str:
        """Put the page (or ``region`` of it: [x0, y0, x1, y1] as fractions of its width and
        height) on the clipboard as a picture, with the terms marked as shown, and its source
        written under it as the copy options say (``copy_options``): ``source`` (the file the page
        is from, a Word file for its PDF export), the headings above the page (``trail``, outer
        first) and its number, as counted in the PDF and as ``printed`` on it. ``partial`` and
        ``circles`` are framed and ringed as on the screen (see ``page``)."""
        from docwhere.viewer import render_page

        allowed(self._db, pdf, renditions=True, pdf_only=True)
        with self._pdf_lock:
            data = render_page(pdf, int(page), _texts(terms), COPY_DPI, "png", _texts(quotes), source=self._open_pdf(pdf),
                               partial=_texts(partial), circles=_rects(circles))
        options = copy_options(self._db)
        name = cite_name(str(source or pdf), options["cite_path"], indexed_roots(self._db))
        caption = picture_caption(name, _texts(trail), int(page), printed, options)
        png, dib, size = page_picture(data, region, caption if options["copy_caption"] else "")
        _put_picture(png, dib)
        return f"{size[0]} x {size[1]}"

    @bridge_method
    def copy_options(self) -> dict:
        return copy_options(self._db)

    @bridge_method
    def save_copy_options(self, values: dict) -> dict:
        """Only what is written under a copied picture: the rest of the settings stay as they are."""
        save_copy_options(self._db, values)
        return copy_options(self._db)

    @bridge_method
    def zoom(self) -> dict:
        """The page size last chosen in the viewer: {"mode": "width" | "fit", "scale": float}."""
        saved = load_settings(self._db).get("zoom")
        saved = saved if isinstance(saved, dict) else {}
        mode = saved.get("mode") if saved.get("mode") in ("width", "fit") else "width"
        try:
            scale = min(MAX_ZOOM, max(MIN_ZOOM, float(saved.get("scale", 1.0))))
        except (TypeError, ValueError):
            scale = 1.0
        return {"mode": mode, "scale": scale}

    @bridge_method
    def save_zoom(self, mode: str, scale: float) -> dict:
        save_settings(self._db, zoom={"mode": "fit" if mode == "fit" else "width",
                                       "scale": min(MAX_ZOOM, max(MIN_ZOOM, float(scale)))})
        return self.zoom()

    def _facts_of(self, pdf: str, doc) -> dict:
        """Printed-page offset and outline of an open PDF, worked out once."""
        from docwhere.folio import printed_offset

        if pdf not in self._facts:
            self._facts[pdf] = {"offset": printed_offset(doc) or 0, "toc": [[lvl, title, page] for lvl, title, page, *_ in doc.get_toc()]}
        return self._facts[pdf]

    @bridge_method
    def toc(self, pdf: str) -> list:
        """The PDF's outline as [level, title, page] rows."""
        allowed(self._db, pdf, renditions=True, pdf_only=True)
        with self._pdf_lock:
            return self._facts_of(pdf, self._open_pdf(pdf))["toc"]

    @bridge_method
    def links(self, pdf: str, page: int) -> dict:
        import pymupdf

        allowed(self._db, pdf, renditions=True, pdf_only=True)
        with self._pdf_lock:
            doc = self._open_pdf(pdf)
            page = int(page)
            if not 1 <= page <= doc.page_count:
                raise LookupError(f"no page {page}")
            p = doc[page - 1]
            w, h = p.rect.width, p.rect.height
            out = []
            for link in p.get_links():
                target = link.get("page", -1)
                if link["kind"] in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED) and target is not None and target >= 0:
                    r = link["from"]
                    out.append({"x": r.x0 / w, "y": r.y0 / h, "w": r.width / w, "h": r.height / h, "page": target + 1})
            from docwhere.folio import printed

            facts = self._facts_of(pdf, doc)
            return {"pages": doc.page_count, "links": out, "offset": facts["offset"],
                    "printed": printed(facts["offset"], page), "trail": _outline_trail(facts["toc"], page)}

    @bridge_method
    def open(self, spec: str) -> str:
        from docwhere.opener import open_at

        body = json.loads(spec)
        path, anchor = str(body.get("path", "")), body.get("anchor") or {}
        if not isinstance(anchor, dict):
            raise ValueError("bad anchor")
        allowed(self._db, path, renditions=False)
        try:
            import pythoncom

            pythoncom.CoInitialize()
        except ImportError:
            pythoncom = None
        try:
            return f"{Path(path).name}: {open_at(path, anchor, pdf_app(self._db))}"
        finally:
            if pythoncom is not None:
                pythoncom.CoUninitialize()

    @bridge_method
    def reveal(self, path: str) -> str:
        """Show an indexed file selected in its folder in Explorer."""
        path = str(path)
        allowed(self._db, path, renditions=False)
        said = show_in_folder(Path(path))
        if self._pinned:  # a window kept on top stays above the folder, which looks like nothing happened
            said += "（この窓を手前に表示しているので、フォルダはこの窓の後ろに出ます）"
        return said

    @bridge_method
    def open_url(self, url: str) -> str:
        """Open a page of an added wiki in the browser; any other address is refused."""
        import webbrowser

        from docwhere.wiki import origin, safe_url
        from docwhere.wiki.registry import wikis

        url = str(url)
        if not url.startswith(("http://", "https://")) or origin(url) not in {origin(w["url"]) for w in wikis(self._db)}:
            raise PermissionError("登録した wiki のページではありません")
        webbrowser.open(safe_url(url))
        return "ブラウザで開きました"

    @bridge_method
    def copy(self, text: str) -> bool:
        import win32clipboard

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(str(text)[:20000], win32clipboard.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
        return True

    @bridge_method
    def settings(self) -> dict:
        return settings_values(self._db)

    @bridge_method
    def preset(self, program: str) -> str:
        return preset_args(str(program))

    @bridge_method
    def choose_program(self) -> str | None:
        import webview

        if self._window is None:
            return None
        chosen = self._window.create_file_dialog(webview.FileDialog.OPEN, file_types=("プログラム (*.exe)",))
        return str(chosen[0]) if chosen else None

    @bridge_method
    def save_settings(self, values: dict) -> dict:
        save_settings_values(self._db, values)
        _set_window_title(title(self._db))
        return self.settings()

    @bridge_method
    def try_pdf(self, program: str, args: str, pdf: str, page: int) -> str:
        """Open ``pdf`` at ``page`` with the program being set up, before it is saved."""
        allowed(self._db, pdf, renditions=True, pdf_only=True)
        return try_pdf_app(pdf, page, program, args)

    @bridge_method
    def pin(self, on: bool) -> bool:
        self._pinned = bool(on)
        _set_topmost(self._pinned)
        save_settings(self._db, pinned=self._pinned)
        return self._pinned

    @bridge_method
    def pinned(self) -> bool:
        return self._pinned


VIEW_NAME = re.compile(r"[0-9][0-9-]*\.html")


def history_neighbours(views: Path, name: str) -> tuple[dict | None, dict | None]:
    """The history entries asked just before and just after the page ``name``, as {"file",
    "title"}; None at either end or when the page is not in the history."""
    try:
        history = json.loads((views / "history.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(history, list):
        return None, None
    entries = [{"file": str(h.get("file", "")), "title": str(h.get("title", ""))[:200]} for h in history if isinstance(h, dict)]
    entries = [e for e in entries if VIEW_NAME.fullmatch(e["file"]) and (views / e["file"]).exists()]
    at = next((i for i, e in enumerate(entries) if e["file"] == name), None)
    if at is None:
        return (entries[0] if entries else None), None  # an unlisted page: the newest question is the one before
    return (entries[at + 1] if at + 1 < len(entries) else None), (entries[at - 1] if at > 0 else None)


def show_in_folder(path: Path) -> str:
    """Open Explorer at a file's folder with the file selected; at the folder alone when the
    file has gone. The caller checks the file is one it may show.

    Explorer reads its own command line: ``/select,`` then the path in quotes. Handed as one
    argument, the path quoted with ``/select,`` in front of it, a path holding a comma opens
    the Documents folder instead. No Windows path holds a quote, so quoting it is safe.

    The path is made absolute, not resolved: resolving turns a mapped drive into the share it
    maps, so Explorer would show a path the user does not know the file by."""
    target = Path(os.path.abspath(path))
    explorer = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "explorer.exe"
    if target.is_file():
        command = f'"{explorer}" /select,"{target}"'
        said = f"{target.name} のフォルダを開きました"
    elif target.parent.is_dir():
        command = [str(explorer), str(target.parent)]
        said = "ファイルが見つからないので、フォルダだけを開きました"
    elif str(target).startswith("\\\\") or _is_network_drive(target):
        raise FileNotFoundError(f"ネットワークのフォルダに届きません: {target.parent}")
    else:
        raise FileNotFoundError(f"フォルダが見つかりません: {target.parent}")
    _let_take_foreground()
    subprocess.Popen(command)
    return said


def _is_network_drive(path: Path) -> bool:
    import ctypes

    DRIVE_REMOTE = 4
    return bool(path.drive) and ctypes.windll.kernel32.GetDriveTypeW(path.drive + "\\") == DRIVE_REMOTE


def _let_take_foreground() -> None:
    """Let the window opened next come to the front. Explorer opens it in the shell's own
    process, not the one started here, and Windows lets only a process the foreground one
    allows take the foreground; without this the folder may open behind this window."""
    import ctypes

    ASFW_ANY = -1
    ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)


def allowed(db: Path, path: str, renditions: bool, pdf_only: bool = False) -> None:
    """Only files in the index (and, for reading, docwhere's own PDF exports) may be touched."""
    from docwhere.index import Index, path_key

    if not path:
        raise PermissionError("ファイルが指定されていません")
    resolved = Path(path).resolve()
    if pdf_only and resolved.suffix.lower() != ".pdf":
        raise PermissionError("PDF ではありません")
    if renditions and resolved.parent == db.with_name("renditions").resolve():
        return
    index = Index(db)
    try:
        known = index.db.execute("SELECT 1 FROM files WHERE key = ?", (path_key(resolved),)).fetchone()
    finally:
        index.close()
    if known is None:
        raise PermissionError("この資料は今のインデックスにありません（移動や名前の変更のあと読み直された可能性があります）")


def own_window() -> int | None:
    """This process's top-level window, found through Win32.

    pywebview's own window calls (on_top, restore, show) marshal onto the UI thread and wait
    for it; called from a bridge or pipe thread they can deadlock the window ("not
    responding"). The Win32 calls below only post to the window, so they are safe anywhere.
    """
    import win32gui
    import win32process

    found: list[int] = []

    def visit(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid():
            found.append(hwnd)
        return True

    win32gui.EnumWindows(visit, None)
    return found[0] if found else None


def placement(hwnd: int) -> dict:
    """The window's restored size and position, and whether it is maximized.

    GetWindowPlacement gives the normal (restored) rectangle even while maximized or
    minimized, so un-maximizing next time returns to the size the user chose, not the screen.
    Its coordinates are workspace-relative, which matches where pywebview places the window
    on a monitor without a taskbar on the left or top; the small offset otherwise is harmless.

    ``rect`` keeps that rectangle as Windows gave it, for ``restore_placement``: pywebview
    scales a logical position by the scale of the monitor the window is made on, which with two
    monitors at different scales is not always the one it was saved on.
    """
    import win32con
    import win32gui

    flags, show, _, _, (left, top, right, bottom) = win32gui.GetWindowPlacement(hwnd)
    # Windows gives physical pixels; pywebview takes the size and position in logical ones and
    # scales them itself, so a window saved at 150% grew by half at every start
    scale = _scale_of(hwnd)
    minimized = show in (win32con.SW_SHOWMINIMIZED, win32con.SW_MINIMIZE, win32con.SW_SHOWMINNOACTIVE)
    # closed while minimized: whether it comes back maximized is in the flags, not in ``show``
    maximized = show == win32con.SW_SHOWMAXIMIZED or (minimized and bool(flags & win32con.WPF_RESTORETOMAXIMIZED))
    return {"width": round((right - left) / scale), "height": round((bottom - top) / scale),
            "x": round(left / scale), "y": round(top / scale), "maximized": maximized,
            "rect": [left, top, right, bottom]}


def saved_rect(geometry: dict) -> tuple | None:
    """The rectangle ``placement`` saved, when there is one and its title bar lands on a monitor
    that is still connected; else None."""
    rect = geometry.get("rect")
    if not (isinstance(rect, list) and len(rect) == 4 and all(type(v) is int for v in rect)):
        return None
    left, top, right, bottom = rect
    if right - left < 100 or bottom - top < 100:
        return None
    try:
        import win32api
        import win32con

        if win32api.MonitorFromPoint((left + 40, top + 15), win32con.MONITOR_DEFAULTTONULL):
            return (left, top, right, bottom)
    except Exception:
        pass
    return None


def restore_placement(geometry: dict) -> bool:
    """Put the window back on the rectangle ``placement`` saved, maximized again if it was.
    Windows takes back the pixels it gave, so this holds on any monitor at any scale. False
    when there is no such rectangle or no window."""
    import win32con
    import win32gui

    rect = saved_rect(geometry)
    if rect is None or (hwnd := own_window()) is None:
        return False
    show = win32con.SW_SHOWMAXIMIZED if geometry.get("maximized") else win32con.SW_SHOWNOACTIVATE
    try:
        win32gui.SetWindowPlacement(hwnd, (0, show, (-1, -1), (-1, -1), rect))
    except Exception as e:
        _log.info("could not put the window back where it was: %s", e)
        return False
    return True


def _scale_of(hwnd: int | None = None) -> float:
    """The display scale (1.0 at 96 dpi) of the window, or of the system when there is none."""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        dpi = user32.GetDpiForWindow(hwnd) if hwnd else user32.GetDpiForSystem()
        return dpi / 96 if dpi else 1.0
    except Exception:
        return 1.0


def usable_geometry(geometry: dict) -> dict:
    """``geometry`` if its title bar would land on a connected monitor, else size only.

    A position saved on a monitor that has since been unplugged would open the window out of
    sight; then the system default position is used instead.
    """
    if geometry.get("x") is None or geometry.get("y") is None:
        return geometry
    try:
        import win32api
        import win32con

        scale = _scale_of()  # saved in logical pixels; monitors are found by physical ones
        point = (int((int(geometry["x"]) + 40) * scale), int((int(geometry["y"]) + 15) * scale))  # inside the title bar
        if win32api.MonitorFromPoint(point, win32con.MONITOR_DEFAULTTONULL):
            return geometry
    except Exception:
        pass
    return {k: v for k, v in geometry.items() if k not in ("x", "y")}


def _set_window_title(text: str) -> None:
    import win32gui

    if (hwnd := own_window()) is not None:
        win32gui.SetWindowText(hwnd, text)


def _set_topmost(on: bool) -> None:
    import win32con
    import win32gui

    if (hwnd := own_window()) is None:
        return
    flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE | win32con.SWP_ASYNCWINDOWPOS
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST if on else win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)


def bring_to_front(pinned: bool) -> None:
    """Raise and activate the window when it opens or is handed a new page: the answer was
    just asked for.

    Windows lets a background process take the focus only in some cases. The sender grants
    it (allow_foreground) and the window's UI thread is briefly attached to the foreground
    window's input so SetForegroundWindow is honoured. Should activation still be refused,
    being topmost for a moment at least puts the window on top of the others, where it stays
    after ``pinned`` is restored.
    """
    import ctypes

    import win32con
    import win32gui
    import win32process

    if (hwnd := own_window()) is None:
        return
    if win32gui.IsIconic(hwnd):
        # posted, not sent, so it is safe from this thread; pywin32 does not wrap this one
        ctypes.windll.user32.ShowWindowAsync(hwnd, win32con.SW_RESTORE)
    _set_topmost(True)
    time.sleep(0.2)
    _set_topmost(pinned)
    foreground = win32gui.GetForegroundWindow()
    if foreground == hwnd:
        return
    ours = win32process.GetWindowThreadProcessId(hwnd)[0]
    theirs = win32process.GetWindowThreadProcessId(foreground)[0] if foreground else 0
    attached = False
    try:
        if theirs and theirs != ours:
            attached = bool(win32process.AttachThreadInput(ours, theirs, True))
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
    except Exception as e:  # refused: the window is still on top, only not focused
        _log.info("could not activate the window: %s", e)
    finally:
        if attached:
            win32process.AttachThreadInput(ours, theirs, False)


FLASHES = 3  # blinks of the taskbar button when the window also comes up


def flash(hwnd: int, until_seen: bool) -> None:
    """Blink the window's taskbar button: a few times, or ``until_seen`` (until the window is
    switched to), the way Windows marks a program that wants attention."""
    import win32con
    import win32gui

    if until_seen:
        win32gui.FlashWindowEx(hwnd, win32con.FLASHW_ALL | win32con.FLASHW_TIMERNOFG, 0, 0)
    else:
        win32gui.FlashWindowEx(hwnd, win32con.FLASHW_TRAY, FLASHES, 0)


def announce(how: str, pinned: bool) -> None:
    """Make a new answer seen as the setting ``how`` says (see ARRIVAL_MODES).

    "show" brings the window up over the others without activating it, so the keys still go
    to the program they were being typed in: a ``c`` or an ``n`` meant for a chat would
    otherwise copy or move in the reading view. A minimized window is shown again the same
    way, maximized if it was. "flash" leaves the window where it is; "focus" is ``bring_to_front``.
    """
    import ctypes

    import win32con
    import win32gui

    if how == "focus":
        bring_to_front(pinned)
        return
    if (hwnd := own_window()) is None:
        return
    if how == "show":
        if win32gui.IsIconic(hwnd):
            # back to maximized when it was maximized before, and not activated
            ctypes.windll.user32.ShowWindowAsync(hwnd, win32con.SW_SHOWNOACTIVATE)
        _set_topmost(True)  # over the others for a moment, without activation; see bring_to_front
        time.sleep(0.2)
        _set_topmost(pinned)
    if win32gui.GetForegroundWindow() != hwnd:
        flash(hwnd, until_seen=how == "flash")


def give_back(previous: int, pinned: bool) -> None:
    """Hand the keys back to ``previous`` (the window that had them before this window first
    opened) and keep this one in view above it. A new window is activated as it is shown; with
    the "show" and "flash" settings the user goes on typing where they were."""
    import win32gui

    if (hwnd := own_window()) is None or not previous or previous == hwnd:
        return
    try:
        if not (win32gui.IsWindow(previous) and win32gui.GetForegroundWindow() == hwnd):
            return
        win32gui.SetForegroundWindow(previous)  # the foreground window may hand the foreground on
    except Exception as e:
        _log.info("could not hand the keys back: %s", e)
        return
    _set_topmost(True)
    time.sleep(0.2)
    _set_topmost(pinned)


def _foreground() -> int:
    try:
        import win32gui

        return win32gui.GetForegroundWindow() or 0
    except Exception:
        return 0


def allow_foreground() -> None:
    """Let the viewer process take the focus. Called by the sender, which runs in the terminal
    the user is working in and so may grant it; harmless when it may not."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY


def _outline_trail(toc: list, page: int) -> list[list]:
    """The outline headings that contain ``page``, outermost first, as [title, page] pairs."""
    trail: list[list] = []
    for level, title, start in toc:
        if start > page:
            break
        if start >= 1:
            trail = trail[: level - 1] + [[title, start]]
    return trail


def _texts(values) -> list[str]:
    return [str(v)[:MAX_TEXT] for v in values if isinstance(v, str)][:20] if isinstance(values, list) else []


def _rects(values) -> list[tuple]:
    """Rectangles handed back by the page: four numbers each, at most 20; anything else is dropped."""
    if not isinstance(values, list):
        return []
    rects = []
    for v in values[:20]:
        if isinstance(v, list) and len(v) == 4 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
            rects.append(tuple(float(x) for x in v))
    return rects


# ---- the window process ----------------------------------------------------------------------


def fresh_storage(db: Path, name: str = "webview") -> Path:
    """An empty folder for WebView2's own files, next to the index.

    Left to itself, pywebview's private mode hands WebView2 a temporary folder name that is
    deleted at once; WebView2 recreates it and nobody removes it, so each window start left
    several MB in %TEMP%. One folder, emptied at each start, keeps that to one window's worth.
    Only one window runs per index, so nothing is using the old contents by then.
    """
    folder = db.with_name(name)
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


MAX_NOTICE = 300
# Said in the toast of the page on screen, which every docwhere page has; set as text only.
NOTICE_JS = """(() => {
  const box = document.getElementById("toast");
  if (!box) return;
  const text = document.createElement("span");
  text.textContent = MESSAGE;
  box.classList.remove("sticky");
  box.replaceChildren(text);
  box.hidden = false;
})();"""


def notify(db: Path, text: str) -> bool:
    """Say ``text`` in the window, if one is running, while the page it waits for is made."""
    return private(db.parent) and send(db, {"notice": str(text)[:MAX_NOTICE]})


def run(db: Path, page: Path) -> None:
    """Open the window on ``page`` and serve later pages handed over the pipe until it closes."""
    import webview

    from docwhere.viewer import APP_JS

    views = db.with_name("views").resolve()
    if not private(db.parent):
        return  # see private(): pages there may have been swapped after they were signed
    try:
        listener = Listener(pipe_address(db), family="AF_PIPE", authkey=pipe_key(db))
    except Exception:
        send(db, {"page": str(page)})  # another window took the pipe first
        return

    setup_log(db)
    _log.info("window started on %s", page.name)
    settings = load_settings(db)
    saved = settings.get("window") if isinstance(settings.get("window"), dict) else {}
    geometry = usable_geometry(saved)
    # put back exactly once shown (see restore_placement), and maximized only then, on its own monitor
    exact = saved_rect(saved) is not None
    previous = _foreground()  # where the user is typing: the window must not keep the keys from it
    api = Api(db)
    api._pinned = bool(settings.get("pinned"))
    appid.identify()  # on the taskbar as docwhere, under the shortcut's icon, not as Python
    window = webview.create_window(
        title(db), url=page.resolve().as_uri(), js_api=api,
        width=geometry.get("width", DEFAULT_SIZE[0]), height=geometry.get("height", DEFAULT_SIZE[1]),
        x=geometry.get("x"), y=geometry.get("y"), maximized=bool(geometry.get("maximized")) and not exact,
        on_top=api._pinned, min_size=(640, 480), text_select=True,
    )
    api._window = window

    def distrust() -> None:
        api._trusted = False  # a new page is loading; nothing is trusted until it is checked

    def inject() -> None:
        # the reader script, and with it every bridge call, only for a page docwhere signed
        url = urlparse(window.get_current_url() or "")
        shown = Path(url2pathname(url.path)) if url.scheme == "file" else None
        if shown is not None and shown.resolve().parent == views and page_signed(db, shown):
            api._trusted = True
            window.evaluate_js(APP_JS)
        else:
            _log.warning("not a signed docwhere page, reader left off: %s", url.geturl()[:200])

    def remember() -> None:
        try:
            if (hwnd := own_window()) is not None:
                save_settings(db, window=placement(hwnd))
        except Exception:
            pass

    closing = threading.Event()
    timer: list = [None]

    def remember_soon(*_args) -> None:
        # moved or resized: saved once the window has stayed put for a moment, so the place it was
        # left at survives a crash or a forced shutdown, not only a closed window
        if timer[0] is not None:
            timer[0].cancel()
        timer[0] = threading.Timer(1.0, remember)
        timer[0].daemon = True
        timer[0].start()

    def serve() -> None:
        # Nothing may end this loop but the window closing: a dead loop leaves later pages
        # unanswered while the window looks fine.
        while not closing.is_set():
            try:
                conn = listener.accept()
            except Exception:
                if closing.is_set():
                    return
                _log.exception("accepting a page failed")  # e.g. a caller without the key
                time.sleep(0.2)  # never spin if accepting keeps failing
                continue
            try:
                handle(conn)
            except Exception:
                _log.exception("handling a page failed")

    def come_up() -> None:
        try:
            announce(arrival(db), api._pinned)
        except Exception:
            _log.exception("raising the window failed")

    def handle(conn) -> None:
        target = None
        notice = None
        try:
            message = unpack(conn.recv_bytes(MAX_MESSAGE))
            target = Path(str(message["page"])) if message.get("page") else None
            notice = str(message["notice"])[:MAX_NOTICE] if message.get("notice") else None
            # answer first: the sender (a docwhere view in the terminal) must not wait on the page load
            conn.send_bytes(b"ok")
        finally:
            conn.close()
        if notice:
            # a slow page is on its way (Office exporting a file): said at once on the page showing,
            # and only on a docwhere page
            if api._trusted:
                come_up()
                window.evaluate_js(NOTICE_JS.replace("MESSAGE", json.dumps(notice, ensure_ascii=False)))
            return
        if target is None or target.resolve().parent != views or target.suffix != ".html":
            return
        _log.info("showing %s", target.name)
        come_up()  # before loading, so the window comes up even if the load is slow
        window.load_url(target.resolve().as_uri())

    def first_shown() -> None:
        try:
            if exact:
                restore_placement(saved)
            how = arrival(db)
            if how == "focus":
                bring_to_front(api._pinned)  # started behind the terminal
                return
            time.sleep(0.3)  # the window takes the keys as it is shown, and again as its page takes the focus
            give_back(previous, api._pinned)
            if (hwnd := own_window()) is not None:
                flash(hwnd, until_seen=how == "flash")
        except Exception:
            _log.exception("showing the window failed")

    window.events.before_load += distrust
    window.events.loaded += inject
    window.events.shown += first_shown
    window.events.closing += remember
    window.events.moved += remember_soon
    window.events.resized += remember_soon
    window.events.closing += closing.set
    threading.Thread(target=serve, daemon=True).start()
    try:
        webview.start(private_mode=True, gui="edgechromium", storage_path=str(fresh_storage(db)), icon=str(appid.ICON))
    finally:
        closing.set()
        listener.close()

"""The index manager: a window that shows every indexed folder, what changed in it since it was
read and the background reading as it goes, and lets the user read a folder again, stop the
reading, add a folder, change what is left out, rebuild a folder or take it out of the index.
A second tab shows the notes map (``notes.csv``) and edits it; a third searches the index the
way the agent does, and shows a hit in the viewer or opens its file at the spot.

It is a process and a window of its own (``docwhere manage``), so the viewer window stays as
it is while reading goes on. The safety rules are the viewer's: the page is a static file that
docwhere wrote and signed, its CSP forbids scripts, and the manager script is injected from
outside only while that page is showing. What the page may ask of Python is ``ManageApi``;
every method acts only on folders and files that are in the index, and the reading itself is
the background reader that searches use, so the window never reads files on its own.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from multiprocessing import AuthenticationError
from multiprocessing.connection import Listener
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from docwhere import appid, background, notes
from docwhere.index import MIN_FREE_BYTES, SKIP_DIRS, Index, path_key, prefix_of
from docwhere.model import display_lines
from docwhere.settings import load_settings, private, save_settings
from docwhere.window import bridge_method, show_in_folder

KIND = "manage"  # the window's pipe and settings are kept apart from the viewer's
STORAGE = "webview-manage"
PAGE_NAME = "manage.html"
DEFAULT_SIZE = (1040, 800)
START_TIMEOUT = 15.0
MAX_UNREADABLE = 200  # unreadable files listed per folder; the count is always given
ALL_UNREADABLE = 5000  # and listed when the whole list is asked for
SUBFOLDERS_SHOWN = 5  # the folders right inside a folder that hold the most files, offered to leave out
# names of folders that tools make (outputs of runs, builds): offered to be left out when a folder
# is added. Folders starting with "." (.venv), node_modules and __pycache__ are never read anyway.
GENERATED_FOLDERS = ("outputs", "iteration-*", "build", "dist")
GENERATED_LOOK = 3000  # folders looked at for them when a folder is added, at most
GENERATED_SECONDS = 2.0  # and the time that may take (a network share can be slow to list)
SLOWEST_SHOWN = 5  # files that took longest, listed per folder
SEARCH_LIMIT = 30  # hits opened together at most
ROOTS_RECOUNT = 10  # seconds between counts of the index's folders while it keeps changing
INTO_LISTED = 300  # folders below the searched one counted for going down into
PLACES_LISTED = 500  # folders and files the place box lists at once: past this, it says there is more
PLACE_ROWS = 3000  # files looked at for a name typed there
FIRST_PER_FILE = 3  # sections of one file in the first hits shown, so one long file does not fill the list
COLLECTED_NAME = "collected.json"  # hits collected in the search tab, beside the index
MAX_COLLECTED = 50  # hits one reading page shows together
SEARCH_POOL = 1000  # hits the search tab can list ("show more"), counted by kind, format and folder
SLOW_SHORT = 1.0  # seconds a search with a two-letter term may take before the tab says why
HISTORY_NAME = "search_history.json"  # the search tab's recent searches, beside the index
MAX_HISTORY = 50  # searches kept, the ones kept on top among them
HISTORY_MERGE = 30.0  # seconds: a search typed on from the one before it within them replaces it
RELAX_MAX = 8  # ways to loosen a search that found nothing, counted at most
RELAX_SECONDS = 4.0  # and the time they may take together: past it, the rest are not counted
RESULT_ORDERS = ("file", "rank")  # the search tab's list: grouped by file, or every hit in rank order
TAB_TITLES = {"folders": "フォルダ", "map": "地図", "search": "検索"}  # the window's title follows the tab
# a recent search's fields: its text fields with their longest length, and its switches
_HISTORY_TEXT = {"text": 500, "scope": 1000, "scope_name": 300, "within": 1000, "within_shown": 300}
_HISTORY_SWITCHES = ("all", "name", "regex", "variants", "within_file", "pinned")
from docwhere.search import SYNONYMS_NAME  # noqa: E402  (kept importable from here)
PREVIEW_DPI = 110  # a page drawn in the search tab's pane: about the pane's width, small enough to send at once
PREVIEW_MODES = ("text", "page")  # the search tab's pane: the section's text, or its page as a picture
PREVIEW_MAX_SIDE = 2000  # pixels: a drawing sheet (A0) is drawn smaller, not at 3600 x 5100
PREVIEW_MAX_SCALE = 3.0  # the screen's scale the pane's page is drawn for at most (a 4K screen at 300%)
# the index window's zoom (Ctrl+wheel, Ctrl+plus and minus), kept for the next start as the
# reading window keeps its own; the steps are a browser's
ZOOM_STEPS = (0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)
CSV_NAME = "検索結果"  # the name the save dialog offers for the result list, with the date after it
# PyMuPDF must not be used from two threads at once, and each bridge call runs on a thread of
# its own; one page (or one Office export) at a time also keeps the memory and Office use flat
_PAGES = threading.Lock()  # the user's own wordings searched together (search tab)


def page_path(db: Path) -> Path:
    return db.with_name("manage") / PAGE_NAME


def write_page(db: Path) -> Path:
    """Write and sign the manager page (written at every start, so an update takes effect)."""
    from docwhere import window
    from docwhere.viewer import PAGE_TEMPLATE, STATIC_CSP, THEME

    path = page_path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    page = PAGE_TEMPLATE.format(csp=STATIC_CSP, title="インデックス", style=THEME + STYLE, body=BODY)
    path.write_text(page, encoding="utf-8")
    window.sign_page(db, path)
    return path


TABS = ("folders", "map", "search")


def open_manager(db: Path, tab: str = "folders", query: dict | None = None) -> bool:
    """Show the manager window on ``tab``, starting it if none is running. With ``query``
    ({text, scope}: the words, and "" for every folder, a folder of the index or any folder
    below one, or "kind:仕様書"), the search tab opens with them typed in and searched. False
    when the window cannot be used here (no pywebview, or an index folder that others can write to)."""
    from docwhere import window

    if not window.available() or not private(db.parent):
        return False
    search = _search_request(query)
    tab = "search" if search else tab
    write_page(db)
    window.allow_foreground()
    if window.send(db, {"show": True, "tab": tab, **({"search": search} if search else {})}, KIND):
        return True
    asked = [f"--query={search['text']}", f"--scope={search['scope']}"] if search else []  # "=": words may start with -
    background.spawn_detached(["--db", str(db), "manage-window", "--tab", tab, *asked])
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(0.3)
        if window.send(db, {"ping": True}, KIND):
            return True
    return False


# ---- what the page may ask -------------------------------------------------------------------


def _shown_at(raw: list[str], shown: list[tuple[int, str]], line: str | None) -> int | None:
    """Which of the lines shown (``shown``, from display_lines over ``raw``) holds the hit's
    line, the one its snippet was cut from; None when the section no longer holds it."""
    if not line or line not in raw:
        return None
    at = raw.index(line)
    return max(i for i, (start, _) in enumerate(shown) if start <= at)


CSV_COLUMNS = ("番号", "ファイル名", "場所", "見出し", "抜粋", "更新日", "パス", "検索語")


def _csv_cell(value) -> str:
    """A cell as Excel will read it: text that starts like a formula is kept as text."""
    text = " ".join(str(value or "").split())
    return f"'{text}" if text[:1] in ("=", "+", "-", "@") else text


def results_csv(query: str, hits: list[dict]) -> str:
    """The search tab's hits as a CSV table, one row each in rank order (see CSV_COLUMNS)."""
    import csv
    import io

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for n, hit in enumerate(hits, 1):
        writer.writerow([n] + [_csv_cell(v) for v in (
            Path(hit["path"]).name, hit.get("location"), hit.get("crumb") or hit.get("title"),
            hit.get("snippet"), hit.get("modified"), hit["path"], query)])
    return out.getvalue()


def saved_zoom(db: Path) -> float:
    """The index window's zoom as last left (1.0 when none was kept, or the file says otherwise)."""
    try:
        zoom = float(load_settings(db).get("manage_zoom") or 1.0)
    except (TypeError, ValueError):
        return 1.0
    return min(ZOOM_STEPS[-1], max(ZOOM_STEPS[0], zoom)) if zoom == zoom else 1.0  # NaN is not equal to itself


def next_zoom(now: float, step: int) -> float:
    """The zoom one step up (``step`` > 0) or down from ``now``; 1.0 for ``step`` 0."""
    if not step:
        return 1.0
    if step > 0:
        return next((z for z in ZOOM_STEPS if z > now + 0.001), ZOOM_STEPS[-1])
    return next((z for z in reversed(ZOOM_STEPS) if z < now - 0.001), ZOOM_STEPS[0])


def _on_ui(form, run) -> None:
    """Run ``run`` on the window's own thread, where its browser control may be used."""
    from System import Func, Type  # pythonnet, with pywebview's WinForms window

    form.Invoke(Func[Type](run))


def window_zoom(win, factor: float | None = None) -> float | None:
    """The window's zoom, set to ``factor`` first when given; None where the window has no browser
    control to ask (another GUI, or none yet)."""
    form = getattr(win, "native", None)
    control = getattr(form, "webview", None)
    if control is None:
        return None
    seen: list[float] = []

    def run():
        if factor is not None:
            control.ZoomFactor = float(factor)
        seen.append(float(control.ZoomFactor))

    _on_ui(form, run)
    return seen[0] if seen else None


def _search_request(raw) -> dict | None:
    """A search asked for from outside the window (the command line, another window): its words
    and scope, checked; None for anything else."""
    if not isinstance(raw, dict):
        return None
    text = " ".join(str(raw.get("text") or "").split())[:500]
    return {"text": text, "scope": str(raw.get("scope") or "").strip()[:1000]} if text else None


def _search_script(query: dict) -> str:
    # JSON with every character past ASCII escaped: a JavaScript literal whatever the words hold
    return f"window.__docwhereSearch && window.__docwhereSearch({json.dumps(query, ensure_ascii=True)})"


def generated_folders(folder: Path) -> list[dict]:
    """Folders under ``folder`` named as tools name what they make (GENERATED_FOLDERS), by
    pattern: how many there are and the first one's path below ``folder``. Only folders are
    listed, not files, and for at most GENERATED_LOOK folders or GENERATED_SECONDS."""
    found: dict[str, dict] = {}
    looked, deadline = 0, time.monotonic() + GENERATED_SECONDS
    for top, dirs, _ in os.walk(folder):
        keep = []
        for d in dirs:
            if d.startswith(".") or d in SKIP_DIRS:
                continue  # never read anyway
            pattern = next((g for g in GENERATED_FOLDERS if fnmatchcase(d.lower(), g)), None)
            if pattern is None:
                keep.append(d)
                continue
            entry = found.setdefault(pattern, {"pattern": pattern, "folders": 0, "example": os.path.relpath(os.path.join(top, d), folder)})
            entry["folders"] += 1
        dirs[:] = keep  # not gone into: whatever is inside one is left out with it
        looked += 1
        if looked >= GENERATED_LOOK or time.monotonic() > deadline:
            break
    return [found[g] for g in GENERATED_FOLDERS if g in found]


def dropped_paths(event: dict) -> list[str]:
    """The full paths of what was dropped on the window, as pywebview hands a drop event over
    (it adds them to the files of a drop it was asked to follow)."""
    files = ((event or {}).get("dataTransfer") or {}).get("files") or []
    return [str(f["pywebviewFullPath"]) for f in files if isinstance(f, dict) and f.get("pywebviewFullPath")]


class ManageApi:
    """Methods the manager script may call. Attributes are private so pywebview exposes only these.
    Each call opens its own index connection: the bridge runs every call on a thread of its own."""

    def __init__(self, db: Path) -> None:
        self._db = db
        self._window = None
        self._trusted = False  # set while the signed manager page is showing
        self._results: tuple[list[str], list[dict]] = ([], [])  # the search tab's last hits, to open
        self._query = ""  # the words of that search, as typed: what a collected hit was found by
        # Each bridge call runs on its own thread, so a slow search can finish after the one typed
        # next. The page numbers its searches; only the newest one's hits are kept to open.
        self._search_seq = 0
        self._search_lock = threading.Lock()
        self._map_unsaved = False  # the page says so: the window asks before closing over it
        self._folder_lists: dict[str, tuple[tuple, frozenset[str]]] = {}  # see _folders_below
        self._page_asked = 0  # page pictures asked for so far: one that waited behind a newer one is dropped
        self._roots_cache = None  # (what the index looked like, its folders with their counts, when counted)
        self._roots_lock = threading.Lock()
        self._history_lock = threading.Lock()  # two searches settling at once write the file in turn
        self._tab = "folders"  # the tab showing, which the window's title names
        self._doc_lock = threading.Lock()
        self._doc_job: dict = {}  # the check of .doc and .ppt files started from the settings (see doc_check)
        self._doc_thread: threading.Thread | None = None
        # folders the user chose or dropped that hold folders tools make, by key: added once the
        # user says whether to leave those out (see add_proposed)
        self._proposed: dict[str, tuple[Path, list[str]]] = {}

    def _index(self) -> Index:
        return Index(self._db)

    @staticmethod
    def _root(index: Index, path: str) -> Path:
        """``path`` as an indexed folder; anything else is refused."""
        key = path_key(Path(str(path)))
        row = index.db.execute("SELECT path FROM roots WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise LookupError("このフォルダはインデックスにありません")
        return Path(row["path"])

    @bridge_method
    def overview(self) -> dict:
        index = self._index()
        try:
            background.expire(index)
            roots = self._counted_roots(index)
            keys = {path_key(Path(r["path"])): r["path"] for r in roots}
            # what the notes map says of each folder: the row for it, or how many rows lie inside it
            mapped: dict[str, dict] = {}
            for item in notes.load(self._db)["items"]:
                cells = item.get("cells") or {}
                where = cells.get("path", "").strip()
                if where and not where.lower().startswith("wiki:") and Path(where).is_absolute():
                    mapped.setdefault(path_key(Path(where)), {"kind": cells.get("kind", "").strip(), "note": cells.get("note", "").strip()})
            out = []
            for r in roots:
                key = path_key(Path(r["path"]))
                inside = sum(k.startswith(prefix_of(key)) for k in mapped)
                # a folder searched on its own inside another indexed folder: its files are the
                # outer folder's too, so the window shows it under that folder, counted once
                parent = index.enclosing(path_key(Path(r["path"])))
                out.append({
                    **r,
                    "name": Path(r["path"]).name or r["path"],
                    "parent": parent,
                    "exists": Path(r["path"]).is_dir(),
                    "map": mapped.get(key),
                    "map_inside": inside,
                })
            queued = [q["path"] for q in index.db.execute("SELECT path FROM queue ORDER BY requested_at")]
            return {
                "roots": out,
                "pending": [q for q in queued if path_key(Path(q)) not in keys],  # added, not read yet
                **self._reading(index),
            }
        finally:
            index.close()

    @staticmethod
    def _reading(index: Index) -> dict:
        """The background reader's state and the room left for it: what the window shows of
        reading on every tab."""
        reader = background.state(index)
        state = None
        if reader is not None:
            state = {
                "current": reader.current, "done": reader.done, "total": reader.total, "rate": reader.rate(),
                "seconds_left": reader.seconds_left(),
                "queued": reader.queued, "reading": reader.reading,
            }
        return {
            "reader": state,
            "disk_low": index.disk_low(),  # bytes free, when too few to go on reading
            "disk_min": MIN_FREE_BYTES,
            "disk": index.path.anchor,
            "now": time.time(),
        }

    @bridge_method
    def status(self) -> dict:
        """Only the reading (``overview`` without the folders): asked every second or so while
        the folders tab is not showing, so no folder is counted or looked at on disk."""
        index = self._index()
        try:
            return self._reading(index)
        finally:
            index.close()

    @bridge_method
    def tab_shown(self, tab: str) -> str:
        """Told by the page which tab it shows: the window's title names it."""
        from docwhere import window as viewer_window

        if tab in TAB_TITLES:
            self._tab = tab
            viewer_window._set_window_title(self._title())
        return self._title()

    def _title(self) -> str:
        from docwhere import window as viewer_window

        return f"{viewer_window.title(self._db)} - {TAB_TITLES[self._tab]}"

    def _counted_roots(self, index: Index) -> list[dict]:
        """``index.roots()`` with its counts made again only when the files changed since (one
        read, dropped or failed), and while they keep changing (being read) at most every
        ROOTS_RECOUNT seconds: counting reads every section, which on a large index takes long
        enough to show when the window asks every second. The folders themselves, their
        exclusions and dates are read each time, so what is done in the window shows at once."""
        mark = (
            tuple(index.db.execute("SELECT count(*), max(id), total(mtime_ns), count(error), count(note) FROM files").fetchone()),
            index.db.execute("SELECT max(id) FROM chunks").fetchone()[0],
        )
        with self._roots_lock:
            cached = self._roots_cache
        fresh = cached is not None and (cached[0] == mark or time.monotonic() - cached[2] < ROOTS_RECOUNT)
        roots = index.roots(cached[1] if fresh else None)  # a folder new since is counted all the same
        counts = {r["key"]: (r["files"], r["errors"], r["partly"], r["chunks"]) for r in roots}
        with self._roots_lock:
            self._roots_cache = (cached[0], counts, cached[2]) if fresh else (mark, counts, time.monotonic())
        return roots

    @bridge_method
    def changes(self, path: str) -> dict:
        index = self._index()
        try:
            root = self._root(index, path)
            prefix = prefix_of(path_key(root))
            inside = [Path(p) for p in index.root_paths() if path_key(Path(p)).startswith(prefix)]
            return {"path": str(root), **index.changes(root, inside)}
        finally:
            index.close()

    @bridge_method
    def times(self, path: str | None = None) -> dict:
        """Where reading spent its time, for one folder or (``path`` None) the whole index: per
        kind of file, and the slowest files. Asked for apart from ``overview``, which runs every
        second, because it adds up every file read."""
        index = self._index()
        try:
            root = self._root(index, path) if path else None
            kinds = index.read_times(root)
            return {
                "total": round(sum(k["seconds"] for k in kinds.values()), 1),
                "kinds": [{"ext": ext, **k} for ext, k in kinds.items()],
                "slowest": index.slowest(root, SLOWEST_SHOWN) if root else [],
            }
        finally:
            index.close()

    @bridge_method
    def update(self, paths: list) -> dict:
        """Hand the folders to the background reader (it reads only what changed)."""
        index = self._index()
        try:
            roots = [self._root(index, p) for p in paths[:100]]
            for root in roots:
                background.request(index, root)
                index.keep(root)
            return {"queued": [str(r) for r in roots]}
        finally:
            index.close()

    @bridge_method
    def stop(self) -> dict:
        index = self._index()
        try:
            return {"stopped": background.stop(index)}
        finally:
            index.close()

    @bridge_method
    def add_folder(self) -> dict:
        import webview

        chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if not chosen:
            return {"added": None}
        return self._add(Path(chosen[0]))

    def _add(self, chosen: Path) -> dict:
        """Add a folder the user chose (in the dialog or by dropping it on the window). One that
        holds folders tools make is not read yet: they are offered to be left out first."""
        folder = chosen.resolve()
        if not folder.is_dir():
            raise NotADirectoryError(f"フォルダが見つかりません: {folder}")
        index = self._index()
        try:
            if index.db.execute("SELECT 1 FROM roots WHERE key = ?", (path_key(folder),)).fetchone():
                index.keep(folder)  # added by hand: no longer one searched only once
                return {"added": None, "known": str(folder)}
        finally:
            index.close()
        found = generated_folders(folder)
        if found:
            self._proposed[path_key(folder)] = (folder, [f["pattern"] for f in found])
            return {"added": None, "propose": found, "folder": str(folder)}
        return self._start(folder, [])

    def _start(self, folder: Path, leave_out: list[str]) -> dict:
        index = self._index()
        try:
            if leave_out:
                index.add_excludes(folder, leave_out)
            background.request(index, folder)
            return {"added": str(folder), **({"left_out": leave_out} if leave_out else {})}
        finally:
            index.close()

    @bridge_method
    def add_proposed(self, path: str, leave_out: bool) -> dict:
        """Add a folder held back by ``_add``, leaving out the folders tools made in it or not.
        Only a folder the user chose or dropped is taken: the page cannot name another."""
        folder, patterns = self._proposed.pop(path_key(Path(str(path))), (None, []))
        if folder is None:
            raise LookupError("追加するフォルダを選び直してください")
        return self._start(folder, patterns if leave_out else [])

    def _dropped(self, paths: list[str]) -> list[dict]:
        """Folders dropped on the window, each added as if chosen in the dialog; a file says it is not a folder."""
        out = []
        for raw in paths[:20]:
            path = Path(str(raw))
            if not path.is_dir():
                out.append({"added": None, "not_folder": str(path)})
                continue
            try:
                out.append(self._add(path))
            except (OSError, ValueError) as e:
                out.append({"added": None, "error": f"{path.name}: {e}"})
        return out

    @bridge_method
    def relocate(self, path: str) -> dict:
        """An indexed folder that moved (another drive letter, a share renamed): its new place,
        chosen in a dialog, takes its place, keeping what it leaves out, what was read of it
        (read again only where the files differ) and the map's rows for it."""
        import webview

        index = self._index()
        try:
            old = self._root(index, path)
            if index.enclosing(path_key(old)) is not None:
                raise ValueError("中のフォルダは場所を変えられません。外側のフォルダの場所を変えてください")
        finally:
            index.close()
        chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if not chosen:
            return {"moved": None}
        return self._relocate(old, Path(chosen[0]))

    def _relocate(self, old: Path, chosen: Path) -> dict:
        new = chosen.resolve()
        if not new.is_dir():
            raise NotADirectoryError(f"フォルダが見つかりません: {new}")
        old_key, new_key = path_key(old), path_key(new)
        old_prefix, new_prefix = prefix_of(old_key), prefix_of(new_key)
        if new_key == old_key:
            raise ValueError("前と同じ場所です")
        if new_key.startswith(old_prefix) or old_key.startswith(new_prefix):
            raise ValueError("前の場所の中や外側のフォルダは選べません。移した先のフォルダそのものを選んでください")
        index = self._index()
        try:
            if index.db.execute("SELECT 1 FROM roots WHERE key = ?", (new_key,)).fetchone():
                raise ValueError(f"「{new.name or new}」はもうインデックスにあります")
            old_text, new_text = prefix_of(str(old)), prefix_of(str(new))

            def moved(key: str, text: str) -> tuple[str, str]:
                # the key is the path in lower case, so the part below the folder is cut from the
                # path by the key's length: it keeps the case it was written in
                return new_prefix + key[len(old_prefix):], new_text + text[len(old_text):]

            with index.db:
                rows = index.db.execute("SELECT key, path FROM roots WHERE key = ? OR substr(key, 1, ?) = ?",
                                        (old_key, len(old_prefix), old_prefix)).fetchall()
                for r in rows:
                    key, text = (new_key, str(new)) if r["key"] == old_key else moved(r["key"], r["path"])
                    if index.db.execute("SELECT 1 FROM roots WHERE key = ?", (key,)).fetchone():
                        index.db.execute("DELETE FROM roots WHERE key = ?", (r["key"],))  # one there already stays
                    else:
                        index.db.execute("UPDATE roots SET key = ?, path = ? WHERE key = ?", (key, text, r["key"]))
                files = index.db.execute("SELECT id, key, path FROM files WHERE substr(key, 1, ?) = ?",
                                         (len(old_prefix), old_prefix)).fetchall()
                there = {r["key"] for r in index.db.execute("SELECT key FROM files WHERE substr(key, 1, ?) = ?",
                                                             (len(new_prefix), new_prefix))}
                keep, drop = [], []
                for r in files:
                    key, text = moved(r["key"], r["path"])
                    if key in there:
                        drop.append(r["id"])
                    else:
                        keep.append((key, text, r["id"]))
                index.db.executemany("UPDATE files SET key = ?, path = ? WHERE id = ?", keep)
                index._delete_files(drop)  # files the new place had in the index already (an outer folder's)
                index.db.execute("DELETE FROM queue WHERE key = ? OR substr(key, 1, ?) = ?", (old_key, len(old_prefix), old_prefix))
            background.request(index, new)  # what differs from what was read is read again
        finally:
            index.close()
        out = {"moved": str(new), "from": str(old), "files": len(keep), "map_rows": 0, "map_error": None}
        try:
            out["map_rows"] = notes.relocate(self._db, old, new)
        except notes.Changed:
            out["map_error"] = "地図のファイルが変更されている途中だったため、地図の行は書き換えていません"
        except PermissionError:
            out["map_error"] = "地図のファイルを Excel などで開いているため、地図の行は書き換えていません"
        return out

    @bridge_method
    def subfolders(self, path: str) -> dict:
        """What an indexed folder's files are made of: the folders right inside it that hold the
        most of them, and folders that tools make (GENERATED_FOLDERS) at any depth, each with
        the pattern that leaves it out."""
        index = self._index()
        try:
            root = self._root(index, path)
            prefix = prefix_of(str(root))
            rows = index.db.execute("SELECT path FROM files WHERE substr(key, 1, ?) = ?",
                                    (len(prefix_of(path_key(root))), prefix_of(path_key(root)))).fetchall()
        finally:
            index.close()
        inside: dict[str, list] = {}
        made: dict[str, list] = {}
        for r in rows:
            parts = r["path"][len(prefix):].split(os.sep)[:-1]  # the folders the file lies in, below the root
            if not parts:
                continue
            top = inside.setdefault(parts[0].lower(), [parts[0], 0])
            top[1] += 1
            for name in parts:
                pattern = next((g for g in GENERATED_FOLDERS if fnmatchcase(name.lower(), g)), None)
                if pattern:
                    made.setdefault(pattern, [pattern, 0])[1] += 1
                    break
        # a folder tools made is listed with those, not twice
        plain = [x for x in inside.values() if not any(fnmatchcase(x[0].lower(), g) for g in GENERATED_FOLDERS)]
        largest = sorted(plain, key=lambda x: (-x[1], x[0].lower()))[:SUBFOLDERS_SHOWN]
        return {
            "files": len(rows),
            "largest": [{"name": n, "files": c, "pattern": n} for n, c in largest],
            "generated": [{"pattern": n, "files": c} for n, c in sorted(made.values(), key=lambda x: (-x[1], x[0]))],
        }

    @bridge_method
    def add_exclude(self, path: str, pattern: str) -> dict:
        index = self._index()
        try:
            root = self._root(index, path)
            added, dropped = index.add_excludes(root, [str(pattern)[:200]])
            return {"added": added, "dropped": dropped}
        finally:
            index.close()

    @bridge_method
    def remove_exclude(self, path: str, pattern: str) -> dict:
        index = self._index()
        try:
            removed, _ = index.remove_excludes(self._root(index, path), [str(pattern)])
            return {"removed": removed}
        finally:
            index.close()

    @bridge_method
    def keep(self, path: str) -> dict:
        """Keep a folder searched with --once in the index for good."""
        index = self._index()
        try:
            return {"kept": index.keep(self._root(index, path))}
        finally:
            index.close()

    @bridge_method
    def rebuild(self, path: str) -> dict:
        """Read the folder again from nothing, keeping what it leaves out."""
        index = self._index()
        try:
            root = self._root(index, path)
            index.forget(root, keep_excludes=True)
            background.request(index, root)
            index.keep(root)
            return {"queued": str(root)}
        finally:
            index.close()

    @bridge_method
    def forget(self, path: str) -> dict:
        index = self._index()
        try:
            root = self._root(index, path)
            return {"forgotten": str(root), **index.forget(root)}
        finally:
            index.close()

    @bridge_method
    def unreadable(self, path: str, everything: bool = False) -> dict:
        """The files of a folder that could not be read, or only partly: the first
        MAX_UNREADABLE of each, or (``everything``) up to ALL_UNREADABLE."""
        shown = ALL_UNREADABLE if everything else MAX_UNREADABLE
        index = self._index()
        try:
            root = self._root(index, path)
            errors = index.errors([root])
            partly = index.partly_read([root])
            return {"count": len(errors), "files": [{"path": p, "error": e} for p, e in errors[:shown]],
                    "partly": [{"path": p, "note": n} for p, n in partly[:shown]], "partly_count": len(partly)}
        finally:
            index.close()

    @bridge_method
    def reveal(self, path: str) -> str:
        """Show an indexed folder, or an indexed file selected in its folder, in Explorer; says
        what was opened."""
        index = self._index()
        try:
            key = path_key(Path(str(path)))
            is_root = index.db.execute("SELECT 1 FROM roots WHERE key = ?", (key,)).fetchone()
            is_file = not is_root and index.db.execute("SELECT 1 FROM files WHERE key = ?", (key,)).fetchone()
        finally:
            index.close()  # not held while Explorer starts, which can wait on a network folder
        if is_root:
            os.startfile(str(path))  # an indexed folder, checked above
            return "フォルダを開きました"
        if is_file:
            return show_in_folder(Path(str(path)))  # an indexed file, checked above
        raise LookupError("インデックスにないファイルです")

    # ---- the search tab

    def _kind_folders(self) -> list[tuple[Path, str]]:
        """The folders the notes map gives a kind to (wiki rows and file rows aside)."""
        out = []
        for item in notes.load(self._db)["items"]:
            cells = item.get("cells") or {}
            where, kind = cells.get("path", "").strip(), cells.get("kind", "").strip()
            if kind and where and not where.lower().startswith("wiki:") and Path(where).is_absolute():
                out.append((Path(where), kind))
        return out

    def _scope_roots(self, index: Index, scope: str) -> tuple[list[Path], int]:
        """The folders ``scope`` stands for ("" for every folder, a folder of the index, or
        "kind:仕様書"), and how many folders of that kind are in the map but not in the index."""
        indexed = [Path(p) for p in index.root_paths()]
        missing = 0
        if scope.startswith("kind:"):
            keys = [path_key(r) for r in indexed]
            roots = []
            for folder, kind in self._kind_folders():
                if kind != scope[5:] or not folder.is_dir():
                    continue
                key = path_key(folder)
                if any(key == k or key.startswith(prefix_of(k)) for k in keys):
                    roots.append(folder)
                else:
                    missing += 1  # written in the map, never read: nothing of it to search
        elif scope:
            roots = [self._root(index, scope)]
        else:
            roots = [r for r in indexed if index.enclosing(path_key(r)) is None]
        return roots, missing

    def _folders_below(self, index: Index, prefix: str, span: dict) -> frozenset[str]:
        """Every folder below the folder with key ``prefix`` that holds a file, and the folders
        above those, each as its path below. Kept while the index stays as it is (the files'
        count and the newest reading), since the place box asks at every letter typed."""
        stamp = tuple(index.db.execute("SELECT count(*), coalesce(max(id), 0), coalesce(max(read_ms + mtime_ns), 0) FROM files").fetchone())
        kept = self._folder_lists.get(prefix)
        if kept and kept[0] == stamp:
            return kept[1]
        seen: set[str] = set()
        for (path,) in index.db.execute("SELECT DISTINCT substr(path, 1, length(path) - length("
                                        "replace(path, rtrim(path, replace(path, :sep, '')), ''))  - 1)"
                                        " FROM files WHERE key >= :prefix AND key < :past", {**span, "sep": os.sep}):
            below = path[len(prefix):]
            while below and below not in seen:
                seen.add(below)
                below = below.rpartition(os.sep)[0]
        self._folder_lists[prefix] = (stamp, frozenset(seen))
        return self._folder_lists[prefix][1]

    @staticmethod
    def _shown(roots: list[Path], root: Path, below: str) -> str:
        """A place as the place box writes it: its path below the folder searched, led by that
        folder's name when several are searched (one folder's name stands before the box)."""
        return "\\".join(x for x in ((root.name or str(root)) if len(roots) > 1 else "", below) if x)

    @bridge_method
    def search_places(self, query: dict) -> dict:
        """The places a search can be kept to, for the place box: {places: [{path, shown, file}],
        more}. With nothing typed, every folder of the scope at every depth, as one list ordered
        by path. With ``text``, the folders whose path holds every part typed (split at spaces,
        letter case ignored), then the files whose path does and whose own name holds one of the
        parts: a file is not listed for words that are all its folders' (those name the folder,
        and every file below would follow). ``more`` says the list was cut."""
        parts = [os.path.normcase(p) for p in str(query.get("text") or "")[:200].split()]
        index = self._index()
        try:
            roots, _ = self._scope_roots(index, str(query.get("scope") or ""))
            folders: list[tuple[str, Path]] = []  # (as shown, path)
            files: list[tuple[str, Path]] = []
            more = False
            for root in sorted(roots, key=lambda r: (r.name or str(r)).lower()):
                prefix = prefix_of(path_key(root))
                span = {"prefix": prefix, "past": prefix[:-1] + chr(ord(prefix[-1]) + 1)}
                seen = set(self._folders_below(index, prefix, span))
                if len(roots) > 1:
                    seen.add("")  # one of several folders searched: itself a place
                for below in seen:
                    shown = self._shown(roots, root, below)
                    if all(p in os.path.normcase(shown) for p in parts):
                        folders.append((shown, root / below if below else root))
                if parts:
                    lead = os.path.normcase(self._shown(roots, root, "x"))[:-1]  # what stands before the path below
                    rows = index.db.execute(
                        "SELECT path FROM files WHERE key >= :prefix AND key < :past"
                        + "".join(f" AND instr(:lead || substr(key, :n + 1), :p{i}) > 0" for i in range(len(parts)))
                        + " ORDER BY key LIMIT :limit",
                        {**span, "n": len(prefix), "lead": lead, "limit": PLACE_ROWS, **{f"p{i}": p for i, p in enumerate(parts)}},
                    ).fetchall()
                    more = more or len(rows) == PLACE_ROWS
                    for (path,) in rows:
                        below = path[len(prefix):]
                        name = os.path.normcase(below.rpartition(os.sep)[2])
                        if any(p in name for p in parts):  # named by what was typed, not only lying below it
                            files.append((self._shown(roots, root, below), Path(path)))
            by_path = lambda x: x[0].lower()  # noqa: E731
            listed = ([(s, p, False) for s, p in sorted(folders, key=by_path)]
                      + [(s, p, True) for s, p in sorted(files, key=by_path)])
            return {"places": [{"path": str(p), "shown": s, "file": f} for s, p, f in listed[:PLACES_LISTED]],
                    "more": more or len(listed) > PLACES_LISTED}
        finally:
            index.close()

    @bridge_method
    def search_scopes(self) -> dict:
        """What the search may be limited to: an indexed folder, or a kind of the notes map."""
        index = self._index()
        try:
            tops = [p for p in index.root_paths() if index.enclosing(path_key(Path(p))) is None]
        finally:
            index.close()
        kinds: dict[str, int] = {}
        for _, kind in self._kind_folders():
            kinds[kind] = kinds.get(kind, 0) + 1
        return {
            "roots": [{"path": p, "name": Path(p).name or p} for p in tops],
            "kinds": [{"kind": k, "folders": n} for k, n in kinds.items()],
        }

    @bridge_method
    def search(self, query: dict) -> dict:
        """Search as ``docwhere search`` does, on what is read (no reading is started here).
        ``query``: text (words, "phrases", -left-out), scope ("" for every folder, a folder of
        the index, or "kind:仕様書"), within (a folder at any depth below the scope, or one file of
        it: only that is searched), the switches all, name, regex and variants, and facet
        ({kind, ext, folder}: keep only the hits with these values).

        The answer names the place searched (``within``: its path, whether it is a file, and the
        folders from the scope's folder down to it) and the folders right below it (``into``,
        each with its hits among those listed), so that the page can write the place in its box and
        offer the folders below."""
        from docwhere.search import (
            PatternError,
            expand_variants,
            load_variant_groups,
            parse_query,
            search,
            search_names,
        )

        terms, exclude = parse_query(str(query.get("text") or "")[:500])
        typed = " ".join(str(query.get("text") or "").split())[:200]
        try:
            seq = int(query.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        with self._search_lock:
            self._search_seq = max(self._search_seq, seq)

        def keep(words: list[str], hits: list[dict]) -> None:
            with self._search_lock:
                if seq >= self._search_seq:  # else a newer search is showing: its hits stay
                    self._results, self._query = (words, hits), typed

        if not terms:
            keep([], [])
            # only words to leave out (-旧版) or an empty phrase: nothing to look for
            return {"hits": [], "terms": [], "exclude": exclude, "roots": [], "total": 0, "no_terms": True}
        scope = str(query.get("scope") or "")
        index = self._index()
        try:
            roots, missing = self._scope_roots(index, scope)
            scoped = roots  # the folders of the scope, whatever place within them is searched
            place = None
            if query.get("within"):
                place = self._within(index, roots, str(query["within"]))
                roots = [place["at"]]
            started = time.monotonic()
            regex, name, every = bool(query.get("regex")), bool(query.get("name")), bool(query.get("all"))
            # other wordings of the terms (サーバ / サーバー, ログイン / ログオン), searched alongside them.
            # A wording counts as the term it stands for, so with "every term" either of them will do.
            groups = load_variant_groups(self._db.with_name(SYNONYMS_NAME))
            variants = []
            if query.get("variants") and not (regex or name):
                variants = expand_variants(terms, groups)

            def run(words: list[str], leave_out: list[str], require_all: bool, limit: int, capped=None,
                    per_file: int = FIRST_PER_FILE, counted: dict | None = None,
                    within: list[Path] | None = None, exts: list[str] | None = None) -> list[dict]:
                where = roots if within is None else within
                if not where:
                    return []
                try:
                    if name:
                        hits = search_names(index, where, words, exts=exts, limit=limit, exclude=leave_out, regex=regex)
                    else:
                        hits = search(index, where, words, require_all=require_all, exts=exts, limit=limit,
                                      per_file=per_file, exclude=leave_out, regex=regex, capped=capped,
                                      found=counted, groups=groups)
                except PatternError as e:
                    raise ValueError(f"正規表現として読めません: {e}") from None
                return [h.to_dict() for h in hits]

            capped: list[str] = []  # terms in more sections than are ranked: a better one may be missed
            # how many sections matched, in how many files; and, in one search, first a few of each
            # file, so one long manual does not fill the list, then every other match in rank
            # order, whatever its file, which "show more" reads on into
            counted: dict = {"then_rest": True, "by_file": {}}
            pool = run(terms + variants, exclude, every, SEARCH_POOL, capped, FIRST_PER_FILE, counted)
            for hit in pool[: counted.get("first", len(pool))]:
                hit["first"] = True
            facets = self._facets(pool, roots)
            chosen = query.get("facet") if isinstance(query.get("facet"), dict) else {}
            narrowed = any(chosen.values())  # by kind, format or folder: counted from the list
            if narrowed:
                # searched again within the format and folders chosen: picked from the first
                # SEARCH_POOL of every format, a format whose hits ranked below them showed none
                within, exts = self._narrowed(roots, chosen)
                again: dict = {"then_rest": True, "by_file": {}}
                narrow = run(terms + variants, exclude, every, SEARCH_POOL, None, FIRST_PER_FILE, again, within, exts)
                for hit in narrow[: again.get("first", len(narrow))]:
                    hit["first"] = True
                kept = [h for h, f in zip(narrow, self._facets(narrow, roots)["of"])
                        if all(f.get(k) == v for k, v in chosen.items() if v)]
            else:
                kept = pool
            for n, hit in enumerate(kept, 1):
                hit["n"] = n  # numbered as shown, so the buttons name the hit they show
            keep(terms + variants, kept)
            # what the page tells above the hits, one line each: its kind picks the line's mark and
            # the one button the page offers with it (see the page's notices)
            notices = []
            stuck = counted.get("stuck") or narrowed and again.get("stuck")
            if stuck:  # and not searched again below without the exclusions: it would stop the same way
                notices.append({"kind": "stuck", "text": "正規表現の照合に時間がかかりすぎたため、途中で打ち切りました。"
                                "(a+)+ のような、繰り返しの中に繰り返しがある書き方を変えてください"})
            # nothing found: the ways to loosen the search are counted apart (see relax), once
            # the page has shown that nothing was found
            if capped:
                notices.append({"kind": "capped", "text": f"{'、'.join(capped)} は当たる節が多すぎるか、調べるのに時間が"
                                "かかりすぎるため、一部だけを調べました"})
            # said only when it matters: a one-letter term matches nearly everything, and a term
            # under three letters is searched without the index, which shows on a large one
            if not (regex or name):
                single = [t for t in terms if len(t) == 1]
                short = [t for t in terms if len(t) < 3]
                if single:
                    notices.append({"kind": "single", "text": f"{'、'.join(single)} のような 1 文字の語は、ほとんどの節に当たります"})
                elif short and time.monotonic() - started > SLOW_SHORT:
                    notices.append({"kind": "short", "text": f"{'、'.join(short)} のような 2 文字の語は索引を使わずに探すため"
                                    "遅くなります。3 文字以上の語を足すと速くなります"})
            hints = [n["text"] for n in notices]
            # each listed file's sections matched in all, for the list grouped by file: of every
            # match when the search counted them (not when a term had more than it looked at),
            # else of the listed hits only
            by_file = (again if narrowed else counted).get("by_file") or {}
            listed: dict[str, int] = {}
            for hit in kept:
                listed[hit["path"]] = listed.get(hit["path"], 0) + 1
            every_match = bool(by_file) and not name and not (again if narrowed else counted).get("at_least")
            file_counts = {p: max(by_file.get(p, 0), n) if every_match else n for p, n in listed.items()}
            return {
                "file_counts": file_counts, "file_counts_all": every_match,
                # every match is counted; the list holds the first SEARCH_POOL of them
                "hits": kept, "first": sum(1 for h in kept if h.get("first")),
                "total": len(kept) if narrowed else counted.get("sections", len(kept)),
                "files": len({h["path"] for h in kept}) if narrowed else counted.get("files", len({h["path"] for h in kept})),
                # the count is a lower bound: a term was in more sections than were looked at
                "pooled": not narrowed and counted.get("at_least", False),
                "terms": terms, "variants": variants, "exclude": exclude, "roots": [str(r) for r in roots],
                "missing": missing, "ms": round((time.monotonic() - started) * 1000), "limit": SEARCH_LIMIT,
                "facets": facets["counts"], "facet": chosen, "hints": hints, "notices": notices,
                "within": {"path": str(place["at"]), "file": place["file"], "trail": place["trail"],
                           "shown": "\\".join(t["name"] for t in place["trail"][0 if len(scoped) > 1 else 1:])} if place else None,
                "into": [] if place and place["file"] else self._into(index, roots, pool),
            }
        finally:
            index.close()

    @staticmethod
    def _within(index: Index, roots: list[Path], path: str) -> dict:
        """``path`` as a place inside the folders searched: a folder at any depth below one of
        them, or a file of the index. {at, file, trail}; a place outside them is refused. The
        trail names the folders from the searched one down to the place, each with its path."""
        key = path_key(Path(path))
        top = next((r for r in sorted(roots, key=lambda r: -len(path_key(r)))
                    if key == path_key(r) or key.startswith(prefix_of(path_key(r)))), None)
        if top is None:
            raise LookupError("この場所は、選んでいる範囲の中にありません")
        row = index.db.execute("SELECT path FROM files WHERE key = ?", (key,)).fetchone()
        at = Path(row["path"]) if row else Path(os.path.abspath(path))
        trail = [{"name": top.name or str(top), "path": str(top)}]
        below = str(at)[len(str(top).rstrip("\\/")):].strip("\\/")  # the key matched, whatever the case
        step = top
        for part in Path(below).parts if below else ():
            step = step / part
            trail.append({"name": part, "path": str(step)})
        return {"at": at, "file": row is not None, "trail": trail}

    def _into(self, index: Index, roots: list[Path], hits: list[dict]) -> list[dict]:
        """The folders right below the folders searched: [{path, name, count}], the ones with most
        of the listed hits first, then by name. Every folder that holds a file of the index is
        named, with or without a hit: a folder whose hits are past the ones listed can be chosen
        all the same."""
        tops = [(prefix_of(path_key(root)), root) for root in roots]
        found: dict[tuple[int, str], int] = {}
        names: dict[tuple[int, str], str] = {}
        for i, (prefix, _) in enumerate(tops):
            # asked of the index in one go: a folder of the index may hold a hundred thousand files
            for row in index.db.execute(
                "SELECT substr(key, :n + 1, instr(substr(key, :n + 1), :sep) - 1) AS child, min(path) AS sample"
                # a range of keys, which the index on them answers without reading every file's row
                " FROM files WHERE key >= :prefix AND key < :past AND instr(substr(key, :n + 1), :sep) > 0 GROUP BY child",
                {"n": len(prefix), "prefix": prefix, "past": prefix[:-1] + chr(ord(prefix[-1]) + 1), "sep": os.sep},
            ):
                found[i, row["child"]] = 0
                names[i, row["child"]] = row["sample"][len(prefix):].partition(os.sep)[0]  # as written, not folded
        for hit in hits:
            key = path_key(hit["path"])
            for i, (prefix, _) in enumerate(tops):
                first, sep, _ = key[len(prefix):].partition(os.sep) if key.startswith(prefix) else ("", "", "")
                if sep and (i, first) in found:
                    found[i, first] += 1
                    break
        listed = [{"path": str(tops[i][1] / names[i, first]),
                   "name": "\\".join(x for x in ((tops[i][1].name if len(tops) > 1 else ""), names[i, first]) if x),
                   "count": n} for (i, first), n in found.items()]
        return sorted(listed, key=lambda x: (-x["count"], x["name"].lower()))[:INTO_LISTED]

    def _narrowed(self, roots: list[Path], chosen: dict) -> tuple[list[Path], list[str] | None]:
        """The folders and formats to search again for the facets ``chosen``: a folder facet is
        the first folder under the one searched (named, with several, after that one too), a
        kind the folders the notes map gives it. These may hold more than the facet (the searched
        folder itself, for its files right in it): the hits are still checked against it."""
        exts = [chosen["ext"]] if chosen.get("ext") else None
        within = roots
        if chosen.get("folder"):
            within = [folder] if (folder := self._facet_folder(chosen["folder"], roots)) else roots
        elif chosen.get("kind"):
            kinds = [f for f, k in self._kind_folders() if k == chosen["kind"]]
            inside = [f for f in kinds if any(path_key(f).startswith(prefix_of(path_key(r))) for r in roots)]
            covered = [r for r in roots if any(path_key(r).startswith(prefix_of(path_key(f))) for f in kinds)]
            within = inside + covered or roots
        return within, exts

    @staticmethod
    def _facet_folder(value: str, roots: list[Path]) -> Path | None:
        """The folder a folder facet's value stands for (as ``_facets`` names it), None if none."""
        for root in roots:
            rest = value
            if len(roots) > 1:
                if value == root.name:
                    return root
                if not value.startswith(root.name + "\\"):
                    continue
                rest = value[len(root.name) + 1:]
            elif value == root.name and not (root / value).is_dir():
                return root
            if (root / rest).is_dir():
                return root / rest
        return None

    def _facets(self, hits: list[dict], roots: list[Path]) -> dict:
        """For each hit its kind in the notes map, its format and its folder (the first one under
        the searched folder), and how many hits each value has."""
        kinds = sorted(((prefix_of(path_key(f)), k) for f, k in self._kind_folders()), key=lambda x: -len(x[0]))
        tops = sorted(((prefix_of(path_key(r)), r) for r in roots), key=lambda x: -len(x[0]))
        of, counts = [], {"kind": {}, "ext": {}, "folder": {}}
        for hit in hits:
            key = path_key(Path(hit["path"]))
            f = {
                "kind": next((k for prefix, k in kinds if key.startswith(prefix)), ""),
                "ext": Path(hit["path"]).suffix.lower(),
                "folder": "",
            }
            for prefix, root in tops:
                if key.startswith(prefix):
                    rest = Path(hit["path"]).relative_to(root).parts
                    inner = rest[0] if len(rest) > 1 else ""
                    f["folder"] = "\\".join(x for x in ((root.name if len(roots) > 1 else ""), inner) if x) or root.name
                    break
            of.append(f)
            for k, v in f.items():
                if v:
                    counts[k][v] = counts[k].get(v, 0) + 1
        ordered = {k: sorted(({"value": v, "count": n} for v, n in c.items()), key=lambda x: -x["count"])
                   for k, c in counts.items()}
        return {"of": of, "counts": ordered}

    @bridge_method
    def preview(self, n: int) -> dict:
        """The hit's section with the two before and after it, for the pane beside the results."""
        from docwhere.rendition import SLIDE_EXTS, WORD_EXTS

        hit = self._hit(n)
        ext = Path(hit["path"]).suffix.lower()
        # whether the pane can show the page as a picture: a PDF's own, or an Office file's export
        pages = "pdf" if ext == ".pdf" and hit["anchor"].get("page") else "office" if ext in WORD_EXTS | SLIDE_EXTS else None
        if not hit["chunk_id"]:
            return {"path": hit["path"], "sections": [], "note": hit["snippet"], "pages": None}
        index = self._index()
        try:
            rows = index.chunk_with_neighbors(hit["chunk_id"], 2)
        finally:
            index.close()
        sections = []
        for r in rows:
            raw = r["body"][:20000].split("\n")
            shown = display_lines(raw)
            sections.append({"title": r["title"], "crumb": r["crumb"], "body": "\n".join(t for _, t in shown),
                             "current": r["id"] == hit["chunk_id"],
                             "hit": _shown_at(raw, shown, hit["anchor"].get("text")) if r["id"] == hit["chunk_id"] else None})
        return {"path": hit["path"], "sections": sections, "pages": pages}

    @bridge_method
    def page_image(self, n: int, convert: bool = False, scale: float = 1.0, page: int | None = None) -> dict:
        """The hit's page as a picture with the terms marked. A Word or PowerPoint file is drawn
        from its PDF export: one made before is used at once, a new one only with ``convert``
        (Office takes seconds), otherwise ``convert`` in the answer asks for it. ``scale`` is the
        screen's pixels to the page's (its scaling and the window's zoom), so the picture is sharp
        on a high-DPI screen; ``page`` another page of the same file, turned to in the pane."""
        hit = self._hit(n)
        ext = Path(hit["path"]).suffix.lower()
        if not Path(hit["path"]).is_file():
            return {"note": "ファイルが見つかりません（読み込んだ後に移動か削除されたようです）。本文は読み込んだときのものが見られます。"}
        try:
            scale = min(PREVIEW_MAX_SCALE, max(1.0, float(scale)))
        except (TypeError, ValueError):
            scale = 1.0
        if scale != scale:  # NaN
            scale = 1.0
        page = page if isinstance(page, int) and not isinstance(page, bool) and page > 0 else None
        self._page_asked += 1
        mine = self._page_asked
        with _PAGES:
            if mine != self._page_asked and not convert:
                return {"stale": True}  # the pane has moved on to another hit while this one waited
            return self._draw(hit, ext, bool(convert), scale, page)

    def _draw(self, hit: dict, ext: str, convert: bool, scale: float = 1.0, want: int | None = None) -> dict:
        import pymupdf

        from docwhere.rendition import SLIDE_EXTS
        from docwhere.viewer import _data_uri, _paged, render_page

        renditions = self._db.with_name("renditions")
        paged = _paged(hit, renditions, export=convert)  # Office runs in a worker process (see rendition)
        if not paged.get("pdf"):
            if ext != ".pdf" and not convert:
                return {"convert": True, "app": "PowerPoint" if ext in SLIDE_EXTS else "Word"}
            return {"note": "PDF に書き出せませんでした（Office がないか、ファイルが開けません）。本文に切り替えて見てください。"
                    if ext != ".pdf" else "この結果にはページの位置がありません。本文に切り替えて見てください。"}
        page = found = paged["anchor"]["page"]
        terms = list(dict.fromkeys([*self._results[0], *hit["terms"]]))
        try:
            with pymupdf.open(paged["pdf"]) as doc:
                pages = doc.page_count
                if want is not None and want <= pages:
                    page = want
                rect = doc[page - 1].rect
            # sharper on a high-DPI screen, but a drawing sheet stays a size that is sent at once
            side = PREVIEW_MAX_SIDE * min(scale, 1.5)
            dpi = max(1, int(min(PREVIEW_DPI * scale, side * 72 / max(rect.width, rect.height, 1))))
            image = render_page(paged["pdf"], page, terms, dpi, "jpeg")
        except (LookupError, RuntimeError, ValueError):  # the file changed since it was read, or will not open
            return {"note": "このページを描けませんでした（読み込んだ後にファイルが変わったようです）。本文に切り替えて見てください。"}
        return {"src": _data_uri(image), "page": page, "pages": pages, "hit_page": found, "exported": ext != ".pdf"}

    @bridge_method
    def map_unsaved(self, unsaved: bool) -> None:
        """Told by the page whenever the map gains or loses edits that are not saved."""
        self._map_unsaved = bool(unsaved)

    @bridge_method
    def preview_mode(self, mode: str | None = None) -> str:
        """How the search tab's pane shows a hit, "text" or "page"; with ``mode``, chosen from now on.
        Kept in the settings file: the window's own storage is wiped at every start."""
        if mode in PREVIEW_MODES:
            save_settings(self._db, search_preview=mode)
            return mode
        kept = load_settings(self._db).get("search_preview")
        return kept if kept in PREVIEW_MODES else PREVIEW_MODES[0]

    @bridge_method
    def result_order(self, order: str | None = None) -> str:
        """How the search tab lists hits, "file" (grouped by file) or "rank"; with ``order``,
        chosen from now on. Kept in the settings file, as the pane's choice is."""
        if order in RESULT_ORDERS:
            save_settings(self._db, search_order=order)
            return order
        kept = load_settings(self._db).get("search_order")
        return kept if kept in RESULT_ORDERS else RESULT_ORDERS[0]

    @bridge_method
    def zoom(self, step: int) -> float | None:
        """Ctrl+plus, Ctrl+minus and Ctrl+0: the window's zoom a step up or down (``step`` 1 or -1)
        or back to 100% (0), kept for the next start. Ctrl+wheel is the browser control's own;
        the window keeps what it does too (see run). None where the window has no zoom."""
        now = window_zoom(self._window)
        if now is None:
            return None
        step = step if isinstance(step, int) and not isinstance(step, bool) else 0
        done = window_zoom(self._window, next_zoom(now, max(-1, min(1, step))))
        if done is not None:
            save_settings(self._db, manage_zoom=round(done, 3))
        return done

    @bridge_method
    def export_csv(self) -> str | None:
        """Save the hits of the last search, every one in rank order, as a CSV file where the user
        chooses (UTF-8 with a BOM, so Excel reads the Japanese); its path, or None if cancelled."""
        import webview

        hits = self._results[1]
        if not hits:
            raise LookupError("保存する結果がありません。先に検索してください")
        if self._window is None:
            return None
        chosen = self._window.create_file_dialog(
            webview.FileDialog.SAVE, save_filename=f"{CSV_NAME}_{time.strftime('%Y%m%d_%H%M')}.csv",
            file_types=("CSV ファイル (*.csv)",))
        if not chosen:
            return None
        path = Path(chosen if isinstance(chosen, str) else chosen[0])
        if path.suffix.lower() != ".csv":
            path = path.with_name(path.name + ".csv")
        path.write_text(results_csv(self._query, hits), encoding="utf-8-sig", newline="")
        return str(path)

    # ---- a search that found nothing: the ways to loosen it, each with what it would find

    def _count_for(self, index: Index, query: dict, groups: list) -> tuple[int, bool] | None:
        """How many sections (files, searching by name) ``query`` finds, and whether that is a
        lower bound; None when it cannot be searched (no term, a place outside its scope, a
        pattern that does not compile). Only counted: no hit is kept to be opened."""
        from docwhere.search import PatternError, expand_variants, parse_query, search, search_names

        terms, exclude = parse_query(str(query.get("text") or "")[:500])
        if not terms:
            return None
        regex, name, every = bool(query.get("regex")), bool(query.get("name")), bool(query.get("all"))
        try:
            roots, _ = self._scope_roots(index, str(query.get("scope") or ""))
            if query.get("within"):
                roots = [self._within(index, roots, str(query["within"]))["at"]]
            chosen = query.get("facet") if isinstance(query.get("facet"), dict) else {}
            # a facet as the search narrows to it again: its folders and format (a kind's or a
            # folder's hits are not checked one by one here, so the count may be a little more)
            where, exts = self._narrowed(roots, chosen) if any(chosen.values()) else (roots, None)
            if not where:
                return 0, False
            if name:
                hits = search_names(index, where, terms, exts=exts, limit=SEARCH_POOL, exclude=exclude, regex=regex)
                return len(hits), len(hits) >= SEARCH_POOL
            variants = expand_variants(terms, groups) if query.get("variants") and not regex else []
            found: dict = {}
            search(index, where, terms + variants, require_all=every, exts=exts, limit=1, per_file=1,
                   exclude=exclude, regex=regex, found=found, groups=groups)
        except (LookupError, PatternError):
            return None
        return found.get("sections", 0), bool(found.get("at_least"))

    @staticmethod
    def _query_text(terms: list[str], exclude: list[str]) -> str:
        """Terms and words left out written back as they are typed (see search.parse_query)."""
        def quoted(t: str) -> str:
            return f'"{t}"' if any(c.isspace() for c in t) or t.startswith("-") else t
        return " ".join([*map(quoted, terms), *(f"-{quoted(x)}" for x in exclude)])

    @bridge_method
    def relax(self, query: dict) -> dict:
        """For a search that found nothing (``query`` as ``search`` takes it): the conditions
        that could be dropped, one at a time, each with how many it would find. {ways: [{label,
        apply, count, more}], cut}: ``apply`` holds the fields of the query to change, ``more``
        says the count is a lower bound, ``cut`` that some ways were not counted for time.
        The most likely first: the narrowing chosen, then the place, the scope, the switches,
        the words left out, each term (with more than one), searching names or text instead."""
        from docwhere.search import load_variant_groups, parse_query

        text = str(query.get("text") or "")[:500]
        terms, exclude = parse_query(text)
        if not terms:
            return {"ways": [], "cut": False}
        regex, name = bool(query.get("regex")), bool(query.get("name"))
        facet = query.get("facet") if isinstance(query.get("facet"), dict) else {}
        ways: list[tuple[str, dict]] = []
        names = {"kind": "種類", "ext": "形式", "folder": "フォルダ"}
        for key, value in facet.items():
            if value and key in names:
                ways.append((f"{names[key]}（{value}）の絞り込みを外す", {"facet": {**facet, key: ""}}))
        if query.get("within"):
            index = self._index()
            try:
                one_file = index.db.execute("SELECT 1 FROM files WHERE key = ?",
                                            (path_key(Path(str(query["within"]))),)).fetchone() is not None
            finally:
                index.close()
            ways.append(("ファイルの指定をやめる" if one_file else "場所の指定をやめる", {"within": ""}))
        if query.get("scope"):
            ways.append(("すべてのフォルダで探す", {"scope": "", "within": ""}))
        if query.get("all") and len(terms) > 1:
            ways.append(("「すべての語を含む」を外す", {"all": False}))
        if exclude:
            ways.append((f"除外（{'、'.join(exclude)}）を外す", {"text": self._query_text(terms, [])}))
        if len(terms) > 1:
            for term in terms[:4]:
                rest = [t for t in terms if t != term]
                ways.append((f"「{term}」を外す", {"text": self._query_text(rest, exclude)}))
        if not (regex or name) and not query.get("variants"):
            ways.append(("言い換えも探す", {"variants": True}))
        ways.append(("本文で探す", {"name": False}) if name else ("ファイル名で探す", {"name": True}))
        if regex:
            ways.append(("正規表現をやめる", {"regex": False}))

        groups = load_variant_groups(self._db.with_name(SYNONYMS_NAME))
        out, cut = [], False
        deadline = time.monotonic() + RELAX_SECONDS
        index = self._index()
        try:
            for label, change in ways[:RELAX_MAX]:
                if time.monotonic() > deadline:
                    cut = True
                    break
                counted = self._count_for(index, {**query, **change}, groups)
                if counted is not None:
                    out.append({"label": label, "apply": change, "count": counted[0], "more": counted[1]})
        finally:
            index.close()
        return {"ways": out, "cut": cut or len(ways) > RELAX_MAX}

    # ---- the search tab's recent searches: kept beside the index, the ones kept on top first

    @staticmethod
    def _history_entry(raw) -> dict | None:
        """``raw`` as a history entry, every field checked; None for anything else."""
        if not isinstance(raw, dict):
            return None
        entry = {k: " ".join(str(raw.get(k) or "").split())[:n] if k == "text" else str(raw.get(k) or "")[:n]
                 for k, n in _HISTORY_TEXT.items()}
        if not entry["text"]:
            return None
        entry.update({k: bool(raw.get(k)) for k in _HISTORY_SWITCHES})
        facet = raw.get("facet") if isinstance(raw.get("facet"), dict) else {}
        entry["facet"] = {k: str(facet.get(k) or "")[:200] for k in ("kind", "ext", "folder")}
        try:
            entry["at"] = float(raw.get("at") or 0)
        except (TypeError, ValueError):
            entry["at"] = 0.0
        entry["id"] = str(raw.get("id") or "")[:40]
        return entry

    @staticmethod
    def _same_search(a: dict, b: dict, but: tuple = ()) -> bool:
        keys = ("text", "scope", "within", "all", "name", "regex", "variants", "facet")
        return all(a[k] == b[k] for k in keys if k not in but)

    def _history(self) -> list[dict]:
        try:
            data = json.loads(self._db.with_name(HISTORY_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = data.get("items") if isinstance(data, dict) else None
        entries = [e for e in map(self._history_entry, items if isinstance(items, list) else []) if e and e["id"]]
        return entries[:MAX_HISTORY]

    def _keep_history(self, items: list[dict]) -> dict:
        # newest first; the ones kept on top are listed first, and never pushed out by new ones
        pinned = [e for e in items if e["pinned"]][:MAX_HISTORY]
        rest = sorted((e for e in items if not e["pinned"]), key=lambda e: -e["at"])[: MAX_HISTORY - len(pinned)]
        items = pinned + rest
        path = self._db.with_name(HISTORY_NAME)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "items": items}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return {"items": items}

    @bridge_method
    def history(self) -> dict:
        items = self._history()
        return {"items": [e for e in items if e["pinned"]] + sorted((e for e in items if not e["pinned"]), key=lambda e: -e["at"])}

    @bridge_method
    def remember_search(self, entry: dict) -> dict:
        """Keep a search done in the tab (its words, scope, place, switches and narrowing). The
        same search again moves to the top; one typed on from the newest within HISTORY_MERGE
        seconds (タイム, then タイムアウト) takes its place, so the words typed on the way are not kept."""
        import uuid

        new = self._history_entry({**(entry if isinstance(entry, dict) else {}), "pinned": False})
        with self._history_lock:
            items = self._history()
            if new is None:
                return self.history()
            new["at"] = time.time()
            same = next((e for e in items if self._same_search(e, new)), None)
            if same is not None:
                items.remove(same)
                new.update(id=same["id"], pinned=same["pinned"])
            else:
                new["id"] = uuid.uuid4().hex[:12]
                newest = next((e for e in sorted(items, key=lambda e: -e["at"]) if not e["pinned"]), None)
                if (newest is not None and new["at"] - newest["at"] < HISTORY_MERGE
                        and self._same_search(newest, new, but=("text",))
                        and (new["text"].startswith(newest["text"]) or newest["text"].startswith(new["text"]))):
                    items.remove(newest)
            self._keep_history([new, *items])
        return self.history()

    @bridge_method
    def pin_search(self, entry_id: str, pinned: bool) -> dict:
        """Keep a search on top of the list (or no longer)."""
        with self._history_lock:
            items = self._history()
            for e in items:
                if e["id"] == entry_id:
                    e["pinned"] = bool(pinned)
            self._keep_history(items)
        return self.history()

    @bridge_method
    def forget_search(self, entry_id: str) -> dict:
        with self._history_lock:
            self._keep_history([e for e in self._history() if e["id"] != entry_id])
        return self.history()

    @bridge_method
    def copy(self, text: str) -> bool:
        """Put ``text`` (a citation, a path, or the investigation list's citations) on the clipboard."""
        import win32clipboard

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(str(text)[:20000], win32clipboard.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
        return True

    @bridge_method
    def open_synonyms(self) -> str:
        """Open the user's wordings file (created with an explanation first) in its application."""
        path = self._db.with_name(SYNONYMS_NAME)
        if not path.exists():
            path.write_text(
                "# 同じものを指す言い方を 1 行に 1 組、カンマで区切って書きます。検索タブの「言い換えも探す」で一緒に探します。\n"
                "# 例: 帳票,レポート,出力物\n",
                encoding="utf-8-sig",
            )
        os.startfile(str(path))  # the file beside the index, nothing the page names
        return str(path)

    def _hit(self, n: int) -> dict:
        hits = self._results[1]
        if not isinstance(n, int) or not 1 <= n <= len(hits):
            raise LookupError("もう一度検索してください")
        return hits[n - 1]

    @bridge_method
    def open_hits(self, numbers: list, title: str = "") -> str:
        """Show hits of the last search here in the viewer, with their evidence framed."""
        from types import SimpleNamespace

        from docwhere.present import show_page
        from docwhere.viewer import build_html

        hits = [h for h in (self._hit(n) for n in numbers[:SEARCH_LIMIT]) if h["chunk_id"]]
        if not hits:
            raise LookupError("ファイル名で見つけたものは、ファイルを開いて見てください")
        terms = self._results[0]
        title = str(title)[:200] or " ".join(terms)
        options = SimpleNamespace(pages=0, quote=[], answer="", title=title, browser=False, steps=None)
        index = self._index()
        try:
            with _PAGES:  # the page draws PDF pages too, and may export Word or PowerPoint files
                return show_page(
                index.path,
                    lambda in_window: build_html(index, terms, hits, 1, 0, [], "", title, cut_excerpts=not in_window),
                    title, options, True,
                )
        finally:
            index.close()

    # ---- collected hits: kept across searches and window starts, shown together on one page

    def _collected(self) -> list[dict]:
        try:
            data = json.loads(self._db.with_name(COLLECTED_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = data.get("items") if isinstance(data, dict) else None
        return [i for i in items if isinstance(i, dict) and isinstance(i.get("chunk_id"), int)] if isinstance(items, list) else []

    def _keep_collected(self, items: list[dict]) -> None:
        path = self._db.with_name(COLLECTED_NAME)
        tmp = path.with_suffix(".tmp")
        # a list of one group for now; named groups would be more entries of "groups"
        tmp.write_text(json.dumps({"version": 1, "items": items}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _collected_summary(items: list[dict]) -> dict:
        return {"count": len(items), "ids": [i["chunk_id"] for i in items],
                "items": [{k: i.get(k) for k in ("chunk_id", "path", "crumb", "title", "location", "query")} for i in items]}

    @bridge_method
    def link(self, n: int) -> str:
        """The search tab's hit ``n`` as a Markdown link that opens the reading view at its line
        (a docwhere:// link; see links.link_for)."""
        from docwhere.links import link_for

        hit = self._hit(int(n))
        if not hit.get("chunk_id"):
            raise LookupError("ファイル名で見つけたものにはリンクを作れません")
        anchor = hit.get("anchor") or {}
        heading = hit.get("crumb") or hit.get("title") or ""
        url = link_for(hit["path"], anchor, anchor.get("text") or "", heading=heading or None, terms=hit.get("terms") or ())
        label = f"{Path(hit['path']).name} {hit.get('location') or ''}".strip()
        label = "".join("\\" + c if c in "[]\\" else c for c in label)
        return f"[{label}]({url})"

    @bridge_method
    def collected(self) -> dict:
        return self._collected_summary(self._collected())

    @bridge_method
    def collect(self, n: int) -> dict:
        """Add the search tab's hit ``n`` to the collected hits, with the words it was found by."""
        hit = self._hit(int(n))
        if not hit.get("chunk_id"):
            raise LookupError("ファイル名で見つけたものはリストに入れられません。ファイルを開いて見てください")
        items = self._collected()
        if all(i["chunk_id"] != hit["chunk_id"] for i in items):
            if len(items) >= MAX_COLLECTED:
                raise ValueError(f"調査リストに入れられるのは {MAX_COLLECTED} 件までです。見終わったものを外してください")
            items.append({**{k: v for k, v in hit.items() if k != "n"}, "query": self._query})
            self._keep_collected(items)
        return self._collected_summary(items)

    @bridge_method
    def uncollect(self, chunk_id: int) -> dict:
        items = [i for i in self._collected() if i["chunk_id"] != chunk_id]
        self._keep_collected(items)
        return self._collected_summary(items)

    @bridge_method
    def clear_collected(self) -> dict:
        self._keep_collected([])
        return self._collected_summary([])

    @bridge_method
    def open_collected(self, title: str = "") -> str:
        """Show the collected hits on one reading page named ``title``, kept in the history of
        questions. Each is shown only as it is in the index now: the file is taken from the index,
        and a section no longer there is left out."""
        from types import SimpleNamespace

        from docwhere.present import show_page
        from docwhere.viewer import build_html

        index = self._index()
        try:
            hits = []
            for item in self._collected():
                row = index.db.execute("SELECT f.path FROM chunks c JOIN files f ON f.id = c.file_id WHERE c.id = ?",
                                       (item["chunk_id"],)).fetchone()
                if row is None:
                    continue
                hits.append({**item, "path": row["path"], "n": len(hits) + 1,
                             "terms": [str(t) for t in item.get("terms") or []],
                             "anchor": item.get("anchor") if isinstance(item.get("anchor"), dict) else {}})
            if not hits:
                raise LookupError("調査リストの箇所が、今のインデックスにありません。検索し直して入れ直してください")
            terms = list(dict.fromkeys(t for h in hits for t in h["terms"]))
            title = str(title).strip()[:200] or "調査リスト"
            options = SimpleNamespace(pages=0, quote=[], answer="", title=title, browser=False, steps=None)
            with _PAGES:  # the page draws PDF pages too, and may export Word or PowerPoint files
                return show_page(
                    index.path,
                    lambda in_window: build_html(index, terms, hits, 1, 0, [], "", title, cut_excerpts=not in_window),
                    title, options, True,
                )
        finally:
            index.close()

    @bridge_method
    def open_file(self, n: int, more: int | None = None) -> str:
        """Open a hit's file in its application at the spot (page, sheet and cell, heading); with
        ``more``, at that one of the section's other pages folded into the hit."""
        import pythoncom

        from docwhere.opener import open_at
        from docwhere.window import pdf_app

        hit = self._hit(n)
        anchor = hit["anchor"]
        if more is not None:
            places = hit.get("more_in_section") or []
            if not isinstance(more, int) or not 0 <= more < len(places):
                raise LookupError("もう一度検索してください")
            anchor = places[more]["anchor"]
        pythoncom.CoInitialize()  # each bridge call runs on a thread of its own; Office is reached through COM
        try:
            return open_at(hit["path"], anchor, pdf_app(self._db))
        finally:
            pythoncom.CoUninitialize()

    # ---- settings: the reading window's own, kept in the same file and checked the same way

    @bridge_method
    def settings(self) -> dict:
        from docwhere.window import settings_values

        return settings_values(self._db)

    @bridge_method
    def preset(self, program: str) -> str:
        from docwhere.window import preset_args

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
        from docwhere import window as viewer_window

        viewer_window.save_settings_values(self._db, values)
        viewer_window._set_window_title(self._title())
        return viewer_window.settings_values(self._db)

    @bridge_method
    def try_pdf(self, program: str, args: str, n: int) -> str:
        """Open the search tab's hit ``n``, a PDF, at its page with the program being set up."""
        from docwhere.window import try_pdf_app

        hit = self._hit(int(n))
        if Path(hit["path"]).suffix.lower() != ".pdf":
            raise ValueError("検索タブで PDF が見つかる検索をすると、その 1 件目で試せます")
        return try_pdf_app(hit["path"], int((hit.get("anchor") or {}).get("page") or 1), program, args)

    @bridge_method
    def doc_check(self, start: bool = False) -> dict:
        """Whether this PC's .doc and .ppt files read without Office as Word and PowerPoint read
        them (what ``docwhere doc-check`` tells), checked on the window's own thread: started
        when ``start`` and none is under way, and in any case how far it went."""
        with self._doc_lock:
            job = self._doc_job
            if start and not job.get("running"):
                job = self._doc_job = {"running": True, "done": 0, "total": 0, "found": 0, "result": None, "error": None}
                self._doc_thread = threading.Thread(target=self._run_doc_check, args=(job,), daemon=True)
                self._doc_thread.start()
            return dict(job)

    def _run_doc_check(self, job: dict) -> None:
        from docwhere import doccheck
        from docwhere.index import MAX_FILE_BYTES

        try:
            index = self._index()
            try:
                rows = index.db.execute("SELECT path FROM files WHERE key LIKE '%.doc' OR key LIKE '%.ppt'").fetchall()
            finally:
                index.close()
            found = sorted({Path(r["path"]) for r in rows
                            if Path(r["path"]).is_file() and doccheck._size(Path(r["path"])) <= MAX_FILE_BYTES})
            if not found:
                raise LookupError("インデックスに .doc・.ppt のファイルがありません")
            picked = doccheck.sample(found, doccheck.DEFAULT_SAMPLE)
            with self._doc_lock:
                job.update(found=len(found), total=len(picked))

            def progress(done: int, total: int) -> None:
                with self._doc_lock:
                    job.update(done=done, total=total)

            report = doccheck.check(picked, len(found), progress)
            with self._doc_lock:
                job["result"] = report.as_dict()
        except Exception as e:  # noqa: BLE001 - said in the dialog, which waits for an answer
            logging.getLogger("docwhere.window").exception("checking .doc and .ppt files failed")
            with self._doc_lock:
                job["error"] = str(e) if isinstance(e, LookupError) else f"確かめられませんでした（{type(e).__name__}: {e}）"
        finally:
            with self._doc_lock:
                job["running"] = False

    # ---- the notes map

    def _describe(self, index: Index, path: str, wikis: set[str]) -> dict:
        """What a map row's path points at, for the mark beside it."""
        text = str(path).strip()
        if not text:
            return {"kind": "empty"}
        if text.lower().startswith("wiki:"):
            return {"kind": "wiki", "known": text[5:].split("/")[0] in wikis}
        target = Path(text)
        if not target.is_absolute():
            return {"kind": "relative"}
        try:
            kind = "folder" if target.is_dir() else "file" if target.is_file() else "missing"
        except OSError:
            kind = "missing"
        if kind == "missing":
            return {"kind": kind}
        key = path_key(target)
        indexed = any(key == k or key.startswith(prefix_of(k)) for k in (path_key(Path(p)) for p in index.root_paths()))
        return {"kind": kind, "indexed": indexed}

    def _wikis(self) -> list[dict]:
        from docwhere.wiki.registry import wikis

        return wikis(self._db)

    def _in_map(self, path: str) -> Path:
        """``path`` as a path written in the map; anything else is refused."""
        wanted = path_key(Path(str(path)))
        for item in notes.load(self._db)["items"]:
            cell = (item.get("cells") or {}).get("path", "").strip()
            if cell and not cell.lower().startswith("wiki:") and Path(cell).is_absolute() and path_key(Path(cell)) == wanted:
                return Path(cell)
        raise LookupError("地図にない場所です")

    @bridge_method
    def notes(self) -> dict:
        data = notes.load(self._db)
        wikis = self._wikis()
        names = {w["name"] for w in wikis}
        index = self._index()
        try:
            for item in data["items"]:
                if "cells" in item:
                    item["status"] = self._describe(index, item["cells"].get("path", ""), names)
            data["roots"] = index.root_paths()
        finally:
            index.close()
        data["wikis"] = [f"wiki:{w['name']}" for w in wikis] + [f"wiki:{w['name']}/{s}" for w in wikis for s in w.get("spaces") or []]
        return data

    @bridge_method
    def describe(self, path: str) -> dict:
        index = self._index()
        try:
            return self._describe(index, str(path)[: notes.MAX_CELL], {w["name"] for w in self._wikis()})
        finally:
            index.close()

    @bridge_method
    def save_notes(self, items: list, version: str | None, overwrite: bool = False) -> dict:
        """Write the map as the page has it, if the file is still as it was loaded; with
        ``overwrite`` (the user chose to keep their edits over a change made elsewhere) in any case."""
        if overwrite:
            version = notes.version_of(notes.notes_path(self._db))
        try:
            notes.save(self._db, items, version)
        except notes.Changed:
            raise RuntimeError("地図のファイルがほかで変更されています。読み込み直してから編集してください") from None
        except PermissionError:
            raise RuntimeError("地図のファイルを Excel などで開いているため保存できません。閉じてから保存してください") from None
        return self.notes()

    @bridge_method
    def pick(self, kind: str) -> str | None:
        """A folder (``kind`` "folder") or file chosen in a dialog, for a map row; nothing is read."""
        import webview

        dialog = webview.FileDialog.FOLDER if kind == "folder" else webview.FileDialog.OPEN
        chosen = self._window.create_file_dialog(dialog)
        return str(Path(chosen[0]).resolve()) if chosen else None

    @bridge_method
    def open_notes(self) -> str:
        """Open the map in its default application (usually Excel), creating it if missing."""
        path = notes.notes_path(self._db)
        if not path.exists():
            notes.save(self._db, [], None)
        os.startfile(str(path))  # the map beside the index, nothing the page names
        return str(path)

    @bridge_method
    def reveal_note(self, path: str) -> str:
        target = self._in_map(path)
        if target.is_dir():
            os.startfile(str(target))  # a folder written in the map, checked above
            return "フォルダを開きました"
        if target.is_file():
            return show_in_folder(target)  # a file written in the map, checked above
        raise FileNotFoundError("見つかりません")

    @bridge_method
    def index_note(self, path: str) -> dict:
        """Start reading a folder written in the map, so searches find what is in it."""
        target = self._in_map(path)
        if not target.is_dir():
            raise NotADirectoryError("フォルダではありません")
        index = self._index()
        try:
            background.request(index, target.resolve())
            index.keep(target)
            return {"queued": str(target)}
        finally:
            index.close()


# ---- the window process ----------------------------------------------------------------------


def run(db: Path, tab: str = "folders", query: dict | None = None) -> None:
    """The manager window process: show the page and come to the front when asked again.
    ``query`` is a search to type in and run once the page shows (see open_manager)."""
    import pywintypes
    import webview

    from docwhere import window as viewer_window

    if not private(db.parent):
        return
    page = write_page(db).resolve()
    try:
        listener = Listener(viewer_window.pipe_address(db, KIND), family="AF_PIPE", authkey=viewer_window.pipe_key(db))
    except OSError:
        viewer_window.send(db, {"show": True}, KIND)  # another manager took the pipe first
        return
    viewer_window.setup_log(db)  # bridge errors and slow calls go to window.log, as the viewer's do
    log = logging.getLogger("docwhere.window")  # the viewer's log: one window.log for both
    log.info("index window started")
    win32_errors = (OSError, pywintypes.error)

    saved = load_settings(db).get("manage_window")
    saved = saved if isinstance(saved, dict) else {}
    geometry = viewer_window.usable_geometry(saved)
    exact = viewer_window.saved_rect(saved) is not None  # see viewer_window.restore_placement
    api = ManageApi(db)
    api._tab = tab if tab in TAB_TITLES else "folders"
    appid.identify()  # on the taskbar as docwhere, under the shortcut's icon, not as Python
    win = webview.create_window(
        f"{viewer_window.title(db)} - {TAB_TITLES.get(tab, TAB_TITLES['folders'])}", url=page.as_uri() + (f"#{tab}" if tab in TABS[1:] else ""), js_api=api,
        width=geometry.get("width", DEFAULT_SIZE[0]), height=geometry.get("height", DEFAULT_SIZE[1]),
        x=geometry.get("x"), y=geometry.get("y"), maximized=bool(geometry.get("maximized")) and not exact,
        min_size=(720, 520), text_select=True,
    )
    api._window = win
    asked = [search] if (search := _search_request(query)) else []  # run once, on the first page shown
    zoom_kept: list[bool] = []

    def distrust() -> None:
        api._trusted = False

    def keep_zoom(sender, _args) -> None:  # Ctrl+wheel, on the window's own thread
        try:
            save_settings(db, manage_zoom=round(float(sender.ZoomFactor), 3))
        except (OSError, ValueError):
            log.exception("keeping the index window's zoom failed")

    def zoom_as_left() -> None:
        """The zoom the window was left at, and from now on every change kept (once per window)."""
        form = getattr(win, "native", None)
        control = getattr(form, "webview", None)
        if control is None or zoom_kept:
            return
        zoom_kept.append(True)
        start = saved_zoom(db)

        def hook():
            if abs(start - 1.0) > 0.001:
                control.ZoomFactor = start
            control.ZoomFactorChanged += keep_zoom

        try:
            _on_ui(form, hook)
        except Exception:  # noqa: BLE001  (the .NET side's errors: the window works without it)
            log.exception("restoring the index window's zoom failed")

    def dropped(event) -> None:
        # pywebview runs this on a thread of its own: a drop is added as a folder chosen in the dialog
        if not api._trusted:
            return
        try:
            out = api._dropped(dropped_paths(event))
        except Exception:  # noqa: BLE001 - logged; the page shows nothing for a drop that failed here
            log.exception("adding dropped folders failed")
            return
        if out:
            win.evaluate_js(f"window.__docwhereDropped && window.__docwhereDropped({json.dumps(out, ensure_ascii=False)})")

    def follow_drops() -> None:
        # only pywebview's own DOM events carry the dropped files' full paths; without them
        # (an older pywebview) the page still takes the drop and says to use フォルダを追加
        try:
            from webview.dom import DOMEventHandler

            win.dom.document.events.drop += DOMEventHandler(dropped, prevent_default=True)
        except Exception:  # noqa: BLE001
            log.warning("dropping folders on the window is not available here", exc_info=True)

    def inject() -> None:
        url = urlparse(win.get_current_url() or "")
        shown = Path(url2pathname(url.path)).resolve() if url.scheme == "file" else None
        if shown == page and viewer_window.page_signed(db, shown):
            api._trusted = True
            win.evaluate_js(MANAGE_JS)
            if asked:
                win.evaluate_js(_search_script(asked.pop()))
            zoom_as_left()
            if hasattr(win, "dom"):
                follow_drops()

    def remember() -> None:
        try:
            if (hwnd := viewer_window.own_window()) is not None:
                save_settings(db, manage_window=viewer_window.placement(hwnd))
        except win32_errors:
            log.exception("saving the index window's placement failed")

    closing = threading.Event()

    def on_closing():
        # one handler: every handler of the event runs even after one refuses, and the pipe must
        # go on being served when the window stays open
        if not may_close(api, lambda: ask_discard(viewer_window.own_window())):
            return False
        remember()
        closing.set()
        return None

    def serve() -> None:
        while not closing.is_set():
            try:
                conn = listener.accept()
            except (OSError, EOFError, AuthenticationError):
                if closing.is_set():
                    return
                log.exception("accepting a request for the index window failed")  # e.g. a caller without the key
                time.sleep(0.2)
                continue
            message = {}
            try:
                message = viewer_window.unpack(conn.recv_bytes(viewer_window.MAX_MESSAGE))
                conn.send_bytes(b"ok")
            except (OSError, EOFError, ValueError):
                log.exception("answering a request for the index window failed")
            finally:
                conn.close()
            search = _search_request(message.get("search"))
            if search and api._trusted:
                win.evaluate_js(_search_script(search))  # shows the search tab, with the words searched
            elif message.get("tab") in TABS and api._trusted:
                win.evaluate_js(f"window.__docwhereTab && window.__docwhereTab({message['tab']!r})")
            try:
                viewer_window.bring_to_front(False)
            except win32_errors:
                log.exception("raising the index window failed")

    win.events.before_load += distrust
    win.events.loaded += inject
    if exact:
        win.events.shown += lambda: viewer_window.restore_placement(saved)
    win.events.shown += lambda: viewer_window.bring_to_front(False)
    win.events.closing += on_closing
    threading.Thread(target=serve, daemon=True).start()
    try:
        webview.start(private_mode=True, gui="edgechromium", storage_path=str(viewer_window.fresh_storage(db, STORAGE)),
                      icon=str(appid.ICON))
    finally:
        closing.set()
        listener.close()


def may_close(api: ManageApi, ask) -> bool:
    """Whether the window may close: always, unless the map has edits that are not saved and
    ``ask()`` (does the user want them thrown away?) says no."""
    return not api._map_unsaved or bool(ask())


def ask_discard(hwnd: int | None) -> bool:
    """A yes/no box over the window; "no" is the default, so Enter keeps the edits. The plain
    Windows box: it may be shown from the thread the window is closing on."""
    import ctypes

    MB_YESNO, MB_ICONWARNING, MB_DEFBUTTON2, IDYES = 0x4, 0x30, 0x100, 6
    answer = ctypes.windll.user32.MessageBoxW(
        hwnd or 0, "地図に保存していない変更があります。\n保存せずに閉じますか？", "docwhere",
        MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2)
    return answer == IDYES


# ---- the page --------------------------------------------------------------------------------

# The folders tab says it is loading until the script, injected by the window, fills it in.
BODY = """<div class="wrap" id="app">
<div class="topbar">
<nav class="tabs" id="tabs" role="tablist" aria-label="表示するもの" hidden>
  <button type="button" role="tab" id="tab-folders" aria-controls="panel-folders" aria-selected="true" data-tab="folders">フォルダ</button>
  <button type="button" role="tab" id="tab-map" aria-controls="panel-map" aria-selected="false" data-tab="map" tabindex="-1" title="資料の地図: どのフォルダに何の資料があるかを書いた表（notes.csv）。AI はこれを見て探す場所を選びます">地図</button>
  <button type="button" role="tab" id="tab-search" aria-controls="panel-search" aria-selected="false" data-tab="search" tabindex="-1">検索</button>
</nav>
<button type="button" class="link" id="settings-open" data-act="settings" hidden title="PDF を開くアプリ、ウィンドウの名前、読み取り画面の開き方">設定</button>
</div>
<p class="sr" id="reading-live" aria-live="polite"></p>
<div id="panel-folders" role="tabpanel" aria-labelledby="tab-folders">
<header class="head">
  <div class="head-text">
    <h1>フォルダ</h1>
    <p class="summary" id="summary">読み込んでいます…</p>
    <p class="aside">検索用に、文書の文字を読み込んでこの PC のインデックスに保存します。元のファイルは変更しません。</p>
    <p class="checked" id="checked" hidden><span id="checked-text"></span><button type="button" class="link" data-act="recheck">再確認</button></p>
  </div>
  <div class="head-actions" id="head-actions" hidden>
    <button type="button" class="btn" data-act="add">フォルダを追加</button>
    <button type="button" class="btn primary" data-act="update-all" hidden>変更のあるフォルダを更新</button>
  </div>
</header>
<section class="costs" id="costs" hidden></section>
<p class="search-note error" id="disk-low" role="status" hidden></p>
<section class="band" id="band" hidden aria-label="読み込みの進み具合"></section>
<div class="filter" id="filter-box" hidden>
  <input type="search" id="filter" placeholder="フォルダを絞り込む（名前やパスの一部。/ で移動）" autocomplete="off" spellcheck="false"
    aria-label="フォルダを絞り込む" aria-controls="folders">
  <span class="filter-count" id="filter-count" aria-live="polite"></span>
</div>
<ul class="folders" id="folders"></ul>
<p class="no-match" id="no-match" hidden></p>
<div class="empty" id="empty" hidden>
  <p class="empty-title">検索するフォルダがまだありません</p>
  <p>フォルダを追加すると、すぐに更新を始めます。終わる前でも、読み込めた分から検索できます。</p>
  <button type="button" class="btn primary" data-act="add">フォルダを追加</button>
</div>
</div>
<div id="panel-map" role="tabpanel" aria-labelledby="tab-map" hidden>
<header class="head">
  <div class="head-text">
    <h1>資料の地図</h1>
    <p class="summary" id="map-summary">読み込んでいます…</p>
    <p class="aside">どのフォルダに何の資料があるかを書いた表（notes.csv）です。AI が探す場所を選ぶ手がかりにし、検索タブでは種類で範囲を選べます。</p>
    <p class="aside">任意です。書かなくても、フォルダのタブにあるフォルダはすべて検索できます。</p>
  </div>
  <div class="head-actions">
    <button type="button" class="btn" data-act="map-excel">Excel で開く</button>
    <button type="button" class="btn primary" data-act="map-add" disabled>行を追加</button>
  </div>
</header>
<div class="no-match map-failed" id="map-failed" role="alert" hidden>
  <p class="empty-title">地図を読み込めませんでした</p>
  <p id="map-failed-text"></p>
  <button type="button" class="btn primary" data-act="map-retry">再試行</button>
</div>
<p class="sr" id="map-live" aria-live="polite"></p>
<div class="filter" id="map-filter-box" hidden>
  <input type="search" id="map-filter" placeholder="地図を絞り込む（場所・種類・メモ。/ で移動）" autocomplete="off" spellcheck="false"
    aria-label="地図を絞り込む" aria-controls="map-rows">
  <span class="filter-count" id="map-filter-count" aria-live="polite"></span>
</div>
<div class="map-wrap" id="map-wrap" hidden>
<table class="map">
<colgroup><col class="c-path"><col class="c-section"><col class="c-kind"><col class="c-note"><col class="c-ops"></colgroup>
<thead><tr><th scope="col">場所</th><th scope="col">見出し・位置</th><th scope="col">種類</th><th scope="col">メモ</th><th scope="col"><span class="sr">操作</span></th></tr></thead>
<tbody id="map-rows"></tbody>
</table>
</div>
<p class="no-match" id="map-no-match" hidden></p>
<div class="empty" id="map-empty" hidden>
  <p class="empty-title">地図はまだありません</p>
  <p>どの種類の資料がどのフォルダにあるかを書いておくと、検索するフォルダを選ぶのに使われます。AI に「地図作って」と頼むと下書きを作ります。</p>
  <button type="button" class="btn primary" data-act="map-add" disabled>行を追加</button>
</div>
<p class="hint map-hint" id="map-hint" hidden>場所はフォルダかファイルの絶対パス、または wiki:名前。ファイルの行には見出しやページ（3.2、p.12、slide 4、Sheet!D5）を書けます。# で始まる行はメモとして残ります。行の中で Alt+↑ Alt+↓ を押すと、行を上下に動かせます。</p>
<datalist id="map-paths"></datalist><datalist id="map-kinds"></datalist>
<div class="unsaved" id="map-unsaved" role="status" hidden>
  <span>保存していない変更があります</span>
  <button type="button" class="btn" data-act="map-revert">変更を取り消す</button>
  <button type="button" class="btn primary" data-act="map-save">保存（Ctrl+S）</button>
</div>
</div>
<div id="panel-search" role="tabpanel" aria-labelledby="tab-search" hidden>
<header class="head search-head">
  <div class="head-text">
    <h1>検索</h1>
    <p class="summary">インデックスにある資料を、AI と同じしくみで探します。</p>
  </div>
</header>
<div class="search-bar" id="search-bar-box">
  <span class="q-box">
    <input type="search" id="q" placeholder="探す語（↓ で最近の検索）" autocomplete="off"
      title="空白で区切ると、どれかを含む節が出ます。-旧版 で除外、&quot;…&quot; でひと続きの語句"
      spellcheck="false" role="combobox" aria-label="探す語" aria-controls="results" aria-expanded="false" aria-autocomplete="list">
    <button type="button" class="q-history" id="history-open" title="最近の検索（Ctrl+H）" aria-label="最近の検索"
      aria-controls="history-list" aria-expanded="false"><svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"
      focusable="false"><path d="M2.6 8a5.4 5.4 0 1 0 1.6-3.8M2.4 2.6v2.6H5M8 4.8V8l2.2 1.5"/></svg></button>
    <ul class="place-list history-list" id="history-list" role="listbox" aria-label="最近の検索" hidden></ul>
  </span>
  <select id="scope" aria-label="範囲（探すインデックスのフォルダか、地図の種類）"
    title="範囲: どのフォルダ（インデックスに入れたフォルダか、地図の種類）を探すか"><option value="">範囲: すべてのフォルダ</option></select>
  <span class="place-box" title="場所: 範囲の中の、探すフォルダか 1 つのファイル。空なら範囲の全体を探します">
    <span class="place-root" id="place-root" hidden></span>
    <input type="search" id="place" placeholder="場所: 範囲の中のフォルダ・ファイル" autocomplete="off" spellcheck="false"
      role="combobox" aria-label="範囲の中で探す場所を、フォルダやファイルの名前の一部で選ぶ" aria-controls="place-list" aria-expanded="false"
      aria-autocomplete="list">
    <ul class="place-list" id="place-list" role="listbox" aria-label="場所の候補" hidden></ul>
  </span>
</div>
<div class="conds" id="conds" role="group" aria-label="いま効いている条件" hidden></div>
<div class="search-opts">
  <label id="variants-label" title="サーバ／サーバー、ログイン／ログオンのような言い方の違いも一緒に探します"><input type="checkbox" id="opt-variants" checked aria-describedby="variants-off">言い換えも探す</label>
  <span class="opt-off" id="variants-off" hidden>（正規表現・ファイル名では使いません）</span>
  <label title="すべての語を含む節だけを出します"><input type="checkbox" id="opt-all">すべての語を含む</label>
  <button type="button" class="link" data-act="synonyms" title="自分の言い換え（帳票／レポートなど）を書き足します">言い換えを編集</button>
  <button type="button" class="link" id="more-opts-toggle" aria-expanded="false" aria-controls="more-opts">詳細条件</button>
  <span class="more-opts" id="more-opts" hidden>
    <label title="本文ではなく、ファイルの名前で探します"><input type="checkbox" id="opt-name">ファイル名で探す</label>
    <label title="E&#92;d{4} のような形で探します（例: エラーコード）"><input type="checkbox" id="opt-regex">正規表現</label>
  </span>
  <span class="seg-group" id="order" role="group" aria-label="結果の並べ方">
    <button type="button" class="seg" data-order="file" aria-pressed="true" title="同じファイルの当たりをまとめます。← → でたたむ・開く">ファイルごと</button><button type="button" class="seg" data-order="rank" aria-pressed="false" title="当たりのよい順に、ファイルを問わず並べます">当たり順</button>
  </span>
  <button type="button" class="link" id="keys-open" aria-expanded="false" aria-controls="keys" title="キー操作の一覧（? または Ctrl+/）">キー</button>
  <span class="search-meta" id="search-meta"></span>
  <span class="sr" id="search-live" aria-live="polite"></span>
</div>
<div class="keys-pop" id="keys" role="dialog" aria-label="キー操作" hidden>
  <table>
    <tr><th>↑ ↓、PageUp PageDown</th><td>結果を選ぶ（Home End は入力欄の外で）</td></tr>
    <tr><th>← →</th><td>ファイルをたたむ・開く（結果の一覧を選んでいるとき）</td></tr>
    <tr><th>Enter</th><td>読み取り画面で開く（ファイル名で見つけたものはファイルを開く）</td></tr>
    <tr><th>Ctrl+Enter</th><td>ファイルをその箇所で開く</td></tr>
    <tr><th>Alt+PageDown / Alt+PageUp</th><td>プレビューを送る・戻す</td></tr>
    <tr><th>Alt+↓ / Alt+↑</th><td>プレビューで、次・前の語へ</td></tr>
    <tr><th>← →（プレビューのページ表示で）</th><td>前・次のページ</td></tr>
    <tr><th>Ctrl+Shift+C</th><td>出典をコピー</td></tr>
    <tr><th>Ctrl+Alt+C</th><td>パスをコピー</td></tr>
    <tr><th>空の入力欄で ↓、Ctrl+H</th><td>最近の検索（Delete で消す、Ctrl+B で上に留める）</td></tr>
    <tr><th>Esc</th><td>開いている一覧を閉じる。なければ探す語を選ぶ（消しません）</td></tr>
    <tr><th>/ または Ctrl+F</th><td>探す語の欄へ</td></tr>
    <tr><th>? または Ctrl+/</th><td>この一覧を開く・閉じる</td></tr>
    <tr><th>Ctrl+1 / 2 / 3</th><td>フォルダ・地図・検索のタブへ</td></tr>
    <tr><th>Ctrl+＋ / Ctrl+− / Ctrl+0</th><td>表示を大きく・小さく・元の大きさに（Ctrl+ホイールでも。次に開いたときも同じ大きさ）</td></tr>
  </table>
</div>
<div class="collect-bar" id="collect-bar" hidden>
  <button type="button" class="link collect-count" id="collect-count" aria-expanded="false" aria-controls="collect-panel" title="リストの中身を見る・外す"></button>
  <input type="text" id="collect-title" maxlength="200" placeholder="ページの名前（省略可）" aria-label="リストから開くページの名前">
  <button type="button" class="btn primary" data-act="collect-view" title="調査リストの箇所を読み取り画面に並べます。質問の履歴にも残ります">リストを見る</button>
  <button type="button" class="btn" data-act="collect-cite" title="リストの箇所の出典を、1 行に 1 件ずつコピーします">出典をまとめてコピー</button>
  <button type="button" class="btn" data-act="collect-clear">空にする</button>
  <ul class="collect-items" id="collect-panel" aria-label="調査リストの箇所" hidden></ul>
</div>
<p class="search-note" id="search-note" hidden></p>
<div class="facets" id="facets" hidden></div>
<div class="search-body" id="search-body" hidden>
  <div class="search-list">
    <ol class="results" id="results" role="listbox" aria-label="検索結果" tabindex="0"></ol>
    <div class="search-more" id="search-more" hidden>
      <button type="button" class="btn" id="more-hits" data-act="more-hits" hidden>もっと見る</button>
      <button type="button" class="btn" id="view-all" data-act="view-all" title="上から順に、該当箇所に枠を付けて読み取り画面に並べます">まとめて読み取り画面で見る</button>
    </div>
  </div>
  <button type="button" class="pv-toggle" id="pv-toggle" aria-expanded="true" aria-controls="preview"
    title="選んだ結果の中身を、一覧の下に出す・しまう">プレビュー</button>
  <aside class="preview" id="preview" aria-label="プレビュー（選んだ結果の中身）" tabindex="0"></aside>
</div>
<div class="empty search-empty" id="search-empty" hidden>
  <p class="empty-title">まだ探せる資料がありません</p>
  <p>探したい資料のあるフォルダを追加してください。追加すると裏で読み込みます。読み込んだ分からすぐ探せます。</p>
  <button type="button" class="btn primary" id="search-add">フォルダを追加…</button>
  <p><button type="button" class="link" id="search-to-folders">フォルダのタブを見る</button></p>
</div>
<div class="empty search-tips" id="search-tips">
  <p class="empty-title">インデックスにある資料から探します</p>
  <p>語を空白で区切ると、どれかを含む節が出ます。多くの語を含む節や、見出しに語がある節ほど上に出ます。</p>
  <p>-旧版 のように前に - を付けると、その語を含む節やフォルダを外します。&quot;接続 タイムアウト&quot; のように引用符で囲むと、ひと続きの語句として探します。</p>
  <p>↑↓ で結果を選ぶと、プレビューにその箇所の中身が出ます。Enter（またはダブルクリック）で根拠に枠を付けた読み取り画面が開き、Ctrl+Enter でファイルをその箇所で開きます。ほかのキーは「キー」か ? で見られます。</p>
</div>
</div>
</div>
<dialog id="confirm"><form method="dialog" class="confirm">
  <h2 id="confirm-title"></h2><p id="confirm-text"></p>
  <div class="buttons"><button value="cancel" class="btn">やめる</button><button value="alt" class="btn" id="confirm-alt" hidden></button><button value="ok" class="btn" id="confirm-ok"></button></div>
</form></dialog>
<dialog id="settings" aria-labelledby="settings-title"><form method="dialog" class="confirm settings">
  <h2 id="settings-title">設定</h2>
  <fieldset>
    <legend>PDF を開くアプリ <small class="when">反映: すぐ</small></legend>
    <label class="choice"><input type="radio" name="pdfmode" value="auto"> 自動（Acrobat があれば Acrobat、なければ Windows の既定のアプリ）</label>
    <label class="choice"><input type="radio" name="pdfmode" value="custom"> アプリを指定する</label>
    <fieldset class="custom" id="settings-custom">
      <label>プログラム<span class="add-row"><input type="text" name="program" spellcheck="false"><button type="button" class="btn" id="settings-browse">参照…</button></span></label>
      <label>引数<input type="text" name="args" spellcheck="false"></label>
      <p class="hint">{page} にページ番号、{file} に PDF のパスが入ります。SumatraPDF と Acrobat は選ぶと自動で入ります。</p>
      <button type="button" class="btn" id="settings-try" title="検索タブで直前に探した結果のうち、最初の PDF をそのページで開きます">試す（直前の検索の 1 件目の PDF で開きます）</button>
      <p class="hint" id="settings-tried" aria-live="polite" hidden></p>
    </fieldset>
  </fieldset>
  <label>ウィンドウの名前 <small class="when">反映: このウィンドウはすぐ、読み取り画面は次に開くときから</small><input type="text" name="title" spellcheck="false" maxlength="80"></label>
  <p class="hint">読み取り画面と、このウィンドウの名前に使います。</p>
  <label class="check"><input type="checkbox" name="caption"> 画像をコピーするとき、下に出典（ファイル名・見出し・ページ）を入れる <small class="when">反映: すぐ</small></label>
  <fieldset>
    <legend>出典に入れる場所 <small class="when">反映: すぐ（読み取り画面に書いてある出典は、次に開くページから）</small></legend>
    <label class="choice"><input type="radio" name="cite" value="name"> ファイル名だけ</label>
    <label class="choice"><input type="radio" name="cite" value="root"> インデックスのフォルダから（例: 資料&#92;第2版&#92;仕様書.pdf）</label>
    <label class="choice"><input type="radio" name="cite" value="full"> フルパス（PC の中の場所がそのまま写ります）</label>
  </fieldset>
  <label class="check"><input type="checkbox" name="docfast"> 古い Word・PowerPoint のファイル（.doc・.ppt）を Office を使わずに読む（速い。Office で読んだときと同じ結果になり、同じに読めないファイルは Office で読む） <small class="when">反映: 次の読み込みから</small></label>
  <p class="hint doc-check">切り替える前に、この PC の .doc・.ppt が Office と同じに読めるかを確かめられます。
    <button type="button" class="btn" id="settings-doc-check">Office なしで同じに読めるか確かめる</button></p>
  <p class="hint" id="settings-doc-state" aria-live="polite" hidden></p>
  <label class="check"><input type="checkbox" name="pictures"> PDF の中の画像を数える（表や画面が画像になっているページを、検索の結果で知らせます） <small class="when">反映: 次の読み込みから</small></label>
  <p class="hint">画像の中の文字は読みません。数えると、画像の多い PDF の読み込みが 4 割ほど長くなります。</p>
  <fieldset>
    <legend>読み取り画面の開き方 <small class="when">反映: 次に開く読み取り画面から</small></legend>
    <label class="choice"><input type="radio" name="viewer" value="window"> 専用のウィンドウ</label>
    <label class="choice"><input type="radio" name="viewer" value="browser"> ブラウザ</label>
  </fieldset>
  <fieldset>
    <legend>新しい回答が届いたとき <small class="when">反映: 次の回答から</small></legend>
    <label class="choice"><input type="radio" name="arrival" value="show"> 前に出す（入力は奪わない）</label>
    <label class="choice"><input type="radio" name="arrival" value="focus"> 前に出して入力も移す</label>
    <label class="choice"><input type="radio" name="arrival" value="flash"> 点滅だけ</label>
  </fieldset>
  <p class="error" id="settings-error" role="alert" hidden></p>
  <div class="buttons"><button type="button" class="btn" id="settings-cancel">やめる</button><button type="submit" class="btn primary" id="settings-save">保存</button></div>
</form></dialog>"""

STYLE = """
* { box-sizing: border-box; }
[hidden] { display: none !important; }  /* the flex and grid boxes below would otherwise show */
body { margin: 0; background: var(--bg); color: var(--ink);
  font: 14px/1.6 "BIZ UDPGothic", "Yu Gothic UI", "Meiryo", sans-serif; }
.wrap { max-width: 1400px; margin: 0 auto; padding: 24px 24px 80px; }  /* one width for every tab and state: nothing jumps sideways */
.on-search .wrap { max-width: none; }  /* the list and the pane beside it use a wide window's width */
button { font: inherit; }
/* bars, edges and dots in the marker colour: on the light ground the marker itself is too pale
   to be seen as a mark (about 1.6:1), so they take a darker one there */
:root { --marker-line: #c77700; }
@media (prefers-color-scheme: dark) { :root { --marker-line: var(--marker); } }
.btn { padding: 5px 14px; color: var(--ink); background: var(--surface); border: 1px solid var(--rule);
  border-radius: 6px; cursor: pointer; white-space: nowrap; }
.btn:hover:not(:disabled) { border-color: var(--muted); }
.btn:disabled { opacity: .45; cursor: default; }
.btn.primary { color: var(--surface); background: var(--blue); border-color: var(--blue); }
.btn.danger { color: var(--warn); }
.btn.quiet { border-color: transparent; background: transparent; color: var(--blue); padding: 3px 6px; }
:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; border-radius: 4px; }

/* the tabs, and at their end the settings shared with the reading window */
.topbar { display: flex; align-items: center; gap: 16px; margin: -8px 0 20px; border-bottom: 1px solid var(--rule); }
.tabs { display: flex; gap: 4px; flex: 1; }
.topbar > .link { font-size: 13px; }
.tabs button { margin-bottom: -1px; padding: 8px 18px; border: 0; border-bottom: 3px solid transparent; background: none;
  color: var(--muted); font-weight: 700; cursor: pointer; }
.tabs button:hover { color: var(--ink); }
.tabs button[aria-selected="true"] { color: var(--ink); border-bottom-color: var(--marker-line); }
.tabs button { position: relative; }
.tabs button.unsaved::after { content: ""; position: absolute; top: 9px; right: 6px; width: 7px; height: 7px;
  border-radius: 50%; background: var(--marker-line); }  /* beside the label, so the tab keeps its size */
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
/* the map: a sheet whose cells are typed into in place */
.map-wrap { background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; overflow-x: auto; }
.map { width: 100%; min-width: 760px; border-collapse: collapse; table-layout: fixed; }
.map .c-path { width: 38%; } .map .c-section { width: 15%; } .map .c-kind { width: 12%; } .map .c-ops { width: 176px; }
.map th { padding: 8px 12px; text-align: left; font-size: 12px; font-weight: 700; color: var(--muted);
  border-bottom: 1px solid var(--rule); }
.map td { padding: 4px 6px; vertical-align: top; }
.map tr + tr td { border-top: 1px solid var(--rule); }
.map input { width: 100%; padding: 5px 6px; font: inherit; color: var(--ink); background: transparent;
  border: 1px solid transparent; border-radius: 4px; }
.map input:hover { border-color: var(--rule); }
.map input:focus { border-color: var(--blue); background: var(--bg); }
.map input::placeholder { color: var(--muted); opacity: .7; }
.map .path-cell { display: flex; gap: 2px; }
.map .shown { flex: 1; min-width: 0; padding: 4px 6px; text-align: left; color: var(--ink); background: none;
  border: 1px solid transparent; border-radius: 4px; cursor: text; }
.map .shown:hover { border-color: var(--rule); }
.map .shown b { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 700; }
.map .shown small { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 12px; }
.map .shown.blank { color: var(--muted); }
.map .mark { display: block; padding: 0 7px 4px; font-size: 12px; color: var(--muted); }
.map .mark.warn { color: var(--warn); }
.map .mark button { margin-left: 8px; padding: 0; border: 0; background: none; color: var(--blue); cursor: pointer; font-size: 12px; }
.map tr.edited > td:first-child { box-shadow: inset 4px 0 0 var(--marker-line); }
.map tr.comment input { font-style: italic; color: var(--muted); }
.map .ops { display: flex; justify-content: flex-end; gap: 2px; }
.icon { flex: none; width: 30px; height: 30px; padding: 0; border: 0; border-radius: 6px; background: transparent;
  color: var(--muted); cursor: pointer; }
.icon:hover { background: var(--bg); color: var(--ink); }
.icon.danger:hover { color: var(--warn); }
.map-hint { margin: 10px 2px 0; }
.map .ops .icon.move { width: 24px; }
.map .pick { flex: none; align-self: center; padding: 2px 8px; font-size: 12px; }
.map-failed { margin: 0 0 12px; }
.map-failed p { margin: 0 0 8px; }
.unsaved { position: sticky; bottom: 16px; z-index: 5; display: flex; align-items: center; gap: 10px; margin-top: 16px;
  padding: 10px 12px 10px 18px; background: var(--surface); border-left: 6px solid var(--marker-line);
  border-radius: 0 8px 8px 0; box-shadow: 0 4px 16px rgba(0, 0, 0, .18); }
.unsaved span { flex: 1; font-weight: 700; }
/* search: one field, the scope beside it, the switches under it */
.search-bar { position: relative; display: flex; gap: 8px; margin: 0 0 10px; }
/* the scrollbar's room is kept even before the results make the page long, so nothing narrows when it appears */
html { scrollbar-gutter: stable; }
/* a search taking a moment: a line runs under the box, and the results it will replace are dimmed in place */
.search-bar.busy::after { content: ""; position: absolute; left: 0; right: 0; bottom: -5px; height: 2px; border-radius: 1px;
  background: linear-gradient(90deg, transparent, var(--blue), transparent) no-repeat; background-size: 35% 100%;
  animation: seeking 1.1s linear infinite; }
@keyframes seeking { from { background-position: -60% 0; } to { background-position: 160% 0; } }
@media (prefers-reduced-motion: reduce) { .search-bar.busy::after { animation: none; background: var(--blue); opacity: 0.5; } }
.stale { opacity: 0.5; transition: opacity 0.15s; }
.search-bar input { flex: 1; min-width: 0; padding: 10px 14px; font: inherit; font-size: 16px; color: var(--ink);
  background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; }
.search-bar input:focus-visible { outline: 2px solid var(--blue); outline-offset: 0; border-color: transparent; }
.place-box { position: relative; display: flex; align-items: center; flex: 0 1 34%; min-width: 14em; color: var(--ink);
  background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; }
.place-box:focus-within { outline: 2px solid var(--blue); outline-offset: 0; border-color: transparent; }
.place-root { flex: none; max-width: 45%; padding: 0 0 0 12px; overflow: hidden; color: var(--muted); font-size: 14px;
  white-space: nowrap; text-overflow: ellipsis; }
.search-bar .place-box input { font-size: 14px; padding: 10px 12px 10px 4px; background: none; border: 0; outline: 0; }
.search-bar .place-box .place-root[hidden] + input { padding-left: 12px; }
.place-list { position: absolute; top: 100%; right: 0; z-index: 5; width: max(100%, 36em); max-width: 90vw; max-height: 60vh;
  margin: 4px 0 0; padding: 4px; overflow: auto; list-style: none; background: var(--surface); border: 1px solid var(--rule);
  border-radius: 8px; box-shadow: 0 6px 18px rgba(0, 0, 0, .18); }
.place-icon { flex: none; align-self: center; color: var(--muted); fill: none; stroke: currentColor; stroke-width: 1.2;
  stroke-linejoin: round; stroke-linecap: round; }
.place-icon.folder { fill: currentColor; fill-opacity: .25; }
.place-icon.pdf { color: #e5484d; }
.place-icon.word { color: #4b8fe2; }
.place-icon.sheet { color: #3fa66b; }
.place-icon.slides { color: #e8833a; }
.place-opt[aria-selected="true"] .place-icon, .place-opt:hover .place-icon { color: inherit; }
.place-opt { display: flex; align-items: baseline; gap: 8px; padding: 4px 10px; border-radius: 6px; cursor: pointer;
  font-family: Consolas, "BIZ UDGothic", monospace; font-size: 13px; }
.place-opt[aria-selected="true"], .place-opt:hover { background: var(--blue); color: var(--surface); }
.place-name { overflow-wrap: anywhere; }
.place-opt.here .place-name { font-weight: 700; }
.place-none { padding: 6px 10px; color: var(--muted); font-size: 13px; }
.search-bar select { max-width: 30%; padding: 0 10px; font: inherit; color: var(--ink); background: var(--surface);
  border: 1px solid var(--rule); border-radius: 8px; }
/* the query box, with the recent searches under it */
.q-box { position: relative; display: flex; flex: 1; min-width: 0; }
.search-bar .q-box input { padding-right: 44px; }
.q-history { position: absolute; top: 50%; right: 6px; transform: translateY(-50%); display: grid; place-items: center;
  width: 32px; height: 32px; padding: 0; border: 0; border-radius: 6px; background: transparent; color: var(--muted); cursor: pointer; }
.q-history svg { fill: none; stroke: currentColor; stroke-width: 1.4; stroke-linecap: round; stroke-linejoin: round; }
.q-history:hover, .q-history[aria-expanded="true"] { color: var(--ink); background: var(--bg); }
.history-list { left: 0; right: auto; width: 100%; min-width: 24em; }
.history-list .place-opt { align-items: center; font-family: inherit; font-size: 14px; }
.h-text { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.h-meta { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 13px; }
.place-opt[aria-selected="true"] .h-meta, .place-opt:hover .h-meta { color: inherit; }
.h-btn { flex: none; width: 24px; height: 24px; padding: 0; border: 0; border-radius: 4px; background: transparent;
  color: inherit; cursor: pointer; font-size: 14px; line-height: 1; }
.h-btn:hover { background: color-mix(in srgb, currentColor 18%, transparent); }
.h-pin[aria-pressed="true"] { color: var(--marker); }
.history-foot { padding: 4px 10px 2px; color: var(--muted); font-size: 13px; border-top: 1px solid var(--rule); margin-top: 4px; }
/* the conditions in effect, each one taken off with its ×; what narrows to a place is told from a switch */
.conds { display: flex; flex-wrap: wrap; gap: 6px; margin: -2px 0 10px; }
.cond { display: inline-flex; align-items: center; gap: 4px; padding: 1px 2px 1px 10px; font-size: 13px;
  background: color-mix(in srgb, var(--blue) 10%, var(--surface)); border: 1px solid color-mix(in srgb, var(--blue) 40%, var(--rule));
  border-radius: 6px; max-width: 100%; }
.cond small { color: var(--muted); }
.cond > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cond button { flex: none; width: 24px; height: 24px; padding: 0; border: 0; border-radius: 4px; background: transparent;
  color: var(--muted); cursor: pointer; }
.cond button:hover { background: var(--rule); color: var(--ink); }
.search-opts label.off { opacity: .55; cursor: not-allowed; }
.opt-off { margin-left: -14px; font-size: 13px; }
/* two-way switches: the list's order, and the pane's text or page */
.seg-group { display: inline-flex; border: 1px solid var(--rule); border-radius: 6px; overflow: hidden; }
.seg-group .seg { padding: 2px 10px; font: inherit; font-size: 13px; color: var(--ink); background: var(--surface); border: 0; cursor: pointer; }
.seg-group .seg + .seg { border-left: 1px solid var(--rule); }
.seg-group .seg[aria-pressed="true"] { color: var(--surface); background: var(--blue); }
.seg-group .seg:disabled { color: var(--muted); cursor: not-allowed; }
/* the keys, in a box over the page until Esc or a click elsewhere */
.keys-pop { position: fixed; top: 72px; right: 24px; z-index: 20; max-width: min(560px, calc(100vw - 48px)); max-height: calc(100vh - 96px);
  overflow: auto; padding: 12px 16px; background: var(--surface); border: 1px solid var(--rule); border-radius: 8px;
  box-shadow: 0 6px 24px rgba(0, 0, 0, .25); font-size: 13px; }
.keys-pop table { border-collapse: collapse; }
.keys-pop th { padding: 3px 14px 3px 0; text-align: left; white-space: nowrap; font-weight: 700; vertical-align: top; }
.keys-pop td { padding: 3px 0; color: var(--muted); }
.search-opts { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 20px; margin: 0 0 14px; font-size: 13px;
  color: var(--muted); }
.search-opts label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.search-meta { margin-left: auto; font-variant-numeric: tabular-nums; }
.search-meta .fresh { color: var(--muted); }
/* a search under way: a turning mark and the seconds beside "探しています…", where the count will be,
   so a slow search is told from one that stopped */
.search-meta.waiting { display: inline-flex; align-items: center; gap: 8px; color: var(--blue); font-weight: 700; }
.search-meta .spinner { flex: none; width: 16px; height: 16px; border: 2px solid currentColor; border-right-color: transparent;
  border-radius: 50%; animation: turn .8s linear infinite; }
/* the conditions used now and then, folded behind one switch that says how many are on */
.more-opts { display: inline-flex; flex-wrap: wrap; gap: inherit; }
.more-opts[hidden] { display: none; }
.search-note { margin: 0 0 12px; padding: 6px 14px; font-size: 13px; background: var(--surface);
  border-left: 4px solid var(--marker); border-radius: 0 6px 6px 0; }
.search-note.error { padding: 8px 14px; border-left-color: var(--warn); color: var(--warn); }
/* what is told above the hits: one line each, a mark, the text and at most one button */
.notice { display: flex; align-items: center; gap: 8px; min-height: 30px; margin: 2px 0; }
.notice-mark { flex: none; display: grid; place-items: center; width: 18px; height: 18px; border-radius: 50%;
  font-size: 12px; font-weight: 700; line-height: 1; color: var(--surface); background: var(--muted); }
.notice.warn .notice-mark { background: var(--warn); }
.notice.read .notice-mark { background: var(--blue); }
.notice.slow .notice-mark { background: var(--marker); color: #1b2430; }
.notice-text { flex: 0 1 auto; min-width: 0; }
.notice-act { flex: none; padding: 2px 10px; font-size: 13px; }
.notice-fold { display: inline-flex; align-items: center; gap: 6px; min-height: 30px; padding: 0; border: 0; background: none;
  color: var(--ink); font: inherit; font-weight: 700; cursor: pointer; }
.notice-fold::after { content: "\▸"; color: var(--muted); }
.notice-fold[aria-expanded="true"]::after { content: "\▾"; }
.notice-fold:hover { color: var(--blue); }
/* the other wordings searched along: each one a chip */
.notice-chips { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; min-height: 30px; margin: 2px 0; }
.notice-chips > span:first-child { margin-right: 2px; color: var(--muted); }
.vchip { padding: 0 8px; border: 1px solid var(--rule); border-radius: 999px; background: var(--bg); }
/* a mark the PDF drew from its own font: a small grey "symbol" chip that shows the page, where it is seen */
.glyph { display: inline-block; margin: 0 2px; padding: 0 5px; border: 1px solid var(--rule); border-radius: 4px;
  font: inherit; font-size: 13px; line-height: 1.4; vertical-align: 1px; color: var(--muted); background: var(--bg); }
button.glyph { cursor: pointer; }
button.glyph:hover { color: var(--ink); border-color: var(--muted); }
.results { margin: 0; padding: 0; list-style: none; background: var(--surface); border: 1px solid var(--rule);
  border-radius: 8px; }
.results:empty { display: none; }
.result { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 3px 16px; padding: 12px 16px; cursor: pointer; }
.result + .result { border-top: 1px solid var(--rule); }
.result:hover { background: color-mix(in srgb, var(--bg) 55%, transparent); }
/* the chosen row: a bar at its edge and a stronger ground, both in the link colour of either theme */
.result.active { background: color-mix(in srgb, var(--blue) 24%, var(--surface)); box-shadow: inset 5px 0 0 var(--blue); }
.results:focus { outline: none; }
.results:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
.results:focus-visible .result.active { box-shadow: inset 5px 0 0 var(--blue), inset 0 0 0 1px var(--blue); }
/* grouped by file: a row for each file, its hits under it */
.result.file-row { padding: 9px 16px 8px 10px; gap: 1px; }
.result.file-row + .result.file-row, .result.hit-row + .result.file-row, .result.more-row + .result.file-row { border-top: 1px solid var(--rule); }
.result.hit-row, .result.more-row { padding: 7px 16px 8px 38px; border-top: 0; }
.result.hit-row + .result.hit-row, .result.hit-row + .result.more-row { border-top: 1px dashed color-mix(in srgb, var(--rule) 70%, transparent); }
.r-file { display: flex; align-items: center; gap: 8px; min-width: 0; }
.r-file .r-name { max-width: none; flex: 0 1 auto; min-width: 0; }
.r-disc { flex: none; width: 18px; height: 18px; display: grid; place-items: center; }
.r-disc::before { content: ""; width: 6px; height: 6px; border: solid var(--muted); border-width: 0 2px 2px 0;
  transform: rotate(-45deg); transition: transform .15s; }
.file-row[aria-expanded="true"] .r-disc::before { transform: rotate(45deg); }
.r-count { flex: none; padding: 0 8px; border-radius: 999px; font-size: 13px; font-weight: 700; color: var(--ink);
  background: var(--term); font-variant-numeric: tabular-nums; white-space: nowrap; }
.r-file .r-where { flex: 1 1 0; }
.r-sub { padding-left: 26px; }
.r-best { margin: 2px 0 0 26px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 13px; }
.more-row { color: var(--blue); font-size: 13px; }
.r-head { display: flex; align-items: baseline; gap: 12px; min-width: 0; }
.r-name { flex: none; max-width: 60%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 700; }
.r-where { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 13px; }
.r-snippet { margin: 0; overflow-wrap: anywhere; }
.r-path { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 13px; }
.r-flag { color: var(--warn); font-size: 13px; }
.r-elsewhere { margin: 2px 0 0; color: var(--muted); font-size: 13px; overflow-wrap: anywhere; }
.r-elsewhere-at { color: var(--ink); }
.r-more { margin: 2px 0 0; color: var(--muted); font-size: 13px; overflow-wrap: anywhere; }
.pv-more { margin: 4px 0 0; display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 2px; color: var(--muted); font-size: 13px; }
.pv-more .btn.quiet { min-height: 24px; padding: 2px 6px; font-size: 13px; }  /* 24px: the smallest easy target */
/* hits collected across searches: a bar with their count, and a mark on each one in the list */
.collect-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; margin: 0 0 12px; padding: 8px 12px;
  background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; }
.collect-bar[hidden] { display: none; }
.collect-count { font-weight: 700; }
.collect-bar input { flex: 1; min-width: 160px; max-width: 360px; padding: 5px 10px; font: inherit; color: var(--ink);
  background: var(--bg); border: 1px solid var(--rule); border-radius: 6px; }
.collect-count { margin-left: 0; font-size: 14px; }
.collect-count::after { content: " ▸"; }
.collect-count[aria-expanded="true"]::after { content: " ▾"; }
.collect-items { flex-basis: 100%; max-height: 40vh; overflow: auto; margin: 0; padding: 0; list-style: none;
  border-top: 1px solid var(--rule); }
.collect-items li { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0 10px; padding: 5px 2px; }
.collect-items li + li { border-top: 1px solid color-mix(in srgb, var(--rule) 60%, transparent); }
.collect-items b { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.collect-items small { grid-column: 1; color: var(--muted); font-size: 13px; overflow-wrap: anywhere; }
.collect-items button { grid-row: 1 / span 2; grid-column: 2; }
.r-collected { display: none; flex: none; white-space: nowrap; color: var(--blue); font-size: 13px; font-weight: 700; }
.result.collected .r-collected { display: inline; }
/* results on the left, the chosen one's text on the right: leafing through needs no window */
.search-body { display: grid; grid-template-columns: minmax(0, 5fr) minmax(0, 6fr); gap: 16px; align-items: start; }
.result { grid-template-columns: minmax(0, 1fr); }
.preview { position: sticky; top: 8px; max-height: calc(100vh - 16px); overflow: auto; padding: 0 18px 18px;
  background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; }
.preview:empty { display: none; }
.pv-head { position: sticky; top: 0; z-index: 2; margin: 0 -18px; padding: 10px 18px 10px; background: var(--surface);
  border-bottom: 1px solid var(--rule); }
/* three lines: the file and the place in it, its path, then what to do */
.pv-title { display: flex; align-items: baseline; gap: 10px; min-width: 0; }
.pv-name { flex: 0 1 auto; min-width: 0; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 16px; }
.pv-where { flex: 1 1 0; min-width: 0; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--ink); font-size: 13px; }
.pv-path { margin: 1px 0 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); font-size: 13px; }
.pv-ops { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 8px; }
.pv-ops .seg-group { margin-left: auto; }
/* "…": what is used now and then, in a menu */
.menu-wrap { position: relative; display: inline-flex; }
.menu { position: absolute; top: calc(100% + 4px); left: 0; z-index: 6; min-width: 15em; margin: 0; padding: 4px; list-style: none;
  background: var(--surface); border: 1px solid var(--rule); border-radius: 8px; box-shadow: 0 6px 18px rgba(0, 0, 0, .18); }
.menu button { display: flex; justify-content: space-between; gap: 16px; width: 100%; padding: 5px 10px; font: inherit; font-size: 13px;
  color: var(--ink); text-align: left; background: none; border: 0; border-radius: 6px; cursor: pointer; white-space: nowrap; }
.menu button:hover, .menu button:focus { background: var(--blue); color: var(--surface); }
.menu kbd { font: inherit; font-size: 12px; opacity: .7; }
/* the terms in the pane, stepped through with F3: where the one shown is, and of how many */
.pv-find { display: inline-flex; align-items: center; gap: 2px; color: var(--muted); font-size: 13px; font-variant-numeric: tabular-nums; }
.pv-find .btn.quiet { min-width: 24px; min-height: 24px; padding: 0 4px; }
mark.cur { outline: 2px solid var(--blue); outline-offset: 1px; background: var(--marker); color: #1b2430; }
/* a file chosen: every hit in it, one line each */
.pv-hits { margin: 10px 0 0; padding: 0; list-style: none; }
.pv-hits button { display: grid; grid-template-columns: 5.5em minmax(0, 1fr); gap: 10px; width: 100%; padding: 5px 8px; font: inherit;
  font-size: 13px; text-align: left; color: var(--ink); background: none; border: 0; border-radius: 4px; cursor: pointer; }
.pv-hits button:hover { background: color-mix(in srgb, var(--blue) 12%, transparent); }
.pv-hits li + li button { border-top: 1px solid color-mix(in srgb, var(--rule) 60%, transparent); }
.pv-loc { color: var(--blue); font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pv-snip { overflow-wrap: anywhere; }
.pv-note { margin: 10px 0 0; color: var(--muted); font-size: 13px; }
.pv-sec { margin: 16px 0 0; color: var(--muted); }
.pv-sec h3 { margin: 0 0 4px; font-size: 13px; }
.pv-sec.current { color: var(--ink); padding: 8px 12px; margin-left: -12px; margin-right: -12px;
  border-left: 4px solid var(--marker); background: color-mix(in srgb, var(--marker-soft) 18%, transparent); border-radius: 0 6px 6px 0; }
.pv-text p { margin: 0 0 4px; overflow-wrap: anywhere; }
/* the hit's own line within its marked section: blue, as the section's marker is not */
.pv-text p.pv-hit { margin: 2px -8px 6px; padding: 3px 8px; border-radius: 4px;
  background: color-mix(in srgb, var(--blue) 30%, transparent); box-shadow: inset 3px 0 0 var(--blue); }
.pv-loading { color: var(--muted); margin: 16px 0 0; overflow-wrap: anywhere; }
.pv-mode .seg { padding: 4px 12px; }
.pv-page .btn { margin-top: 10px; }
.pv-page.stale .pv-img { opacity: .55; }
.pv-pager { display: flex; align-items: center; gap: 8px; margin: 8px 0 0; }
.pv-pager .btn { margin: 0; padding: 2px 10px; }
.preview:focus { outline: none; }
.preview:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
.pv-img { display: block; width: 100%; height: auto; margin: 16px 0 0; background: #fff; border: 1px solid var(--rule);
  border-radius: 4px; cursor: zoom-in; }
.pv-cap { margin: 0; color: var(--muted); font-size: 13px; font-variant-numeric: tabular-nums; }
.facets { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 20px; margin: 0 0 12px; }
.facet { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.facet-label { flex: none; color: var(--muted); font-size: 13px; font-weight: 700; }
.chip-btn { padding: 2px 10px; font-size: 13px; color: var(--ink); background: var(--surface); border: 1px solid var(--rule);
  border-radius: 999px; cursor: pointer; }
.chip-btn small { color: var(--muted); }
.chip-btn:hover { border-color: var(--muted); }
.chip-btn[aria-pressed="true"] { color: var(--surface); background: var(--blue); border-color: var(--blue); }
.chip-btn[aria-pressed="true"] small { color: inherit; }
/* a folder to go down into is not a switch: square, with the folder's mark and an arrow */
.chip-btn.go { display: inline-flex; align-items: center; gap: 5px; padding: 2px 8px; border-radius: 6px; border-style: dashed; }
.chip-btn.go::after { content: "›"; color: var(--muted); }
/* a search that found nothing: the ways to loosen it, each one a button with what it finds */
.search-note .relax { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; margin: 4px 0; }
.notice-plain { margin: 4px 0; }
.relax .btn { padding: 3px 10px; font-size: 13px; }
.relax small { color: var(--muted); }
/* the chosen row's own buttons, for a window too narrow to keep the pane beside the list */
.r-acts { display: none; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 6px; cursor: default; }
.r-acts .btn { padding: 3px 12px; }
.pv-toggle { display: none; }
/* too narrow for two columns (a window beside a chat): the heading goes, the pane is a drawer
   under the list that can be closed, and the chosen row carries the buttons the pane has */
@media (max-width: 900px) {
  .on-search .wrap { padding-left: 16px; padding-right: 16px; }
  #panel-search .search-head { display: none; }  /* the tab names it: its room goes to the hits */
  .search-body { grid-template-columns: minmax(0, 1fr); gap: 0; }
  .search-list { margin-bottom: 8px; }
  .pv-toggle { display: flex; align-items: center; gap: 8px; width: 100%; padding: 6px 12px; font: inherit; font-size: 13px;
    font-weight: 700; color: var(--ink); text-align: left; background: var(--surface); border: 1px solid var(--rule);
    border-radius: 8px 8px 0 0; cursor: pointer; }
  .pv-toggle::after { content: "\▾"; margin-left: auto; color: var(--muted); }
  .pv-toggle[aria-expanded="false"] { border-radius: 8px; }
  .pv-toggle[aria-expanded="false"]::after { content: "\▸"; }
  .preview { position: static; max-height: 70vh; border-top: 0; border-radius: 0 0 8px 8px; }
  .search-body.pv-closed .preview { display: none; }
  .search-body.fit { grid-template-rows: minmax(0, 1fr) auto minmax(0, 1fr); }
  .search-body.fit.pv-closed { grid-template-rows: minmax(0, 1fr) auto; }
  .result.active .r-acts { display: flex; }
  /* the narrowing buttons: one line each, scrolled sideways, so the hits stay near the top */
  .facets { flex-direction: column; align-items: stretch; gap: 6px; }
  .facet { flex-wrap: nowrap; overflow-x: auto; scrollbar-width: thin; padding-bottom: 2px; }
  .facet > * { flex: none; }
  .facets > .link { align-self: flex-start; margin-left: 0; }
}
/* narrower still (720 px, or zoomed to 150%): the words get the whole line, the scope and the place under them */
@media (max-width: 760px) {
  .search-bar { flex-wrap: wrap; }
  .search-bar .q-box { flex: 1 1 100%; }
  .search-bar select { flex: 1 1 12em; max-width: none; min-height: 40px; }
  .search-bar .place-box { flex: 1 1 16em; min-width: 0; }
  .search-opts { gap: 6px 14px; }
}
/* fitted to the window: the list and the pane scroll on their own, so the box above stays in view
   and the chosen section can be brought to the top of the pane (fitPanes sets the height) */
.search-fit .wrap { padding-bottom: 16px; }
.search-body.fit { height: var(--pane-h); align-items: stretch; }
.search-body.fit > * { min-height: 0; }
.search-body.fit .search-list { display: flex; flex-direction: column; }
.search-body.fit .results { flex: 0 1 auto; min-height: 0; overflow: auto; }
.search-body.fit .preview { position: relative; top: auto; max-height: none; }
.search-more { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0 0; }
.search-more[hidden] { display: none; }
.search-tips p { max-width: 640px; margin: 0 auto 8px; color: var(--muted); }
.search-tips p.empty-title { color: var(--ink); }
.head { display: flex; align-items: flex-end; justify-content: space-between; gap: 16px; flex-wrap: wrap;
  margin-bottom: 18px; }
.head-text { flex: 1 1 360px; min-width: 0; }
.head h1 { margin: 0; font-size: 24px; line-height: 1.3; }
.summary { margin: 4px 0 0; }
.checked, .aside { margin: 2px 0 0; color: var(--muted); font-size: 13px; }
.link { margin-left: 10px; padding: 0; border: 0; background: none; color: var(--blue); cursor: pointer; font-size: 13px; }
.link:hover { text-decoration: underline; }
.head-actions { display: flex; gap: 8px; flex-wrap: wrap; }

/* the one thing on the page that moves: the reading in progress */
.band { position: sticky; top: 8px; z-index: 5; margin: 0 0 18px; padding: 16px 20px 18px; background: var(--surface);
  border-left: 6px solid var(--marker-line); border-radius: 0 8px 8px 0; box-shadow: 0 4px 16px rgba(0, 0, 0, .18); }
.band-top { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.band-title { margin: 0; font-size: 17px; font-weight: 700; }
.band-count { font-variant-numeric: tabular-nums; color: var(--muted); }
.bar { height: 8px; margin: 10px 0 8px; background: var(--bg); border-radius: 4px; overflow: hidden; }
.bar > span { display: block; height: 100%; width: 0; background: var(--marker-line); border-radius: 4px;
  transition: width .6s ease; }
.bar.scanning > span { width: 30%; animation: sweep 1.4s ease-in-out infinite; }
@keyframes sweep { from { transform: translateX(-100%); } to { transform: translateX(340%); } }
.band-meta { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
  color: var(--muted); }
.band-files { margin: 8px 0 0; padding: 0; list-style: none; color: var(--muted); font-size: 13px; }
.band-files .slow { color: var(--warn); }

.filter { display: flex; align-items: center; gap: 12px; margin: 0 0 10px; }
.filter input { flex: 1; min-width: 0; padding: 7px 12px; font: inherit; color: var(--ink); background: var(--surface);
  border: 1px solid var(--rule); border-radius: 8px; }
.filter input:focus-visible { outline: 2px solid var(--blue); outline-offset: 0; border-color: transparent; }
.filter-count { color: var(--muted); font-size: 13px; font-variant-numeric: tabular-nums; white-space: nowrap; }
.no-match { margin: 0; padding: 28px; text-align: center; color: var(--muted); background: var(--surface);
  border: 1px dashed var(--rule); border-radius: 8px; }
mark { color: inherit; background: var(--marker-soft); border-radius: 2px; }
.folder.active > .row { background: color-mix(in srgb, var(--blue) 14%, transparent); }
.filtering .facts .where { white-space: normal; word-break: break-all; }
.row-bar { grid-column: 2 / -1; height: 4px; margin: 6px 0 0; background: var(--bg); border-radius: 2px;
  overflow: hidden; }
.row-bar > span { display: block; height: 100%; width: 0; background: var(--marker-line); transition: width .6s ease; }
.row-bar.scanning > span { width: 30%; animation: sweep 1.4s ease-in-out infinite; }
/* where reading time goes: one bar of shares, the largest in the accent, the rest quieter */
.costs { margin: 0 0 18px; }
.costs-head { display: flex; align-items: baseline; gap: 12px; margin: 0 0 6px; font-size: 13px; color: var(--muted); }
.costs-head strong { color: var(--ink); font-weight: 700; }
.share { display: flex; height: 10px; border-radius: 5px; overflow: hidden; background: var(--bg); }
.share > span { height: 100%; }
.share > span + span { border-left: 2px solid var(--bg); }
.legend { display: flex; flex-wrap: wrap; gap: 4px 18px; margin: 8px 0 0; padding: 0; list-style: none; font-size: 13px;
  font-variant-numeric: tabular-nums; }
.legend li::before { content: ""; display: inline-block; width: 9px; height: 9px; margin-right: 6px; border-radius: 2px;
  background: var(--dot); vertical-align: 0; }
.legend small { color: var(--muted); }
.cost-table { width: 100%; max-width: 560px; border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; }
.cost-table th { color: var(--muted); font-weight: 400; text-align: right; padding: 2px 10px 4px 0; }
.cost-table th:first-child, .cost-table td:first-child { text-align: left; }
.cost-table td { text-align: right; padding: 3px 10px 3px 0; border-top: 1px solid var(--rule); }
.cost-table .pct { width: 150px; }
.cost-table .pct > span { display: flex; align-items: center; justify-content: flex-end; gap: 8px; }
.cost-table .track { flex: 1; height: 6px; border-radius: 3px; background: var(--bg); overflow: hidden; }
.cost-table .track i { display: block; height: 100%; background: var(--marker); }
.cost-table .pct b { min-width: 3.2em; font-weight: 400; text-align: right; }
.slow-files { max-width: 560px; margin: 0; padding: 0; list-style: none; }
.slow-files li { display: flex; justify-content: space-between; gap: 12px; padding: 4px 0; border-top: 1px solid var(--rule);
  font-size: 13px; font-variant-numeric: tabular-nums; }
.slow-files button { padding: 0; border: 0; background: none; color: var(--blue); cursor: pointer; text-align: left;
  word-break: break-all; }
.slow-files .gave-up { color: var(--warn); white-space: nowrap; }
.folders { margin: 0; padding: 0; list-style: none; background: var(--surface); border: 1px solid var(--rule);
  border-radius: 8px; }
.folders:empty { display: none; }
.folder + .folder { border-top: 1px solid var(--rule); }
.row { display: grid; grid-template-columns: 32px minmax(0, 1fr) minmax(132px, max-content) minmax(96px, max-content); align-items: center; gap: 2px 12px;
  padding: 10px 16px 10px 6px; cursor: pointer; }
.folder.child .row { padding-left: calc(var(--depth, 1) * 28px + 4px); }
.row:hover { background: color-mix(in srgb, var(--bg) 55%, transparent); }
.disclose { display: grid; place-items: center; width: 32px; height: 32px; padding: 0; border: 0;
  background: transparent; cursor: pointer; border-radius: 6px; }
.disclose::before { content: ""; width: 7px; height: 7px; border: solid var(--muted); border-width: 0 2px 2px 0;
  transform: rotate(-45deg); transition: transform .15s; }
.disclose[aria-expanded="true"]::before { transform: rotate(45deg); }
.row:hover .disclose::before { border-color: var(--ink); }
/* a folder with changes carries the same mark as the reading band: the two things to act on */
.folder.has-changes { box-shadow: inset 4px 0 0 var(--marker-line); }
.ident { min-width: 0; }
.name { font-weight: 700; font-size: 15px; }
.facts { display: flex; flex-wrap: wrap; gap: 2px 14px; margin-top: 1px; color: var(--muted); font-size: 12px;
  font-variant-numeric: tabular-nums; }
.facts .where { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; max-width: 100%; }
.pill-cell { justify-self: end; }
.actions { justify-self: end; }
.facts .bad { color: var(--warn); }
.pill { padding: 2px 10px; border-radius: 999px; font-size: 12px; white-space: nowrap; color: var(--muted);
  border: 1px solid var(--rule); }
.pill.changed { color: var(--ink); background: var(--marker-soft); border-color: transparent; font-weight: 700; }
.pill.reading, .pill.queued { color: var(--ink); background: var(--term); border-color: transparent; }
.pill.missing { color: var(--warn); border-color: currentColor; }
.pill.fresh::before { content: "✓ "; }

.details { padding: 4px 16px 18px 44px; display: grid; gap: 16px; }
.folder.child .details { padding-left: calc(var(--depth, 1) * 28px + 40px); }
.facts .on-map { color: var(--ink); }
/* a folder searched once leaves the index on its own: said in the warning colour, with the way to keep it */
.facts .once { display: inline-flex; gap: 8px; color: var(--warn); }
.facts .map-link { padding: 0; border: 0; background: none; color: var(--blue); cursor: pointer; font: inherit; }
.facts .kids { padding: 0; border: 0; background: none; color: var(--blue); cursor: pointer; font: inherit; }
.facts .kids::after { content: " ▸"; }
.facts .kids[aria-expanded="true"]::after { content: " ▾"; }
.details h3 { margin: 0 0 6px; font-size: 13px; color: var(--muted); font-weight: 700; }
.details .gone h3 { color: var(--warn); }
.details .gone .none { margin-bottom: 8px; }
.subs { max-width: 560px; margin: 0; padding: 0; list-style: none; }
.subs li { display: flex; align-items: center; gap: 12px; min-height: 30px; border-top: 1px solid var(--rule); font-size: 13px; }
.subs .sub-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.subs small { color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
.errors li > button + span, .errors li > button:only-child { font-size: 12px; }
/* a folder dragged over the window: the folders tab says it can be let go of there */
.dropping #panel-folders .folders, .dropping #panel-folders .empty { outline: 2px dashed var(--blue); outline-offset: 4px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 8px; padding: 0; list-style: none; }
.chip { display: inline-flex; align-items: center; gap: 4px; padding: 2px 4px 2px 10px; background: var(--bg);
  border: 1px solid var(--rule); border-radius: 999px; font-size: 13px; }
.chip small { color: var(--muted); }
.chip button { width: 22px; height: 22px; padding: 0; border: 0; border-radius: 50%; background: transparent;
  color: var(--muted); cursor: pointer; }
.chip button:hover { background: var(--rule); color: var(--ink); }
.add-row { display: flex; gap: 6px; max-width: 520px; }
.add-row input { flex: 1; min-width: 0; padding: 5px 10px; font: inherit; color: var(--ink); background: var(--bg);
  border: 1px solid var(--rule); border-radius: 6px; }
.hint { margin: 6px 0 0; color: var(--muted); font-size: 12px; }
.none { margin: 0; color: var(--muted); }
.errors { margin: 0; padding: 0; list-style: none; max-height: 260px; overflow: auto; border: 1px solid var(--rule);
  border-radius: 6px; scrollbar-width: thin; }
.errors li { display: grid; grid-template-columns: minmax(0, 1fr); padding: 6px 10px; }
.errors li + li { border-top: 1px solid var(--rule); }
.errors button { justify-self: start; padding: 0; border: 0; background: none; color: var(--blue); cursor: pointer;
  text-align: left; word-break: break-all; }
.errors span { color: var(--muted); font-size: 12px; word-break: break-all; }
.ops { display: flex; flex-wrap: wrap; gap: 8px; }
.place { margin: 0 0 8px; color: var(--muted); font-size: 13px; word-break: break-all; }

.empty { padding: 40px 24px; text-align: center; background: var(--surface); border: 1px dashed var(--rule);
  border-radius: 8px; }
.empty-title { margin: 0 0 4px; font-size: 17px; font-weight: 700; }
.empty p { color: var(--muted); }

#toast[hidden] { display: none; }
#toast { position: fixed; left: 50%; bottom: 24px; transform: translateX(-50%); display: flex; align-items: center;
  gap: 14px; max-width: min(640px, 92vw); padding: 10px 12px 10px 18px; border-radius: 8px; background: var(--ink);
  color: var(--bg); box-shadow: 0 6px 24px rgba(0, 0, 0, .25); z-index: 10; }
/* something being opened: a turning mark in the toast and a busy pointer, still when motion is reduced */
#toast .spinner { flex: none; width: 14px; height: 14px; border: 2px solid currentColor; border-right-color: transparent;
  border-radius: 50%; animation: turn .8s linear infinite; }
@keyframes turn { to { transform: rotate(360deg); } }
body.opening, body.opening * { cursor: progress; }
#toast button { padding: 3px 10px; border: 1px solid currentColor; border-radius: 6px; background: transparent;
  color: inherit; cursor: pointer; }
#toast.error { background: var(--warn); color: var(--surface); flex-wrap: wrap; }  /* stays until closed: it says what did not happen */
#toast .toast-also { flex-basis: 100%; font-size: 12px; }  /* news that came while an error was showing */
#toast button.toast-close { border-color: transparent; padding: 3px 8px; }
dialog#confirm, dialog#settings { width: min(480px, 92vw); padding: 0; color: var(--ink); background: var(--surface);
  border: 1px solid var(--rule); border-radius: 10px; }
dialog#settings { width: min(600px, 92vw); }
dialog#confirm::backdrop, dialog#settings::backdrop { background: rgba(0, 0, 0, .45); }
.settings fieldset { margin: 0 0 14px; padding: 8px 12px 10px; border: 1px solid var(--rule); border-radius: 8px; }
.settings legend { padding: 0 4px; color: var(--muted); font-size: 13px; }
.settings label { display: block; margin: 6px 0; }
.settings label > input[type=text] { display: block; width: 100%; margin-top: 4px; padding: 5px 10px; font: inherit;
  color: var(--ink); background: var(--bg); border: 1px solid var(--rule); border-radius: 6px; }
.settings input[type=text]:focus-visible { outline: 2px solid var(--blue); outline-offset: 0; border-color: transparent; }
.settings .add-row { display: flex; gap: 8px; align-items: center; margin-top: 4px; }
.settings .add-row input { flex: 1; }
/* the program's fields, inside the PDF box without a box of their own; off (and out of Tab's way) on 自動 */
.settings fieldset.custom { margin: 4px 0 0; padding: 0; border: 0; min-width: 0; }
.settings fieldset.custom:disabled { opacity: .5; }
.settings .when { margin-left: 6px; color: var(--muted); font-size: 12px; font-weight: 400; }
.settings .doc-check .btn { margin-left: 6px; padding: 2px 10px; font-size: 12px; }
.settings .hint { margin: 4px 0 8px; color: var(--muted); font-size: 12px; }
.settings .error { margin: 0 0 12px; color: var(--warn); }
.confirm { padding: 20px 22px; }
.confirm h2 { margin: 0 0 8px; font-size: 17px; }
.confirm p { margin: 0 0 18px; color: var(--muted); white-space: pre-line; }
.confirm .buttons { display: flex; justify-content: flex-end; gap: 8px; }
@media (prefers-reduced-motion: reduce) {
  /* still turning, slower: a mark that stands still cannot tell waiting from stopped */
  #toast .spinner, .search-meta .spinner { animation-duration: 1.6s; }
  .bar > span, .disclose::before, .r-disc::before { transition: none; }
  .bar.scanning > span, .row-bar.scanning > span { animation: none; width: 100%; opacity: .5; }
  .row-bar > span { transition: none; }
}
@media (max-width: 720px) {
  .row { grid-template-columns: 32px minmax(0, 1fr) auto; }
  .row .actions { grid-column: 2 / -1; justify-self: start; }
}
/* Windows high contrast drops backgrounds and shadows: what only they showed gets a line of its own */
@media (forced-colors: active) {
  .tabs button.unsaved::after { forced-color-adjust: none; background: CanvasText; }
  .tabs button[aria-selected="true"] { border-bottom-color: Highlight; }
  .map tr.edited > td:first-child { box-shadow: none; border-left: 4px solid CanvasText; }
  .folder.has-changes { box-shadow: none; border-left: 4px solid CanvasText; }
  .folder.active > .row, .result.active, .place-opt[aria-selected="true"] { outline: 2px solid Highlight; outline-offset: -2px; }
  .unsaved, .band { border-left-color: CanvasText; }
  .bar > span, .row-bar > span, .cost-table .track i { forced-color-adjust: none; background: Highlight; }
  .disclose::before, .r-disc::before { border-color: CanvasText; }
}
"""

# Injected by the manager window after the signed page loads (the page's CSP forbids scripts).
# Plain DOM, no libraries; text from the index (paths, errors) is only ever set as text.
MANAGE_JS = r"""(() => {
  "use strict";
  if (window.__docwhereManage) return;
  window.__docwhereManage = true;

  const $ = (sel, root = document) => root.querySelector(sel);
  const h = (tag, props, ...kids) => {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : String(kid));
    return el;
  };
  // replaceChildren() would write a skipped part (null) as the text "null"
  const put = (el, ...kids) => el.replaceChildren(...kids.flat().filter((k) => k != null && k !== false));
  const fmt = (n) => Number(n || 0).toLocaleString("ja-JP");
  // the end of a path is what tells folders apart; the whole path is in the tooltip and the details
  const shortPath = (p) => {
    const parts = String(p).split(/[\\/]/).filter(Boolean);
    return parts.length > 4 ? `${parts[0]}\\…\\${parts.slice(-3).join("\\")}` : String(p);
  };
  // fzf-like matching: each space-separated word must match as an in-order subsequence of the
  // path. A match at the start of a segment (after \ / _ - or a space) or right after the
  // previous matched character scores higher, so "specv2" ranks specs_v2 above s-p-e-c-v-2.
  const fold = (t) => String(t).normalize("NFKC").toLowerCase();
  const matchWord = (word, text, from) => {
    // the best of: greedy from each place the first character occurs (texts here are short)
    let best = null;
    for (let start = text.indexOf(word[0], from); start !== -1; start = text.indexOf(word[0], start + 1)) {
      const at = [start];
      let i = start;
      for (const ch of word.slice(1)) {
        i = text.indexOf(ch, i + 1);
        if (i === -1) break;
        at.push(i);
      }
      if (at.length !== word.length) break;
      let score = 0;
      at.forEach((pos, n) => {
        score += 1;
        if (pos === 0 || "\\/_- .".includes(text[pos - 1])) score += 3;
        if (n && pos === at[n - 1] + 1) score += 2;
        else if (n) score -= Math.min(3, (pos - at[n - 1]) / 8);
      });
      if (!best || score > best.score) best = { score, at };
    }
    return best;
  };
  const fuzzy = (query, path) => {
    const words = fold(query).split(/\s+/).filter(Boolean);
    if (!words.length) return { score: 0, at: [] };
    const text = fold(path);
    let score = 0;
    const at = [];
    for (const word of words) {
      const m = matchWord(word, text, 0);
      if (!m) return null;
      score += m.score;
      at.push(...m.at);
    }
    // the folder's own name counts more than the folders above it
    const nameStart = String(path).replace(/[\\/]+$/, "").search(/[^\\/]*$/);
    score += at.filter((i) => i >= nameStart).length;
    score -= text.length / 1000;  // of equal matches, the shorter path first
    return { score, at };
  };
  // text with the matched characters (positions from ``offset`` in the full string) marked
  const marked = (text, at, offset = 0) => {
    const hits = new Set(at.map((i) => i - offset));
    const out = [];
    let run = "", inMark = false;
    const flush = () => { if (run) out.push(inMark ? h("mark", { text: run }) : run); run = ""; };
    [...text].forEach((ch, i) => {
      const hit = hits.has(i);
      if (hit !== inMark) { flush(); inMark = hit; }
      run += ch;
    });
    flush();
    return out;
  };

  const base = (p) => String(p).replace(/[\\/]+$/, "").split(/[\\/]/).pop() || String(p);
  const VIEW_TOGETHER = 10;  // hits put on one reading page by the button under the list
  // how a source names its file (the settings' choice; see settings.cite_name): its name, its
  // path from the outermost indexed folder it lies in, or the whole path
  const CITE_MODES = ["name", "root", "full"];
  let citeMode = "root";
  const citeName = (path) => {
    if (citeMode === "full") return String(path);
    if (citeMode === "root" && data) {
      const key = keyOf(path);
      const tops = data.roots.filter((r) => key.startsWith(`${keyOf(r.path)}\\`)).sort((a, b) => a.path.length - b.path.length);
      if (tops.length) return `${base(tops[0].path)}\\${String(path).slice(String(tops[0].path).replace(/[\\/]+$/, "").length).replace(/^[\\/]+/, "")}`;
    }
    return base(path);
  };
  // a letter key, by its place on the keyboard (whatever the layout or Shift make of it) or by the letter
  const letter = (e, x) => e.code === `Key${x.toUpperCase()}` || String(e.key).toLowerCase() === x;
  // a key pressed while a Japanese conversion is open (229: the key the IME took for itself)
  const composing = (e) => e.isComposing || e.keyCode === 229;
  // the two folders a file lies in: what tells hits apart in a list (the full path is the title)
  const nearDir = (p) => {
    const parts = String(p).split(/[\\/]/).filter(Boolean).slice(0, -1);
    return parts.length > 2 ? `…\\${parts.slice(-2).join("\\")}` : parts.join("\\");
  };
  const keyOf = (p) => String(p).replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
  const ago = (t, now) => {
    if (!t) return "未更新";
    const s = Math.max(0, now - t);
    if (s < 60) return "たった今";
    if (s < 3600) return `${Math.floor(s / 60)} 分前`;
    if (s < 86400) return `${Math.floor(s / 3600)} 時間前`;
    if (s < 172800) return "昨日";
    if (s < 30 * 86400) return `${Math.floor(s / 86400)} 日前`;
    const d = new Date(t * 1000);
    return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}`;
  };
  const kindName = (ext) => ext || "(拡張子なし)";
  const seconds = (sec) => (sec < 0.1 ? "0.1 秒未満" : sec < 60 ? `${sec.toFixed(1)} 秒` : duration(sec));
  const share = (part, whole) => (whole ? Math.round((part / whole) * 100) : 0);
  // the largest kind in the accent, the next ones in steps of the link colour, the rest grey
  const SHADES = ["var(--marker)", "var(--blue)", "color-mix(in srgb, var(--blue) 60%, var(--bg))",
    "color-mix(in srgb, var(--blue) 35%, var(--bg))"];
  const OTHER = "var(--muted)";
  const duration = (sec) => {
    sec = Math.max(1, Math.round(sec));
    if (sec < 60) return `${sec} 秒`;
    const m = Math.round(sec / 60);
    return m < 60 ? `${m} 分` : `${Math.floor(m / 60)} 時間 ${m % 60} 分`;
  };

  // ---- the bridge
  let api = null;
  const ready = (async () => {
    for (let i = 0; i < 200; i++) {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.overview) { api = window.pywebview.api; return; }
      await new Promise((r) => setTimeout(r, 50));
    }
    throw new Error("この画面からは操作できません（ウィンドウを開き直してください）");
  })();
  const reason = (e) => String((e && e.message) || e || "").replace(/^[A-Za-z]+Error:\s*/, "");

  // ---- toast, with an optional action (undo)
  const toastBox = $("#toast");
  let toastTimer = 0;
  // a time as month/day hour:minute, for when a folder searched once leaves the index
  const clock = (t) => { const d = new Date(t * 1000), two = (n) => String(n).padStart(2, "0");
    return `${d.getMonth() + 1}/${d.getDate()} ${two(d.getHours())}:${two(d.getMinutes())}`; };
  // what went wrong stays until it is closed: it is read when one looks back, not only at once
  const toast = (message, action, error = false) => {
    if (!error && !action && !toastBox.hidden && toastBox.classList.contains("error")) {
      // an error still showing is not replaced by news after it: the news goes under it for a moment
      const line = h("span", { class: "toast-also", text: message });
      toastBox.append(line);
      setTimeout(() => line.remove(), 4000);
      return;
    }
    toastBox.replaceChildren(h("span", { text: message }));
    toastBox.classList.toggle("error", error);
    toastBox.setAttribute("role", error ? "alert" : "status");
    if (action) {
      toastBox.append(h("button", { type: "button", text: action.label, onclick: () => { toastBox.hidden = true; action.run(); } }));
    }
    if (error) toastBox.append(h("button", { type: "button", class: "toast-close", text: "×", "aria-label": "閉じる", title: "閉じる",
      onclick: () => { toastBox.hidden = true; } }));
    toastBox.hidden = false;
    clearTimeout(toastTimer);
    if (!error) toastTimer = setTimeout(() => { toastBox.hidden = true; }, action ? 8000 : 4000);
  };
  const failed = (message) => (e) => toast(`${message}: ${reason(e)}`, null, true);
  // opening a page or a file can take seconds (Word and PowerPoint are exported first): past a
  // moment, a turning mark says it is under way, until the toast that says how it went; a second
  // press meanwhile opens nothing twice
  let openingNow = "";  // the label of what is being opened, while it is
  let openingSince = 0;
  let openingTick = 0;
  const OPENING_COUNT_FROM = 3;  // seconds: past them the toast counts the seconds, which shows it is not stuck
  const showOpening = (label) => {
    const text = h("span", { text: label });
    toastBox.classList.remove("error");
    toastBox.setAttribute("role", "status");
    toastBox.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), text);
    toastBox.hidden = false;
    clearTimeout(toastTimer);  // stays until the outcome replaces it
    clearInterval(openingTick);
    openingTick = setInterval(() => {
      const seconds = Math.floor((Date.now() - openingSince) / 1000);
      if (seconds >= OPENING_COUNT_FROM) text.textContent = `${label}（${seconds} 秒）`;
    }, 1000);
  };
  const opening = (label, run) => {
    if (openingNow) { showOpening(openingNow); return Promise.resolve(); }  // still under way: say so again
    openingNow = label;
    openingSince = Date.now();
    document.body.classList.add("opening");
    const shown = setTimeout(() => showOpening(label), 150);
    return run().finally(() => {
      clearTimeout(shown);
      clearInterval(openingTick);
      openingNow = "";
      document.body.classList.remove("opening");
    });
  };

  // ---- confirmation
  const dialog = $("#confirm");
  // a question with two ways on besides やめる: answers "ok", "alt" or "cancel"
  const chooseAction = (title, text, okLabel, altLabel, danger) => new Promise((resolve) => {
    $("#confirm-title").textContent = title;
    $("#confirm-text").textContent = text;
    const ok = $("#confirm-ok");
    ok.textContent = okLabel;
    ok.className = danger ? "btn danger" : "btn primary";
    const alt = $("#confirm-alt");
    alt.hidden = !altLabel;
    alt.textContent = altLabel || "";
    dialog.returnValue = "cancel";
    dialog.onclose = () => resolve(dialog.returnValue || "cancel");
    dialog.showModal();
    $("button[value=cancel]", dialog).focus();
  });
  const confirmAction = (title, text, okLabel, danger) => chooseAction(title, text, okLabel, null, danger).then((r) => r === "ok");

  // ---- settings: the reading window's, filled through .value / .checked only
  const settingsBox = $("#settings");
  const settingsForm = $("form", settingsBox);
  const field = (name) => settingsForm.elements.namedItem(name);
  const settingsError = $("#settings-error");
  const showSettingsError = (e) => { settingsError.textContent = reason(e); settingsError.hidden = false; };
  const pdfMode = (mode) => {
    $(`input[name=pdfmode][value=${mode}]`, settingsForm).checked = true;
    // a disabled fieldset: its fields and 試す are out of Tab's way too, not only greyed
    $("#settings-custom").disabled = mode === "auto";
  };
  const settingsValues = () => {
    const auto = $("input[name=pdfmode][value=auto]", settingsForm).checked;
    return {
      pdf_program: auto ? "" : field("program").value,
      pdf_args: auto ? "" : field("args").value,
      title: field("title").value,
      viewer: $("input[name=viewer]:checked", settingsForm).value,
      arrival: $("input[name=arrival]:checked", settingsForm).value,
      copy_caption: field("caption").checked,
      cite_path: $("input[name=cite]:checked", settingsForm).value,
      count_pictures: field("pictures").checked,
      doc_reader: field("docfast").checked ? "fast" : "office",
    };
  };
  let settingsAsOpened = "";  // the values the dialog opened with: Esc asks before dropping others
  const openSettings = () => api.settings().then((current) => {
    field("program").value = current.pdf_program;
    field("args").value = current.pdf_args;
    field("title").value = current.title;
    field("caption").checked = current.copy_caption !== false;
    field("pictures").checked = current.count_pictures !== false;
    field("docfast").checked = current.doc_reader === "fast";
    $(`input[name=cite][value=${CITE_MODES.includes(current.cite_path) ? current.cite_path : "root"}]`, settingsForm).checked = true;
    $(`input[name=viewer][value=${current.viewer === "browser" ? "browser" : "window"}]`, settingsForm).checked = true;
    $(`input[name=arrival][value=${["show", "focus", "flash"].includes(current.arrival) ? current.arrival : "show"}]`, settingsForm).checked = true;
    pdfMode(current.pdf_program ? "custom" : "auto");
    settingsError.hidden = true;
    $("#settings-tried").hidden = true;
    settingsAsOpened = JSON.stringify(settingsValues());
    settingsBox.showModal();
    docCheck(false);
  }).catch(failed("設定を開けませんでした"));
  settingsForm.querySelectorAll("input[name=pdfmode]").forEach((r) => r.addEventListener("change", () => pdfMode(r.value)));
  field("program").addEventListener("change", () => {
    if (!field("args").value.trim()) api.preset(field("program").value).then((a) => { field("args").value = a; });
  });
  $("#settings-browse").addEventListener("click", () => api.choose_program().then((chosen) => {
    if (!chosen) return;
    field("program").value = chosen;
    return api.preset(chosen).then((a) => { field("args").value = a; });
  }).catch(showSettingsError));
  $("#settings-try").addEventListener("click", () => {
    // the first PDF the last search found, whichever hit is chosen: what the button says
    const hits = results && results.hits ? results.hits : [];
    const hit = hits.find((x) => /\.pdf$/i.test(String(x.path)));
    if (!hit) { showSettingsError("検索タブで PDF が見つかる検索をすると、その 1 件目で試せます"); return; }
    settingsError.hidden = true;
    // said in the dialog: a toast would sit behind it
    api.try_pdf(field("program").value, field("args").value, hit.n)
      .then((r) => { $("#settings-tried").textContent = r; $("#settings-tried").hidden = false; }).catch(showSettingsError);
  });
  // Esc closes a dialog at once: with something changed in it, it asks first
  settingsBox.addEventListener("cancel", (e) => {
    if (JSON.stringify(settingsValues()) === settingsAsOpened) return;
    e.preventDefault();
    confirmAction("変更を捨てますか？", "設定に保存していない変更があります。", "捨てる", true)
      .then((ok) => { if (ok) settingsBox.close(); else field("title").focus(); });
  });
  $("#settings-cancel").addEventListener("click", () => settingsBox.close());
  settingsForm.addEventListener("submit", (e) => {
    e.preventDefault();  // the dialog closes once the settings are saved, not before
    api.save_settings(settingsValues())
      .then((saved) => { citeMode = saved.cite_path; settingsBox.close(); toast("設定を保存しました"); }).catch(showSettingsError);
  });
  // whether this PC's .doc and .ppt read without Office as Office reads them: checked in the
  // window, a file at a time through Word or PowerPoint, so it is followed while the dialog is open
  let docTimer = 0;
  const docState = $("#settings-doc-state");
  const docCheck = (start) => api.doc_check(start).then((job) => {
    clearTimeout(docTimer);
    const button = $("#settings-doc-check");
    button.disabled = Boolean(job.running);
    if (!job.running && !job.result && !job.error) { docState.hidden = true; return; }
    docState.hidden = false;
    if (job.running) {
      setText(docState, job.total ? `確かめています… ${fmt(job.done)} / ${fmt(job.total)} 件（Word・PowerPoint で 1 件ずつ読むため、数分かかることがあります）`
        : "確かめるファイルを探しています…");
      if (settingsBox.open) docTimer = setTimeout(() => docCheck(false), 1000);
      return;
    }
    if (job.error) { setText(docState, job.error); return; }
    const r = job.result;
    const left = Object.values(r.to_office || {}).reduce((n, k) => n + k, 0);
    const failedNote = r.office_failed.length ? `Office で開けなかったファイルが ${r.office_failed.length} 件あります。` : "";
    setText(docState, `${fmt(r.total)} 件のうち ${fmt(r.checked)} 件を確かめました。`
      + (r.differ.length ? `${r.differ.length} 件が Office と違って読めました。この項目はオフのままにしてください。`
        : r.same ? `Office と同じに読めました（${fmt(r.same)} 件。Office に任せるもの ${fmt(left)} 件）。オンにしてかまいません。`
        : "Office なしで読めるファイルはありませんでした。") + failedNote);
  }).catch(showSettingsError);
  $("#settings-doc-check").addEventListener("click", () => docCheck(true));

  // ---- state
  let data = null;
  const checks = new Map();  // folder key -> {state: "checking" | "done" | "error", result, at}
  const rows = new Map();    // folder key -> row parts
  const expanded = new Set();
  const loaded = new Map();  // folder key -> unreadable list, loaded when the row is opened
  const costs = new Map();   // folder key -> where its reading time went, loaded when the row is opened
  const subs = new Map();    // folder key -> its largest folders and the folders tools made in it, loaded when opened
  const loadSubs = (root, parts) => api.subfolders(root.path).then((r) => {
    subs.set(keyOf(root.path), { ...r, at: root.files });
    parts.sig = "";
    fillRow(parts.root, parts);
  }).catch(() => {});  // the details show without them
  const gone = new Set();    // folders seen missing: read again by themselves once they are back
  const loadCost = (root, parts) => api.times(root.path).then((t) => {
    costs.set(keyOf(root.path), t);
    parts.sig = "";
    fillRow(parts.root, parts);
  }).catch(failed("読み込み時間を表示できませんでした"));
  let lastCurrent = null;

  const readerOf = () => (data && data.reader) || null;
  // folders inside another indexed folder: their files are the outer folder's too, so they are
  // shown under it (folded until opened), checked with it and counted once
  const within = (key, outer) => key.startsWith(`${outer}\\`);
  const topOf = (root) => {
    let r = root;
    while (r && r.parent) r = data.roots.find((x) => keyOf(x.path) === keyOf(r.parent)) || null;
    return r || root;
  };
  const kidsOf = (root) => data.roots.filter((r) => r.parent && keyOf(r.parent) === keyOf(root.path));
  const inner = (root) => data.roots.filter((r) => within(keyOf(r.path), keyOf(root.path)));
  const openKids = new Set();  // folders whose inner folders are shown
  const depthOf = (root) => { let n = 0; for (let r = root; r && r.parent; n++) r = data.roots.find((x) => keyOf(x.path) === keyOf(r.parent)); return n; };
  const label = (root) => {
    if (!root.parent) return root.name;
    const outer = String(root.parent).replace(/[\\/]+$/, "");
    return String(root.path).slice(outer.length).replace(/^[\\/]+/, "") || root.name;
  };
  // folders handed to the reader from this window, until it is seen to have finished them:
  // a folder with nothing to read is done within the polling gap, so without this the button
  // would seem to do nothing
  const requested = new Map();  // folder key -> {name, at, seen}
  const handedOver = (key) => {
    const reader = readerOf();
    return Boolean(reader && ((reader.current && keyOf(reader.current) === key) || reader.queued.some((q) => keyOf(q) === key)));
  };

  const statusOf = (root) => {
    const key = keyOf(root.path);
    const reader = readerOf();
    if (!root.exists) return { cls: "missing", text: "フォルダが見つかりません" };
    if (reader && reader.current && (keyOf(reader.current) === key || within(key, keyOf(reader.current)))) {
      const pct = reader.total ? Math.floor((reader.done / reader.total) * 100) : 0;
      return { cls: "reading", text: reader.total ? `更新中 ${pct}%` : "変更を確認中", busy: true };
    }
    if (reader && reader.current && within(keyOf(reader.current), key)) {
      return { cls: "reading", text: "中のフォルダを更新中", busy: true };
    }
    if (reader && reader.queued.some((q) => keyOf(q) === key)) return { cls: "queued", text: "順番待ち", busy: true };
    if (requested.has(key)) return { cls: "queued", text: "更新を準備中", busy: true };
    const check = checks.get(key);
    if (!check || check.state === "checking") return { cls: "", text: "確認中…" };
    if (check.state === "error") return { cls: "", text: "確認できませんでした", title: check.result };
    const r = check.result;
    if (!r.exists) return { cls: "missing", text: "フォルダが見つかりません" };
    const n = r.new + r.changed + r.gone;
    if (!n) return { cls: "fresh", text: "最新" };
    const parts = [r.new && `追加 ${fmt(r.new)} 件`, r.changed && `変更 ${fmt(r.changed)} 件`, r.gone && `削除 ${fmt(r.gone)} 件`]
      .filter(Boolean).join("、");
    return { cls: "changed", text: `変更 ${fmt(n)} 件`, title: parts, changes: n };
  };

  // ---- change checks, two at a time, never for a folder being read
  const waiting = [];
  let checking = 0;
  const queueCheck = (path) => {
    const root = data && data.roots.find((r) => keyOf(r.path) === keyOf(path));
    const top = root ? topOf(root) : null;
    if (top) path = top.path;
    const key = keyOf(path);
    if (waiting.some((p) => keyOf(p) === key)) return;
    checks.set(key, { state: "checking", at: Date.now() });
    if (top) for (const r of inner(top)) checks.set(keyOf(r.path), { state: "checking", at: Date.now() });
    waiting.push(path);
    pump();
  };
  const checked = (path, result) => {
    const at = Date.now();
    checks.set(keyOf(path), { state: "done", result, at });
    const found = new Map(Object.entries(result.inside || {}).map(([p, r]) => [keyOf(p), r]));
    const root = data && data.roots.find((r) => keyOf(r.path) === keyOf(path));
    for (const r of root ? inner(root) : []) {
      const k = keyOf(r.path);
      checks.set(k, found.has(k) ? { state: "done", result: found.get(k), at } : { state: "error", result: "もう一度確認してください", at });
    }
  };
  const pump = () => {
    while (checking < 2 && waiting.length) {
      const path = waiting.shift();
      checking++;
      api.changes(path)
        .then((result) => checked(path, result))
        .catch((e) => checks.set(keyOf(path), { state: "error", result: reason(e), at: Date.now() }))
        .finally(() => { checking--; render(); pump(); });
    }
    render();
  };
  const recheckAll = () => { if (data) data.roots.filter((r) => r.exists && !r.parent).forEach((r) => queueCheck(r.path)); };

  // ---- actions
  const update = (paths, said) => api.update(paths).then(() => {
    paths.forEach((p) => { checks.delete(keyOf(p)); requested.set(keyOf(p), { name: base(p), at: Date.now(), seen: false }); });
    toast(said || (paths.length === 1 ? `「${base(paths[0])}」を更新します` : `${paths.length} つのフォルダを更新します`));
    refresh();
  }).catch(failed("更新を始められませんでした"));

  const stop = () => api.stop().then(() => {
    toast("更新を中止しました。ここまでに読み込んだ分は検索に使えます。続きは次の検索か「更新」で再開します");
    refresh();
  }).catch(failed("中止できませんでした"));

  // what adding a folder came to: added, there already, or holding folders tools made, which are
  // offered to be left out before anything is read
  const added = async (r) => {
    if (r.known) { toast(`「${base(r.known)}」はもうインデックスにあります`); return; }
    if (r.not_folder) { toast(`「${base(r.not_folder)}」はフォルダではありません。フォルダをドロップしてください`, null, true); return; }
    if (r.error) { toast(`フォルダを追加できませんでした: ${r.error}`, null, true); return; }
    if (r.propose) {
      const lines = r.propose.map((f) => `・${f.pattern}（${f.folders} か所。例: ${f.example}）`).join("\n");
      const choice = await chooseAction("自動で作られたらしいフォルダを除外しますか？",
        `「${base(r.folder)}」の中に、ツールが作るような名前のフォルダがあります。\n${lines}\n`
          + "除外すると、その中のファイルは検索に出ません。除外はあとで「除外するもの」から外せます。",
        "除外して追加", "そのまま追加");
      if (choice === "cancel") return;
      try { r = await api.add_proposed(r.folder, choice === "ok"); } catch (e) { failed("フォルダを追加できませんでした")(e); return; }
    }
    if (!r.added) return;
    const out = r.left_out && r.left_out.length ? `（${r.left_out.join("、")} を除外）` : "";
    toast(`「${base(r.added)}」を追加しました${out}。更新が終わる前でも、読み込めた分から検索できます`);
    refresh();
  };
  const addFolder = () => api.add_folder().then(added).catch(failed("フォルダを追加できませんでした"));
  // folders dropped on the window: the window hands their paths over (see manage.run)
  window.__docwhereDropped = async (results) => {
    if (tab !== "folders") showTab("folders");
    for (const r of results) await added(r);
  };
  const dragging = (e) => Boolean(e.dataTransfer && [...e.dataTransfer.types].includes("Files"));
  document.addEventListener("dragover", (e) => {
    if (!dragging(e)) return;
    e.preventDefault();  // a file let go of here is not opened in place of the page
    e.dataTransfer.dropEffect = "copy";
    $("#app").classList.add("dropping");
  });
  document.addEventListener("dragleave", (e) => { if (!e.relatedTarget) $("#app").classList.remove("dropping"); });
  document.addEventListener("drop", (e) => {
    $("#app").classList.remove("dropping");
    if (dragging(e)) e.preventDefault();
  });
  // a folder that moved: the new place takes its place, with its exclusions and the map's rows
  const relocate = (root) => api.relocate(root.path).then((r) => {
    if (!r.moved) return;
    expanded.delete(keyOf(root.path));
    gone.delete(keyOf(root.path));
    const rows = r.map_rows ? `地図の ${r.map_rows} 行も書き換えました。` : "";
    toast(`「${label(root)}」の場所を ${r.moved} に変えました。除外はそのまま引き継ぎ、変わったファイルだけ読み込み直します。${rows}`
      + (r.map_error ? r.map_error : ""), null, Boolean(r.map_error));
    if (map.loaded && !mapDirty()) loadMap(false);
    refresh();
  }).catch(failed("場所を変えられませんでした"));

  const addExclude = (root, input) => {
    const pattern = input.value.trim();
    if (!pattern) { input.focus(); return; }
    api.add_exclude(root.path, pattern).then((r) => {
      input.value = "";
      if (!r.added.length) { toast(`「${pattern}」はもう除外しています`); return; }
      const dropped = r.dropped ? `（インデックスから ${fmt(r.dropped)} 件外しました）` : "";
      toast(`「${pattern}」を除外しました${dropped}`, { label: "元に戻す", run: () => removeExclude(root, pattern, true) });
      checks.delete(keyOf(root.path));
      refresh().then(() => queueCheck(root.path));
    }).catch(failed("除外できませんでした"));
  };
  const removeExclude = (root, pattern, quiet) => api.remove_exclude(root.path, pattern).then(() => {
    if (!quiet) {
      toast(`「${pattern}」の除外をやめました。次の更新から検索に含めます`, {
        label: "元に戻す", run: () => api.add_exclude(root.path, pattern).then(() => refresh().then(() => queueCheck(root.path)))
          .catch(failed("除外し直せませんでした")) });
    }
    refresh().then(() => queueCheck(root.path));
  }).catch(failed("除外をやめられませんでした"));

  const rebuild = async (root) => {
    const ok = await confirmAction(`「${root.name}」を作り直しますか？`,
      `${fmt(root.files)} 件のファイルをすべて読み込み直します。除外の設定は残ります。\n終わる前でも、読み込めた分から検索できます。`, "作り直す");
    if (!ok) return;
    api.rebuild(root.path).then(() => { toast(`「${root.name}」を作り直しています`); refresh(); }).catch(failed("作り直せませんでした"));
  };
  const forget = async (root) => {
    const outer = root.parent ? base(root.parent) : null;
    const kids = inner(root).length;
    const text = outer
      ? `「${outer}」の中にあるので、ファイルは「${outer}」の一部として検索に残ります。一覧から外れ、このフォルダに設定した除外は消えます。`
      : "このフォルダは検索の対象から外れます。ファイル自体は削除されません。\nこのフォルダに設定した除外も消えます。"
        + (kids ? `\n中のフォルダ ${kids} か所も一緒に外れます。` : "");
    const ok = await confirmAction(`「${label(root)}」をインデックスから外しますか？`, text, "外す", true);
    if (!ok) return;
    api.forget(root.path).then(() => {
      expanded.delete(keyOf(root.path));
      toast(outer ? `「${label(root)}」を一覧から外しました（「${outer}」の一部として検索できます）` : `「${root.name}」をインデックスから外しました`);
      refresh();
    }).catch(failed("インデックスから外せませんでした"));
  };
  // a network folder can take a while to answer: say so at once, then what was opened
  const reveal = (path) => { toast("エクスプローラーで開いています…"); return api.reveal(path).then(toast).catch(failed("開けませんでした")); };

  // ---- rendering: rows are kept and updated in place, so focus and typed text survive refreshes
  let totals = null;  // where the whole index spends its time; asked for when it may have changed
  const loadTotals = () => api.times(null).then((t) => { totals = t; renderCosts(); }).catch(() => {});
  const renderCosts = () => {
    const box = $("#costs");
    if (!totals || !data || !data.roots.length) { box.hidden = true; return; }
    box.hidden = false;
    if (!totals.total) {
      put(box, h("p", { class: "costs-head", text: "読み込みにかかった時間は、次に更新したファイルから記録されます。全体を測るには、フォルダを「作り直す」と記録されます。" }));
      return;
    }
    const top = totals.kinds.slice(0, SHADES.length);
    const rest = totals.kinds.slice(SHADES.length);
    const parts = top.map((k, i) => ({ label: kindName(k.ext), files: k.files, seconds: k.seconds, color: SHADES[i] }));
    if (rest.length) {
      parts.push({ label: "その他", files: rest.reduce((n, k) => n + k.files, 0),
        seconds: rest.reduce((n, k) => n + k.seconds, 0), color: OTHER });
    }
    put(box,
      h("p", { class: "costs-head" }, h("strong", { text: "読み込みにかかった時間" }), `合計 ${duration(totals.total)}`),
      h("div", { class: "share", role: "img", "aria-label": parts.map((x) => `${x.label} ${share(x.seconds, totals.total)}%`).join("、") },
        parts.map((x) => h("span", { style: `width:${(x.seconds / totals.total) * 100}%;background:${x.color}`,
          title: `${x.label} ${share(x.seconds, totals.total)}%（${fmt(x.files)} 件、${duration(x.seconds)}）` }))),
      h("ul", { class: "legend" }, parts.map((x) => h("li", { style: `--dot:${x.color}` },
        `${x.label} ${share(x.seconds, totals.total)}% `, h("small", { text: `${fmt(x.files)} 件、${duration(x.seconds)}` })))),
    );
  };

  const band = $("#band");
  // built once and written into: made anew every second, its 中止 button would lose the keyboard
  const bandParts = {
    title: h("p", { class: "band-title" }),
    count: h("span", { class: "band-count" }),
    fill: h("span"),
    pace: h("span"),
    files: h("ul", { class: "band-files" }),
  };
  bandParts.bar = h("div", { class: "bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100" }, bandParts.fill);
  band.append(h("div", { class: "band-top" }, bandParts.title, bandParts.count), bandParts.bar,
    h("div", { class: "band-meta" }, bandParts.pace, h("button", { type: "button", class: "btn", text: "中止", onclick: () => stop() })),
    bandParts.files);
  const setText = (el, text) => { if (el.textContent !== text) el.textContent = text; };
  // the band changes every second, so it is not read aloud: only a start is said, here (the end is
  // said by the toast that tells it)
  let saidReading = "";
  const renderBand = () => {
    const reader = readerOf();
    band.hidden = !reader;
    const now = reader ? keyOf(reader.current || "") : "";
    if (now !== saidReading) {
      if (reader && reader.current) setText($("#reading-live"), `「${base(reader.current)}」の読み込みを始めました`);
      saidReading = now;
    }
    if (!reader) return;
    const name = reader.current ? base(reader.current) : "フォルダ";
    const scanning = !reader.total;
    const pct = scanning ? 0 : Math.min(100, (reader.done / reader.total) * 100);
    const left = reader.total - reader.done;
    // the reader estimates again as files finish, weighing each file left by its kind
    const secondsLeft = reader.seconds_left;
    const perSecond = reader.rate ? `毎秒 ${reader.rate >= 10 ? fmt(Math.round(reader.rate)) : reader.rate.toFixed(1)} 件` : "";
    const pace = scanning ? "対象のファイルを数えています"
      : secondsLeft == null || !reader.done ? "残り時間を見積もっています"
      : left <= 0 ? "仕上げています"
      : `残り約 ${secondsLeft < 1 ? "1 秒" : duration(secondsLeft)}` + (perSecond ? `（${perSecond}）` : "");
    const next = reader.queued.length ? `次は ${reader.queued.map((q) => `「${base(q)}」`).join("、")}` : "";
    const slow = reader.reading.filter(([, s]) => s >= 5);
    setText(bandParts.title, scanning ? `「${name}」の変更を確認しています` : `「${name}」を更新しています`);
    setText(bandParts.count, scanning ? "" : `${fmt(reader.done)} / ${fmt(reader.total)} 件`);
    bandParts.bar.classList.toggle("scanning", scanning);
    bandParts.bar.setAttribute("aria-label", `「${name}」の更新`);
    if (scanning) bandParts.bar.removeAttribute("aria-valuenow");
    else bandParts.bar.setAttribute("aria-valuenow", String(Math.round(pct)));
    bandParts.fill.style.width = scanning ? "" : `${pct}%`;
    setText(bandParts.pace, [pace, next].filter(Boolean).join("。"));
    bandParts.files.hidden = !slow.length;
    put(bandParts.files, slow.map(([p, s]) => h("li", { class: s >= 60 ? "slow" : null,
      text: `${base(p)} を読み込み中（${duration(s)}）${s >= 60 ? "。3 分を超えたファイルは読み飛ばし、読めないファイルとして記録します" : ""}` })));
  };

  const moreUnreadable = (root, parts, n) => h("button", { type: "button", text: `ほか ${fmt(n)} 件も表示`,
    onclick: () => api.unreadable(root.path, true).then((r) => { loaded.set(keyOf(root.path), r); parts.sig = ""; fillRow(parts.root, parts); })
      .catch(failed("読めないファイルを表示できませんでした")) });
  const leaveOut = (root, pattern) => {
    const input = h("input");
    input.value = pattern;
    addExclude(root, input);
  };
  // the folders that make up most of a folder, and the ones tools made, each left out at a click
  const subsSection = (root) => {
    const s = subs.get(keyOf(root.path));
    if (!s || !root.exists) return null;
    const set = new Set(root.excludes.map((x) => x.pattern.toLowerCase()));
    const row = (name, files, pattern, why) => h("li", {},
      h("span", { class: "sub-name", text: name, title: why }),
      h("small", { text: `${fmt(files)} 件（${share(files, s.files)}%）` }),
      set.has(pattern.toLowerCase()) ? h("small", { text: "除外しています" })
        : h("button", { type: "button", class: "btn quiet", text: "除外", "aria-label": `「${name}」を除外`,
          title: `${why}。除外すると、次の更新を待たずに検索から外れます`, onclick: () => leaveOut(root, pattern) }));
    const largest = s.largest.filter((f) => f.files > 1);
    if (!largest.length && !s.generated.length) return null;
    return h("section", {}, h("h3", { text: "ファイルの多いフォルダ" }),
      h("ul", { class: "subs" },
        s.generated.map((g) => row(`${g.pattern}（自動で作られたらしいフォルダ）`, g.files, g.pattern, `この名前のフォルダを、どの深さでも除外します`)),
        largest.map((f) => row(f.name, f.files, f.pattern, `「${f.name}」という名前のフォルダを、どの深さでも除外します`))));
  };
  const detailsOf = (root, parts) => {
    const key = keyOf(root.path);
    const box = parts.details;
    // keep the pattern being typed across refreshes
    const typed = box.querySelector("input") ? box.querySelector("input").value : "";
    const hadFocus = box.contains(document.activeElement) && document.activeElement.tagName === "INPUT";
    const input = h("input", { type: "text", placeholder: "例: 旧版、*_bak*、old/2019", "aria-label": `${root.name} で除外するもの` });
    input.value = typed;
    input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !composing(e)) addExclude(root, input); });
    const chips = root.excludes.map((x) => h("li", { class: "chip" },
      h("span", { text: x.pattern }),
      x.matched ? h("small", { text: `${fmt(x.matched)} か所` }) : null,
      h("button", { type: "button", "aria-label": `${x.pattern} の除外をやめる`, title: "除外をやめる", text: "×",
        onclick: (e) => { e.stopPropagation(); removeExclude(root, x.pattern); } })));
    const errors = loaded.get(key);
    const errorList = root.errors === 0 ? h("p", { class: "none", text: "ありません" })
      : !errors ? h("p", { class: "none", text: "取得しています…" })
      : h("ul", { class: "errors" }, errors.files.map((f) => h("li", {},
          h("button", { type: "button", text: base(f.path), title: `${f.path}\nエクスプローラーで表示`, onclick: () => reveal(f.path) }),
          h("span", { text: f.error }))),
          errors.count > errors.files.length ? h("li", {}, moreUnreadable(root, parts, errors.count - errors.files.length)) : null);
    const cost = costs.get(key);
    let costSection = null;
    const slow = cost ? cost.slowest.filter((f) => f.seconds >= 1) : [];  // a list of 0.1 s files tells nothing
    if (cost && cost.total) {
      costSection = h("section", {}, h("h3", { text: `読み込みにかかった時間（合計 ${duration(cost.total)}）` }),
        h("table", { class: "cost-table" },
          h("thead", {}, h("tr", {}, ["形式", "件数", "合計", "1 件平均", "割合"].map((t) => h("th", { text: t })))),
          h("tbody", {}, cost.kinds.map((k) => h("tr", {},
            h("td", { text: kindName(k.ext) }), h("td", { text: `${fmt(k.files)} 件` }), h("td", { text: duration(k.seconds) }),
            h("td", { text: seconds(k.average) }),
            h("td", { class: "pct" }, h("span", {}, h("span", { class: "track" }, h("i", { style: `width:${share(k.seconds, cost.total)}%` })),
              h("b", { text: `${share(k.seconds, cost.total)}%` }))))))),
        slow.length ? h("h3", { text: "1 秒以上かかったファイル（長い順）", style: "margin-top:12px" }) : null,
        slow.length ? h("ul", { class: "slow-files" }, slow.map((f) => h("li", {},
          h("button", { type: "button", text: base(f.path), title: `${f.path}\nエクスプローラーで表示`, onclick: () => reveal(f.path) }),
          f.error && /timed out/.test(f.error) ? h("span", { class: "gave-up", text: `${seconds(f.seconds)}で打ち切り` })
            : h("span", { text: seconds(f.seconds) })))) : null);
    } else if (cost) {
      costSection = h("section", {}, h("h3", { text: "読み込みにかかった時間" }),
        h("p", { class: "none", text: "まだ記録がありません。次に更新したファイルから記録されます（全体を測るには「作り直す」）。" }));
    }
    // not reachable: why, what happens when it is back, and the two ways on
    const missing = root.exists ? null : h("section", { class: "gone" }, h("h3", { text: "フォルダが見つかりません" }),
      h("p", { class: "none", text: "ドライブや共有フォルダがつながっていないか、フォルダが移されたか消されました。"
        + "つながったら自動で読み込み直します。" }),
      h("div", { class: "ops" },
        root.parent ? null : h("button", { type: "button", class: "btn primary", text: "場所が変わった…",
          title: "新しい場所を選ぶと、除外と地図の行を引き継ぎ、変わったファイルだけ読み込み直します", onclick: () => relocate(root) }),
        h("button", { type: "button", class: "btn danger", text: "インデックスから外す", onclick: () => forget(root) })));
    put(box,
      missing,
      h("section", {}, h("h3", { text: "除外するもの" }),
        chips.length ? h("ul", { class: "chips" }, chips) : h("p", { class: "none", text: "除外しているものはありません" }),
        // what to leave out is set on a folder that can be reached: it is checked against it
        root.exists ? h("div", { class: "add-row" }, input, h("button", { type: "button", class: "btn", text: "追加", onclick: () => addExclude(root, input) })) : null,
        h("p", { class: "hint", text: "名前はどの深さのフォルダやファイルにも当たります。/ を含めると、このフォルダからのパスになります。大文字小文字は区別しません。" })),
      h("section", {}, h("h3", { text: `読めないファイル${root.errors ? `（${fmt(root.errors)} 件）` : ""}` }), errorList),
      // read, but with pages no search reaches: scanned pages in a PDF that has text elsewhere
      subsSection(root),
      root.partly ? h("section", {}, h("h3", { text: `一部のページを探せないファイル（${fmt(root.partly)} 件）` }),
        !errors ? h("p", { class: "none", text: "取得しています…" })
        : h("ul", { class: "errors" }, errors.partly.map((f) => h("li", {},
            h("button", { type: "button", text: base(f.path), title: `${f.path}\nエクスプローラーで表示`, onclick: () => reveal(f.path) }),
            h("span", { text: f.note }))),
            errors.partly_count > errors.partly.length ? h("li", {}, moreUnreadable(root, parts, errors.partly_count - errors.partly.length)) : null)) : null,
      costSection,
      h("section", {}, h("h3", { text: "場所" }), h("p", { class: "place", text: root.path })),
      // a folder not reachable has its own two ways on, above: the rest would all be off
      missing ? null : h("section", {}, h("h3", { text: "操作" }), h("div", { class: "ops" },
        h("button", { type: "button", class: "btn", text: "今すぐ更新", disabled: Boolean(statusOf(root).busy) || !root.exists,
          onclick: () => update([root.path]) }),
        // a folder not reachable now (a drive or share not connected): rebuilding it would forget
        // everything read of it and find nothing to read again
        h("button", { type: "button", class: "btn", text: "エクスプローラーで開く", disabled: !root.exists,
          onclick: () => reveal(root.path) }),
        h("button", { type: "button", class: "btn", text: "作り直す", disabled: !root.exists,
          title: root.exists ? "" : "フォルダが見つからないため作り直せません。つながってから押してください。前回読んだ内容は検索に使えます",
          onclick: () => rebuild(root) }),
        h("button", { type: "button", class: "btn danger", text: "インデックスから外す", onclick: () => forget(root) }))),
    );
    if (hadFocus) input.focus();
  };

  const toggle = (root, parts) => {
    const key = keyOf(root.path);
    const open = !expanded.has(key);
    if (open) expanded.add(key); else expanded.delete(key);
    parts.disclose.setAttribute("aria-expanded", String(open));
    parts.details.hidden = !open;
    if (open) {
      parts.sig = "";
      fillRow(root, parts);
      if ((root.errors || root.partly) && !loaded.get(key)) {
        api.unreadable(root.path).then((r) => { loaded.set(key, r); parts.sig = ""; fillRow(parts.root, parts); })
          .catch(failed("読めないファイルを表示できませんでした"));
      }
      if (!costs.has(key)) loadCost(root, parts);
      if (!subs.has(key) && root.exists) loadSubs(root, parts);
    }
  };

  let rowSeq = 0;  // ids only ever go up: one taken from the count of rows came back after a folder was removed
  const rowFor = (root) => {
    const key = keyOf(root.path);
    let parts = rows.get(key);
    if (!parts) {
      const id = `d${++rowSeq}`;
      parts = {};
      parts.disclose = h("button", { type: "button", class: "disclose", "aria-expanded": "false", "aria-controls": id });
      parts.name = h("span", { class: "name" });
      parts.kids = h("button", { type: "button", class: "kids", "aria-expanded": "false" });
      parts.kids.addEventListener("click", (e) => {
        e.stopPropagation();
        const k = keyOf(parts.root.path);
        if (openKids.has(k)) openKids.delete(k); else openKids.add(k);
        render();
      });
      parts.facts = h("div", { class: "facts" });
      parts.pill = h("span", { class: "pill" });
      parts.pillCell = h("div", { class: "pill-cell" }, parts.pill);
      parts.action = h("button", { type: "button", class: "btn" });
      parts.details = h("div", { class: "details", id, hidden: true });
      parts.barFill = h("span");
      parts.bar = h("div", { class: "row-bar", hidden: true, "aria-hidden": "true" }, parts.barFill);
      parts.row = h("div", { class: "row" }, parts.disclose, h("div", { class: "ident" }, parts.name, parts.facts),
        parts.pillCell, h("div", { class: "actions" }, parts.action), parts.bar);
      parts.el = h("li", { class: "folder" }, parts.row, parts.details);
      parts.row.addEventListener("click", (e) => { if (!e.target.closest(".actions")) toggle(parts.root, parts); });
      parts.action.addEventListener("click", (e) => { e.stopPropagation(); parts.act(); });
      rows.set(key, parts);
    }
    parts.root = root;
    return parts;
  };

  const fillRow = (root, parts) => {
    const status = statusOf(root);
    const depth = parts.match ? 0 : depthOf(root);  // a filtered list is flat
    parts.el.classList.toggle("child", depth > 0);
    parts.el.style.setProperty("--depth", String(depth));
    const match = parts.match;
    const name = label(root);
    const nameAt = root.path.replace(/[\\/]+$/, "").length - name.length;
    if (match && match.at.length) put(parts.name, marked(name, match.at, nameAt));
    else parts.name.textContent = name;
    if (parts.disclose.getAttribute("aria-label") !== `「${name}」の詳細`) parts.disclose.setAttribute("aria-label", `「${name}」の詳細`);
    const kids = kidsOf(root);
    const open = openKids.has(keyOf(root.path));
    parts.kids.textContent = `中のフォルダ ${kids.length}`;
    parts.kids.setAttribute("aria-expanded", String(open));
    parts.kids.title = open ? "中のフォルダをたたむ" : `${kids.map(label).join("、")}（このフォルダの一部として、別に検索したフォルダ）`;
    parts.row.title = root.path;
    put(parts.facts,
      h("span", { text: `${fmt(root.files)} ファイル` }),
      root.errors ? h("span", { class: "bad", text: `読めない ${fmt(root.errors)} 件` }) : null,
      root.partly ? h("span", { class: "bad", text: `一部読めない ${fmt(root.partly)} 件`,
        title: "文字のない（スキャンした）ページがあり、そのページは検索で見つかりません" }) : null,
      h("span", { text: root.synced_at ? `最終更新 ${ago(root.synced_at, data.now)}` : "まだ読み込んでいません" }),
      root.exists ? null : h("span", { class: "bad", text: "つながったら自動で読み込み直します" }),
      root.excludes.length ? h("span", { text: `除外 ${root.excludes.length} 件` }) : null,
      root.once_until ? h("span", { class: "once" }, h("span", { text: `一時: ${clock(root.once_until)} にインデックスから外れます`,
          title: "AI が一度だけ探すために読み込んだフォルダです。この時刻を過ぎると外れます。元のファイルはそのままです" }),
        h("button", { type: "button", class: "map-link", text: "残す", title: "インデックスに残し、外れないようにします",
          onclick: (e) => { e.stopPropagation(); api.keep(root.path).then(() => { toast("インデックスに残します"); refresh(); }).catch(failed("残せませんでした")); } })) : null,
      kids.length && !match ? parts.kids : null,
      root.map ? h("span", { class: "on-map", title: root.map.note ? `地図のメモ: ${root.map.note}` : "地図にある種類" },
          `地図: ${root.map.kind || "種類なし"}`)
        : root.map_inside ? h("span", { text: `地図: 中に ${root.map_inside} 行` })
        : !root.parent && !root.once_until ? h("button", { type: "button", class: "map-link", text: "地図に追加",
            title: "資料の地図にこのフォルダの行を足します。AI はこの地図を見て検索するフォルダを選びます",
            onclick: (e) => { e.stopPropagation(); addToMap(root); } }) : null,
      match && match.at.length ? h("span", { class: "where" }, marked(root.path, match.at)) : h("span", { class: "where", text: shortPath(root.path) }),
    );
    parts.pill.className = `pill ${status.cls}`;
    parts.pill.textContent = status.text;
    parts.pill.title = status.title || "";
    parts.el.classList.toggle("has-changes", Boolean(status.changes));
    const reader = readerOf();
    const reading = status.cls === "reading" && reader;
    parts.bar.hidden = !(reading || requested.has(keyOf(root.path)));  // not while waiting behind another folder
    parts.bar.classList.toggle("scanning", !reading || !reader.total);
    parts.barFill.style.width = reading && reader.total ? `${Math.min(100, (reader.done / reader.total) * 100)}%` : "";
    // a folder that cannot be reached offers its new place; one with changes, to be read
    const moved = !root.exists && !root.parent;
    setText(parts.action, moved ? "場所が変わった…" : "更新");
    parts.action.hidden = !status.changes && !moved;
    parts.action.className = moved ? "btn" : "btn primary";
    parts.action.setAttribute("aria-label", moved ? `「${root.name}」の新しい場所を選ぶ` : `「${root.name}」を更新`);
    parts.act = moved ? () => relocate(parts.root) : () => update([parts.root.path]);
    // the details only when what they show changed: rebuilding them every second would reset
    // the scroll of the unreadable list and the caret in the pattern field
    if (!expanded.has(keyOf(root.path))) return;
    const errors = loaded.get(keyOf(root.path));
    if (errors && (errors.count !== root.errors || errors.partly_count !== root.partly)) {
      loaded.delete(keyOf(root.path));
      api.unreadable(root.path).then((r) => { loaded.set(keyOf(root.path), r); parts.sig = ""; fillRow(parts.root, parts); })
        .catch(failed("読めないファイルを表示できませんでした"));
    }
    // what the buttons there say too: 今すぐ更新 is off while the folder is being read or cannot be reached
    const sub = subs.get(keyOf(root.path));
    if (sub && sub.at !== root.files && !status.busy && root.exists) { subs.delete(keyOf(root.path)); loadSubs(root, parts); }
    const sig = JSON.stringify([root.excludes, root.errors, root.partly, Boolean(loaded.get(keyOf(root.path))), costs.get(keyOf(root.path)) || null,
      Boolean(status.busy), root.exists, sub || null]);
    if (sig !== parts.sig) { parts.sig = sig; detailsOf(root, parts); }
  };

  const checkedWhen = (t) => {
    const when = ago(t, Date.now() / 1000);
    return when === "たった今" ? "たった今、変更を確認しました" : `${when}に変更を確認しました`;
  };

  const filterInput = $("#filter");
  let active = null;  // the key of the row the arrow keys are on
  let shown = [];     // the parts of the rows shown, in order

  const render = () => {
    if (!data) return;
    const list = $("#folders");
    const query = filterInput.value.trim();
    const keep = new Set();
    const matched = [];
    for (const root of data.roots) {
      const parts = rowFor(root);
      keep.add(keyOf(root.path));
      parts.match = query ? fuzzy(query, root.path) : null;
      if (!query || parts.match) matched.push(parts);
    }
    if (query) matched.sort((a, b) => b.match.score - a.match.score);
    else {
      // outer folders in order, each followed by its inner folders when opened
      const byKey = new Map(matched.map((p) => [keyOf(p.root.path), p]));
      const tree = [];
      const visit = (p) => {
        tree.push(p);
        if (openKids.has(keyOf(p.root.path))) kidsOf(p.root).forEach((r) => byKey.has(keyOf(r.path)) && visit(byKey.get(keyOf(r.path))));
      };
      matched.filter((p) => !p.root.parent).forEach(visit);
      matched.splice(0, matched.length, ...tree);
    }
    for (const parts of matched) fillRow(parts.root, parts);
    shown = matched;
    if (query && !shown.some((p) => keyOf(p.root.path) === active)) active = shown.length ? keyOf(shown[0].root.path) : null;
    if (!query) active = null;
    for (const parts of rows.values()) parts.el.classList.toggle("active", keyOf(parts.root.path) === active);
    const order = shown.map((p) => p.el);
    $("#app").classList.toggle("filtering", Boolean(query));
    const total = data.roots.length;
    $("#filter-box").hidden = total < 2;
    setText($("#filter-count"), query ? `${shown.length} / ${total} フォルダ` : "");
    $("#no-match").hidden = !(query && !shown.length);
    $("#no-match").textContent = `「${query}」に合うフォルダはありません。Esc で絞り込みを消せます`;
    for (const path of query ? data.pending.filter((p) => fuzzy(query, p)) : data.pending) {
      order.push(h("li", { class: "folder" }, h("div", { class: "row" }, h("span"),
        h("div", { class: "ident" }, h("span", { class: "name", text: base(path) }),
          h("div", { class: "facts" }, h("span", { text: "まだ読み込んでいません" }), h("span", { class: "where", text: shortPath(path) }))),
        h("div", { class: "pill-cell" }, h("span", { class: "pill queued", text: "順番待ち" })), h("span"))));
    }
    for (const key of rows.keys()) if (!keep.has(key)) rows.delete(key);
    // put back only when the rows changed: moving a row out and in again drops the keyboard focus
    // inside it and makes a screen reader read the list again, at every look (every few seconds)
    const same = order.length === list.children.length && order.every((el, i) => list.children[i] === el);
    if (!same) list.replaceChildren(...order);

    const tops = data.roots.filter((r) => !r.parent);  // inner folders' files are counted in their outer folder
    const files = tops.reduce((n, r) => n + r.files, 0);
    const errors = tops.reduce((n, r) => n + r.errors, 0);
    $("#summary").textContent = data.roots.length
      ? `${fmt(files)} ファイルを検索できます（${tops.length} フォルダ）。` + (errors ? `読めないファイルが ${fmt(errors)} 件あります。` : "")
      : "検索できるフォルダはまだありません。";
    const done = [...checks.values()].filter((c) => c.state !== "checking");
    const busy = [...checks.values()].some((c) => c.state === "checking");
    $("#checked").hidden = !data.roots.length;
    $("#checked-text").textContent = busy ? "変更を確認しています…"
      : done.length ? checkedWhen(Math.min(...done.map((c) => c.at)) / 1000) : "";
    $("#empty").hidden = data.roots.length > 0 || data.pending.length > 0;
    $("#head-actions").hidden = false;
    const changed = data.roots.filter((r) => !r.parent && statusOf(r).changes);
    const all = $("[data-act=update-all]");
    all.hidden = changed.length === 0;
    all.textContent = changed.length > 1 ? `変更のあるフォルダを更新（${changed.length}）` : "変更のあるフォルダを更新";
    renderBand();
    renderCosts();
    const low = $("#disk-low");
    low.hidden = data.disk_low == null;
    if (data.disk_low != null) {
      const gb = (n) => (n / 2 ** 30).toFixed(n < 10 * 2 ** 30 ? 1 : 0);
      setText(low, `インデックスを置いているドライブ（${data.disk}）の空きが ${gb(data.disk_low)} GB しかないため、`
        + `読み込みを止めています（${Math.round(data.disk_min / 2 ** 30)} GB を下回ると止めます）。`
        + "ここまでに読み込んだ分は検索できます。空きを増やしてから更新すると、続きから読み込みます。");
    }
  };

  // ---- the notes map: the user's file, edited in place and written only when saved
  const map = { loaded: false, version: null, items: [], saved: "", path: "" };
  const savedById = new Map();  // row id -> its content as last loaded or saved
  let nextId = 1;
  const contentOf = (it) => JSON.stringify(it.cells ? it.cells : it.comment);
  const payload = () => map.items
    .filter((it) => !it.cells || Object.values(it.cells).some((v) => String(v).trim()))  // a blank row is dropped
    .map((it) => (it.cells ? { cells: it.cells } : { comment: it.comment }));
  const mapDirty = () => map.loaded && JSON.stringify(payload()) !== map.saved;
  const mapFilter = $("#map-filter");

  const markOf = (st) => {
    if (!st) return null;
    // only what needs a look is marked; a row in order says nothing
    if (st.kind === "folder") return st.indexed ? null : { text: "インデックスにないフォルダです", warn: true, add: true };
    if (st.kind === "file") return st.indexed ? null : { text: "入っているフォルダがインデックスにありません", warn: true };
    if (st.kind === "wiki") return st.known ? null : { text: "この PC に追加されていない wiki です", warn: true };
    if (st.kind === "missing") return { text: "見つかりません", warn: true };
    if (st.kind === "relative") return { text: "C:\\ や \\\\ から始まる絶対パスで書いてください", warn: true };
    return null;
  };

  let toldUnsaved = false;
  const updateDirty = () => {
    const dirty = mapDirty();
    $("#map-unsaved").hidden = !dirty;
    $("#tab-map").classList.toggle("unsaved", dirty);
    // the dot beside the tab's name is only seen: said in its name too
    if (dirty) $("#tab-map").setAttribute("aria-label", "地図（保存していない変更あり）");
    else $("#tab-map").removeAttribute("aria-label");
    // the window asks before closing over unsaved edits, so it has to know of them
    if (dirty !== toldUnsaved) { toldUnsaved = dirty; api.map_unsaved(dirty).catch(() => {}); }
  };
  const touched = (it, tr) => {
    tr.classList.toggle("edited", contentOf(it) !== savedById.get(it.id));
    updateDirty();
  };

  const removeRow = (it) => {
    const at = map.items.indexOf(it);
    if (at === -1) return;
    map.items.splice(at, 1);
    renderMap();
    updateDirty();
    toast("行を削除しました（保存するまでファイルは変わりません）", { label: "元に戻す", run: () => {
      map.items.splice(Math.min(at, map.items.length), 0, it);
      renderMap();
      updateDirty();
    } });
  };
  // the control of a row that had the keyboard, found again in the row made anew
  const rowControls = (tr) => [...tr.querySelectorAll("input:not([hidden]), button:not([hidden])")];
  const refocus = (it, at) => {
    const tr = $(`#map-rows tr[data-id="${it.id}"]`);
    if (!tr) return;
    const all = rowControls(tr);
    (all[Math.min(Math.max(at, 0), all.length - 1)] || tr).focus();
    tr.scrollIntoView({ block: "nearest" });
  };
  const moveRow = (it, step, tr) => {
    if (mapFilter.value.trim()) { toast("絞り込みを消すと、行を並べ替えられます"); return; }
    const at = map.items.indexOf(it);
    const to = at + step;
    if (at === -1 || to < 0 || to >= map.items.length) return;
    const where = rowControls(tr).indexOf(document.activeElement);
    map.items.splice(at, 1);
    map.items.splice(to, 0, it);
    renderMap();
    updateDirty();
    refocus(it, where);
    setText($("#map-live"), `${to + 1} 行目へ動かしました`);
  };
  const copyRow = (it) => {
    const at = map.items.indexOf(it);
    const copy = { id: nextId++, cells: it.cells ? { ...it.cells } : null, comment: it.comment, status: it.status };
    map.items.splice(at + 1, 0, copy);
    if (mapFilter.value) mapFilter.value = "";
    renderMap();
    updateDirty();
    refocus(copy, 0);
    setText($("#map-live"), "行を複製しました");
  };
  // what a row's place is: a folder or a file, each chosen in its own dialog
  const pickFor = () => chooseAction("場所を選ぶ", "地図に書く場所は、フォルダとファイルのどちらですか？", "フォルダを選ぶ…", "ファイルを選ぶ…")
    .then((r) => (r === "cancel" ? null : api.pick(r === "ok" ? "folder" : "file")));

  const mapRow = (it) => {
    const tr = h("tr", { class: contentOf(it) !== savedById.get(it.id) ? "edited" : null, "data-id": String(it.id) });
    const del = h("button", { type: "button", class: "icon danger", text: "×", title: "行を削除", "aria-label": "行を削除",
      onclick: () => removeRow(it) });
    // up and down are for the mouse; the keyboard has Alt+↑ and Alt+↓ anywhere in the row
    const up = h("button", { type: "button", class: "icon move", text: "↑", title: "上へ（Alt+↑）", "aria-label": "行を上へ", tabindex: "-1",
      onclick: () => moveRow(it, -1, tr) });
    const down = h("button", { type: "button", class: "icon move", text: "↓", title: "下へ（Alt+↓）", "aria-label": "行を下へ", tabindex: "-1",
      onclick: () => moveRow(it, 1, tr) });
    const dup = h("button", { type: "button", class: "icon", text: "⧉", title: "行を複製", "aria-label": "行を複製", onclick: () => copyRow(it) });
    tr.addEventListener("keydown", (e) => {
      if (e.altKey && !e.ctrlKey && !e.shiftKey && (e.key === "ArrowUp" || e.key === "ArrowDown") && !composing(e)) {
        e.preventDefault();
        moveRow(it, e.key === "ArrowUp" ? -1 : 1, tr);
      }
    });
    if (!it.cells) {
      tr.classList.add("comment");
      const input = h("input", { type: "text", "aria-label": "メモの行（# で始まる行）" });
      input.value = it.comment;
      input.addEventListener("input", () => { it.comment = input.value; touched(it, tr); });
      tr.append(h("td", { colspan: "4" }, input), h("td", {}, h("div", { class: "ops" }, up, down, dup, del)));
      return tr;
    }
    const cell = (name, label, extra) => {
      const input = h("input", { type: "text", "aria-label": label, ...extra });
      input.value = it.cells[name] || "";
      input.addEventListener("input", () => { it.cells[name] = input.value; touched(it, tr); });
      return input;
    };
    const fresh = !savedById.has(it.id);
    const path = cell("path", "場所", { list: "map-paths", spellcheck: "false", placeholder: fresh ? "D:\\資料\\仕様書 や wiki:名前" : null });
    // shown as the folder's name over a short path (full paths all start alike); typed into once clicked
    const shown = h("button", { type: "button", class: "shown" });
    const showPath = () => {
      const v = path.value.trim();
      shown.classList.toggle("blank", !v);
      shown.title = v ? `${v}\nクリックで編集` : "";
      put(shown, v ? [h("b", { text: v.toLowerCase().startsWith("wiki:") ? v : base(v) }),
        v.toLowerCase().startsWith("wiki:") ? null : h("small", { text: shortPath(v) })] : ["場所を入力"]);
    };
    const editing = (on) => { path.hidden = !on; shown.hidden = on; if (on) { path.focus(); path.select(); } else showPath(); };
    shown.addEventListener("click", () => editing(true));
    path.addEventListener("blur", () => { if (path.value.trim()) editing(false); });
    path.addEventListener("keydown", (e) => { if ((e.key === "Enter" || e.key === "Escape") && !composing(e)) { e.preventDefault(); path.blur(); } });
    const mark = h("span", { class: "mark" });
    const saved = () => contentOf(it) === savedById.get(it.id);
    const showMark = () => {
      const m = markOf(it.status);
      mark.hidden = !m;
      if (!m) return;
      mark.className = `mark${m.warn ? " warn" : ""}`;
      put(mark, m.text, m.add && saved() ? h("button", { type: "button", text: "インデックスに追加",
        onclick: () => api.index_note(it.cells.path).then(() => {
          toast("インデックスに追加しました。読み込みが終わる前でも、読めた分から検索できます");
          refresh();
          loadMap(true);
        }).catch(failed("インデックスに追加できませんでした")) }) : null);
    };
    path.addEventListener("change", () => api.describe(path.value).then((st) => { it.status = st; showMark(); }).catch(() => {}));
    const pick = h("button", { type: "button", class: "btn pick", text: "参照…", title: "フォルダかファイルを選ぶ",
      "aria-label": "場所をフォルダかファイルから選ぶ",
      onclick: () => pickFor().then((chosen) => {
        if (!chosen) return;
        path.value = chosen;
        it.cells.path = chosen;
        touched(it, tr);
        editing(false);
        path.dispatchEvent(new Event("change"));
      }).catch(failed("場所を選べませんでした")) });
    const open = h("button", { type: "button", class: "icon", text: "↗", title: "エクスプローラーで開く", "aria-label": "エクスプローラーで開く",
      onclick: () => {
        if (!saved()) { toast("保存してから開いてください"); return; }
        toast("エクスプローラーで開いています…");
        api.reveal_note(it.cells.path).then(toast).catch(failed("開けませんでした"));
      } });
    showMark();
    const typing = fresh && !it.cells.path;
    path.hidden = !typing;
    shown.hidden = typing;
    showPath();
    const isFile = it.status && it.status.kind === "file";
    tr.append(
      h("td", {}, h("div", { class: "path-cell" }, shown, path, pick), mark),
      h("td", {}, cell("section", "見出し・位置", { placeholder: isFile || fresh ? "例: 3.2、p.12" : null })),
      h("td", {}, cell("kind", "種類", { list: "map-kinds", placeholder: fresh ? "仕様書 など" : null })),
      h("td", {}, cell("note", "メモ", { placeholder: fresh ? "検索の手がかりになる言葉" : null })),
      h("td", {}, h("div", { class: "ops" }, it.status && ["folder", "file"].includes(it.status.kind) ? open : null, up, down, dup, del)));
    return tr;
  };

  const renderMap = () => {
    const query = mapFilter.value.trim();
    const rowsShown = map.items.filter((it) => !query || fuzzy(query, it.cells ? Object.values(it.cells).join(" ") : it.comment));
    put($("#map-rows"), rowsShown.map(mapRow));
    const rows = map.items.filter((it) => it.cells);
    const count = (kind) => rows.filter((it) => it.status && it.status.kind === kind).length;
    const warns = rows.filter((it) => (markOf(it.status) || {}).warn).length;
    $("#map-empty").hidden = map.items.length > 0;
    $("#map-wrap").hidden = !rowsShown.length;
    $("#map-hint").hidden = !map.items.length;
    $("#map-filter-box").hidden = map.items.length < 6;
    setText($("#map-filter-count"), query ? `${rowsShown.length} / ${map.items.length} 行` : "");
    $("#map-no-match").hidden = !(query && !rowsShown.length);
    $("#map-no-match").textContent = `「${query}」に合う行はありません。Esc で絞り込みを消せます`;
    $("#map-summary").textContent = rows.length
      ? `${fmt(rows.length)} 行（フォルダ ${count("folder")}、ファイル ${count("file")}、wiki ${count("wiki")}）。`
        + (warns ? `確かめたほうがよい行が ${warns} 行あります。` : "AI はこの地図を見て、検索するフォルダを選びます。")
      : "まだ行がありません。";
    $("#map-summary").title = map.path;
  };

  const applyMap = (data) => {
    map.loaded = true;
    map.version = data.version;
    map.path = data.path;
    savedById.clear();
    map.items = data.items.map((raw) => {
      const it = { id: nextId++, cells: raw.cells ? { ...raw.cells } : null, comment: raw.comment, status: raw.status || null };
      savedById.set(it.id, contentOf(it));
      return it;
    });
    map.saved = JSON.stringify(payload());
    const kinds = new Set(["仕様書", "設計書", "マニュアル"]);
    map.items.forEach((it) => it.cells && it.cells.kind && kinds.add(it.cells.kind.trim()));
    put($("#map-kinds"), [...kinds].filter(Boolean).map((k) => h("option", { value: k })));
    put($("#map-paths"), [...data.roots, ...data.wikis].map((p) => h("option", { value: p })));
    renderMap();
    updateDirty();
  };
  // the map could not be read (the file locked or unreadable): said in place with a way to try
  // again, and nothing can be added meanwhile, as edits to a map not loaded could never be saved
  const mapFailed = (e) => {
    $("#map-failed").hidden = false;
    setText($("#map-failed-text"), reason(e));
    setText($("#map-summary"), "地図を読み込めませんでした。");
  };
  const mapReady = () => {
    $("#map-failed").hidden = true;
    document.querySelectorAll("[data-act=map-add]").forEach((b) => { b.disabled = !map.loaded; });
  };
  const statusesOf = (items) => JSON.stringify(items.map((it) => it.status || null));
  const loadMap = (force) => {
    if (!force && mapDirty()) return Promise.resolve();
    return api.notes().then((data) => {
      if (!force && mapDirty()) return;
      // coming back to the window loads the map again: made anew only when the file (or what its
      // rows point at) changed, so a cell clicked into keeps the keyboard
      if (!force && map.loaded && data.version === map.version && statusesOf(data.items) === statusesOf(map.items)) return;
      applyMap(data);
      mapReady();
    }).catch((e) => {
      if (map.loaded) failed("地図を読み込めませんでした")(e);
      else mapFailed(e);
    });
  };
  // how many rows differ from the file: changed, added (with something in them) or removed
  const unsavedRows = () => {
    const ids = new Set(map.items.map((it) => it.id));
    const changed = map.items.filter((it) => contentOf(it) !== savedById.get(it.id)
      && (!it.cells || savedById.has(it.id) || Object.values(it.cells).some((v) => String(v).trim()))).length;
    return changed + [...savedById.keys()].filter((id) => !ids.has(id)).length;
  };
  const revertMap = () => {
    if (!mapDirty()) return;
    const n = unsavedRows();
    confirmAction("変更を取り消しますか？", n ? `保存していない ${n} 行の変更を捨てます。` : "行の並べ替えを元に戻します。", "変更を捨てる", true)
      .then((ok) => (ok ? loadMap(true).then(() => toast("変更を取り消しました")) : null));
  };
  const saveMap = (overwrite = false) => {
    if (!mapDirty()) return;
    api.save_notes(payload(), map.version, overwrite).then((data) => {
      applyMap(data);
      toast("地図を保存しました");
    }).catch((e) => {
      const message = reason(e);
      if (!/ほかで変更/.test(message)) { toast(`保存できませんでした: ${message}`, null, true); return; }
      // changed in Excel meanwhile: which one is kept is the user's choice, not a reload that drops theirs
      chooseAction("地図のファイルがほかで変更されています",
        "このウィンドウで開いた後に、Excel などで地図のファイルが変更されました。\n"
          + "「自分の変更で上書き」はほかでの変更を消し、「ファイルの内容を読む」はここでの変更を捨てます。",
        "自分の変更で上書き", "ファイルの内容を読む", true)
        .then((r) => {
          if (r === "ok") saveMap(true);
          else if (r === "alt") loadMap(true).then(() => toast("ファイルの内容を読み込みました"));
        });
    });
  };
  const addMapRow = () => {
    if (!map.loaded) return;
    if (mapFilter.value) mapFilter.value = "";
    const it = { id: nextId++, cells: { path: "", section: "", kind: "", note: "" }, status: null };
    map.items.push(it);
    renderMap();
    updateDirty();
    const inputs = $("#map-rows").querySelectorAll("tr:last-child input");
    if (inputs.length) { inputs[0].focus(); inputs[0].scrollIntoView({ block: "nearest" }); }
  };
  // from a folder's row: a map row for it, its kind to be typed
  const addToMap = (root) => {
    showTab("map");
    loadMap(false).then(() => {
      if (!map.loaded) return;  // said in the tab, with 再試行
      if (mapFilter.value) mapFilter.value = "";
      const it = { id: nextId++, cells: { path: root.path, section: "", kind: "", note: "" }, status: { kind: "folder", indexed: true } };
      map.items.push(it);
      renderMap();
      updateDirty();
      const kind = $("#map-rows").querySelector("tr:last-child input[list=map-kinds]");
      if (kind) { kind.focus(); kind.scrollIntoView({ block: "nearest" }); }
      toast(`「${label(root)}」の行を足しました。種類を書いて保存してください`);
    });
  };
  mapFilter.addEventListener("input", renderMap);
  mapFilter.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { if (mapFilter.value) { mapFilter.value = ""; renderMap(); } else mapFilter.blur(); e.preventDefault(); }
  });

  // ---- search: the index the agent searches, for a person
  const q = $("#q");
  const scopeSel = $("#scope");
  const resultsEl = $("#results");
  const switches = { all: $("#opt-all"), name: $("#opt-name"), regex: $("#opt-regex"), variants: $("#opt-variants") };
  let searchSeq = 0;
  let results = null;  // the last answer: {hits, terms, facets, ...} or {error}
  let shownFor = "";   // the query the hits shown answer (see queryKey)
  let searching = false;
  // a folder below the scope, or one file, that alone is searched ("" for the whole scope); and
  // the last answer's account of it, shown while a new search is on its way or found nothing
  let withinPath = "";
  let place = null;
  const queryKey = () => JSON.stringify([q.value.trim(), scopeSel.value, withinPath, switches.all.checked, switches.name.checked,
    switches.regex.checked, switches.variants.checked]);
  let activeHit = 0;  // the hit chosen, or the best hit of the file chosen: what the keys act on
  let searchTimer = 0;
  let facet = { kind: "", ext: "", folder: "" };  // narrowing chosen among the hits
  let previewSeq = 0;
  let previewTimer = 0;
  const fillScopes = () => api.search_scopes().then((s) => {
    const keep = scopeSel.value;
    scopeRoots = s.roots;
    put(scopeSel, h("option", { value: "", text: "範囲: すべてのフォルダ" }),
      s.kinds.length ? h("optgroup", { label: "地図の種類" },
        s.kinds.map((k) => h("option", { value: `kind:${k.kind}`, text: `${k.kind}（地図の ${k.folders} フォルダ）` }))) : null,
      h("optgroup", { label: "フォルダ" }, s.roots.map((r) => h("option", { value: r.path, text: r.name, title: r.path }))));
    if ([...scopeSel.options].some((o) => o.value === keep)) scopeSel.value = keep;
    showPlace();
    renderConds();
  }).catch(() => {});
  // text with every term marked as the index matches it: letter case and full- or half-width
  // forms aside (NFKC, as ``fold``). A letter is folded with the sound marks after it, so a
  // half-width ｶﾞ is found by ガ; positions are counted in characters, as ``marked`` counts them
  const JOINS = /[̀-゙゚ͯﾞﾟ]/;
  const markTerms = (text, terms) => {
    const chars = [...String(text)];
    let folded = "";
    const from = [], to = [];  // for each unit of ``folded``: the first and last character it came from
    for (let i = 0; i < chars.length;) {
      let j = i + 1;
      while (j < chars.length && JOINS.test(chars[j])) j++;
      const piece = fold(chars.slice(i, j).join(""));
      for (let k = 0; k < piece.length; k++) { from.push(i); to.push(j - 1); }
      folded += piece;
      i = j;
    }
    const on = new Array(chars.length).fill(false);
    for (const t of terms) {
      const f = fold(t);
      if (!f) continue;
      for (let at = folded.indexOf(f); at !== -1; at = folded.indexOf(f, at + 1)) {
        for (let c = from[at]; c <= to[at + f.length - 1]; c++) on[c] = true;
      }
    }
    return marked(chars.join(""), on.flatMap((x, i) => (x ? [i] : [])));
  };
  // a mark a PDF drew from a font of its own is read as 〔f0c1〕 (its code), which is kept for the
  // agent and the command line; here it is a small grey 「記号」, which shows the page, where the
  // mark itself and the page's legend for it are seen (``onGlyph``, where the page can be shown)
  const GLYPH = /〔[0-9a-f]{4}〕/g;
  const GLYPH_TITLE = "この印はページの凡例を参照してください（ページ表示で見えます）";
  const withGlyphs = (text, terms, onGlyph) => {
    const str = String(text == null ? "" : text);
    const out = [];
    let last = 0;
    for (const m of str.matchAll(GLYPH)) {
      if (m.index > last) out.push(...markTerms(str.slice(last, m.index), terms));
      out.push(onGlyph ? h("button", { type: "button", class: "glyph", text: "記号", title: GLYPH_TITLE, onclick: onGlyph })
        : h("span", { class: "glyph", text: "記号", title: GLYPH_TITLE }));
      last = m.index + m[0].length;
    }
    if (last < str.length || !out.length) out.push(...markTerms(str.slice(last), terms));
    return out;
  };
  // shown only past a moment, so a quick search does not flash it
  let busyTimer = 0;
  let waitClock = 0;  // counts the seconds of the search under way (see runSearch)
  const busy = (on) => {
    clearTimeout(busyTimer);
    clearInterval(waitClock);
    const meta = $("#search-meta");
    if (!on) meta.classList.remove("waiting");
    const mark = (x) => {
      $("#search-bar-box").classList.toggle("busy", x);
      for (const id of ["#search-body", "#facets", "#search-note"]) $(id).classList.toggle("stale", x);
      resultsEl.setAttribute("aria-busy", String(x));
    };
    if (on) busyTimer = setTimeout(() => mark(true), 300);
    else mark(false);
  };
  const allTerms = () => (results ? [...(results.terms || []), ...(results.variants || [])] : []);
  // the search as the box, the scope, the place and the switches hold it: what history keeps
  const searchState = () => ({
    text: q.value.trim(), scope: scopeSel.value,
    scope_name: scopeSel.value && scopeSel.selectedOptions[0] ? scopeSel.selectedOptions[0].text : "",
    within: withinPath, within_shown: withinPath ? (place && place.shown) || base(withinPath) : "",
    within_file: Boolean(withinPath && place && place.file),
    all: switches.all.checked, name: switches.name.checked, regex: switches.regex.checked, variants: switches.variants.checked,
    facet: { ...facet },
  });
  // a search settled (no other typed after it for a moment): its count is read aloud, it is kept
  // in the history when it found something, and when it found nothing the ways out are counted
  let settleTimer = 0;
  const took = (ms) => `${(ms / 1000).toFixed(ms < 10000 ? 2 : 1)} 秒`;
  const settled = (mine) => {
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => {
      if (mine !== searchSeq || !results) return;
      $("#search-live").textContent = results.error ? results.error : results.total
        ? `${fmt(results.total)} ${switches.name.checked ? "ファイル" : "か所"}${results.pooled ? "以上" : ""}見つかりました` : "見つかりません";
      if (results.error) return;
      if (results.total) rememberSoon();
      else askRelax(mine);
    }, 700);
  };
  const runSearch = (keepFacet) => {
    clearTimeout(searchTimer);
    clearTimeout(rememberTimer);
    if (!keepFacet) facet = { kind: "", ext: "", folder: "" };
    readDone = false;
    syncSwitches();
    renderConds();
    const text = q.value.trim();
    const mine = ++searchSeq;  // an answer to an older query is dropped
    const key = queryKey();
    if (!text) { busy(false); searching = false; results = null; shownFor = key; renderResults(); return; }
    busy(true);
    // the seconds are kept out of what is read aloud: the count's place announces every change,
    // which would be once a second
    const started = Date.now();
    const secs = h("span", { "aria-hidden": "true" });
    const meta = $("#search-meta");
    meta.classList.add("waiting");
    meta.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), "探しています…", secs);
    waitClock = setInterval(() => {
      const s = Math.floor((Date.now() - started) / 1000);
      secs.textContent = s >= 1 ? `${s} 秒` : "";
    }, 1000);
    searching = true;
    api.search({ text, scope: scopeSel.value, within: withinPath, all: switches.all.checked, name: switches.name.checked,
      regex: switches.regex.checked, variants: switches.variants.checked, facet, seq: mine })
      .then((r) => {
        if (mine !== searchSeq) return;
        r.whileReading = Boolean(readerOf());  // what the reading adds later may hold more hits
        busy(false); searching = false; results = r; place = r.within || null; showPlace(); shownFor = key;
        newResults(); renderResults(); renderConds(); settled(mine);
      })
      .catch((e) => {
        if (mine !== searchSeq) return;
        busy(false); searching = false; results = { error: reason(e), hits: [] }; shownFor = key; newResults(); renderResults(); settled(mine);
      });
  };
  // a search put back as a whole (from the history) or in part (a way out of finding nothing)
  const applyState = (s) => {
    if ("text" in s) q.value = s.text;
    if ("scope" in s) scopeSel.value = [...scopeSel.options].some((o) => o.value === s.scope) ? s.scope : "";
    if ("within" in s) {
      withinPath = s.within || "";
      place = withinPath ? { path: withinPath, file: Boolean(s.within_file), shown: s.within_shown || base(withinPath), trail: [] } : null;
    }
    for (const k of ["all", "name", "regex", "variants"]) if (k in s) switches[k].checked = Boolean(s[k]);
    if ("facet" in s) facet = { kind: "", ext: "", folder: "", ...(s.facet || {}) };
    closePlaces();
    showPlace();
    showMore();
    runSearch(true);
  };
  const viewHits = (numbers) => { remember(); return opening("読み取り画面を作っています…（Word・PowerPoint は数秒かかることがあります）",
    () => api.open_hits(numbers, q.value.trim())
      .then(() => toast("読み取り画面で開きました"))
      .catch(failed("読み取り画面で開けませんでした"))); };
  const openFile = (n, more = null, said = "ファイルを開きました") => { remember(); return opening("ファイルを開いています…", () => api.open_file(n, more)
    .then(() => toast(said))
    .catch(failed("ファイルを開けませんでした"))); };
  const citation = (hit) => {
    const name = citeName(hit.path);
    const section = hit.crumb || (hit.title !== name ? hit.title : "");
    return `${name}${section ? `「${section}」` : ""}${hit.location ? ` ${hit.location}` : ""}`;
  };
  const copyCitation = (hit) => { remember(); return api.copy(citation(hit))
    .then(() => toast(`出典をコピーしました: ${citation(hit)}`))
    .catch(failed("コピーできませんでした")); };
  // all the words were asked for, and some are not here but further on in the same section:
  // where, with the words around them, so the reader can tell whether the two belong together
  // the section's other pages that match too, folded into the hit so one section does not fill
  // the list: runs of pages ("p.12-15, p.21-23"), as search.pages_label writes them
  const pagesLabel = (places) => {
    const pages = places.map((p) => /^p\.(\d+)$/.exec(p.location)).filter(Boolean).map((m) => Number(m[1])).sort((a, b) => a - b);
    if (!pages.length || pages.length !== places.length) return "";
    const runs = [[pages[0], pages[0]]];
    for (const page of pages.slice(1)) {
      if (page === runs[runs.length - 1][1] + 1) runs[runs.length - 1][1] = page; else runs.push([page, page]);
    }
    return runs.map(([a, b]) => (a === b ? `p.${a}` : `p.${a}-${b}`)).join(", ");
  };
  const moreLine = (hit) => {
    const places = hit.more_in_section || [];
    if (!places.length) return null;
    const label = pagesLabel(places);
    return h("p", { class: "r-more", text: label ? `同じ節のほかのページ：${label}` : `同じ節のほかに ${places.length} か所` });
  };
  const MORE_BUTTONS = 12;  // pages named as buttons in the pane; the rest are counted
  const moreButtons = (hit) => {
    const places = hit.more_in_section || [];
    if (!places.length) return null;
    const shown = places.slice(0, MORE_BUTTONS).map((p, k) => h("button", {
      type: "button", class: "btn quiet", text: p.location || `別の箇所 ${k + 1}`, title: "このページでファイルを開きます",
      onclick: () => openFile(hit.n, k) }));
    const rest = places.length - shown.length;
    return h("p", { class: "pv-more" }, h("span", { text: "同じ節のほかのページ：" }), ...shown,
      rest > 0 ? h("span", { text: `ほか ${rest}` }) : null);
  };
  const elsewhereLines = (hit) => (hit.elsewhere || []).map((e) => h("p", { class: "r-elsewhere" },
    h("span", { class: "r-elsewhere-at", text: e.location ? `同じ節の ${e.location}：` : "同じ節の別の箇所：" }),
    withGlyphs(e.snippet, [e.term])));
  const copyPath = (path) => api.copy(path)
    .then(() => toast(`パスをコピーしました: ${path}`))
    .catch(failed("コピーできませんでした"));
  const pendingIn = (roots) => {
    // changes the folder tab found in the searched folders, not read yet: the answer may lie there
    // with when the oldest of their checks was made, when every one of them was checked and none
    // lost a file (``sure``): the hits are then of the files as they are, as of that time
    let n = 0, checkedAt = Infinity, sure = true, any = false;
    const folders = [];
    for (const root of data ? data.roots.filter((r) => !r.parent) : []) {
      const inScope = roots.some((p) => { const k = keyOf(p), r = keyOf(root.path); return k === r || within(k, r) || within(r, k); });
      if (!inScope) continue;
      any = true;
      const c = checks.get(keyOf(root.path));
      if (!(c && c.state === "done" && c.result.exists)) { sure = false; continue; }
      checkedAt = Math.min(checkedAt, c.at);
      if (c.result.gone) sure = false;  // deleted files may still be among the hits: not "unchanged"
      const changes = c.result.new + c.result.changed;
      if (changes) { n += changes; folders.push(root.path); }
    }
    return { n, folders, checkedAt: any && sure ? checkedAt / 1000 : null };
  };
  let searchAfterUpdate = false;  // the search to run again once the folders asked for are read

  // ---- the history of searches: kept beside the index; the empty box lists it (↓ or a click)
  const historyList = $("#history-list");
  let historyShown = [];
  let historyAt = -1;
  let rememberTimer = 0;
  // kept when it found something and was looked at: an action on a hit, Enter, or a moment's pause
  const remember = () => {
    clearTimeout(rememberTimer);
    const s = searchState();
    if (!s.text || !results || results.error || queryKey() !== shownFor) return;
    api.remember_search(s).catch(() => {});
  };
  const rememberSoon = () => { clearTimeout(rememberTimer); rememberTimer = setTimeout(remember, 2500); };
  const historyOpen = () => !historyList.hidden;
  const conditionsOf = (e) => [e.scope ? e.scope_name || base(e.scope) : "", e.within ? e.within_shown || base(e.within) : "",
    e.facet.kind, e.facet.ext, e.facet.folder, e.all ? "すべての語" : "", e.name ? "ファイル名" : "", e.regex ? "正規表現" : ""]
    .filter(Boolean).join("・");
  const markHistory = () => {
    [...historyList.querySelectorAll(".place-opt")].forEach((li, i) => {
      li.setAttribute("aria-selected", String(i === historyAt));
      if (i === historyAt) li.scrollIntoView({ block: "nearest" });
    });
    if (historyAt >= 0) q.setAttribute("aria-activedescendant", `hist-${historyAt}`);
    else q.removeAttribute("aria-activedescendant");
  };
  const renderHistory = () => {
    put(historyList, historyShown.map((e, i) => h("li", {
      role: "option", id: `hist-${i}`, class: "place-opt", "aria-selected": String(i === historyAt),
      title: conditionsOf(e) ? `${e.text}（${conditionsOf(e)}）` : e.text,
      onmousedown: (ev) => { if (ev.target.closest(".h-btn")) return; ev.preventDefault(); restoreHistory(e); } },
      h("button", { type: "button", class: "h-btn h-pin", tabindex: "-1", "aria-pressed": String(e.pinned),
        "aria-label": e.pinned ? "上に留めるのをやめる" : "上に留める", title: e.pinned ? "上に留めるのをやめる（Ctrl+B）" : "上に留める（Ctrl+B）",
        text: e.pinned ? "★" : "☆", onmousedown: (ev) => ev.preventDefault(), onclick: () => pinHistory(e) }),
      h("span", { class: "h-text", text: e.text }),
      conditionsOf(e) ? h("span", { class: "h-meta", text: conditionsOf(e) }) : null,
      h("button", { type: "button", class: "h-btn", tabindex: "-1", "aria-label": "この検索を消す", title: "消す（Delete）", text: "×",
        onmousedown: (ev) => ev.preventDefault(), onclick: () => forgetHistory(e) }))),
      h("li", { class: "history-foot", "aria-hidden": "true", text: "Enter で探す・Delete で消す・Ctrl+B で上に留める" }));
    markHistory();
  };
  const historyButton = $("#history-open");
  const closeHistory = () => {
    if (historyList.hidden) return false;
    historyList.hidden = true;
    historyAt = -1;
    historyButton.setAttribute("aria-expanded", "false");
    q.setAttribute("aria-expanded", "false");
    q.setAttribute("aria-controls", "results");
    pointAtLine();
    return true;
  };
  // ↓ in the empty box opens it; the button and Ctrl+H whatever the box holds
  const openHistory = (any = false) => api.history().then((r) => {
    if ((q.value.trim() && !any) || document.activeElement !== q) return;
    if (!r.items.length) { if (any) toast("最近の検索はまだありません。探すと、ここに残ります"); return; }
    historyShown = r.items;
    historyAt = -1;
    historyList.hidden = false;
    historyButton.setAttribute("aria-expanded", "true");
    q.setAttribute("aria-expanded", "true");
    q.setAttribute("aria-controls", "history-list");
    renderHistory();
  }).catch(() => {});
  const restoreHistory = (e) => {
    closeHistory();
    if (e.scope && ![...scopeSel.options].some((o) => o.value === e.scope)) {
      toast(`範囲「${e.scope_name || base(e.scope)}」がいまはないため、すべてのフォルダで探します`);
    }
    applyState(e);
  };
  const historyChanged = (r) => {
    historyShown = r.items;
    if (!r.items.length) { closeHistory(); return; }
    historyAt = Math.min(historyAt, r.items.length - 1);
    renderHistory();
  };
  const pinHistory = (e) => api.pin_search(e.id, !e.pinned).then(historyChanged).catch(failed("留められませんでした"));
  const forgetHistory = (e) => api.forget_search(e.id).then(historyChanged).catch(failed("消せませんでした"));
  q.addEventListener("keydown", (e) => {
    if (composing(e)) return;  // Enter, the arrows and Escape belong to the conversion then
    if (historyOpen()) {
      const n = historyShown.length;
      const at = historyShown[historyAt];
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        historyAt = historyAt < 0 ? (e.key === "ArrowDown" ? 0 : n - 1) : (historyAt + (e.key === "ArrowDown" ? 1 : n - 1)) % n;
        markHistory();
      } else if (e.key === "Enter" && at) restoreHistory(at);
      else if (e.key === "Delete" && at) forgetHistory(at);
      else if (letter(e, "b") && e.ctrlKey && at) pinHistory(at);
      else if (e.key === "Escape") closeHistory();
      else { if (e.key === "Tab") closeHistory(); return; }
      e.preventDefault();
      e.stopPropagation();  // not the list's keys as well
      return;
    }
    if (e.key === "ArrowDown" && !q.value.trim()) { e.preventDefault(); e.stopPropagation(); openHistory(); }
  });
  q.addEventListener("click", () => { if (!q.value.trim()) openHistory(); });
  q.addEventListener("blur", () => closeHistory());
  const toggleHistory = () => { if (!closeHistory()) { q.focus(); openHistory(true); } };
  historyButton.addEventListener("mousedown", (e) => e.preventDefault());  // the box keeps the keyboard
  historyButton.addEventListener("click", toggleHistory);

  // ---- the conditions in effect, as chips under the box: each one taken off by its ×
  const QUERY_TOKEN = /(-?)"([^"]*)"|(\S+)/g;  // as search.parse_query reads the box
  const leftOutWords = () => {
    const out = [];
    for (const m of q.value.matchAll(QUERY_TOKEN)) {
      const minus = m[3] ? m[3].startsWith("-") && m[3].length > 1 : m[1] === "-";
      const word = (m[3] ? (minus ? m[3].slice(1) : m[3]) : m[2]).trim();
      if (minus && word) out.push({ word, at: m.index, length: m[0].length });
    }
    return out;
  };
  const flip = (box) => { box.checked = !box.checked; box.dispatchEvent(new Event("change")); };
  const renderConds = () => {
    const chips = [];
    // the scope shows in its list and 「すべての語を含む」 in its box: neither is a chip as well
    if (withinPath) chips.push([place && place.file ? "ファイル" : "場所", (place && place.shown) || base(withinPath), () => goTo("")]);
    for (const [k, label] of [["kind", "種類"], ["ext", "形式"], ["folder", "フォルダ"]]) {
      if (facet[k]) chips.push([label, facet[k], () => { facet = { ...facet, [k]: "" }; runSearch(true); }]);
    }
    // the folded conditions are chips while they are folded away, and not once their boxes show
    const folded = $("#more-opts").hidden;
    if (folded && switches.regex.checked) chips.push(["", "正規表現", () => flip(switches.regex)]);
    if (folded && switches.name.checked) chips.push(["", "ファイル名で探す", () => flip(switches.name)]);
    for (const x of leftOutWords()) {
      chips.push(["除外", x.word, () => {
        const v = q.value;
        q.value = `${v.slice(0, x.at)} ${v.slice(x.at + x.length)}`.replace(/\s+/g, " ").trim();
        runSearch(true);
      }]);
    }
    put($("#conds"), chips.map(([label, value, drop]) => h("span", { class: "cond" },
      label ? h("small", { text: label }) : null, h("span", { text: value, title: value }),
      h("button", { type: "button", text: "×", title: "この条件を外す", "aria-label": `${label ? `${label} ` : ""}${value} を外す`, onclick: drop }))));
    $("#conds").hidden = !chips.length;
  };
  // the wordings are not searched by pattern or by name: the box says so, and cannot be ticked
  const syncSwitches = () => {
    const off = switches.regex.checked || switches.name.checked;
    switches.variants.disabled = off;
    $("#variants-label").classList.toggle("off", off);
    $("#variants-off").hidden = !off;
    for (const b of $("#order").querySelectorAll(".seg")) b.disabled = switches.name.checked;
    $("#order").title = switches.name.checked ? "ファイル名で探すときは、1 ファイルが 1 件です" : "";
  };

  // narrowing buttons: the hits by kind in the map, by format and by folder, with their counts
  // The folder is not among them: a folder is gone down into (see goTo), and is then what is
  // searched, so its hits are all counted and none is left out for being past the ones listed.
  const FACETS = [["kind", "種類"], ["ext", "形式"]];
  const goTo = (path) => {
    withinPath = path;
    if (!path) place = null;
    showPlace();
    runSearch(false);
    q.focus({ preventScroll: true });
  };
  // the folders right below the place searched that hold the listed hits, to go down into; the
  // place itself is written in the place box, where any other is chosen
  const renderPlace = () => {
    const rows = [];
    const into = (results && !results.error && results.into) || [];
    if (into.length) {
      // the folders holding the listed hits; any other folder, and any file, is reached by its name
      // in the place box
      const top = into.filter((x) => x.count).slice(0, 8);
      const others = into.length - top.length;
      if (top.length) {
        rows.push(h("div", { class: "facet", role: "group", "aria-label": "下のフォルダ" },
          h("span", { class: "facet-label", text: withinPath ? "この下のフォルダ" : "フォルダ" }),
          top.map((x) => h("button", { type: "button", class: "chip-btn go", title: `${x.path} の中だけを探す`, onclick: () => goTo(x.path) },
            placeIcon("folder"), x.name, h("small", { text: ` ${fmt(x.count)}` }))),
          others ? h("button", { type: "button", class: "link", text: `ほか ${fmt(others)} フォルダ`,
            title: "場所の欄に、フォルダがパスの一覧で並びます。名前の一部を打って探すこともできます", onclick: () => placeIn.focus() }) : null));
      }
    }
    if (withinPath) {
      rows.push(h("button", { type: "button", class: "link", text: "場所の指定をやめる", title: "範囲の全体を探します（場所の欄を空にしても同じです）",
        onclick: () => goTo("") }));
    }
    return rows;
  };

  // ---- the place box: it holds the place searched (empty for the whole scope), and its list is
  // every folder of the scope by path, narrowed by what is typed; a name typed also finds files
  const placeIn = $("#place");
  const placeList = $("#place-list");
  let placeSeq = 0;
  let placeItems = [];
  let placeAt = -1;
  let placeTimer = 0;
  let placeTyped = false;  // typed in since the box was entered: its text is then a filter, not the place
  let scopeRoots = [];
  // one folder searched: its name stands before the box, and the places are written from below it
  const showPlace = () => {
    const one = scopeRoots.find((r) => r.path === scopeSel.value) || (!scopeSel.value && scopeRoots.length === 1 ? scopeRoots[0] : null);
    $("#place-root").textContent = one ? `${one.name}\\` : "";
    $("#place-root").hidden = !one;
    if (document.activeElement !== placeIn) placeIn.value = withinPath && place ? place.shown : "";
    placeIn.title = withinPath ? withinPath : "";
  };
  // a folder, or a sheet of paper in its format's colour: what a row is shows before it is read
  const SHEET = "M4.3 1.8h4.6l3.3 3.3v7.8c0 .7-.6 1.3-1.3 1.3H4.3c-.7 0-1.3-.6-1.3-1.3V3.1c0-.7.6-1.3 1.3-1.3zM8.8 1.9v3.4h3.3";
  const PLACE_ICONS = {
    folder: "M1.8 4.3c0-.7.6-1.3 1.3-1.3h3.1l1.4 1.5h5.3c.7 0 1.3.6 1.3 1.3v5.9c0 .7-.6 1.3-1.3 1.3H3.1c-.7 0-1.3-.6-1.3-1.3z",
    file: SHEET,
    // the sheet with what the format holds drawn on it: lines of text, a table, a slide
    pdf: `${SHEET}M5.4 8.4h5.2M5.4 10.3h5.2M5.4 12.2h5.2`,
    word: `${SHEET}M5.4 8.4h5.2M5.4 10.3h5.2M5.4 12.2h3`,
    sheet: `${SHEET}M5.3 7.9h5.4v4.4H5.3zM5.3 10.1h5.4M8 7.9v4.4`,
    slides: `${SHEET}M5.3 8.2h5.4v3.6H5.3z`,
  };
  const FILE_KINDS = { pdf: "pdf", doc: "word", docx: "word", docm: "word", xls: "sheet", xlsx: "sheet", xlsm: "sheet", csv: "sheet",
    tsv: "sheet", ppt: "slides", pptx: "slides", pptm: "slides" };
  const fileKind = (path) => FILE_KINDS[(/\.([^.\\/]+)$/.exec(String(path)) || ["", ""])[1].toLowerCase()] || "file";
  const placeIcon = (kind) => {
    const NS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(NS, "svg");
    for (const [k, v] of Object.entries({ class: `place-icon ${kind}`, viewBox: "0 0 16 16", width: "16", height: "16",
      "aria-hidden": "true", focusable: "false" })) svg.setAttribute(k, v);
    const path = document.createElementNS(NS, "path");
    path.setAttribute("d", PLACE_ICONS[kind]);
    svg.append(path);
    return svg;
  };
  const closePlaces = () => {
    placeSeq += 1;  // an answer still on its way is not shown
    clearTimeout(placeTimer);
    const open = !placeList.hidden;
    placeItems = [];
    placeAt = -1;
    placeList.hidden = true;
    placeIn.setAttribute("aria-expanded", "false");
    placeIn.removeAttribute("aria-activedescendant");
    return open;
  };
  const markPlace = () => {
    [...placeList.querySelectorAll(".place-opt")].forEach((li, i) => {
      li.setAttribute("aria-selected", String(i === placeAt));
      if (i === placeAt) { placeIn.setAttribute("aria-activedescendant", li.id); li.scrollIntoView({ block: "nearest" }); }
    });
    if (placeAt < 0) placeIn.removeAttribute("aria-activedescendant");
  };
  const pickPlace = (x) => {
    closePlaces();
    placeTyped = false;
    withinPath = x ? x.path : "";
    place = x ? { path: x.path, file: x.file, shown: x.shown, trail: [] } : null;  // known at once, with or without words to search
    q.focus({ preventScroll: true });  // the box is left, and then shows the place
    showPlace();
    runSearch(false);
  };
  const askPlaces = () => {
    const text = placeTyped ? placeIn.value.trim() : "";  // on entering, every folder: the place held is not a filter
    const mine = ++placeSeq;
    api.search_places({ text, scope: scopeSel.value }).then((r) => {
      if (mine !== placeSeq || document.activeElement !== placeIn) return;
      placeItems = r.places;
      // typing takes the first place; on entering, the place held now is the one marked
      placeAt = placeTyped ? (r.places.length ? 0 : -1) : r.places.findIndex((x) => keyOf(x.path) === keyOf(withinPath));
      put(placeList,
        r.places.map((x, i) => h("li", { role: "option", id: `place-opt-${i}`, title: x.path,
          "aria-label": `${x.file ? "ファイル" : "フォルダ"} ${x.shown}`,
          class: keyOf(x.path) === keyOf(withinPath) ? "place-opt here" : "place-opt",
          onmousedown: (e) => { e.preventDefault(); pickPlace(x); } },  // before the box loses the keyboard
          placeIcon(x.file ? fileKind(x.path) : "folder"),
          h("span", { class: "place-name", text: x.shown }))),
        r.places.length ? null : h("li", { class: "place-none", text: text ? "合うフォルダやファイルはありません" : "フォルダはありません" }),
        r.more ? h("li", { class: "place-none", text: "ほかにもあります。名前の一部を打つと絞れます" }) : null);
      placeList.hidden = false;
      placeIn.setAttribute("aria-expanded", "true");
      markPlace();
    }).catch(() => closePlaces());
  };
  const placesSoon = () => { placeTyped = true; clearTimeout(placeTimer); placeTimer = setTimeout(askPlaces, 120); };
  placeIn.addEventListener("input", (e) => { if (!e.isComposing) placesSoon(); });
  placeIn.addEventListener("compositionend", placesSoon);
  placeIn.addEventListener("keydown", (e) => {
    if (composing(e)) return;  // Enter, the arrows and Escape belong to the conversion then
    if ((e.key === "ArrowDown" || e.key === "ArrowUp") && placeItems.length) {
      e.preventDefault();
      const n = placeItems.length;
      placeAt = placeAt < 0 ? (e.key === "ArrowDown" ? 0 : n - 1) : (placeAt + (e.key === "ArrowDown" ? 1 : n - 1)) % n;
      markPlace();
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (!placeIn.value.trim()) pickPlace(null);  // emptied: the whole scope
      else if (placeItems[placeAt]) pickPlace(placeItems[placeAt]);
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      q.focus({ preventScroll: true });  // left as it was: the box shows the place again
    }
  });
  placeIn.addEventListener("focus", () => { placeTyped = false; placeIn.select(); askPlaces(); });
  placeIn.addEventListener("blur", () => { closePlaces(); placeTyped = false; setTimeout(showPlace, 0); });

  const renderFacets = () => {
    const box = $("#facets");
    const counts = (results && results.facets) || {};
    // a group is shown when it can narrow: two values or more, or one value that some hits lack
    const narrows = (k) => (counts[k] || []).length > 1 || ((counts[k] || []).length === 1 && counts[k][0].count < results.total);
    const groups = FACETS.filter(([k]) => narrows(k) || facet[k]).map(([k, label]) =>
      h("div", { class: "facet", role: "group", "aria-label": label }, h("span", { class: "facet-label", text: label }),
        (counts[k] || []).slice(0, 8).map((x) => h("button", { type: "button", class: "chip-btn", "aria-pressed": String(facet[k] === x.value),
          onclick: () => { facet = { ...facet, [k]: facet[k] === x.value ? "" : x.value }; runSearch(true); } },
          x.value, h("small", { text: ` ${fmt(x.count)}` })))));
    if (Object.values(facet).some(Boolean)) {
      groups.push(h("button", { type: "button", class: "link", text: "絞り込みをやめる",
        onclick: () => { facet = { kind: "", ext: "", folder: "" }; runSearch(true); } }));
    }
    const places = renderPlace();
    put(box, places, groups);
    box.hidden = !(groups.length + places.length);
  };

  // the pane shows the hit's text, or its page as a picture; the choice is kept for next time
  let pvMode = "text";
  let pvOnce = "";  // the page shown for one hit from a 記号 in its text, without changing the choice
  ready.then(() => api.preview_mode()).then((m) => { pvMode = m; }).catch(() => {});
  const setMode = (m) => {
    pvMode = m;
    pvOnce = "";
    api.preview_mode(m).catch(() => {});  // kept in the settings file for the next window
    renderPreview(true);
  };

  // the page as a picture: a PDF's own page, or a Word or PowerPoint file's once exported to
  // PDF. Exporting starts Office and takes seconds, so it waits for a click; an export made
  // before is shown at once
  // drawn for the screen's pixels (its scaling and the window's zoom), at most 3 to 1
  let pager = null;  // the page view showing: {hit, mine, box, page, pages, hitPage, asked}
  const drawPage = (convert = false) => {
    const pv = pager;
    if (!pv) return;
    const ask = ++pv.asked;
    pv.box.classList.add("stale");
    api.page_image(pv.hit.n, convert, Math.min(3, window.devicePixelRatio || 1), pv.page || null).then((r) => {
      if (pv !== pager || pv.mine !== previewSeq || ask !== pv.asked || r.stale) return;
      pv.box.classList.remove("stale");
      if (r.src) {
        pv.page = r.page;
        pv.pages = r.pages;
        pv.hitPage = r.hit_page || r.page;
        const turn = (step, label, keys) => h("button", { type: "button", class: "btn", text: label, title: `${keys}（← →）`,
          "aria-label": keys, disabled: (step < 0 ? r.page <= 1 : r.page >= r.pages) ? "" : null, onclick: () => turnPage(step) });
        put(pv.box, h("img", { class: "pv-img", src: r.src, alt: `${base(pv.hit.path)} の ${r.page} ページ目`,
          title: "クリックで読み取り画面を開く", onclick: () => viewHits([pv.hit.n]) }),
          h("div", { class: "pv-pager" }, turn(-1, "‹", "前のページ"),
            h("p", { class: "pv-cap", text: `${r.page} / ${r.pages} ページ${r.page === pv.hitPage ? "（当たったページ）" : ""}`
              + `${r.exported ? "　PDF に書き出したもの" : ""}` }),
            turn(1, "›", "次のページ"),
            r.page !== pv.hitPage ? h("button", { type: "button", class: "btn quiet", text: "当たったページへ",
              onclick: () => { pv.page = pv.hitPage; drawPage(false); } }) : null));
      } else if (r.convert) {
        const go = h("button", { type: "button", class: "btn", text: "ページの画像を作る" });
        go.addEventListener("click", () => {
          go.disabled = true;
          go.textContent = "Office で PDF にしています…";
          drawPage(true);
        });
        put(pv.box, h("p", { class: "pv-loading", text: `${r.app} で PDF に書き出して描きます。初めてのファイルは数秒かかります。` }), go);
      } else {
        put(pv.box, h("p", { class: "pv-loading", text: r.note || "このファイルのページは描けませんでした。本文に切り替えて見てください。" }));
      }
    }).catch((e) => {
      if (pv !== pager || pv.mine !== previewSeq || ask !== pv.asked) return;
      pv.box.classList.remove("stale");
      put(pv.box, h("p", { class: "pv-loading", text: `描けませんでした: ${reason(e)}` }));
    });
  };
  const pageView = (hit, mine, pane, head) => {
    const box = h("div", { class: "pv-page" }, h("p", { class: "pv-loading", text: "ページを描いています…" }));
    put(pane, head, box);
    pager = { hit, mine, box, page: 0, pages: 0, hitPage: 0, asked: 0 };
    drawPage(false);
  };
  // ← and → in the pane's page view: the page before or after (true when the keys were the pane's)
  const turnPage = (step) => {
    const pv = pager;
    if (!pv || !pv.box.isConnected || !pv.pages) return false;
    const to = pv.page + step;
    if (to >= 1 && to <= pv.pages) { pv.page = to; drawPage(false); }
    return true;
  };

  // ---- collected hits: kept beside the index across searches, shown together on one reading page
  let collectedIds = new Set();
  let collectedItems = [];
  const collectPanel = $("#collect-panel");
  const collectCount = $("#collect-count");
  const markCollected = () => {
    for (const li of resultsEl.children) li.classList.toggle("collected", collectedIds.has(Number(li.dataset.chunk)));
    const button = $("#pv-collect");
    const hit = results && results.hits ? results.hits[activeHit] : null;
    if (button && hit) {
      const has = collectedIds.has(hit.chunk_id);
      button.textContent = has ? "リストから外す" : "リストに入れる";
      button.title = has ? "調査リストから外します" : "この箇所を調査リストに入れます。検索を変えても残り、まとめて見られます";
    }
  };
  const closeCollect = () => {
    if (collectPanel.hidden) return false;
    collectPanel.hidden = true;
    collectCount.setAttribute("aria-expanded", "false");
    return true;
  };
  // the list's items, each with the words it was found by, and the way to take it out
  const renderCollected = () => put(collectPanel, collectedItems.map((it) => {
    const name = base(it.path);
    const heading = it.crumb || (it.title !== name ? it.title : "");
    return h("li", {},
      h("b", { text: name, title: it.path }),
      h("small", { text: [heading, it.location, it.query ? `「${it.query}」で見つけた` : ""].filter(Boolean).join("　") }),
      h("button", { type: "button", class: "btn quiet", text: "外す", "aria-label": `${name} ${it.location || heading} をリストから外す`,
        onclick: () => api.uncollect(it.chunk_id).then((r) => { showCollected(r); collectCount.focus(); toast("調査リストから外しました"); })
          .catch(failed("外せませんでした")) }));
  }));
  const showCollected = (r) => {
    collectedIds = new Set(r.ids);
    collectedItems = r.items || [];
    $("#collect-bar").hidden = !r.count;
    collectCount.textContent = `調査リスト ${fmt(r.count)} 件`;
    if (!r.count) closeCollect();
    renderCollected();
    markCollected();
  };
  collectCount.addEventListener("click", () => {
    const open = collectPanel.hidden;
    collectPanel.hidden = !open;
    collectCount.setAttribute("aria-expanded", String(open));
  });
  const copyCollected = () => api.copy(collectedItems.map(citation).join("\n"))
    .then(() => toast(`出典を ${fmt(collectedItems.length)} 件コピーしました`))
    .catch(failed("コピーできませんでした"));
  const toggleCollect = (hit) => {
    const has = collectedIds.has(hit.chunk_id);
    if (!has) remember();
    (has ? api.uncollect(hit.chunk_id) : api.collect(hit.n))
      .then((r) => { showCollected(r); toast(has ? "調査リストから外しました" : "調査リストに入れました。検索を変えても残ります"); })
      .catch(failed(has ? "外せませんでした" : "リストに入れられませんでした"));
  };
  const viewCollected = () => opening("読み取り画面を作っています…（Word・PowerPoint は数秒かかることがあります）",
    () => api.open_collected($("#collect-title").value)
      .then(() => toast("読み取り画面で開きました。質問の履歴にも残ります"))
      .catch(failed("開けませんでした")));
  $("#collect-title").addEventListener("keydown", (e) => { if (e.key === "Enter" && !composing(e)) { e.preventDefault(); viewCollected(); } });
  ready.then(() => api.collected()).then(showCollected).catch(() => {});
  ready.then(() => api.settings()).then((current) => { if (CITE_MODES.includes(current.cite_path)) citeMode = current.cite_path; }).catch(() => {});

  // ---- "…": a button and the menu it opens; the arrows move in it, Esc and Tab close it
  let openMenu = null;  // {button, list} of the menu open
  let menuCount = 0;
  const closeMenu = (focusButton) => {
    if (!openMenu) return false;
    const m = openMenu;
    openMenu = null;
    m.list.hidden = true;
    m.button.setAttribute("aria-expanded", "false");
    if (focusButton && m.button.isConnected) m.button.focus();
    return true;
  };
  const menuButton = (label, items) => {
    const id = `menu-${++menuCount}`;
    const button = h("button", { type: "button", class: "btn", text: "…", "aria-label": label, title: label,
      "aria-haspopup": "menu", "aria-expanded": "false", "aria-controls": id });
    const list = h("div", { class: "menu", role: "menu", id, "aria-label": label, hidden: true },
      items.filter(Boolean).map(([text, run, keys, itemId]) => h("button", { type: "button", role: "menuitem", tabindex: "-1", id: itemId || null,
        onclick: () => { closeMenu(true); run(); } }, h("span", { text }), keys ? h("kbd", { text: keys }) : null)));
    const show = (at) => {
      closeMenu(false);
      openMenu = { button, list };
      list.hidden = false;
      button.setAttribute("aria-expanded", "true");
      const all = list.querySelectorAll("[role=menuitem]");
      (all[at < 0 ? all.length - 1 : at] || all[0]).focus();
    };
    button.addEventListener("click", () => (openMenu && openMenu.list === list ? closeMenu(true) : show(0)));
    button.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      e.preventDefault();
      e.stopPropagation();
      show(e.key === "ArrowDown" ? 0 : -1);
    });
    list.addEventListener("keydown", (e) => {
      const all = [...list.querySelectorAll("[role=menuitem]")];
      const at = all.indexOf(document.activeElement);
      let next = null;
      if (e.key === "ArrowDown") next = (at + 1) % all.length;
      else if (e.key === "ArrowUp") next = (at + all.length - 1) % all.length;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = all.length - 1;
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeMenu(true); return; }
      else if (e.key === "Tab") { closeMenu(false); return; }
      else return;
      e.preventDefault();
      e.stopPropagation();
      all[next].focus();
    });
    return h("span", { class: "menu-wrap" }, button, list);
  };
  document.addEventListener("mousedown", (e) => { if (openMenu && !e.target.closest(".menu-wrap")) closeMenu(false); });

  // ---- the terms in the pane, gone through with Alt+↓ and Alt+↑ from the hit's line on (F3 is the
  // browser's own and never reaches the page)
  const finder = { el: null, count: null, marks: [], at: -1, start: 0 };
  const finderBox = () => {
    finder.count = h("span", {});
    finder.el = h("span", { class: "pv-find", hidden: true, role: "group", "aria-label": "右の中の語" },
      h("button", { type: "button", class: "btn quiet", text: "‹", "aria-label": "前の語（Alt+↑）", title: "前の語（Alt+↑）", onclick: () => findTerm(-1) }),
      finder.count,
      h("button", { type: "button", class: "btn quiet", text: "›", "aria-label": "次の語（Alt+↓）", title: "次の語（Alt+↓）", onclick: () => findTerm(1) }));
    finder.marks = [];
    finder.at = -1;
    return finder.el;
  };
  const armFinder = (pane) => {
    finder.marks = [...pane.querySelectorAll(".pv-text mark")];
    finder.at = -1;
    const line = pane.querySelector(".pv-hit");
    const first = line ? finder.marks.findIndex((m) => line.contains(m) || (line.compareDocumentPosition(m) & Node.DOCUMENT_POSITION_FOLLOWING)) : 0;
    finder.start = Math.max(0, first);
    if (!finder.el) return;
    finder.el.hidden = !finder.marks.length;
    finder.count.textContent = finder.marks.length ? `語 ${fmt(finder.marks.length)} か所` : "";
  };
  const findTerm = (step) => {
    const pane = $("#preview");
    if (!finder.marks.length || !finder.marks[0].isConnected) return;
    if (finder.marks[finder.at]) finder.marks[finder.at].classList.remove("cur");
    const n = finder.marks.length;
    finder.at = finder.at < 0 ? (step > 0 ? finder.start : (finder.start + n - 1) % n) : (finder.at + step + n) % n;
    const m = finder.marks[finder.at];
    m.classList.add("cur");
    finder.count.textContent = `${finder.at + 1} / ${n}`;
    $("#search-live").textContent = `語 ${finder.at + 1} / ${n}`;
    const head = pane.querySelector(".pv-head");
    if (pane.scrollHeight > pane.clientHeight + 1) {
      const above = head ? head.offsetHeight : 0;
      pane.scrollTop += m.getBoundingClientRect().top - pane.getBoundingClientRect().top - above - (pane.clientHeight - above) / 3;
    } else m.scrollIntoView({ block: "center" });
  };
  // Alt+PageDown / Alt+PageUp: the pane read on without leaving the list
  const scrollPane = (dir) => {
    const pane = $("#preview");
    if (pane.scrollHeight > pane.clientHeight + 1) pane.scrollBy({ top: dir * pane.clientHeight * 0.85 });
    else window.scrollBy({ top: dir * innerHeight * 0.85 });
  };

  // the file and the place, the path, then what to do: the primary action, opening the file,
  // the rest in a menu, the terms' steps and the text-or-page switch
  const pathLine = (hit) => h("p", { class: "pv-path", title: hit.path }, h("span", { text: `${hit.modified}　${shortPath(hit.path)}` }));
  const csvItem = () => ["結果の一覧を CSV で保存…", () => exportCsv()];
  const hitOps = (hit, inPane) => [
    hit.chunk_id ? h("button", { type: "button", class: "btn primary", text: "読み取り画面", title: "読み取り画面で、該当箇所に枠を付けて見ます（Enter）",
      onclick: () => viewHits([hit.n]) }) : null,
    h("button", { type: "button", class: "btn", text: "ファイルを開く", title: "ファイルをこの箇所で開きます（Ctrl+Enter）", onclick: () => openFile(hit.n) }),
    menuButton("ほかの操作", [
      ["フォルダを開く", () => reveal(hit.path)],
      ["パスをコピー", () => copyPath(hit.path), "Ctrl+Alt+C"],
      ["出典をコピー", () => copyCitation(hit), "Ctrl+Shift+C"],
      hit.chunk_id ? ["出典リンクをコピー（Markdown）", () => api.link(hit.n).then((md) => api.copy(md))
        .then(() => toast("出典のリンクをコピーしました。Markdown として表示できる所に貼ると、押してこの箇所を開けます"))
        .catch(failed("リンクを作れませんでした"))] : null,
      hit.chunk_id ? [collectedIds.has(hit.chunk_id) ? "リストから外す" : "リストに入れる", () => toggleCollect(hit), "", inPane ? "pv-collect" : null] : null,
      place && place.file ? null : ["このファイルの中だけを探す", () => goTo(hit.path)],
      csvItem(),
    ]),
  ];
  const fileOps = (g, inPane) => {
    const best = results.hits[g.hits[0]];
    const withText = g.hits.filter((i) => results.hits[i].chunk_id).length;
    return [
      withText ? h("button", { type: "button", class: "btn primary", text: "読み取り画面",
        title: `このファイルの上から ${Math.min(VIEW_TOGETHER, withText)} か所を、読み取り画面にまとめて並べます（Enter）`, onclick: () => viewFile(g) }) : null,
      h("button", { type: "button", class: "btn", text: "ファイルを開く", title: "いちばん当たりのよい箇所で開きます（Ctrl+Enter）", onclick: () => openFile(best.n) }),
      menuButton(inPane ? "このファイルのほかの操作" : "ほかの操作", [
        ["フォルダを開く", () => reveal(g.path)],
        ["パスをコピー", () => copyPath(g.path), "Ctrl+Alt+C"],
        place && place.file ? null : ["このファイルの中だけを探す", () => goTo(g.path)],
        csvItem(),
      ]),
    ];
  };
  // the whole list (every hit of the answer, in rank order) as a table, saved where the user says
  const exportCsv = () => api.export_csv()
    .then((path) => { if (path) toast(`保存しました: ${path}`); })
    .catch(failed("保存できませんでした"));

  // the pane beside the results: the chosen hit's section with those around it, or its page; or,
  // with a file's row chosen, every hit of the file one line each
  let previewKey = "";
  const renderPreview = (force) => {
    const pane = $("#preview");
    const line = lines[activeLine];
    if (!results || !results.hits || !line) { pane.replaceChildren(); previewKey = ""; return; }
    const key = line.kind === "hit" ? `h${line.i}` : `f${line.path}`;
    if (key === previewKey && !force) return;
    if (key !== previewKey) pvOnce = "";
    previewKey = key;
    pager = null;
    closeMenu(false);
    if (line.kind !== "hit") { filePreview(pane, line.g); return; }
    const hit = results.hits[line.i];
    clearTimeout(previewTimer);
    const mine = ++previewSeq;
    const modes = h("div", { class: "seg-group pv-mode", role: "group", "aria-label": "右の表示" });
    const head = h("header", { class: "pv-head" },
      h("div", { class: "pv-title" }, h("h2", { class: "pv-name", text: base(hit.path), title: hit.path }),
        h("span", { class: "pv-where", text: [hit.crumb || "", hit.location].filter(Boolean).join("　"),
          title: [hit.crumb || "", hit.location].filter(Boolean).join("　") })),
      pathLine(hit),
      ...elsewhereLines(hit),
      moreButtons(hit),
      hit.newer_version ? h("p", { class: "r-flag", text: `新しい版かもしれません: ${base(hit.newer_version)}` }) : null,
      h("div", { class: "pv-ops" }, ...hitOps(hit, true), finderBox(), modes));
    put(pane, head, h("p", { class: "pv-loading", text: "読み込んでいます…" }));
    markCollected();
    // moving through the list quickly asks only for the hit it stops on
    previewTimer = setTimeout(() => api.preview(hit.n).then((p) => {
      if (mine !== previewSeq) return;
      const mode = p.pages ? pvOnce || pvMode : "text";
      put(modes, [["text", "本文"], ["page", "ページ"]].map(([m, label]) => h("button", {
        type: "button", class: "seg", text: label, "aria-pressed": String(mode === m),
        disabled: m === "page" && !p.pages ? "" : null,
        title: m === "page" ? (p.pages ? "ページを画像で見ます。検索語に印が付きます" : "この形式にはページがありません") : "節の文字を見ます",
        onclick: () => { if (m !== mode) setMode(m); } })));
      // a 記号 in the text shows this hit's page, once: the choice of text or page stays as it was
      const toPage = p.pages ? () => { pvOnce = "page"; renderPreview(true); } : null;
      if (mode === "page") { pageView(hit, mine, pane, head); return; }
      const terms = allTerms().concat(hit.terms);
      // a heading only where the file has one: a file's name as its only "title" says nothing new
      const heading = (sec) => sec.crumb || (sec.title !== base(hit.path) ? sec.title : "");
      // a section's text starts with its own heading: shown once, above it. [lines, how many
      // were dropped from the top], so the hit's line is still found by its place
      const secLines = (sec) => {
        const all = sec.body.split("\n");
        const own = heading(sec).split(" > ").pop().trim();
        return own && all[0].trim() === own ? [all.slice(1), 1] : [all, 0];
      };
      // the line the hit's snippet was cut from is marked, apart from the rest of its section:
      // in a long section it is what to read first, and the terms are marked everywhere
      const text = (sec) => {
        const [shown, dropped] = secLines(sec);
        const hitAt = sec.hit == null ? -1 : sec.hit - dropped;
        return shown.map((line, i) => h("p", i === hitAt ? { class: "pv-hit", title: "この結果の行" } : {},
          withGlyphs(line.split("\t").join("　｜　"), terms, toPage)));
      };
      const body = p.sections.length ? p.sections.map((sec) => h("section", { class: `pv-sec${sec.current ? " current" : ""}` },
        heading(sec) ? h("h3", { text: heading(sec) }) : null,
        h("div", { class: "pv-text" }, text(sec))))
        : [h("p", { class: "pv-loading", text: p.note || "この結果には本文がありません（ファイル名で見つけたもの）。ファイルを開いて見てください。" })];
      put(pane, head, body);
      armFinder(pane);
      // the hit's line a third of the way down, with what leads up to it above; else its section's top
      const line = pane.querySelector(".pv-hit");
      const current = pane.querySelector(".pv-sec.current");
      if (line) {
        const room = pane.clientHeight - head.offsetHeight;
        pane.scrollTop += line.getBoundingClientRect().top - pane.getBoundingClientRect().top - head.offsetHeight - room / 3;
      } else if (current) pane.scrollTop += current.getBoundingClientRect().top - pane.getBoundingClientRect().top - head.offsetHeight - 12;
    }).catch((e) => { if (mine === previewSeq) put(pane, head, h("p", { class: "pv-loading", text: `表示できませんでした: ${reason(e)}` })); }), 120);
  };
  // a file's row chosen: each of its hits listed as one line, its place and the line it is on
  const countOf = (g) => (results.file_counts || {})[g.path] || g.hits.length;
  const filePreview = (pane, g) => {
    previewSeq++;  // a hit's text still on its way is not drawn over this
    clearTimeout(previewTimer);
    const best = results.hits[g.hits[0]];
    const terms = allTerms();
    const n = countOf(g);
    const head = h("header", { class: "pv-head" },
      h("div", { class: "pv-title" }, h("h2", { class: "pv-name", text: base(g.path), title: g.path }),
        h("span", { class: "pv-where", text: `${fmt(n)} か所`,
          title: results.file_counts_all ? "このファイルで当たった節の数" : "一覧の中で、このファイルに当たった節の数" })),
      pathLine(best),
      h("div", { class: "pv-ops" }, ...fileOps(g, true)));
    const items = h("ol", { class: "pv-hits", "aria-label": "このファイルの当たり" }, g.hits.map((i) => {
      const hit = results.hits[i];
      return h("li", {}, h("button", { type: "button", title: [hit.crumb, hit.location].filter(Boolean).join("　"), onclick: () => showHit(i) },
        h("span", { class: "pv-loc", text: hit.location || hit.crumb || "—" }),
        h("span", { class: "pv-snip" }, withGlyphs(hit.snippet, terms.concat(hit.terms)))));
    }));
    const note = n > g.hits.length
      ? h("p", { class: "pv-note", text: `一覧にあるのは、このファイルの ${fmt(n)} か所のうち当たりのよい ${fmt(g.hits.length)} か所です。` }) : null;
    put(pane, head, items, note);
    pane.scrollTop = 0;
  };

  // ---- the list: grouped by file (a row for each file, its hits under it), or every hit in rank order
  const OPEN_FIRST = 3;   // files shown open when the hits come; the rest show their best line
  const PER_FILE = 3;     // a file's hits shown before its "あと N か所"
  const FILES_STEP = 20;  // files listed at first, and added by "show more"
  let order = "file";
  let groups = [];        // [{path, hits: [index into results.hits]}], in the order of each file's best hit
  let groupOf = new Map();
  const openFiles = new Set();
  const fullFiles = new Set();  // files showing every one of their hits
  let filesShown = FILES_STEP;
  let lines = [];         // what the list shows, in order: {kind: "file" | "hit" | "more", path, i, g, el}
  let activeLine = -1;
  const grouped = () => order === "file" && !switches.name.checked;
  const showOrder = () => { for (const b of $("#order").querySelectorAll(".seg")) b.setAttribute("aria-pressed", String(b.dataset.order === order)); };
  ready.then(() => api.result_order()).then((o) => { order = o; showOrder(); if (results && !results.error) renderResults(); }).catch(() => {});
  $("#order").addEventListener("click", (e) => {
    const b = e.target.closest("[data-order]");
    if (!b || b.disabled || b.dataset.order === order) return;
    order = b.dataset.order;
    showOrder();
    api.result_order(order).catch(() => {});
    if (!results || results.error) return;
    const hit = results.hits[activeHit];
    if (hit && grouped()) { openFiles.add(hit.path); if (groupOf.get(hit.path).hits.indexOf(activeHit) >= PER_FILE) fullFiles.add(hit.path); }
    if (!grouped() && activeHit >= visible) visible = Math.min(results.hits.length, activeHit + 1);
    renderResults({ kind: "hit", i: activeHit, path: hit && hit.path });
  });
  const groupsOf = (hits) => {
    const by = new Map();
    hits.forEach((hit, i) => {
      if (!by.has(hit.path)) by.set(hit.path, { path: hit.path, hits: [] });
      by.get(hit.path).hits.push(i);
    });
    return by;
  };
  const newResults = () => {
    activeHit = 0;
    activeLine = -1;
    previewKey = "";
    visible = firstShown(results);
    filesShown = FILES_STEP;
    groupOf = groupsOf((results && results.hits) || []);
    groups = [...groupOf.values()];
    openFiles.clear();
    fullFiles.clear();
    groups.slice(0, OPEN_FIRST).forEach((g) => openFiles.add(g.path));
  };
  const buildLines = () => {
    const out = [];
    if (!grouped()) {
      results.hits.slice(0, visible).forEach((hit, i) => out.push({ kind: "hit", i, path: hit.path, g: groupOf.get(hit.path) }));
      return out;
    }
    for (const g of groups.slice(0, filesShown)) {
      out.push({ kind: "file", path: g.path, g });
      if (!openFiles.has(g.path)) continue;
      const n = fullFiles.has(g.path) ? g.hits.length : Math.min(PER_FILE, g.hits.length);
      g.hits.slice(0, n).forEach((i) => out.push({ kind: "hit", i, path: g.path, g }));
      if (n < g.hits.length) out.push({ kind: "more", path: g.path, g, left: g.hits.length - n });
    }
    return out;
  };
  // the line to choose again after the list is drawn anew: the same one, else its file's row
  const findLine = (want) => {
    if (!want) return -1;
    let k = lines.findIndex((l) => l.kind === want.kind && (want.kind === "hit" ? l.i === want.i : l.path === want.path));
    if (k === -1 && want.kind === "more") k = lines.findIndex((l) => l.kind === "hit" && l.path === want.path && l.i === want.i);
    if (k === -1) k = lines.findIndex((l) => l.kind === "file" && l.path === want.path);
    return k;
  };
  // the list's chosen row is told to assistive technology from the box and from the list itself
  const pointAtLine = () => {
    const line = lines[activeLine];
    if (line && line.el) {
      if (!historyOpen()) q.setAttribute("aria-activedescendant", line.el.id);
      resultsEl.setAttribute("aria-activedescendant", line.el.id);
    } else {
      if (!historyOpen()) q.removeAttribute("aria-activedescendant");
      resultsEl.removeAttribute("aria-activedescendant");
    }
  };
  const selectLine = (k, scroll = true) => {
    if (!lines.length) { activeLine = -1; pointAtLine(); renderPreview(); return; }
    activeLine = Math.max(0, Math.min(lines.length - 1, k));
    const line = lines[activeLine];
    activeHit = line.kind === "hit" ? line.i : line.g.hits[0];
    lines.forEach((l, j) => { l.el.classList.toggle("active", j === activeLine); l.el.setAttribute("aria-selected", String(j === activeLine)); });
    rowActs(line);
    pointAtLine();
    if (scroll) line.el.scrollIntoView({ block: "nearest" });
    renderPreview();
  };
  const rowActs = (line) => {
    for (const old of resultsEl.querySelectorAll(".r-acts")) {
      if (line && line.el.contains(old)) return;  // the same row: its buttons stay, an open menu with them
      const had = old.contains(document.activeElement);
      old.remove();
      if (had) resultsEl.focus({ preventScroll: true });
    }
    if (!line || line.kind === "more") return;
    line.el.append(h("div", { class: "r-acts", role: "group", "aria-label": "この結果の操作" },
      line.kind === "file" ? fileOps(line.g, false) : hitOps(results.hits[line.i], false)));
  };
  const viewFile = (g) => {
    const numbers = g.hits.map((i) => results.hits[i]).filter((x) => x.chunk_id).slice(0, VIEW_TOGETHER).map((x) => x.n);
    if (numbers.length) viewHits(numbers); else openFile(results.hits[g.hits[0]].n);
  };
  // Enter on a row (Ctrl+Enter: the file at the spot); a row of hits not shown yet shows them
  const lineAction = (line, toFile) => {
    if (!line) return;
    if (line.kind === "more") { fullFiles.add(line.path); renderResults({ kind: "hit", i: line.g.hits[PER_FILE], path: line.path }); return; }
    if (line.kind === "file") { if (toFile) openFile(results.hits[line.g.hits[0]].n); else viewFile(line.g); return; }
    const hit = results.hits[line.i];
    if (toFile) openFile(hit.n);
    else if (hit.chunk_id) viewHits([hit.n]);
    else openFile(hit.n, null, "ファイルを開きました（ファイル名で見つけたものは、Enter でファイルを開きます）");
  };
  // a hit chosen in the pane's list of a file: shown in the list under its file, and chosen there
  const showHit = (i) => {
    const hit = results.hits[i];
    if (grouped()) {
      openFiles.add(hit.path);
      if (groupOf.get(hit.path).hits.indexOf(i) >= PER_FILE) fullFiles.add(hit.path);
    } else if (i >= visible) visible = Math.min(results.hits.length, i + 1);
    renderResults({ kind: "hit", i, path: hit.path });
    resultsEl.focus({ preventScroll: true });
  };
  // ← and →: a file's row folds and unfolds; on a hit, ← goes up to its file's row
  const sideways = (open) => {
    const line = lines[activeLine];
    if (!line || !grouped()) return;
    const isOpen = openFiles.has(line.path);
    if (line.kind !== "file") {
      if (!open) selectLine(findLine({ kind: "file", path: line.path }));
      return;
    }
    if (open && isOpen) { selectLine(activeLine + 1); return; }
    if (open === isOpen) return;
    if (open) openFiles.add(line.path); else { openFiles.delete(line.path); fullFiles.delete(line.path); }
    renderResults({ kind: "file", path: line.path });
  };
  const moreLeft = () => (grouped() ? groups.length - filesShown : results.hits.length - visible);

  // how many of the answer's hits the list shows: at first a few of each file (at least
  // MORE_STEP / 2, at most SEARCH_SHOWN), then MORE_STEP more each time "show more" is pressed
  const MORE_STEP = 20;
  const SEARCH_SHOWN = 30;
  let visible = 0;
  const firstShown = (r) => (r && r.hits ? Math.min(r.hits.length, Math.min(SEARCH_SHOWN, Math.max(r.first || 0, MORE_STEP / 2))) : 0);
  // a search that found nothing: what each condition dropped would find, counted once it settled
  const askRelax = (mine) => {
    results.relax = { pending: true };
    renderResults();
    const s = searchState();
    api.relax(s).then((r) => { if (mine === searchSeq && results) { results.relax = r; renderResults(); } })
      .catch(() => { if (mine === searchSeq && results) { results.relax = null; renderResults(); } });
  };
  const relaxNote = () => {
    const r = results.relax;
    if (!r) return null;
    if (r.pending) return "条件をゆるめると見つかるかを数えています…";
    const ways = r.ways.filter((w) => w.count > 0);
    if (!ways.length) return r.ways.length ? "条件を 1 つずつゆるめても見つかりませんでした。別の語で探してみてください。" : null;
    return h("div", { class: "relax" }, h("span", { text: "こうすると見つかります:" }),
      ways.map((w) => {
        const unit = ("name" in w.apply ? w.apply.name : switches.name.checked) ? "ファイル" : "か所";
        return h("button", { type: "button", class: "btn", onclick: () => applyState(w.apply) },
          w.label, h("small", { text: `（${fmt(w.count)}${w.more ? " 以上" : ""} ${unit}）` }));
      }));
  };
  // ---- what is told above the hits: one line each, with its mark and at most one button. From the
  // second search of the window on, two or more fold into one line 「お知らせ N 件」 that opens them
  // (and stay open once opened). The wordings searched along are a line of chips, and what found
  // nothing is always shown: it is the answer then
  let readDone = false;      // the reading ended after this answer: what it read may hold more hits
  let noticeSearches = 0;    // answers that had something to tell, in this window
  let noticesFor = null;     // the answer last counted among them
  let noticesOpen = null;    // opened or folded by the user (null: not yet)
  const notice = (kind, text, act) => h("p", { class: `notice ${kind}` },
    h("span", { class: "notice-mark", "aria-hidden": "true", text: kind === "read" ? "↻" : kind === "info" ? "i" : "!" }),
    h("span", { class: "notice-text", text }),
    act ? h("button", { type: "button", class: "btn notice-act", text: act.label, title: act.title || null, onclick: act.run }) : null);
  const actFor = (n) => {
    if (n.kind !== "capped") return null;
    // more than it could look at: all the words in one section, or a smaller place, finds the rest
    if ((results.terms || []).length > 1 && !switches.all.checked) {
      return { label: "すべての語を含む", title: "すべての語を含む節だけを探します", run: () => flip(switches.all) };
    }
    return { label: "場所を選ぶ", title: "範囲の中の、探すフォルダかファイルを選びます", run: () => placeIn.focus() };
  };
  const renderNotes = () => {
    const note = $("#search-note");
    if (!results || results.error) return;
    const told = [];
    const pending = pendingIn(results.roots || []);
    if (pending.n && !searchAfterUpdate) {
      told.push(notice("read", `探した範囲に、まだ読み込んでいない変更が ${fmt(pending.n)} 件あります`, {
        label: "更新して探し直す", title: "変わったファイルを読み込み、終わったら同じ条件で探し直します",
        run: () => {
          searchAfterUpdate = true;
          renderNotes();
          // not taken (the reading could not start): nothing to wait for
          update(pending.folders).then(() => {
            if (!pending.folders.some((p) => requested.has(keyOf(p)))) { searchAfterUpdate = false; renderNotes(); }
          });
        } }));
    } else if (searchAfterUpdate) {
      told.push(notice("read", "変わったファイルを読み込んでいます。終わったら同じ条件で探し直します"));
    } else if (readDone) {
      told.push(notice("read", "この検索の後に読み込みが終わりました", {
        label: "新しく読み込んだ分を含めて探し直す", run: () => runSearch(true) }));
    } else if (readerOf()) {
      told.push(notice("read", "裏で読み込み中です。読み込めた分から探しています"));
    }
    if (results.missing) told.push(notice("info", `地図のこの種類のうち ${fmt(results.missing)} フォルダはインデックスにないため、探していません`));
    for (const n of results.notices || []) told.push(notice(n.kind === "short" ? "slow" : "warn", n.text, actFor(n)));
    const answer = [];
    if (results.no_terms) answer.push(notice("warn", "除外する語だけでは探せません。探す語を 1 つ以上入れてください"));
    else if (!results.hits.length && !results.roots.length) {
      answer.push(notice("info", "探すフォルダがありません", { label: "フォルダを追加…", run: () => addFolder().then(fillScopes) }));
    } else if (!results.total) {
      const relax = relaxNote();
      if (relax) answer.push(typeof relax === "string" ? h("p", { class: "notice-plain", text: relax }) : relax);
    }
    if (told.length && noticesFor !== results) { noticesFor = results; noticeSearches += 1; }
    const foldable = told.length > 1 && (noticeSearches > 1 || noticesOpen !== null);
    const open = !foldable || noticesOpen === true;
    const kids = [];
    if (results.variants && results.variants.length) {
      kids.push(h("p", { class: "notice-chips", title: "言い換えも一緒に探しました（「言い換えも探す」）" },
        h("span", { text: "言い換えも探しました" }), results.variants.map((v) => h("span", { class: "vchip", text: v }))));
    }
    if (foldable) {
      kids.push(h("button", { type: "button", class: "notice-fold", "aria-expanded": String(open), text: `お知らせ ${told.length} 件`,
        onclick: () => { noticesOpen = !open; renderNotes(); } }));
    }
    if (open) kids.push(...told);
    kids.push(...answer);
    note.className = "search-note";
    note.hidden = !kids.length;
    put(note, kids);
  };
  // the folder tab's look at the index: the empty state, and what the reading did since the search
  const noIndex = () => Boolean(data) && !data.roots.length && !readerOf() && !requested.size;
  const showEmpty = () => {
    const none = noIndex();
    $("#search-empty").hidden = !none || Boolean(results);
    $("#search-tips").hidden = none || Boolean(results);
  };
  const searchSeen = (before, next) => {
    showEmpty();
    if (!before || Boolean(before.reader) === Boolean(next.reader)) return;
    if (before.reader && results && !results.error && results.whileReading && !searchAfterUpdate) readDone = true;
    fillScopes();  // a folder just read: its name among the scopes
    if (results && !results.error) renderNotes();
  };
  const renderResults = (want) => {
    const list = resultsEl;
    const note = $("#search-note");
    showEmpty();
    $("#search-body").hidden = !results || Boolean(results.error) || !results.hits.length;
    $("#search-more").hidden = true;
    note.hidden = true;
    note.className = "search-note";
    const before = lines[activeLine];
    const keep = want || (before ? { kind: before.kind, i: before.i, path: before.path } : null);
    if (!results || results.error) {
      list.replaceChildren();
      lines = [];
      activeLine = -1;
      pointAtLine();
      $("#search-meta").textContent = "";
      if (results) {
        note.hidden = false;
        note.classList.add("error");
        note.textContent = results.error;
      }
      renderFacets();
      renderPreview();
      return;
    }
    // every match counted, then how many are shown: the list holds a few of each file first
    const unit = switches.name.checked ? "ファイル" : "か所";
    const files = !switches.name.checked && results.files ? `（${fmt(results.files)} ファイル）` : "";
    lines = buildLines();
    const hitsShown = lines.filter((l) => l.kind === "hit").length;
    const shown = !grouped() && hitsShown < results.total ? `のうち ${fmt(hitsShown)} ${unit}を表示` : "";
    $("#search-meta").textContent = results.total
      ? `${fmt(results.total)}${results.pooled ? ` ${unit}以上` : ` ${unit}`}${files}${shown}　${took(results.ms)}` : "見つかりません";
    const pending = pendingIn(results.roots || []);
    // nothing changed since the folders searched were checked: said beside the count, quietly
    if (results.total && !pending.n && pending.checkedAt && !searchAfterUpdate && !readerOf()) {
      const when = ago(pending.checkedAt, Date.now() / 1000);
      $("#search-meta").append(h("span", { class: "fresh", text: `　変更なし（${when === "たった今" ? "たった今" : `${when}に`}確認）` }));
    }
    renderNotes();
    renderFacets();
    const terms = allTerms();
    list.setAttribute("role", grouped() ? "tree" : "listbox");
    list.setAttribute("aria-label", grouped() ? "検索結果（ファイルごと）" : "検索結果");
    put(list, lines.map((line, k) => {
      const el = line.kind === "file" ? fileRow(line.g, terms) : line.kind === "more" ? moreRow(line) : hitRow(results.hits[line.i], terms, grouped());
      el.id = `res-${k}`;
      line.el = el;
      el.addEventListener("click", (e) => {
        if (e.target.closest(".r-acts")) return;  // its own buttons act
        if (line.kind === "file" && e.target.closest(".r-disc")) { activeLine = k; sideways(!openFiles.has(line.path)); }
        else if (line.kind === "more") lineAction(line);
        else selectLine(k, false);
        resultsEl.focus({ preventScroll: true });
      });
      el.addEventListener("dblclick", (e) => { if (!e.target.closest(".r-acts")) lineAction(line); });
      return el;
    }));
    // the hits with a spot to frame, up to VIEW_TOGETHER, as they stand in the list (a folded file: its best)
    const inOrder = lines.map((l) => (l.kind === "hit" ? l.i : l.kind === "file" && !openFiles.has(l.path) ? l.g.hits[0] : null))
      .filter((i) => i != null).map((i) => results.hits[i]).filter((x) => x.chunk_id);
    const together = Math.min(VIEW_TOGETHER, inOrder.length);
    viewTogether = inOrder.slice(0, VIEW_TOGETHER).map((x) => x.n);
    const left = moreLeft();
    $("#view-all").hidden = together < 2;
    $("#view-all").textContent = `上から ${together} か所を読み取り画面で見る`;
    $("#more-hits").hidden = left <= 0;
    // the list holds the first SEARCH_POOL matches: past them, the count says more than can be shown
    const beyond = results.total > results.hits.length ? `。上位 ${fmt(results.hits.length)} ${unit}まで` : "";
    $("#more-hits").textContent = grouped() ? `もっと見る（残り ${fmt(left)} ファイル${beyond}）` : `もっと見る（残り ${fmt(left)} ${unit}${beyond}）`;
    $("#search-more").hidden = together < 2 && left <= 0;
    fitPanes();
    let k = findLine(keep);
    if (k === -1) {  // new hits: the best one, the list from its top
      k = Math.max(0, lines.findIndex((l) => l.kind === "hit"));
      list.scrollTop = 0;
    }
    selectLine(k, Boolean(want));
  };
  let viewTogether = [];
  // under its file's row a hit is told by its place: the page first, then the end of its heading
  // path (the start is the same for the hits of one chapter); the whole path is the title
  const headTail = (crumb) => String(crumb || "").split(" > ").slice(-2).join(" > ");
  const hitRow = (hit, terms, sub) => {
    const name = base(hit.path);
    const heading = hit.crumb || (hit.title !== name ? hit.title : "");
    return h("li", { class: `result${sub ? " hit-row" : ""}${collectedIds.has(hit.chunk_id) ? " collected" : ""}`,
      role: sub ? "treeitem" : "option", "aria-level": sub ? "2" : null, "aria-selected": "false", "data-chunk": hit.chunk_id || "" },
      h("div", { class: "r-head" }, sub ? null : h("span", { class: "r-name", text: name, title: hit.path }),
        h("span", { class: "r-where", title: [heading, hit.location].filter(Boolean).join("　"),
          text: (sub ? [hit.location, headTail(heading)] : [heading, hit.location]).filter(Boolean).join("　") }),
        h("span", { class: "r-collected", text: "調査リスト" })),
      h("p", { class: "r-snippet" }, withGlyphs(hit.snippet, terms.concat(hit.terms))),
      ...elsewhereLines(hit),
      moreLine(hit),
      // the name is in bold above: the date first, so it is never the part cut off, then the folder
      sub ? null : h("span", { class: "r-path", text: `${hit.modified}　${nearDir(hit.path)}`, title: hit.path }),
      hit.newer_version ? h("span", { class: "r-flag", text: `新しい版かもしれません: ${base(hit.newer_version)}` }) : null);
  };
  // a file's row: its name, how many of its sections matched, its folder and its best hit's heading;
  // folded, the best hit's line under it
  const fileRow = (g, terms) => {
    const best = results.hits[g.hits[0]];
    const open = openFiles.has(g.path);
    const name = base(g.path);
    const heading = best.crumb || (best.title !== name ? best.title : "");
    const n = countOf(g);
    return h("li", { class: "result file-row", role: "treeitem", "aria-level": "1", "aria-expanded": String(open), "aria-selected": "false" },
      h("div", { class: "r-file" }, h("span", { class: "r-disc", "aria-hidden": "true", title: open ? "たたむ（←）" : "開く（→）" }),
        placeIcon(fileKind(g.path)),
        h("span", { class: "r-name", text: name, title: g.path }),
        h("span", { class: "r-count", text: `${fmt(n)} か所`,
          title: results.file_counts_all ? "このファイルで当たった節の数" : "一覧の中で、このファイルに当たった節の数" }),
        h("span", { class: "r-where", text: headTail(heading), title: heading })),
      h("span", { class: "r-path r-sub", text: `${best.modified}　${nearDir(g.path)}`, title: g.path }),
      open ? null : h("p", { class: "r-best" }, withGlyphs(best.snippet, terms.concat(best.terms))),
      best.newer_version ? h("span", { class: "r-flag r-sub", text: `新しい版かもしれません: ${base(best.newer_version)}` }) : null);
  };
  const moreRow = (line) => h("li", { class: "result more-row", role: "treeitem", "aria-level": "2", "aria-selected": "false" },
    `あと ${fmt(line.left)} か所を見る`);
  // more hits under the list (more files, grouped); the chosen one stays in the pane
  const showMoreHits = () => {
    if (grouped()) filesShown = Math.min(groups.length, filesShown + FILES_STEP);
    else visible = Math.min(results.hits.length, visible + MORE_STEP);
    renderResults();
  };

  // the list and the pane take the rest of the window's height (one above the other when narrow);
  // a window too short for that scrolls as a whole page instead
  const fitPanes = () => {
    const body = $("#search-body");
    const fit = tab === "search" && !body.hidden;
    document.body.classList.toggle("search-fit", fit);
    body.classList.remove("fit");
    if (!fit) return;
    const height = innerHeight - (body.getBoundingClientRect().top + scrollY) - 16;
    if (height < 320) { document.body.classList.remove("search-fit"); return; }
    body.style.setProperty("--pane-h", `${height}px`);
    body.classList.add("fit");
    const over = document.documentElement.scrollHeight - innerHeight;  // whatever lies below still showing
    if (over > 0) body.style.setProperty("--pane-h", `${Math.max(320, height - over)}px`);
  };
  addEventListener("resize", fitPanes);
  const pvToggle = $("#pv-toggle");
  pvToggle.addEventListener("click", () => {
    const open = pvToggle.getAttribute("aria-expanded") !== "true";
    pvToggle.setAttribute("aria-expanded", String(open));
    $("#search-body").classList.toggle("pv-closed", !open);
    fitPanes();
    if (open) renderPreview(true);
  });
  // the note and the narrowing buttons above change height as results come and go
  const aboveObserver = new ResizeObserver(() => fitPanes());
  for (const id of ["#search-bar-box", "#search-note", "#facets", "#conds", "#collect-bar"]) aboveObserver.observe($(id));
  // the reading typed before a Japanese conversion is not a term yet: search once it is confirmed
  const searchSoon = () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => runSearch(false), 250); };
  q.addEventListener("input", (e) => { if (q.value.trim()) closeHistory(); if (!e.isComposing) searchSoon(); });
  q.addEventListener("compositionend", searchSoon);
  scopeSel.addEventListener("change", () => { withinPath = ""; place = null; closePlaces(); showPlace(); runSearch(false); });  // another scope: its own places
  Object.values(switches).forEach((box) => box.addEventListener("change", () => runSearch(false)));
  // the folded conditions: the switch counts the ones on, so a search narrowed by one says so
  const moreToggle = $("#more-opts-toggle");
  const moreBox = $("#more-opts");
  const showMore = () => {
    const on = [switches.name, switches.regex].filter((box) => box.checked).length;
    moreToggle.textContent = on ? `詳細条件（${on}）` : "詳細条件";
    moreToggle.setAttribute("aria-expanded", String(!moreBox.hidden));
  };
  moreToggle.addEventListener("click", () => { moreBox.hidden = !moreBox.hidden; showMore(); renderConds(); });
  [switches.name, switches.regex].forEach((box) => box.addEventListener("change", showMore));

  // ---- the keys of the search tab, wherever the keyboard is in it (see the 「キー」 box)
  const keysBox = $("#keys");
  const keysButton = $("#keys-open");
  const toggleKeys = (open = keysBox.hidden) => { keysBox.hidden = !open; keysButton.setAttribute("aria-expanded", String(open)); };
  const closeKeys = () => { if (keysBox.hidden) return false; toggleKeys(false); return true; };
  keysButton.addEventListener("click", () => toggleKeys());
  document.addEventListener("mousedown", (e) => { if (!keysBox.hidden && !e.target.closest("#keys, #keys-open")) toggleKeys(false); });
  // what Esc closes first: a menu, the keys, a list under a box, the investigation list
  const closePopups = () => closeMenu(true) || closeKeys() || closeHistory() || closeCollect();
  const textBox = (el) => Boolean(el && el.closest && el.closest("input:not([type=checkbox]):not([type=radio]), textarea, select, [contenteditable]"));
  const pageRows = () => {
    const line = lines[activeLine];
    const tall = line && line.el ? Math.max(24, line.el.offsetHeight) : 60;
    return Math.max(1, Math.floor((resultsEl.clientHeight || innerHeight / 2) / tall) - 1);
  };
  const searchKeys = (e) => {
    const t = e.target;
    const inQ = t === q;
    const typing = textBox(t);
    const k = e.key;
    if (k === "Escape") {
      e.preventDefault();  // a search box would empty itself
      if (closePopups()) return;
      q.focus();
      q.select();  // the words are kept: typing replaces them, the arrows keep them
      return;
    }
    if ((k === "?" && !typing) || (k === "/" && e.ctrlKey)) { e.preventDefault(); toggleKeys(); return; }
    if (e.ctrlKey && !e.altKey && !e.shiftKey && letter(e, "h")) { e.preventDefault(); toggleHistory(); return; }
    if (e.altKey && !e.ctrlKey && (k === "PageDown" || k === "PageUp")) { e.preventDefault(); scrollPane(k === "PageDown" ? 1 : -1); return; }
    const hit = results && results.hits && lines.length ? results.hits[activeHit] : null;
    if (e.ctrlKey && e.shiftKey && !e.altKey && letter(e, "c") && hit) { e.preventDefault(); copyCitation(hit); return; }
    if (e.ctrlKey && e.altKey && !e.shiftKey && letter(e, "c") && hit) { e.preventDefault(); copyPath(hit.path); return; }
    if (typing && !inQ) return;  // the other boxes keep their keys
    if ((k === "ArrowLeft" || k === "ArrowRight") && !e.altKey && !e.ctrlKey && !e.shiftKey && !inQ
      && t.closest && t.closest("#preview") && !t.closest(".menu") && turnPage(k === "ArrowRight" ? 1 : -1)) { e.preventDefault(); return; }
    if (e.altKey && !e.ctrlKey && (k === "ArrowDown" || k === "ArrowUp")) { e.preventDefault(); findTerm(k === "ArrowDown" ? 1 : -1); return; }
    if (k === "Enter") {
      if (!inQ && t.closest && t.closest("button, a[href], summary, input")) return;  // the button pressed acts
      e.preventDefault();
      // typed on since the hits came, or still searching: the hits shown are another query's,
      // and Enter must not open one of them under the new words
      const stale = searching || queryKey() !== shownFor;
      if (inQ && (stale || !results || results.error || !lines.length)) { runSearch(false); return; }
      lineAction(lines[activeLine], e.ctrlKey);
      return;
    }
    if (!lines.length || e.altKey || e.metaKey || (e.ctrlKey && k !== "Home" && k !== "End")) {
      // a letter typed with the list chosen goes into the box
      if (!typing && !e.ctrlKey && !e.altKey && !e.metaKey && k.length === 1 && k !== " " && k !== "/" && t === resultsEl) q.focus();
      return;
    }
    let to = null;
    if (k === "ArrowDown" || k === "ArrowUp") to = activeLine + (k === "ArrowDown" ? 1 : -1);
    else if (k === "PageDown" || k === "PageUp") to = activeLine + (k === "PageDown" ? 1 : -1) * pageRows();
    else if (!typing && k === "Home") to = 0;
    else if (!typing && k === "End") to = lines.length - 1;
    else if (!typing && (k === "ArrowLeft" || k === "ArrowRight") && grouped()) { e.preventDefault(); sideways(k === "ArrowRight"); return; }
    else {
      if (!typing && k.length === 1 && k !== " " && k !== "/" && t === resultsEl) q.focus();
      return;
    }
    e.preventDefault();
    if (to > lines.length - 1 && moreLeft() > 0) showMoreHits();  // past the last row shown: the next ones come in
    selectLine(Math.max(0, Math.min(lines.length - 1, to)), true);
  };

  $("#search-add").addEventListener("click", () => addFolder().then(() => { fillScopes(); refresh(); }));
  $("#search-to-folders").addEventListener("click", () => showTab("folders"));
  // Ctrl+plus, Ctrl+minus, Ctrl+0: the window's zoom (the browser's own keys are off in this window);
  // the window keeps it for the next start, as it keeps Ctrl+wheel's
  document.addEventListener("keydown", (e) => {
    if (!e.ctrlKey || e.altKey || composing(e)) return;
    const k = e.key, c = e.code;
    const step = k === "+" || k === ";" || k === "=" || c === "NumpadAdd" ? 1 : k === "-" || c === "NumpadSubtract" ? -1
      : k === "0" || c === "Numpad0" ? 0 : null;
    if (step === null) return;
    e.preventDefault();
    api.zoom(step).then((z) => { if (z) toast(`表示の大きさ ${Math.round(z * 100)}%`); }).catch(() => {});
  });
  // a search asked for from outside (the command line, or the reading view's 「検索語」): the tab
  // shows it typed in and searched. The scope may be a folder below one of the index: it is then
  // the place within the folder that holds it
  window.__docwhereSearch = (asked) => ready.then(() => { showTab("search"); return fillScopes(); }).then(() => {
    const want = String((asked && asked.scope) || "");
    const state = { text: String((asked && asked.text) || ""), scope: "", within: "", facet: {} };
    if (want.startsWith("kind:")) {
      if ([...scopeSel.options].some((o) => o.value === want)) state.scope = want;
      else toast(`地図の種類「${want.slice(5)}」がないため、すべてのフォルダで探します`);
    } else if (want) {
      const top = scopeRoots.filter((r) => keyOf(want) === keyOf(r.path) || within(keyOf(want), keyOf(r.path)))
        .sort((a, b) => b.path.length - a.path.length)[0];
      if (top) { state.scope = top.path; if (keyOf(want) !== keyOf(top.path)) { state.within = want; state.within_shown = base(want); } }
      else toast(`「${base(want)}」はインデックスにないため、すべてのフォルダで探します`);
    }
    closeHistory();
    applyState(state);
    q.focus({ preventScroll: true });
  }).catch(() => {});

  // ---- tabs
  const tabButtons = { folders: $("#tab-folders"), map: $("#tab-map"), search: $("#tab-search") };
  let tab = "folders";
  const showTab = (name) => {
    if (!tabButtons[name]) return;
    tab = name;
    for (const [k, b] of Object.entries(tabButtons)) {
      const on = k === name;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
      $(`#panel-${k}`).hidden = !on;
    }
    if (name === "map") loadMap(false);
    if (name === "search") { fillScopes(); q.focus(); }
    if (name === "folders" && data) refresh();  // the other tabs looked only at the reading meanwhile
    document.body.classList.toggle("on-search", name === "search");
    api.tab_shown(name).catch(() => {});  // the window's title names the tab
    fitPanes();
    try { history.replaceState(null, "", `#${name}`); } catch (e) { /* the hash only remembers the tab */ }
  };
  window.__docwhereTab = showTab;
  $("#tabs").addEventListener("click", (e) => { const b = e.target.closest("[data-tab]"); if (b) showTab(b.dataset.tab); });
  $("#tabs").addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    const order = Object.keys(tabButtons);
    const next = order[(order.indexOf(tab) + (e.key === "ArrowRight" ? 1 : order.length - 1)) % order.length];
    showTab(next);
    tabButtons[next].focus();
    e.preventDefault();
  });

  // ---- polling: every second while reading, every few seconds otherwise. The folders tab asks
  // for every folder; the map and search tabs only for the reading (see tick)
  let timer = 0;
  let toldUnreadable = false;  // said once, not at every look while the index cannot be read
  const HIDDEN_POLL = 15000;  // ms: a window out of sight looks now and then, not every second
  const schedule = () => {
    clearTimeout(timer);
    const quiet = document.hidden && !requested.size && !searchAfterUpdate;
    timer = setTimeout(tick, quiet ? HIDDEN_POLL : requested.size ? 500 : data && data.reader ? 1000 : 4000);
  };
  // back in sight: what changed meanwhile is shown at once
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { clearTimeout(timer); tick(); } });
  const tick = async () => {
    if (tab === "folders" || !data || requested.size || searchAfterUpdate) { await refresh(); return; }
    clearTimeout(timer);
    let s = null;
    try { s = await api.status(); } catch (e) { s = null; }
    const was = data.reader;
    // the reader started, ended or moved on to another folder: the folders are counted again
    if (!s || Boolean(was) !== Boolean(s.reader) || (was && s.reader && keyOf(was.current || "") !== keyOf(s.reader.current || ""))) {
      await refresh();
      return;
    }
    toldUnreadable = false;
    Object.assign(data, s);
    renderBand();  // written into in place
    schedule();
  };
  const refresh = async () => {
    clearTimeout(timer);
    try {
      const next = await api.overview();
      const before = data;
      data = next;
      // a folder back after it could not be reached (a drive or share connected again): read again
      const back = [];
      for (const root of next.roots) {
        const k = keyOf(root.path);
        if (!root.exists) gone.add(k);
        else if (gone.delete(k) && !root.parent) back.push(root.path);
      }
      if (back.length) update(back, back.length === 1 ? `「${base(back[0])}」がつながったので、読み込み直します` : `${back.length} つのフォルダがつながったので、読み込み直します`);
      if (!before) recheckAll();
      // a folder the reader just finished (or a reader that just ended): look at it again
      const current = next.reader && next.reader.current;
      const finished = [];
      if (lastCurrent && keyOf(lastCurrent) !== keyOf(current || "")) { queueCheck(lastCurrent); finished.push(keyOf(lastCurrent)); }
      lastCurrent = current || null;
      // tell when each folder asked for here is done, however quickly it went
      let told = false;
      for (const [key, req] of requested) {
        if (handedOver(key)) { req.seen = true; continue; }
        if (req.seen || Date.now() - req.at > 1500) {
          requested.delete(key);
          checks.delete(key);
          const root = next.roots.find((r) => keyOf(r.path) === key);
          if (root) queueCheck(root.path);
          finished.push(key);
          toast(`「${req.name}」の更新が終わりました`);
          told = true;
        }
      }
      if (before && before.reader && !next.reader && !told) toast("更新が終わりました");
      if (!before || finished.length || (before.reader && !next.reader)) loadTotals();
      for (const key of finished) {
        costs.delete(key);
        const parts = rows.get(key);
        if (parts && expanded.has(key)) loadCost(parts.root, parts);
      }
      for (const root of next.roots) if (!checks.has(keyOf(root.path)) && root.exists && !statusOf(root).busy) queueCheck(root.path);
      render();
      searchSeen(before, next);
      if (searchAfterUpdate && !next.reader && !requested.size) {
        searchAfterUpdate = false;
        if (q.value.trim()) runSearch(true);  // the narrowing chosen stays
      }
      toldUnreadable = false;
    } catch (e) {
      if (!toldUnreadable) toast(`インデックスを読み込めませんでした: ${reason(e)}`, null, true);
      toldUnreadable = true;
    } finally {
      schedule();
    }
  };

  document.addEventListener("click", (e) => {
    const act = e.target.closest("[data-act]");
    if (!act) return;
    const what = act.dataset.act;
    if (what === "add") addFolder();
    else if (what === "recheck") { recheckAll(); loadTotals(); toast("変更を確認しています"); }
    else if (what === "synonyms") {
      api.open_synonyms().then(() => toast("言い換えのファイルを開きました。保存すると、次の検索から使います")).catch(failed("開けませんでした"));
    }
    else if (what === "view-all") viewHits(viewTogether);
    else if (what === "collect-cite") copyCollected();
    else if (what === "settings") openSettings();
    else if (what === "more-hits") showMoreHits();
    else if (what === "collect-view") viewCollected();
    else if (what === "collect-clear") {
      confirmAction("調査リストを空にしますか", "調査リストの中身を消します。リストから開いたページは質問の履歴に残ります。", "空にする", true)
        .then((ok) => (ok ? api.clear_collected().then((r) => { showCollected(r); toast("調査リストを空にしました"); }) : null))
        .catch(failed("空にできませんでした"));
    }
    else if (what === "map-add") addMapRow();
    else if (what === "map-save") saveMap();
    else if (what === "map-revert") revertMap();
    else if (what === "map-retry") loadMap(true);
    else if (what === "map-excel") {
      api.open_notes().then(() => toast("Excel で開きました。Excel で開いている間は、ここから保存できません。Excel で保存したら、このウィンドウに戻ると読み込み直します"))
        .catch(failed("開けませんでした"));
    }
    else if (what === "update-all") update(data.roots.filter((r) => !r.parent && statusOf(r).changes).map((r) => r.path));
  });
  filterInput.addEventListener("input", () => render());
  filterInput.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (filterInput.value) { filterInput.value = ""; render(); } else filterInput.blur();
      e.preventDefault();
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      if (!shown.length) return;
      e.preventDefault();
      const i = shown.findIndex((p) => keyOf(p.root.path) === active);
      const next = shown[Math.max(0, Math.min(shown.length - 1, (i === -1 ? -1 : i) + (e.key === "ArrowDown" ? 1 : -1)))];
      active = keyOf(next.root.path);
      for (const parts of shown) parts.el.classList.toggle("active", keyOf(parts.root.path) === active);
      next.el.scrollIntoView({ block: "nearest" });
    } else if (e.key === "Enter") {
      const target = shown.find((p) => keyOf(p.root.path) === active) || shown[0];
      if (target) { e.preventDefault(); toggle(target.root, target); }
    }
  });
  document.addEventListener("keydown", (e) => {
    const modal = $("#confirm").open || $("#settings").open;
    const typing = e.target.closest("input, textarea, [contenteditable]") || modal;
    if (letter(e, "s") && e.ctrlKey && tab === "map" && !modal) { e.preventDefault(); saveMap(); return; }
    // Ctrl+1, 2, 3: the tabs, in their order
    const nth = { 1: "folders", 2: "map", 3: "search" }[(/^Digit(\d)$/.exec(e.code) || [])[1] || e.key];
    if (nth && e.ctrlKey && !e.altKey && !e.shiftKey && !modal && !composing(e)) { e.preventDefault(); showTab(nth); return; }
    if (tab === "search" && !modal && !composing(e) && !e.defaultPrevented) {
      if (!(e.key === "/" && !e.ctrlKey) && !(letter(e, "f") && e.ctrlKey)) { searchKeys(e); return; }
    }
    if ((e.key === "/" && !typing) || (letter(e, "f") && e.ctrlKey && !modal)) {
      const box = tab === "map" ? $("#map-filter-box") : tab === "search" ? $("#search-bar-box") : $("#filter-box");
      const input = tab === "map" ? mapFilter : tab === "search" ? q : filterInput;
      if (box.hidden) return;
      e.preventDefault();
      input.focus();
      input.select();
    }
  });

  // coming back to the window: look again at folders checked over a minute ago
  window.addEventListener("focus", () => {
    if (tab === "map") loadMap(false);  // edited in Excel meanwhile: shown unless edits here are unsaved
    if (!data) return;
    const stale = Date.now() - 60000;
    data.roots.forEach((r) => { const c = checks.get(keyOf(r.path)); if (c && c.state !== "checking" && c.at < stale) queueCheck(r.path); });
  });
  // the page may only show itself: no link leads anywhere
  document.addEventListener("click", (e) => { if (e.target.closest("a[href]")) e.preventDefault(); }, true);

  $("#tabs").hidden = false;
  $("#settings-open").hidden = false;
  ready.then(() => { showTab(["#map", "#search"].includes(location.hash) ? location.hash.slice(1) : "folders"); return refresh(); }).catch((e) => { $("#summary").textContent = `このウィンドウを開き直してください（${reason(e)}）`; });
})();
"""

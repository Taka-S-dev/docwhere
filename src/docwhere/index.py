"""SQLite index of files and their chunks, with a trigram FTS5 table for substring search.

The index is a cache: it lives under %LOCALAPPDATA%\\docwhere, is kept current by comparing
mtime and size on every sync, and is simply rebuilt when its schema version changes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from docwhere import workers as worker_pool
from docwhere.eta import Estimate
from docwhere.excludes import Matcher, normalize
from docwhere.extractors import (
    COUNT_PICTURES_ENV,
    DOC_READER_ENV,
    EXTRACTOR_VERSION,
    OUTPUT_VERSION,
    OUTPUT_VERSION_BY_EXT,
    NeedsApplication,
    counting_pictures,
    extract,
    is_serial,
    notes,
    pictures,
    supported_extensions,
)
from docwhere.model import Chunk
from docwhere.versions import family, newer_versions

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 200 * 1024 * 1024
SKIP_DIRS = {"node_modules", "__pycache__", "$RECYCLE.BIN", "System Volume Information"}
# Each worker loads the extraction libraries once (a second or more), so a few files share one.
FILES_PER_WORKER = 20
MAX_WORKERS = 8
# A reader working on a large PDF holds about this much memory; the readers started together are
# as many as the memory free when reading starts can hold, leaving MEMORY_KEPT_FREE to the rest of
# the PC, so a PC with little memory to spare reads more slowly instead of slowing to a crawl.
MEMORY_PER_WORKER = 400 * 1024 * 1024
MEMORY_KEPT_FREE = 1024 * 1024 * 1024
# Reading stops when the drive holding the index has less free than this: the index of a large
# folder grows to many gigabytes, and a drive filled to the last byte leaves Windows itself
# unable to work. What was read is kept.
MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024
# A file still being read after this long is given up on and recorded as unreadable: an Office
# conversion waiting on a dialog, or a reader stuck in a damaged file, would otherwise stop the
# whole sync. Generous, since a large workbook can legitimately take minutes.
FILE_TIMEOUT = 180
# Extracted files are saved in batches; a sync stopped part way loses at most the last batch.
SAVE_EVERY_FILES = 50
SAVE_EVERY_SECONDS = 5
# A file that could not be opened (Word holding it, a share that dropped for a moment) is tried
# again this long after, though its date and size are the same: given up on until it changed, a
# file open in Word when it was first read stayed unsearchable. Not at once on every search, so
# a file no one may read does not start the reader each time.
RETRY_SECONDS = 300
# errors of the file, not of its content: the same file may well be read a moment later
_PASSING_ERRORS = ("PermissionError", "OSError", "BlockingIOError", "TimeoutError", "InterruptedError")
STALE_NOTE = "could not be read again ({}): its text is as it was when last read"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS roots(
    key TEXT PRIMARY KEY, path TEXT NOT NULL, synced_at REAL,
    excludes TEXT NOT NULL DEFAULT '[]', exclude_hits TEXT, once_until REAL);
CREATE TABLE IF NOT EXISTS files(
    id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, version INTEGER NOT NULL, error TEXT);
CREATE TABLE IF NOT EXISTS chunks(
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    title TEXT NOT NULL, crumb TEXT NOT NULL, body TEXT NOT NULL, anchors TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_file ON chunks(file_id);
-- the highest chunk id ever handed out: SQLite gives a new row the highest id in the table + 1,
-- so the sections of a file read again (or of another file) took the ids a search had just
-- printed, and show --id then showed another file's section as the hit
CREATE TABLE IF NOT EXISTS counters(name TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS queue(
    key TEXT PRIMARY KEY, path TEXT NOT NULL, requested_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reader(
    id INTEGER PRIMARY KEY CHECK (id = 1), pid INTEGER, heartbeat REAL, started REAL,
    current TEXT, done INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
    stop INTEGER NOT NULL DEFAULT 0);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    title, crumb, body, content='chunks', content_rowid='id', tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, title, crumb, body)
    VALUES (new.id, new.title, new.crumb, new.body);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, title, crumb, body)
    VALUES ('delete', old.id, old.title, old.crumb, old.body);
END;
"""

@dataclass
class SyncProgress:
    done: int
    total: int
    reading: list[tuple[Path, float]]  # files being read now, with the seconds spent so far
    seconds_left: float | None = None  # estimated again at every step (see docwhere.eta)


Progress = Callable[[SyncProgress], None]


def default_db_path() -> Path:
    if env := os.environ.get("DOCWHERE_DB"):
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or Path.home() / ".cache"
    return Path(base) / "docwhere" / "index.db"


def path_key(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(path))


def prefix_of(root_key: str) -> str:
    return root_key if root_key.endswith(os.sep) else root_key + os.sep


@dataclass
class SyncStats:
    files: int = 0
    updated: int = 0
    unchanged: int = 0  # of updated: modified, but the content is what was read, so not read again
    removed: int = 0
    failed: int = 0
    timed_out: list[str] = field(default_factory=list)
    excluded_by: tuple[str, str] | None = None  # (folder, pattern) when the folder itself is left out
    # every pattern that applied, keyed (folder it is set on, pattern): the folders and files it
    # left out in this sync (a left-out folder counts once, its contents are not walked)
    left_out: dict[tuple[str, str], int] = field(default_factory=dict)
    # folders that could not be listed (no permission, a share that dropped): what the index
    # holds of them is kept, and nothing new in them was seen
    unlisted: list[str] = field(default_factory=list)


@dataclass
class Scan:
    root: Path
    # (key, path, mtime_ns, size, sha256) of every file still to read; sha256 is that of the
    # content read before, when it is worth comparing (same size, read by the current extractors)
    todo: list[tuple]
    stats: SyncStats
    # the entries of ``todo`` read before and modified since (not new, not a retry after an
    # extractor update): a search can leave these as last read
    changed: list[tuple] = field(default_factory=list)


class LowDisk(OSError):
    """Reading stopped because the drive holding the index is almost full (``MIN_FREE_BYTES``)."""


class NewerIndex(Exception):
    """The index is in a format a newer docwhere wrote: left as it is, not opened."""


class Stopped(Exception):
    """A sync was asked to stop part way (``Index.extract``'s ``should_stop``)."""


class Index:
    def __init__(self, db_path: Path | None = None) -> None:
        self.path = Path(db_path or default_db_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = self._connect()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)  # wait out a concurrent sync instead of failing
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA_VERSION):
            # made by a newer docwhere: deleted and made again, it took the folders, their
            # exclusions and the wikis' settings with it, for an index the newer version can use
            db.close()
            raise NewerIndex(f"{self.path} was made by a newer docwhere (format {version}, this one reads"
                             f" {SCHEMA_VERSION}); update docwhere, or set DOCWHERE_DB to use another index")
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(_SCHEMA)
        # Columns added after the first release: added in place so an existing index is kept.
        columns = {r["name"] for r in db.execute("PRAGMA table_info(roots)")}
        if "excludes" not in columns:
            db.execute("ALTER TABLE roots ADD COLUMN excludes TEXT NOT NULL DEFAULT '[]'")
        if "exclude_hits" not in columns:
            db.execute("ALTER TABLE roots ADD COLUMN exclude_hits TEXT")
        if "once_until" not in columns:  # a folder searched with --once: dropped after this time
            db.execute("ALTER TABLE roots ADD COLUMN once_until REAL")
        if "read_ms" not in {r["name"] for r in db.execute("PRAGMA table_info(files)")}:
            db.execute("ALTER TABLE files ADD COLUMN read_ms INTEGER")  # how long reading the file took
        if "sha256" not in {r["name"] for r in db.execute("PRAGMA table_info(files)")}:
            db.execute("ALTER TABLE files ADD COLUMN sha256 TEXT")  # of the content that was read
        if "note" not in {r["name"] for r in db.execute("PRAGMA table_info(files)")}:
            db.execute("ALTER TABLE files ADD COLUMN note TEXT")  # read, but part of it could not be
        if "pictures" not in {r["name"] for r in db.execute("PRAGMA table_info(files)")}:
            # pictures whose words are not read, as JSON: {page: [how many, share of the page]}
            db.execute("ALTER TABLE files ADD COLUMN pictures TEXT")
        if "family" not in {r["name"] for r in db.execute("PRAGMA table_info(files)")}:
            # the name versions of one document share (versions.family): a search looks up the
            # versions of the files it found, not every file of the folders searched
            db.execute("ALTER TABLE files ADD COLUMN family TEXT")
            db.executemany("UPDATE files SET family = ? WHERE id = ?",
                           [(family(r["path"])[0], r["id"]) for r in db.execute("SELECT id, path FROM files")])
        # asked first: even with IF NOT EXISTS, creating an index waits for the write lock
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'files_family'").fetchone():
            db.execute("CREATE INDEX IF NOT EXISTS files_family ON files(family)")
        if "retry_at" not in {r["name"] for r in db.execute("PRAGMA table_info(files)")}:
            db.execute("ALTER TABLE files ADD COLUMN retry_at REAL")  # see RETRY_SECONDS
        if "reading" not in {r["name"] for r in db.execute("PRAGMA table_info(reader)")}:
            db.execute("ALTER TABLE reader ADD COLUMN reading TEXT")  # files being read now, as JSON
        if "seconds_left" not in {r["name"] for r in db.execute("PRAGMA table_info(reader)")}:
            db.execute("ALTER TABLE reader ADD COLUMN seconds_left REAL")  # the reader's own estimate
            db.execute("ALTER TABLE reader ADD COLUMN estimated_at REAL")  # and when it was made
        if version != SCHEMA_VERSION:
            # only a new index: written on every open, it made show and view wait for, and then
            # fail on, whichever docwhere was writing the index at that moment
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        db.commit()  # what was added above stays, even if this index is only read and closed
        return db

    def close(self) -> None:
        self.db.close()

    # ---- writing -----------------------------------------------------------------------

    def sync(
        self, root: Path, progress: Progress | None = None, workers: int | None = None, timeout: float = FILE_TIMEOUT
    ) -> SyncStats:
        """Bring the index for ``root`` up to date: extract new or changed files, drop deleted ones.

        Files that could not be read are tried again when they change or when the extractors
        do (``EXTRACTOR_VERSION``); files that were read, only when their output would change.
        """
        return self.extract(self.scan(root), progress, workers, timeout)

    def scan(self, root: Path) -> Scan:
        """The quick half of a sync: list the folder, drop files that are gone and find the files
        to read. Nothing is extracted, so this takes seconds even for a large folder."""
        root = Path(root).resolve()
        if not root.is_dir():
            raise NotADirectoryError(f"not a folder: {root}")
        root_key = path_key(root)

        stats = SyncStats()
        matcher = self._matcher(root_key)
        hits: dict[tuple[str, str], int] = {}
        if rule := matcher.match(root_key):  # a parent folder's pattern leaves this whole folder out
            stats.excluded_by = (self._root_path(rule[0]), rule[1])
            hits[rule] = 1
            on_disk = {}
        else:
            on_disk = {path_key(p): (p, st.st_mtime_ns, st.st_size) for p, st in _walk(root, matcher, hits, stats.unlisted)}
        stats.left_out = {(self._root_path(k), p): hits.get((k, p), 0) for k, p in matcher.sources()}
        known = {r["key"]: r for r in self._files_under(root_key, "id, key, mtime_ns, size, version, error, sha256, pictures, retry_at")}
        stats.files = len(on_disk)
        counting = self.counting_pictures()

        # A folder that could not be listed (no permission, a share that dropped) says nothing
        # about its files: they stay in the index, rather than be dropped now and read again later.
        unseen = tuple(prefix_of(path_key(folder)) for folder in stats.unlisted)
        unseen_files = {path_key(Path(p)) for p in stats.unlisted}  # a file whose details could not be had
        gone = [r["id"] for k, r in known.items()
                if k not in on_disk and k not in unseen_files and not k.startswith(unseen)]
        todo = [
            (k, p, mtime, size, _comparable_hash(known.get(k), size, counting))
            for k, (p, mtime, size) in on_disk.items()
            if not _current(known.get(k), mtime, size, counting)
        ]
        changed = [t for t in todo if t[0] in known and (known[t[0]]["mtime_ns"], known[t[0]]["size"]) != (t[2], t[3])]
        stats.removed = len(gone)
        hits_json = json.dumps({p: hits.get((root_key, p), 0) for p in self._excludes(root_key)}, ensure_ascii=False)
        with self.db:
            self._delete_files(gone)
            self.db.execute(
                "INSERT INTO roots(key, path, synced_at, exclude_hits) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET path = excluded.path, synced_at = excluded.synced_at,"
                " exclude_hits = excluded.exclude_hits",
                (root_key, str(root), time.time(), hits_json),
            )
        return Scan(root, todo, stats, changed)

    def extract(
        self,
        scan: Scan,
        progress: Progress | None = None,
        workers: int | None = None,
        timeout: float = FILE_TIMEOUT,
        should_stop: Callable[[], bool] | None = None,
    ) -> SyncStats:
        """The slow half of a sync: read the files ``scan`` found. When ``should_stop`` returns
        true (asked about every second) the reading stops with ``Stopped``; what was read is kept."""
        stats, todo = scan.stats, scan.todo
        # too large to read: not read at all, but listed with the unreadable files, so a search
        # that misses what is in one says so instead of passing over it unseen
        for key, path, mtime, size, _ in (t for t in todo if t[3] > MAX_FILE_BYTES):
            self._store(key, path, mtime, size, [], f"too large to read: {size >> 20} MB"
                        f" (files over {MAX_FILE_BYTES >> 20} MB are not read)")
            stats.updated += 1
            stats.failed += 1
        todo = [t for t in todo if t[3] <= MAX_FILE_BYTES]
        if todo:
            self._check_disk()
        # the readers are other processes: they learn of the settings through the environment,
        # which they are started with (and which tells which files go to the Office worker)
        from docwhere.settings import read_without_office

        os.environ[COUNT_PICTURES_ENV] = "1" if self.counting_pictures() else "0"
        os.environ[DOC_READER_ENV] = "fast" if read_without_office(self.path) else "word"
        done, reading, saved = 0, [], time.monotonic()
        workers = _pool_size(todo, workers)
        history = {ext: k["seconds"] / k["files"] for ext, k in self.read_times().items() if k["files"]} if todo else {}
        estimate = Estimate([t[1] for t in todo], is_serial, workers, history)

        def tick(now_reading: list[tuple[str, float]] | None = None) -> None:
            nonlocal reading
            if should_stop and should_stop():
                raise Stopped
            if now_reading is not None:
                reading = [(Path(p), s) for p, s in now_reading]
            if progress:
                progress(SyncProgress(done, len(todo), reading, estimate.seconds_left(reading)))

        outcomes = _extract_all(todo, workers, timeout, tick)
        try:
            for key, path, mtime, size, chunks, error, timed_out, seconds, digest, note, drawn in outcomes:
                estimate.done(path, seconds)
                if chunks is None:  # the same content as before: keep what was read
                    self._touch(key, path, mtime, seconds)
                    stats.unchanged += 1
                else:
                    self._store(key, path, mtime, size, chunks, error, seconds, digest, note, drawn)
                done += 1
                stats.updated += 1
                stats.failed += error is not None
                if timed_out:
                    stats.timed_out.append(str(path))
                if done % SAVE_EVERY_FILES == 0 or time.monotonic() - saved >= SAVE_EVERY_SECONDS:
                    self.db.commit()  # a sync stopped part way keeps what it read
                    saved = time.monotonic()
                    self._check_disk()
                tick()
        finally:
            outcomes.close()  # stops the readers, and the Office instances they started, at once
            self.db.commit()
        return stats

    def disk_low(self) -> int | None:
        """The bytes free on the drive holding the index, when fewer than ``MIN_FREE_BYTES``."""
        free = free_bytes(self.path)
        return free if free is not None and free < MIN_FREE_BYTES else None

    def _check_disk(self) -> None:
        if (free := self.disk_low()) is not None:
            raise LowDisk(
                f"the drive holding the index has {free / 2**30:.1f} GB free, so reading stopped"
                f" (it stops below {MIN_FREE_BYTES / 2**30:.0f} GB); what was read is kept and searched"
            )

    def pending(self, todo: list[tuple]) -> list[tuple]:
        """The entries of a scan's ``todo`` that are still not read (another process may be
        reading them)."""
        left = []
        for i in range(0, len(todo), 500):
            batch = todo[i : i + 500]
            marks = ",".join("?" * len(batch))
            rows = {
                r["key"]: r
                for r in self.db.execute(
                    f"SELECT key, mtime_ns, size, version, error, pictures, retry_at FROM files WHERE key IN ({marks})",
                    [t[0] for t in batch]
                )
            }
            counting = self.counting_pictures()
            left += [t for t in batch if not _current(rows.get(t[0]), t[2], t[3], counting)]
        return left

    def forget(self, root: Path, keep_excludes: bool = False) -> dict:
        """Drop everything indexed under ``root`` (the next sync re-extracts it) and, unless
        ``keep_excludes``, the folder's exclusion patterns.

        Forgetting a folder also forgets the indexed folders inside it (``inside``). A folder
        inside another indexed one (``kept_by``) only stops being listed: its files are still
        the outer folder's, so they stay searchable.
        """
        root_key = path_key(Path(root).resolve())
        outer = None if keep_excludes else self.enclosing(root_key)
        prefix = prefix_of(root_key)
        inside = [] if keep_excludes else [
            r["path"] for r in self.db.execute("SELECT key, path FROM roots ORDER BY path") if r["key"].startswith(prefix)
        ]
        with self.db:
            if outer is None:
                self._delete_files([r["id"] for r in self._files_under(root_key, "id")])
            if not keep_excludes:
                self.db.execute("DELETE FROM roots WHERE key = ? OR substr(key, 1, ?) = ?", (root_key, len(prefix), prefix))
        return {"inside": inside, "kept_by": outer}

    def lifetime(self, root: Path) -> str | None:
        """How long ``root`` stays indexed: "kept" for good (itself, or as part of an outer folder
        kept for good), "once" only until its time is up (see ``mark_once``), None when not indexed."""
        key = path_key(Path(root).resolve())
        covering = [
            r["once_until"] for r in self.db.execute("SELECT key, once_until FROM roots")
            if r["key"] == key or key.startswith(prefix_of(r["key"]))
        ]
        if not covering:
            return None
        return "kept" if any(u is None for u in covering) else "once"

    def mark_once(self, root: Path, until: float) -> None:
        """Drop ``root`` from the index once ``until`` has passed (``docwhere.background.expire``):
        a folder searched once, not to be kept."""
        with self.db:
            self.db.execute("UPDATE roots SET once_until = ? WHERE key = ?", (until, path_key(Path(root).resolve())))

    def keep(self, root: Path) -> list[str]:
        """Keep ``root`` for good, and every folder around it that was to be dropped (dropping an
        outer folder would drop this one with it). Returns the folders that were to be dropped."""
        key = path_key(Path(root).resolve())
        rows = [
            r for r in self.db.execute("SELECT key, path FROM roots WHERE once_until IS NOT NULL")
            if r["key"] == key or key.startswith(prefix_of(r["key"]))
        ]
        if rows:
            with self.db:
                self.db.executemany("UPDATE roots SET once_until = NULL WHERE key = ?", [(r["key"],) for r in rows])
        return [r["path"] for r in rows]

    def drop_once(self, root: Path) -> None:
        """Forget a folder searched once, but not the folders inside it that are kept for good:
        their files stay, as if the outer folder had never been searched."""
        root_key = path_key(Path(root).resolve())
        prefix = prefix_of(root_key)
        inside = [r for r in self.db.execute("SELECT key, once_until FROM roots") if r["key"].startswith(prefix)]
        kept = [prefix_of(r["key"]) for r in inside if r["once_until"] is None]
        with self.db:
            if self.enclosing(root_key) is None:  # inside a folder kept for good, its files are that folder's
                self._delete_files([r["id"] for r in self._files_under(root_key, "id, key")
                                    if not any(r["key"].startswith(k) for k in kept)])
            self.db.executemany("DELETE FROM roots WHERE key = ?",
                                [(root_key,)] + [(r["key"],) for r in inside if r["once_until"] is not None])

    def once_roots(self) -> list[tuple[str, str, float]]:
        """(key, path, drop after) of every folder searched once."""
        return [(r["key"], r["path"], r["once_until"])
                for r in self.db.execute("SELECT key, path, once_until FROM roots WHERE once_until IS NOT NULL")]

    def enclosing(self, root_key: str) -> str | None:
        """The nearest indexed folder that ``root_key`` lies inside, or None."""
        best = None
        for r in self.db.execute("SELECT key, path FROM roots"):
            inside = r["key"] != root_key and root_key.startswith(prefix_of(r["key"]))
            if inside and (best is None or len(r["key"]) > len(best["key"])):
                best = r
        return best["path"] if best else None

    # ---- exclusions --------------------------------------------------------------------

    def excludes(self, root: Path) -> list[str]:
        """The patterns set on ``root`` itself (see ``docwhere.excludes``)."""
        return self._excludes(path_key(Path(root).resolve()))

    def add_excludes(self, root: Path, patterns: list[str]) -> tuple[list[str], int]:
        """Leave ``patterns`` out of ``root`` from now on. Indexed files they match are dropped
        at once, without a sync. Returns the patterns that were new and the number of files dropped."""
        root = Path(root).resolve()
        if not root.is_dir():
            raise NotADirectoryError(f"not a folder: {root}")
        key = path_key(root)
        current = self._excludes(key)
        added: list[str] = []
        for p in map(normalize, patterns):
            if p.lower() not in {c.lower() for c in current + added}:
                added.append(p)
        with self.db:
            self.db.execute(
                "INSERT INTO roots(key, path, excludes) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET excludes = excluded.excludes",
                (key, str(root), json.dumps(current + added, ensure_ascii=False)),
            )
            matcher = self._matcher(key)
            dropped = [r["id"] for r in self._files_under(key, "id, key") if matcher.match(r["key"])]
            self._delete_files(dropped)
        return added, len(dropped)

    def remove_excludes(self, root: Path, patterns: list[str] | None = None) -> tuple[list[str], list[str]]:
        """Stop leaving ``patterns`` (all of them when None) out of ``root``; the next sync reads
        their files. Returns the patterns removed and the given ones that were not set."""
        key = path_key(Path(root).resolve())
        current = self._excludes(key)
        wanted = None if patterns is None else {normalize(p).lower() for p in patterns}
        removed = [c for c in current if wanted is None or c.lower() in wanted]
        set_now = {c.lower() for c in current}
        unknown = [p for p in patterns or [] if normalize(p).lower() not in set_now]
        keep = [c for c in current if c not in removed]
        with self.db:
            self.db.execute("UPDATE roots SET excludes = ? WHERE key = ?", (json.dumps(keep, ensure_ascii=False), key))
            # a folder registered only to hold patterns goes away with its last one
            self.db.execute("DELETE FROM roots WHERE key = ? AND synced_at IS NULL AND excludes = '[]'", (key,))
        return removed, unknown

    def excludes_applying(self, root: Path) -> list[dict]:
        """Every pattern that leaves something out under ``root``, with the folder it is set on."""
        rules = self._matcher(path_key(Path(root).resolve())).sources()
        return [{"pattern": p, "set_on": self._root_path(k)} for k, p in rules]

    def _excludes(self, root_key: str) -> list[str]:
        row = self.db.execute("SELECT excludes FROM roots WHERE key = ?", (root_key,)).fetchone()
        return json.loads(row["excludes"]) if row else []

    def _matcher(self, root_key: str) -> Matcher:
        """The patterns that apply while indexing ``root_key``: those set on it, on a folder
        above it and on a folder below it."""
        rules = []
        for r in self.db.execute("SELECT key, excludes FROM roots WHERE excludes != '[]'"):
            k = r["key"]
            if k == root_key or root_key.startswith(prefix_of(k)) or k.startswith(prefix_of(root_key)):
                rules += [(k, p) for p in json.loads(r["excludes"])]
        return Matcher(rules)

    def _root_path(self, root_key: str) -> str:
        row = self.db.execute("SELECT path FROM roots WHERE key = ?", (root_key,)).fetchone()
        return row["path"] if row else root_key

    def _store(
        self,
        key: str,
        path: Path,
        mtime: int,
        size: int,
        chunks: list[Chunk],
        error: str | None,
        seconds: float = 0.0,
        digest: str | None = None,
        note: str | None = None,
        pictures: str | None = None,
    ) -> None:
        row = self.db.execute("SELECT id, note FROM files WHERE key = ?", (key,)).fetchone()
        read_ms = round(seconds * 1000)
        passing = error is not None and error.split(":", 1)[0] in _PASSING_ERRORS
        retry_at = time.time() + RETRY_SECONDS if passing else None
        if passing and row and self.db.execute("SELECT 1 FROM chunks WHERE file_id = ? LIMIT 1", (row["id"],)).fetchone():
            # read before, and only not now: what was read stays searchable, said to be as it was
            # (deleted, the sections of a file open in Word went from the search until Word let go)
            stale = STALE_NOTE.format(error)
            kept = [n for n in (row["note"] or "").split("; ") if n and not n.startswith(STALE_NOTE[:24])]
            self.db.execute("UPDATE files SET mtime_ns = ?, size = ?, retry_at = ?, note = ? WHERE id = ?",
                            (mtime, size, retry_at, "; ".join([stale, *kept]), row["id"]))
            return
        if row:
            file_id = row["id"]
            self.db.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))
            self.db.execute(
                "UPDATE files SET path = ?, mtime_ns = ?, size = ?, version = ?, error = ?, read_ms = ?, sha256 = ?,"
                " note = ?, pictures = ?, family = ?, retry_at = ? WHERE id = ?",
                (str(path), mtime, size, EXTRACTOR_VERSION, error, read_ms, digest, note, pictures,
                 family(str(path))[0], retry_at, file_id),
            )
        else:
            file_id = self.db.execute(
                "INSERT INTO files(key, path, mtime_ns, size, version, error, read_ms, sha256, note, pictures, family,"
                " retry_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key, str(path), mtime, size, EXTRACTOR_VERSION, error, read_ms, digest, note, pictures,
                 family(str(path))[0], retry_at),
            ).lastrowid
        first = self._new_chunk_ids(len(chunks))
        self.db.executemany(
            "INSERT INTO chunks(id, file_id, title, crumb, body, anchors) VALUES (?, ?, ?, ?, ?, ?)",
            [(first + i, file_id, c.title, c.crumb, "\n".join(c.lines), _pack_anchors(c.anchors))
             for i, c in enumerate(chunks)],
        )

    def _new_chunk_ids(self, n: int) -> int:
        """The first of ``n`` chunk ids never used before (see the counters table): an id a
        search printed names that section until the file is read again, then no section at all."""
        row = self.db.execute("SELECT value FROM counters WHERE name = 'chunk_id'").fetchone()
        top = self.db.execute("SELECT coalesce(max(id), 0) FROM chunks").fetchone()[0]
        last = max(row[0] if row else 0, top)
        if n:
            self.db.execute("INSERT INTO counters(name, value) VALUES ('chunk_id', ?)"
                            " ON CONFLICT(name) DO UPDATE SET value = excluded.value", (last + n,))
        return last + 1

    def _touch(self, key: str, path: Path, mtime: int, seconds: float) -> None:
        """Only the file's date changed: record the new date, keep its sections (or its error)."""
        self.db.execute(
            "UPDATE files SET path = ?, mtime_ns = ?, read_ms = ? WHERE key = ?",
            (str(path), mtime, round(seconds * 1000), key),
        )

    def _delete_files(self, ids: list[int]) -> None:
        for i in range(0, len(ids), 500):
            batch = ids[i : i + 500]
            marks = ",".join("?" * len(batch))
            self.db.execute(f"DELETE FROM chunks WHERE file_id IN ({marks})", batch)
            self.db.execute(f"DELETE FROM files WHERE id IN ({marks})", batch)

    # ---- reading -----------------------------------------------------------------------

    def _files_under(self, root_key: str, columns: str) -> list[sqlite3.Row]:
        prefix = prefix_of(root_key)
        return self.db.execute(
            f"SELECT {columns} FROM files WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
        ).fetchall()

    def root_paths(self) -> list[str]:
        """The indexed folders, without the counts ``roots`` makes, which read every section."""
        return [r["path"] for r in self.db.execute("SELECT path FROM roots ORDER BY path")]

    def roots(self, counted: dict[str, tuple] | None = None) -> list[dict]:
        """The indexed folders with their counts of files, sections and unreadable files.
        ``counted`` gives counts made before, by folder key, for the folders not to count again."""
        out = []
        for r in self.db.execute("SELECT key, path, synced_at, excludes, exclude_hits, once_until FROM roots ORDER BY path"):
            prefix = prefix_of(r["key"])
            if counted and r["key"] in counted:
                files, errors, partly, chunks = counted[r["key"]]
                out.append(self._root_row(r, files, errors, partly, chunks))
                continue
            files, errors, partly, chunks = self.db.execute(
                "SELECT count(*), count(f.error), coalesce(sum(f.note IS NOT NULL AND f.error IS NULL), 0),"
                " (SELECT count(*) FROM chunks c JOIN files g ON g.id = c.file_id WHERE substr(g.key, 1, ?) = ?)"
                " FROM files f WHERE substr(f.key, 1, ?) = ?",
                (len(prefix), prefix, len(prefix), prefix),
            ).fetchone()
            out.append(self._root_row(r, files, errors, partly, chunks))
        return out

    @staticmethod
    def _root_row(r, files: int, errors: int, partly: int, chunks: int) -> dict:
        hits = json.loads(r["exclude_hits"] or "{}")
        excludes = [{"pattern": p, "matched": hits.get(p)} for p in json.loads(r["excludes"])]
        return {
            "path": r["path"], "key": r["key"], "synced_at": r["synced_at"], "files": files, "chunks": chunks,
            "errors": errors,
            "partly": partly,  # read, but with pages that could not be (see partly_read)
            "excludes": excludes, "once_until": r["once_until"],
        }

    def read_times(self, root: Path | None = None) -> dict[str, dict]:
        """Per extension, the files whose reading time is known and the seconds they took, the
        slowest kind first: where indexing spends its time on this PC (or under ``root``)."""
        totals: dict[str, list] = {}
        if root is None:
            rows = self.db.execute("SELECT path, read_ms FROM files WHERE read_ms IS NOT NULL")
        else:
            prefix = prefix_of(path_key(Path(root).resolve()))
            rows = self.db.execute(
                "SELECT path, read_ms FROM files WHERE read_ms IS NOT NULL AND substr(key, 1, ?) = ?",
                (len(prefix), prefix),
            )
        for r in rows:
            ext = os.path.splitext(r["path"])[1].lower()
            entry = totals.setdefault(ext, [0, 0])
            entry[0] += 1
            entry[1] += r["read_ms"]
        return {
            ext: {"files": n, "seconds": round(ms / 1000, 1), "average": round(ms / n / 1000, 2)}
            for ext, (n, ms) in sorted(totals.items(), key=lambda kv: -kv[1][1])
        }

    def slowest(self, root: Path | None = None, limit: int = 5) -> list[dict]:
        """The files that took longest to read (under ``root``), with the error of those given up."""
        where, args = "read_ms IS NOT NULL", []
        if root is not None:
            prefix = prefix_of(path_key(Path(root).resolve()))
            where += " AND substr(key, 1, ?) = ?"
            args = [len(prefix), prefix]
        rows = self.db.execute(
            f"SELECT path, read_ms, error FROM files WHERE {where} ORDER BY read_ms DESC LIMIT ?", (*args, limit)
        )
        return [{"path": r["path"], "seconds": round(r["read_ms"] / 1000, 1), "error": r["error"]} for r in rows]

    def changes(self, root: Path, inside: list[Path] = ()) -> dict:
        """What reading ``root`` again would do, without doing it: how many files are new, how
        many changed (or are due again after an extractor update) and how many are gone.

        Read only, unlike ``scan``, which also records the visit and drops the files that are
        gone, so that looking at a folder does not count as reading it. ``exists`` is false
        when the folder cannot be reached. For each folder of ``inside`` (indexed folders within
        ``root``) the same counts are given under ``inside``, from the same look at the disk.
        """
        root = Path(root).resolve()
        if not root.is_dir():
            return {"exists": False}
        root_key = path_key(root)
        matcher = self._matcher(root_key)
        if matcher.match(root_key):  # left out by a pattern on a parent folder
            on_disk = {}
        else:
            on_disk = {path_key(p): (st.st_mtime_ns, st.st_size) for p, st in _walk(root, matcher, {})}
        known = {r["key"]: r for r in self._files_under(root_key, "key, mtime_ns, size, version, error, pictures, retry_at")}
        counting = self.counting_pictures()

        def counts(within: str) -> dict:
            disk = [k for k in on_disk if k.startswith(within)]
            return {
                "exists": True,
                "files": len(disk),
                "new": sum(k not in known for k in disk),
                "changed": sum(k in known and not _current(known[k], *on_disk[k], counting) for k in disk),
                "gone": sum(k not in on_disk for k in known if k.startswith(within)),
            }

        out = counts(prefix_of(root_key))
        if inside:
            out["inside"] = {}
            for folder in map(Path, inside):
                folder = folder.resolve()
                out["inside"][str(folder)] = counts(prefix_of(path_key(folder))) if folder.is_dir() else {"exists": False}
        return out

    def errors(self, roots: list[Path] | None = None) -> list[tuple[str, str]]:
        """Files that could not be read (all of them, not only those that failed in the last sync)."""
        if roots is None:
            rows = self.db.execute("SELECT path, error FROM files WHERE error IS NOT NULL ORDER BY path").fetchall()
        else:
            rows = []
            for root in roots:
                rows += [r for r in self._files_under(path_key(Path(root).resolve()), "path, error") if r["error"]]
            rows.sort(key=lambda r: r["path"])
        return [(r["path"], r["error"]) for r in rows]

    def partly_read(self, roots: list[Path]) -> list[tuple[str, str]]:
        """(path, note) of the files under ``roots`` read but with a part that could not be (a
        PDF's scanned pages): searches do not reach that part."""
        rows = []
        for root in roots:
            rows += [r for r in self._files_under(path_key(Path(root).resolve()), "path, error, note")
                     if r["note"] and not r["error"]]
        return sorted(((r["path"], r["note"]) for r in rows), key=lambda x: x[0])

    def newer_among(self, families: set[str], roots: list[Path]) -> dict[str, str]:
        """``versions.newer_versions`` over the files of ``families`` under ``roots``: each file
        of those families superseded by a newer version, mapped to that version."""
        prefixes = [prefix_of(path_key(Path(r).resolve())) for r in roots]
        names = sorted(families)
        rows = []
        for i in range(0, len(names), 500):
            batch = names[i : i + 500]
            rows += self.db.execute(
                f"SELECT key, path, mtime_ns FROM files WHERE family IN ({','.join('?' * len(batch))})", batch
            ).fetchall()
        return newer_versions([(r["path"], r["mtime_ns"]) for r in rows if any(r["key"].startswith(p) for p in prefixes)])

    def files_in(self, roots: list[Path]) -> list[sqlite3.Row]:
        """path and mtime of every indexed file under ``roots``."""
        rows: list[sqlite3.Row] = []
        for root in roots:
            rows += self._files_under(path_key(Path(root).resolve()), "path, mtime_ns")
        return rows

    def counting_pictures(self) -> bool:
        """The setting: whether a PDF's pictures are counted when it is read, and told of by a
        search (settings.count_pictures)."""
        from docwhere.settings import count_pictures

        return count_pictures(self.path)

    def pictures(self, path: str) -> dict[int, tuple[int, float]]:
        """page -> (pictures, share of the page they cover) for the pictures of the file whose
        words are not read (see extractors.pdf); empty for a file without any, and for every
        file while the count is turned off."""
        if not self.counting_pictures():
            return {}
        row = self.db.execute("SELECT pictures FROM files WHERE key = ?", (path_key(path),)).fetchone()
        return _unpack_pictures(row["pictures"] if row else None)

    def pictures_in(self, roots: list[Path]) -> list[tuple[str, int, int]]:
        """(path, pictures, pages with one) of the files under ``roots`` that hold pictures whose
        words are not read, the file with the most first."""
        seen: dict[str, tuple[int, int]] = {}
        for root in roots if self.counting_pictures() else ():
            for r in self._files_under(path_key(Path(root).resolve()), "path, pictures"):
                if pages := _unpack_pictures(r["pictures"]):
                    seen[r["path"]] = (sum(n for n, _ in pages.values()), len(pages))
        return sorted(((p, n, pages) for p, (n, pages) in seen.items()), key=lambda x: (-x[1], x[0]))

    def chunk_on_page(self, chunk_id: int, page: int) -> int | None:
        """The id of the section on ``page`` of the file that section ``chunk_id`` is in, for a
        PDF read a page a section; None when the file has no such section."""
        row = self.db.execute("SELECT file_id FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
        if row is None:
            return None
        found = self.db.execute(
            "SELECT id FROM chunks WHERE file_id = ? AND (anchors LIKE ? OR anchors LIKE ?) ORDER BY id LIMIT 1",
            (row["file_id"], f'%"page":{int(page)}}}%', f'%"page":{int(page)},%'),
        ).fetchone()
        return found["id"] if found else None

    def chunk_with_neighbors(self, chunk_id: int, context: int = 0) -> list[sqlite3.Row]:
        """The chunk plus up to ``context`` chunks before and after it from the same file."""
        row = self.db.execute("SELECT file_id FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
        if row is None:
            return []
        return self.db.execute(
            "SELECT c.id, c.title, c.crumb, c.body, c.anchors, f.path FROM chunks c JOIN files f ON f.id = c.file_id"
            " WHERE c.file_id = ? AND c.id BETWEEN ? AND ? ORDER BY c.id",
            (row["file_id"], chunk_id - context, chunk_id + context),
        ).fetchall()


def _unpack_pictures(packed: str | None) -> dict[int, tuple[int, float]]:
    if not packed:
        return {}
    return {int(page): (count, share) for page, (count, share) in json.loads(packed).items()}


def _pack_anchors(anchors: list[dict]) -> str:
    """Store one anchor when every line shares it (Word sections, PDF pages, slides)."""
    if anchors and all(a == anchors[0] for a in anchors):
        anchors = anchors[:1]
    return json.dumps(anchors, ensure_ascii=False, separators=(",", ":"))


def _current(row: sqlite3.Row | None, mtime: int, size: int, counting: bool = False) -> bool:
    """Whether what was read of the file still stands. With ``counting`` (pictures are counted,
    see Index.counting_pictures), a PDF read while the count was turned off does not: it is read
    again, so that turning the count on reaches the files already in the index."""
    if row is None or (row["mtime_ns"], row["size"]) != (mtime, size):
        return False
    if "retry_at" in row.keys() and row["retry_at"] is not None and time.time() >= row["retry_at"]:  # noqa: SIM118
        return False  # could not be opened last time: tried again (RETRY_SECONDS)
    if row["error"] is not None:
        return row["version"] == EXTRACTOR_VERSION
    ext = os.path.splitext(row["key"])[1].lower()
    if counting and ext == ".pdf" and row["pictures"] is None:
        return False
    floor = max(OUTPUT_VERSION, OUTPUT_VERSION_BY_EXT.get(ext, 0))
    return floor <= row["version"] <= EXTRACTOR_VERSION


def _walk(root: Path, matcher: Matcher, hits: dict, unlisted: list[str] | None = None) -> Iterator[tuple[Path, os.stat_result]]:
    """Files of a readable kind under ``root``, too large ones included: they are recorded as
    unreadable, not passed over unseen. ``hits`` counts, per (folder, pattern) rule, the folders
    and files it left out; a left-out folder is not entered, so its contents are not counted.
    ``unlisted`` is given the folders that could not be listed."""
    exts = supported_extensions()

    def left_out(path: str) -> bool:
        rule = matcher.match(path_key(path)) if matcher else None
        if rule:
            hits[rule] = hits.get(rule, 0) + 1
        return rule is not None

    def failed(error: OSError) -> None:
        if unlisted is not None and error.filename:
            unlisted.append(str(error.filename))

    for dirpath, dirnames, filenames in os.walk(root, onerror=failed):
        dirnames[:] = [
            d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS and not left_out(os.path.join(dirpath, d))
        ]
        for name in filenames:
            if name.startswith("~$") or os.path.splitext(name)[1].lower() not in exts:
                continue  # ~$ = Office lock file
            path = Path(dirpath, name)
            if left_out(str(path)):
                continue
            try:
                st = path.stat()
            except FileNotFoundError:
                continue  # deleted while the folder was listed
            except OSError:
                # there, but not to be looked at just now: as a folder that could not be listed,
                # it is kept as last read (dropped, it left the search until the next read)
                if unlisted is not None:
                    unlisted.append(str(path))
                continue
            yield path, st


def _extract_job(path: str, previous: str | None = None) -> tuple:
    """(sections, error, sha256 of the content, note, pictures). Sections are None when the
    content hashes to ``previous``: a checkout or a copy that only changed the file's date is not
    read again. The note says what of the file could not be read (``extractors.note``); pictures
    is the JSON of ``extractors.pictures``, None for a file without any."""
    try:
        digest = _sha256(Path(path))
    except OSError as e:
        return [], f"{type(e).__name__}: {e}", None, None, None
    if previous is not None and digest == previous:
        return None, None, digest, None, None
    try:
        chunks = extract(Path(path))
        drawn = {str(page): list(seen) for page, seen in sorted(pictures().items())}
        # "{}": counted, and there are none. None: not counted (not a PDF, or the count is off)
        counted = drawn or (path.lower().endswith(".pdf") and counting_pictures())
        return (chunks, None, digest, "; ".join(notes()) or None,
                json.dumps(drawn, separators=(",", ":")) if counted else None)
    except NeedsApplication:
        raise  # the worker hands the file on to the application's worker
    except Exception as e:  # one unreadable file must not stop the sync
        return [], f"{type(e).__name__}: {e}", digest, None, None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def _comparable_hash(row: sqlite3.Row | None, size: int, counting: bool = False) -> str | None:
    """The hash of what was read before, when the file may still hold the same content: same
    size, and read by extractors whose output is still current (or failed with these ones)."""
    if (row is None or row["sha256"] is None or row["size"] != size
            or not _current(row, row["mtime_ns"], size, counting)):
        return None
    return row["sha256"]


def _pool_size(todo: list[tuple], workers: int | None) -> int:
    """Readers working in parallel on the files that need no Office application: as many as
    asked for, else as the processors, the files and the free memory allow."""
    if workers:
        return workers
    pooled = sum(not is_serial(t[1]) for t in todo)
    size = min(MAX_WORKERS, os.cpu_count() or 1, -(-pooled // FILES_PER_WORKER))
    if (free := available_memory()) is not None:
        size = min(size, (free - MEMORY_KEPT_FREE) // MEMORY_PER_WORKER)
    return max(1, size)


def free_bytes(path: Path) -> int | None:
    """Bytes free on the drive holding ``path``; None when that cannot be told."""
    try:
        return shutil.disk_usage(Path(path).parent).free
    except OSError:
        return None


def available_memory() -> int | None:
    """Bytes of memory free for new processes now; None when that cannot be told."""
    try:
        if sys.platform == "win32":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (name, ctypes.c_ulonglong)
                    for name in ("total", "available", "total_page", "available_page", "total_virtual",
                                 "available_virtual", "available_extended")
                ]

            status = MemoryStatus()
            status.length = ctypes.sizeof(MemoryStatus)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return int(status.available)
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError):
        return None


def _extract_all(todo: list[tuple], workers: int | None, timeout: float, tick) -> Iterator[tuple]:
    """(key, path, mtime, size, chunks, error, timed_out, seconds, sha256, note, pictures) for
    every file in ``todo``; chunks is None when the content is what was read before."""
    job = _extract_job  # looked up here so a test can put a slow reader in its place
    tasks = [
        worker_pool.Task(str(item[1]), is_serial(item[1]), item, () if item[4] is None else (item[4],)) for item in todo
    ]
    for out in worker_pool.run(tasks, job, _pool_size(todo, workers), timeout, tick):
        key, path, mtime, size, _ = out.task.data
        if out.failure:
            yield key, path, mtime, size, [], out.failure, out.timed_out, out.seconds, None, None, None
        else:
            chunks, error, digest, *rest = out.result  # a reader put in place by a test may give no note
            note, drawn = (*rest, None, None)[:2]
            yield key, path, mtime, size, chunks, error, False, out.seconds, digest, note, drawn

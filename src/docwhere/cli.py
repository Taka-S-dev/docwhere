"""Command line: search, show, open, view, link, snap, viewer, pictures, clean, index, exclude, forget, status, wiki, shortcut."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from docwhere import __version__, background, doctor
from docwhere.extractors import is_serial
from docwhere.index import (
    FILE_TIMEOUT,
    Index,
    LowDisk,
    NewerIndex,
    SyncProgress,
    SyncStats,
    default_db_path,
    path_key,
)
from docwhere.model import norm
from docwhere.present import EvidenceStep, highlight, show_page
from docwhere.progress import duration
from docwhere.wiki import cli as wiki_cli

HINT = "docwhere show --id ID prints the whole section; docwhere open --id ID opens the hit"
STALE_DAYS = 90  # status flags folders not searched for this long
MAX_UNREADABLE_LISTED = 20
MAX_CHANGED_LISTED = 10
MAX_PICTURE_FILES = 5  # files named when nothing was found and pictures may hold the words
# A search waits this long for new or changed files to be read, then answers from what is read
# and leaves the rest to the background reader, saying how much it has not seen yet.
WAIT = 20
# Rough costs, used only to tell whether a search can read the files itself within WAIT.
READ_STARTUP = 3  # starting the reader processes
SECONDS_PER_FILE = 0.3
SECONDS_PER_CONVERSION = 1.5  # a legacy .doc/.xls/.ppt, converted through Office


class Refused(LookupError):
    """A command that cannot go on, with ``code``: the reason as the --json error names it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _Parser(argparse.ArgumentParser):
    """Says a mistyped command as JSON when --json was asked for, so an agent reading stdout
    learns what was wrong instead of getting nothing."""

    json_errors = False

    def error(self, message: str):
        if _Parser.json_errors:
            _say_error("usage", f"{message} (see: {self.prog} --help)", True)
            sys.exit(2)
        super().error(message)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:  # none when started without a console (a link opened from another program)
            stream.reconfigure(encoding="utf-8", errors="replace")  # cp932 consoles would choke on some characters
    argv = list(sys.argv[1:] if argv is None else argv)
    _Parser.json_errors = "--json" in argv  # also after "--", where it is refused (see cmd_search)
    parser = _parser()
    args, extra = parser.parse_known_args(argv)
    # exclude DIR --remove PATTERN: before Python 3.12, argparse gives PATTERNS out empty at DIR
    # and then refuses the words after the option, so they are taken back here
    if extra and getattr(args, "command", None) == "exclude" and not any(e.startswith("-") for e in extra):
        args.patterns = [*args.patterns, *extra]
    elif extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    args.argv = argv
    as_json = getattr(args, "json", False) or _Parser.json_errors
    try:
        return args.func(args)
    except (FileNotFoundError, NotADirectoryError, LookupError, PermissionError, LowDisk, NewerIndex) as e:
        return _say_error(_error_code(e), str(e), as_json)
    except sqlite3.OperationalError as e:
        if "locked" not in str(e) and "busy" not in str(e):
            raise
        return _say_error("index_busy", "the index is being updated by another docwhere and stayed busy;"
                          " try again in a moment", as_json)
    except KeyboardInterrupt:
        print("\ndocwhere: stopped; what was read so far is kept in the index", file=sys.stderr)
        return 130


def _error_code(e: Exception) -> str:
    if isinstance(e, Refused):
        return e.code
    for kind, code in ((NotADirectoryError, "not_a_folder"), (FileNotFoundError, "not_found"),
                       (PermissionError, "not_allowed"), (LowDisk, "disk_low"), (NewerIndex, "newer_index")):
        if isinstance(e, kind):
            return code
    return "refused"


def _say_error(code: str, message: str, as_json: bool) -> int:
    """An error, on stderr; with --json, as {"error": {...}} on stdout, where the answer would be."""
    if as_json:
        print(json.dumps({"error": {"code": code, "message": message}}, ensure_ascii=False))
    else:
        print(f"docwhere: {message}", file=sys.stderr)
    return 2


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="docwhere",
        description="Search PDF, Word, Excel, PowerPoint and text files section by section, then open the hit.",
    )
    parser.add_argument("--db", type=Path, default=None, help=f"index file (default: {default_db_path()})")
    parser.add_argument("--version", action="version", version=f"docwhere {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("search", help="search (updates the index for the folders first)")
    p.add_argument("terms", nargs="+", help="search terms; a section matching any of them is a hit (see --all). "
                   "A term is matched as written: quote words with spaces to keep them one phrase")
    p.add_argument("--not", dest="exclude", action="append", default=[], metavar="WORD",
                   help="leave out sections containing WORD, or whose file path does (a folder name like 旧版); repeatable")
    p.add_argument("--name", action="store_true",
                   help="match file names (and the folders above them) instead of the text; lists files, "
                        "unreadable and not yet read ones too")
    p.add_argument("--regex", action="store_true",
                   help="the terms are regular expressions, case ignored (E\\d{4}, TIMEOUT_[A-Z]+); "
                        "a hit's terms are the strings matched")
    p.add_argument("--in", dest="roots", type=Path, action="append",
                   help="folder to search, repeatable (default: every folder of the index; give it to search and "
                        "index a new one)")
    p.add_argument("--all", action="store_true", help="only sections containing every term")
    p.add_argument("--must", action="append", default=[], metavar="TERM",
                   help="a term every hit has to contain, beside the others of which any will do "
                        "(the subject, then the ways the answer may be worded); repeatable")
    p.add_argument("--exact", action="store_true",
                   help="search the terms as written only: no other wordings (サーバ / サーバー, ログイン / ログオン, "
                        "the lines of synonyms.csv beside the index)")
    p.add_argument("--ext", help="restrict to extensions, e.g. pdf,docx")
    p.add_argument("-n", "--limit", type=int, default=10, help="hits to list (default 10)")
    p.add_argument("--per-file", type=int, default=3, help="hits to list from one file at most (default 3)")
    p.add_argument("--no-update", action="store_true", help="search the index as is, skip the change scan")
    p.add_argument("--once", action="store_true",
                   help="do not keep the searched folders: one not indexed before is dropped from the index a day "
                        "later (show, view and open work until then); one already indexed is kept")
    p.add_argument("--keep-changed", action="store_true",
                   help="search files modified since they were read as last read (new files are still read); "
                        "the JSON's changed says how many")
    p.add_argument("--wait", type=float, default=WAIT, metavar="SEC",
                   help=f"seconds to wait for new files to be read before answering from what is read (default {WAIT})")
    p.add_argument("--wait-all", action="store_true", help="wait until every file is read, however long it takes")
    p.add_argument("--json", action="store_true", help="machine-readable output; its notices say what the answer "
                   "should tell the user (files not read yet, left out, unreadable)")
    p.add_argument("--view", action="store_true", help="also open the hits as an HTML page (see view)")
    _view_options(p, "with --view: ")
    # a term that is one of these was typed after "--", where options are taken as words
    p.set_defaults(func=cmd_search, options=frozenset(p._option_string_actions))

    p = sub.add_parser("show", help="print the full section of hit N from the last search")
    p.add_argument("n", type=int, nargs="?", help="hit number from the last search (or give --id)")
    p.add_argument("--id", type=int, help="section id from search --json (safe when several searches run at once)")
    p.add_argument("-C", "--context", type=int, default=0, help="also print this many sections before and after")
    p.add_argument("--page", metavar="P",
                   help="show page P of the hit's PDF instead of the hit: the number printed on the page, as the "
                        "manual's own \"see page 5021\" means it (p5023 for the page counted from the file's start)")
    p.add_argument("--grep", action="append", default=[], metavar="WORD",
                   help="print only the lines containing WORD (repeatable), with -L lines around each")
    p.add_argument("-L", "--lines", type=int, default=2, help="with --grep: lines printed either side of a match (default 2)")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("open", help="open hit N from the last search at its location, in the app for its kind")
    p.add_argument("n", type=int, nargs="?", help="hit number from the last search (or give --id)")
    p.add_argument("--id", type=int, help="section id from search --json, instead of the hit number")
    p.add_argument("--term", action="append", default=[], help="with --id: the word to land on in the section")
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("view", help="open the last search's hits as one HTML page: excerpts, and PDF pages as images")
    p.add_argument("n", type=int, nargs="*", help="only these hit numbers (default: all)")
    p.add_argument("--id", type=int, action="append", default=[], help="section id from search --json instead of hit "
                   "numbers, repeatable; safe when several searches run at once (with --term to highlight)")
    p.add_argument("--term", action="append", default=[], help="term to highlight, repeatable (with --id)")
    p.add_argument("-C", "--context", type=int, default=1, help="neighbouring sections to include, collapsed (default 1)")
    _view_options(p)
    p.add_argument("--no-open", action="store_true", help="write the page and print its path only")
    p.set_defaults(func=cmd_view)

    p = sub.add_parser("link", help="print a docwhere:// link to a section and quote, for a citation that opens the "
                       "reading view there when clicked; or register the link with Windows")
    p.add_argument("url", nargs="?", help=argparse.SUPPRESS)  # a link to open (how Windows starts docwhere for one)
    p.add_argument("--id", type=int, help="section id from search --json")
    p.add_argument("--quote", default="", help="the sentence to frame (kept to its first 160 characters)")
    p.add_argument("--title", default="", help="the question, the reading view's title")
    p.add_argument("--term", action="append", default=[], help="term to mark, repeatable")
    p.add_argument("--markdown", action="store_true", help="print [file location](link) instead of the link alone")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--register", action="store_true", help="make docwhere:// links open docwhere, for this user")
    g.add_argument("--unregister", action="store_true", help="undo --register")
    p.set_defaults(func=cmd_link)

    p = sub.add_parser("snap", help="save the PDF page of a hit as a PNG with the terms highlighted")
    p.add_argument("n", type=int, nargs="?", help="hit number from the last search")
    p.add_argument("--id", type=int, help="section id from search --json; with --term to highlight")
    p.add_argument("--term", action="append", default=[], help="term to highlight, repeatable (with --id)")
    p.add_argument("-P", "--pages", type=int, default=0, help="also save this many pages either side")
    p.add_argument("--quote", action="append", default=[], help="answer sentence to frame on the page, repeatable")
    p.set_defaults(func=cmd_snap)

    p = sub.add_parser("viewer", help="where view pages open (window, the default, or browser), the window's title, the PDF app")
    p.add_argument("where", choices=["window", "browser", "status", "title", "pdf"],
                   help="window or browser: where view pages open; status: which it is; title, pdf: see VALUE")
    p.add_argument("value", nargs=argparse.REMAINDER, help="title: the window's name (default Reference). "
                   "pdf: the program and its arguments, {page} and {file} filled in "
                   r'(e.g. "D:\Tools\SumatraPDF.exe" -reuse-instance -page {page} {file}), or auto')
    p.set_defaults(func=cmd_viewer)

    p = sub.add_parser("pictures", help="whether a PDF's pictures are counted when it is read, so that a search "
                       "can say a page holds pictures whose words are not read (on, the default, or off)")
    p.add_argument("to", choices=["on", "off", "status"], nargs="?", default="status")
    p.set_defaults(func=cmd_pictures)

    p = sub.add_parser("doc-reader", help="how .doc and .ppt files are read: by Word and PowerPoint (office, the "
                       "default) or without them (fast), which is much faster and reads them as Office does; check it "
                       "first with doc-check")
    p.add_argument("to", choices=["fast", "office", "status"], nargs="?", default="status")
    p.set_defaults(func=cmd_doc_reader)

    p = sub.add_parser("doc-check", help="read .doc and .ppt files both without Office and by Word or PowerPoint, "
                       "and compare: whether doc-reader fast reads this PC's files as Office does")
    p.add_argument("folders", type=Path, nargs="*", help="where to take the files from (default: the indexed folders)")
    p.add_argument("-n", type=int, default=50, help="files to check, spread over all found (default 50; 0: every file)")
    p.add_argument("--show", action="store_true", help="also print the first line that differs in each file")
    p.add_argument("--enable", action="store_true", help="when no file read differently, turn on doc-reader fast")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_doc_check)

    p = sub.add_parser("reader", help=argparse.SUPPRESS)  # the background reader (started by search)
    p.set_defaults(func=cmd_reader)

    p = sub.add_parser("window", help=argparse.SUPPRESS)  # the window process itself (started by view)
    p.add_argument("page", type=Path)
    p.set_defaults(func=cmd_window)

    p = sub.add_parser("manage", help="open the index window: each folder's state and changes, the reading in "
                       "progress, and updating, stopping, adding folders and exclusions; and the notes map to view and edit")
    p.add_argument("--map", action="store_true", help="open on the notes map (notes.csv) instead of the folders")
    p.add_argument("--search", action="store_true", help="open on the search, for a person to search the index")
    p.add_argument("--query", metavar="TEXT", help="open on the search with these words typed in and searched "
                   "(write --query=TEXT when the words start with -)")
    p.add_argument("--scope", metavar="FOLDER", default="", help="with --query: search only this indexed folder "
                   "(or a folder below one), or kind:KIND for the folders the notes map gives that kind")
    p.add_argument("--update", nargs="*", type=Path, metavar="FOLDER",
                   help="first hand these folders (default: every indexed folder) to the background reading, which "
                        "reads what is new or changed; a folder not indexed yet is added. The window shows the progress")
    p.set_defaults(func=cmd_manage)

    p = sub.add_parser("shortcut", help="add the search window to this user's Start menu (install.ps1 does this),"
                       " or remove it")
    p.add_argument("--remove", action="store_true", help="remove docwhere's shortcuts from the folder")
    p.add_argument("--name", default=None, help="the shortcut's name (default: 資料を探す (docwhere))")
    p.add_argument("--folder", type=Path, default=None, help="where to put it (default: the Start menu)")
    p.set_defaults(func=cmd_shortcut)

    p = sub.add_parser("manage-window", help=argparse.SUPPRESS)  # the index window process (started by manage)
    p.add_argument("--tab", choices=("folders", "map", "search"), default="folders")
    p.add_argument("--query", default="")
    p.add_argument("--scope", default="")
    p.set_defaults(func=cmd_manage_window)

    p = sub.add_parser("clean", help="delete every saved view page, snapshot and Word/PowerPoint PDF export (all are also pruned automatically)")
    p.set_defaults(func=cmd_clean)

    p = sub.add_parser("index", help="build or update the index for folders")
    p.add_argument("roots", type=Path, nargs="*", help="the folders to read; the command waits until they are read")
    p.add_argument("--rebuild", action="store_true", help="drop and re-extract everything under the folders")
    p.add_argument("--stop", action="store_true", help="stop the background reading started by searches")
    p.add_argument("--workers", type=int, default=None, help="files read at once (default: by CPUs and free memory)")
    p.add_argument("--timeout", type=float, default=FILE_TIMEOUT,
                   help=f"seconds one file may take before it is given up as unreadable (default {FILE_TIMEOUT})")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("exclude", help="keep folders or files out of a folder's index and searches; "
                       "with no pattern, list what is excluded there")
    p.add_argument("root", type=Path, help="the folder the patterns apply below, whichever folder is searched")
    p.add_argument("patterns", nargs="*", help="a name (old, *_bak*, *.log) matches a folder or file at any depth; "
                   "a path (specs/archive) is from ROOT. Case is ignored")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--remove", action="store_true", help="stop excluding PATTERNS; the next search or index reads their files")
    g.add_argument("--clear", action="store_true", help="stop excluding everything set on ROOT")
    p.set_defaults(func=cmd_exclude)

    p = sub.add_parser("forget", help="delete the index of folders and their exclusions (rebuilt by the next search there)")
    p.add_argument("roots", type=Path, nargs="+", help="indexed folders, as status lists them")
    p.set_defaults(func=cmd_forget)

    wiki_cli.register(sub)
    doctor.register(sub)

    p = sub.add_parser("status", help="indexed folders, the background reading's progress, and files that could not be read")
    p.add_argument("--errors", action="store_true", help="list unreadable files")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_status)
    # commands docwhere starts for itself: not listed in --help (argparse lists them as ==SUPPRESS==)
    sub._choices_actions = [a for a in sub._choices_actions if a.help != argparse.SUPPRESS]
    sub.metavar = "{" + ",".join(a.dest for a in sub._choices_actions) + "}"
    return parser


def _view_options(p: argparse.ArgumentParser, prefix: str = "") -> None:
    p.add_argument("-P", "--pages", type=int, default=0, help=f"{prefix}PDF pages either side of each hit page (default 0)")
    p.add_argument("--quote", action=EvidenceStep, default=[], help=f"{prefix}sentence that answers the question; marked above the terms, repeatable")
    p.add_argument("--figure", action=EvidenceStep, default=[], help=f"{prefix}a figure that answers it, ringed: its caption "
                   "(図3 構成) or a label in it, or p.12#2 for the second figure on page 12; repeatable")
    p.add_argument("--note", action=EvidenceStep, default="", help=f"{prefix}what the --quote or --figure before it shows; "
                   "with notes the evidence reads as steps leading to --answer")
    p.set_defaults(steps=[])
    p.add_argument("--answer", default="", help=f"{prefix}one-line answer shown at the top of the page")
    p.add_argument("--title", default="", help=f"{prefix}the question, used as the page and tab title (default: the terms)")
    p.add_argument("--browser", action="store_true", help=f"{prefix}open the saved page in the browser, not the docwhere window")


# ---- commands --------------------------------------------------------------------------


def cmd_search(args) -> int:
    from docwhere.folio import page_label
    from docwhere.search import (
        LINE_CHARS,
        SYNONYMS_NAME,
        PatternError,
        compile_patterns,
        expand_variants,
        load_variant_groups,
        pages_label,
        search,
        search_names,
        suggest_parts,
    )

    if typed := [t for t in args.terms if t in args.options]:
        # only after "--" can an option become a term: --json there would quietly be searched for
        raise Refused("option_after_terms", f"{typed[0]} is after --, where everything is a search term: put the"
                      " options before -- and only the terms after it")
    for term in args.terms:
        if term.startswith("-") and term[1:2].isalpha() and not args.regex:
            print(f"searching {term} as written; to leave out sections with {term[1:]}, use --not {term[1:]}",
                  file=sys.stderr)
    if args.regex:
        try:
            compile_patterns(args.terms)  # a mistyped pattern fails before any reading
        except PatternError as e:
            raise Refused("bad_pattern", str(e)) from None
    index = Index(args.db)
    # dropped before the folders to search are listed: listed first, a folder past its time was
    # searched without --once and so kept for good, the opposite of what --once asked
    expired = background.expire(index)
    if expired:
        print(f"dropped from the index (searched with --once a day ago): {', '.join(expired)}", file=sys.stderr)
    # Without --in the folders already in the index are searched, not the folder the command is
    # typed in: that one would be read and kept in the index for good, whatever it is.
    roots = args.roots
    unreachable: list[str] = []
    if not roots:
        indexed = [Path(p) for p in index.root_paths() if index.enclosing(path_key(p)) is None]
        roots = [p for p in indexed if p.is_dir()]
        for p in indexed:
            if not p.is_dir():  # a share not connected now: said, not passed over as if searched
                unreachable.append(str(p))
                print(f"not searched, not reachable now: {p}", file=sys.stderr)
        if not roots and indexed:
            raise Refused("unreachable", "no folder to search: none of the indexed folders can be reached now"
                          f" ({', '.join(unreachable)})")
    if not roots:
        raise Refused("nothing_indexed", "no folder to search: nothing is indexed yet, so name one with --in DIR")
    once = None
    if args.once and not args.no_update:
        # only what this index did not keep already: a folder indexed for good stays so
        once = {"until": time.time() + background.ONCE_KEEP, "folders": [], "kept": []}
        for root in roots:
            (once["kept"] if index.lifetime(root) == "kept" else once["folders"]).append(str(Path(root).resolve()))
    updates: list[SyncStats] = []
    reading = {"complete": None}  # not checked with --no-update
    changed: list[tuple] = []  # files modified since they were read: read again, or kept as read
    unread: list[tuple[str, int]] = []  # with --name: new files, listed by name before they are read
    if not args.no_update:
        waiting = []
        for root in roots:
            scan = index.scan(root)
            if once is None:
                index.keep(root)  # searched without --once: kept for good, even if searched once before
            elif str(scan.root) in once["folders"]:
                index.mark_once(scan.root, once["until"])
            _note_excluded(root, scan.stats)
            updates.append(scan.stats)
            changed += scan.changed
            if args.name:
                # names need no reading: list the new files now and leave reading them to the background
                known = {t[0] for t in scan.changed}
                unread += [(str(t[1]), t[2]) for t in scan.todo if t[0] not in known]
                if scan.todo:
                    background.request(index, scan.root)
                continue
            if args.keep_changed and scan.changed:
                skip = {t[0] for t in scan.changed}
                scan = dataclasses.replace(scan, todo=[t for t in scan.todo if t[0] not in skip])
            if not scan.todo:
                continue
            # Little to read: read it here, as before, even while the background reader works on
            # another folder (queued behind it, a few changed files would wait for the whole folder).
            if _estimate(scan.todo) <= args.wait:
                _extract(index, scan)
            else:
                waiting.append(scan)
        reading = _reading(index, updates, _wait_for_reader(index, waiting, None if args.wait_all else args.wait))
    exts = [e.strip() for e in args.ext.split(",")] if args.ext else None
    capped: list[str] = []  # terms matching more sections than are looked at
    matched: dict = {}  # every matching section and file, before -n and --per-file keep the first
    # Other wordings of the terms are searched with them, as the search window does: a document
    # says サーバ where the question says サーバー. They count as the term they stand for.
    groups = load_variant_groups(index.path.with_name(SYNONYMS_NAME))
    also = [] if args.exact or args.regex or args.name else expand_variants([*args.terms, *args.must], groups)
    if args.name:
        hits = search_names(index, roots, [*args.terms, *args.must], exts=exts, limit=args.limit, exclude=args.exclude,
                            regex=args.regex, unread=unread)
    elif args.regex:
        hits = search(index, roots, [*args.terms, *args.must], require_all=args.all or bool(args.must), exts=exts,
                      limit=args.limit, per_file=args.per_file, exclude=args.exclude, regex=True, capped=capped, found=matched)
    else:
        hits = search(index, roots, [*args.terms, *also], require_all=args.all, exts=exts, limit=args.limit,
                      per_file=args.per_file, exclude=args.exclude, capped=capped, found=matched,
                      must=args.must, groups=groups)
    # nothing found: the parts of the terms that are in the documents, to search again with
    suggest = [] if hits or args.regex or args.name else suggest_parts(index, roots, [*args.terms, *args.must], exts)
    drawn: dict[str, dict] = {}
    for h in hits:
        h.printed_page = _printed_page(index, h.path, h.anchor)
        if "page" in h.anchor:
            if h.path not in drawn:
                drawn[h.path] = index.pictures(h.path)
            if seen := drawn[h.path].get(h.anchor["page"]):
                h.pictures = {"count": seen[0], "page_share": seen[1]}
    # nothing found: the words may be inside pictures, which are not read
    unread = [] if hits or args.name else [
        (p, n, pages) for p, n, pages in index.pictures_in(roots) if not exts or Path(p).suffix.lower().lstrip(".") in {e.lower().lstrip(".") for e in exts}]
    _write_whole(_last_path(index), json.dumps(
        {"terms": [*args.terms, *args.must, *also], "hits": [h.to_dict() for h in hits], "reading": reading}, ensure_ascii=False))

    # Every unreadable file in scope, not only the ones that failed during this sync: a file
    # that failed last week is just as invisible to this search.
    unreadable = index.errors(roots)
    # Read, but with pages no search reaches (a PDF's scanned pages)
    partly = index.partly_read(roots)
    # What the exclusion patterns kept out of this search, so a miss caused by one is noticed.
    excludes = _left_out(index, roots, updates)
    kept = {t[0] for t in changed} if args.keep_changed else set()
    if args.view:
        path = _write_view(index, args.terms, [h.to_dict() for h in hits], 1, args, open_it=True, reading=reading)
        print(f"view: {path}", file=sys.stderr)
    if args.json:
        out = {
            "terms": args.terms,
            # what the terms were matched against and how, and the words that left sections out
            "mode": ("name" if args.name else "text") + (" regex" if args.regex else ""),
            "not": args.exclude,
            "must": args.must,
            # other wordings searched with the terms (--exact turns them off)
            "also_searched": also,
            # when nothing was found: parts of the terms that are in the documents
            "suggest": suggest,
            # when nothing was found: pictures in the files searched, whose words are not read
            "pictures_unread": {
                "pictures": sum(n for _, n, _ in unread),
                "pages": sum(pages for _, _, pages in unread),
                "files": [{"path": p, "pictures": n, "pages": pages} for p, n, pages in unread[:MAX_PICTURE_FILES]],
            } if unread else None,
            # terms matching so many sections that only the likeliest were ranked: a better
            # section may have been passed over, so narrow the search before concluding
            "capped": capped,
            # how many sections and files matched in all: more than the hits listed means more
            # to read past them (-n, or --per-file for one file's)
            "matched": matched or None,
            "roots": [str(Path(r).resolve()) for r in roots],
            "reading": reading,
            # None: not checked (--no-update). kept: searched as last read (--keep-changed)
            "changed": None if args.no_update else {
                "count": len(changed),
                "kept": bool(kept),
                "files": [str(t[1]) for t in changed[:MAX_CHANGED_LISTED]],
            },
            "index": {k: sum(getattr(u, k) for u in updates) for k in ("files", "updated", "removed")},
            "timed_out": [p for u in updates for p in u.timed_out],
            # folders that could not be listed just now: not searched for new files, the answer may be there
            "unlisted": [p for u in updates for p in u.unlisted],
            # indexed folders not reachable now (a drive or share not connected): not searched at all
            "unreachable": unreachable,
            # the drive holding the index is nearly full: new and changed files are not read
            "disk_low": None if (free := index.disk_low()) is None else {"free_gb": round(free / 2**30, 1)},
            "excludes": excludes,
            "excluded_roots": [
                {"root": str(Path(r).resolve()), "set_on": u.excluded_by[0], "pattern": u.excluded_by[1]}
                for r, u in zip(roots, updates) if u.excluded_by
            ],
            "hits": [
                {"id" if k == "chunk_id" else k: v for k, v in h.to_dict().items() if k != "anchor"}
                # the hit line whole (the snippet is cut around the term): what to quote from
                | ({"line": h.anchor["text"][:LINE_CHARS]} if h.anchor.get("text") else {})
                | ({"changed_since_read": True} if path_key(h.path) in kept else {})
                for h in hits
            ],
            "unreadable": [{"path": p, "error": e} for p, e in unreadable[:MAX_UNREADABLE_LISTED]],
            "unreadable_count": len(unreadable),
            "partly_unreadable": [{"path": p, "note": n} for p, n in partly[:MAX_UNREADABLE_LISTED]],
            "partly_unreadable_count": len(partly),
            # wikis added on this PC: a session that did not add them learns here that they exist
            "wikis": _wiki_names(index.path),
            "next": HINT,
        }
        if once is not None:
            # dropped_after: when the folders leave the index; kept: folders indexed before, not dropped
            out["once"] = {"dropped_after": _when(once["until"]), "folders": once["folders"], "kept": once["kept"]}
        # what the answer has to tell the user, worded for it: the fields above stay for the details
        out["notices"] = _notices(args, out, unreadable, partly)
        # no indent and no spaces: an agent reads every character of it, a person pipes it to a viewer
        print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
        return 0

    if not hits:
        print("no hits")
        if suggest:
            parts = ", ".join(f"{s['part']} ({s['sections']})" for s in suggest)
            print(f"not found as written; these parts of it are in the documents: {parts}", file=sys.stderr)
        if unread:
            print(f"words inside pictures are not read: the files searched hold {sum(n for _, n, _ in unread)} picture(s)"
                  f" on {sum(pages for _, _, pages in unread)} page(s)", file=sys.stderr)
    for h in hits:
        heading = h.crumb or (h.title if h.title != Path(h.path).name else "")  # a --name hit is the file itself
        where = (page_label(h.anchor["page"], h.printed_page) if h.printed_page else h.location) + (
            f" (the heading runs over {h.heading_pages})" if h.heading_pages else "")
        line = "  ".join(x for x in (Path(h.path).name, heading, where, f"({h.modified})") if x)
        print(f"{h.n:>2}. {line}")
        print(f"    {highlight(h.snippet, h.terms)}")
        if h.more_in_section:  # the section's other pages that match too, folded into this hit
            print(f"    also in this section: {pages_label(h.more_in_section) or f'{len(h.more_in_section)} more part(s)'}")
        for e in h.elsewhere or ():  # the rest of the words asked for, further on in the same section
            print(f"    {e['term']}: {e['location'] or 'elsewhere'} in the same section: {highlight(e['snippet'], [e['term']])}")
        print(f"    {h.path}")
        if h.newer_version:
            print(f"    ! maybe a newer version: {Path(h.newer_version).name}")
        if path_key(h.path) in kept:
            print("    ! modified since it was read; this is the earlier content")
    if matched and matched["sections"] > len(hits):
        more = " or more" if matched.get("at_least") else ""
        print(f"\n{matched['sections']}{more} section(s) in {matched['files']} file(s) matched; {len(hits)} shown"
              f" (at most {args.per_file} a file): -n or --per-file for more", file=sys.stderr)
    if capped:
        print(f"\n{', '.join(capped)}: found in too many sections to look at them all, or in too long a scan, so a better one may be missing;"
              " add a term with --all, --not or a narrower --in", file=sys.stderr)
    if matched.get("stuck"):
        print("\nthe pattern took too long on one section and was stopped, so the sections after it were not looked at;"
              " a repeat inside a repeat, such as (a+)+, can take hours: write it without one", file=sys.stderr)
    if unreadable:
        print(f"\n{len(unreadable)} file(s) here could not be searched; see: docwhere status --errors", file=sys.stderr)
    for folder in (p for u in updates for p in u.unlisted):
        print(f"could not list {folder}: searched as last read, new files in it were not seen", file=sys.stderr)
    for p, n in partly[:MAX_UNREADABLE_LISTED]:
        print(f"partly searched: {p}: {n}", file=sys.stderr)
    if any(e["left_out"] for e in excludes):
        listed = ", ".join(f"{e['pattern']} ({e['left_out']})" for e in excludes if e["left_out"])
        print(f"left out by exclusions, not searched: {listed}; see: docwhere status", file=sys.stderr)
    if kept:
        print(f"{len(kept)} file(s) modified since they were read were searched as last read;"
              " search without --keep-changed to read them again", file=sys.stderr)
    if reading["complete"] is False:
        print("\n" + _not_finished(reading), file=sys.stderr)
    if once is not None:
        if once["folders"]:
            print(f"not kept: dropped from the index after {_when(once['until'])}: {', '.join(once['folders'])}",
                  file=sys.stderr)
        if once["kept"]:
            print(f"already indexed, so kept: {', '.join(once['kept'])}", file=sys.stderr)
    if names := _wiki_names(index.path):
        print(f"also added: wiki {', '.join(names)}; search it with: docwhere wiki search", file=sys.stderr)
    return 0


def _notices(args, out: dict, unreadable: list, partly: list) -> list[dict]:
    """The search's caveats as the answer should put them: ``say`` a sentence to end the answer
    with (``first``: to begin it with), ``ask`` a question to ask once, ``then`` the command that
    does what the question offers. Fields of ``out`` they come from stay as they are."""
    notices: list[dict] = []
    found = bool(out["hits"])

    def add(kind: str, say: str, ask: str = "", then: str = "", first: bool = False) -> None:
        if UNQUOTABLE in then:  # a word a shell would read otherwise: better no command than a wrong one
            then = ""
        notices.append({"kind": kind, "say": say} | ({"ask": ask} if ask else {}) | ({"then": then} if then else {})
                       | ({"first": True} if first else {}))

    for e in out["excluded_roots"]:
        add("excluded_root", f"{e['root']} は、{e['set_on']} に設定した除外「{e['pattern']}」に当たるため、中を探していません。",
            "除外をやめて探し直しますか？", f"{_exclude_removal(e['set_on'], e['pattern'])} ; {_again(args)}", first=True)
    reading = out["reading"]
    if reading["complete"] is False:
        left = _jp_duration(reading["about_seconds_left"])
        kinds = "・".join(list(reading["remaining_types"])[:2])
        say = f"{reading['files']} 件中 {reading['read']} 件を読んだ時点の答えです（残りは主に {kinds}、あと{left}）。"
        if not found:
            say += "まだ読んでいないファイルに書かれているかもしれません。"
        add("reading_incomplete", say, f"全件で探すなら、読み終わるのを待って探し直します（あと{left}）。待ちますか？",
            _again(args, drop={"--wait": True, "--wait-all": False}, add=["--wait-all"]))
    changed = out["changed"]
    if changed and changed["kept"]:
        names = _names(changed["files"], changed["count"])
        say = f"前回読んだ後に更新されたファイルが {changed['count']} 件あり、更新前の内容で探しました（{names}）。"
        if old := sorted({Path(h["path"]).name for h in out["hits"] if h.get("changed_since_read")}):
            say += f"{'、'.join(old)} は更新前の内容です。"
        add("changed_kept", say, "読み直して探し直しますか？", _again(args, drop={"--keep-changed": False}))
    if out["unreachable"]:
        add("unreachable", f"つながっていないため探していないフォルダがあります: {'、'.join(out['unreachable'])}。")
    if out["unlisted"]:
        add("unlisted", f"一覧できなかったフォルダがあり、その中の新しいファイルは探していません: {'、'.join(out['unlisted'])}。")
    if unreadable:
        add("unreadable", f"読めなかったファイルが {len(unreadable)} 件あり、その中は探していません"
            f"（{_names([p for p, _ in unreadable], len(unreadable))}）。")
    if partly and not found:
        add("partly_unreadable", f"一部のページを読めないファイルが {len(partly)} 件あり、そのページは探していません"
            f"（{_names([p for p, _ in partly], len(partly))}）。")
    if left_out := [e for e in out["excludes"] if e["left_out"]]:
        listed = "、".join(f"{e['pattern']}（{e['left_out']} か所）" for e in left_out)
        removal = " ; ".join(_exclude_removal(e["set_on"], e["pattern"]) for e in left_out)
        add("excludes", f"除外中: {listed} は探していません。",
            *(("除外をやめて探し直しますか？", f"{removal} ; {_again(args)}") if not found else ()))
    if (low := out["disk_low"]) is not None:
        add("disk_low", f"インデックスのドライブの空きが少ないため（残り {low['free_gb']} GB）、新しいファイルと更新されたファイルを"
            "読んでいません。空きを増やすと続きから読みます。")
    if once := out.get("once"):
        say = f"{'、'.join(once['folders'])} はインデックスに残さず、{once['dropped_after']} より後に外します。" if once["folders"] else ""
        if once["kept"]:
            say += f"{'、'.join(once['kept'])} は前からインデックスにあるので残します。"
        add("once", say)
    if pictures := out["pictures_unread"]:
        add("pictures_unread", f"画像の中の文字は探していません（探したファイルに画像が {pictures['pictures']} 枚、"
            f"{pictures['pages']} ページにあります）。")
    return notices


def _names(paths: list[str], count: int, shown: int = 3) -> str:
    """Up to ``shown`` file names, and how many more there are."""
    names = "、".join(Path(p).name for p in paths[:shown])
    return names + (f" ほか {count - shown} 件" if count > shown else "")


def _jp_duration(seconds: float) -> str:
    if seconds < 60:
        return "1 分足らず"
    minutes = round(seconds / 60)
    return f"約 {minutes} 分" if minutes < 60 else f"約 {minutes // 60} 時間 {minutes % 60} 分"


def _again(args, drop: dict[str, bool] | None = None, add: tuple | list = ()) -> str:
    """This command as typed, without the options in ``drop`` (mapped to whether each takes a
    value) and with ``add`` put in before the terms."""
    drop = drop or {}
    words, skip = [], False
    for i, word in enumerate(args.argv):
        if skip:
            skip = False
            continue
        if "--" in args.argv[:i]:
            words.append(word)
            continue
        name = word.split("=", 1)[0]
        if name in drop:
            skip = drop[name] and "=" not in word
            continue
        words.append(word)
    at = words.index(args.command) + 1 if args.command in words else len(words)
    words[at:at] = list(add)
    return " ".join(["docwhere", *(_shell_word(w) for w in words)])


def _exclude_removal(folder: str, pattern: str) -> str:
    return " ".join(["docwhere", "exclude", _shell_word(folder), "--remove", _shell_word(pattern)])


UNQUOTABLE = "\x00"  # in a command: a word no quoting reads back alike in both shells


def _shell_word(word: str) -> str:
    """``word`` as PowerShell and a POSIX shell both read it back: bare when it is plain,
    otherwise in single quotes, inside which both take $, ` and " literally. A word holding a
    single quote or a control character has no such form: UNQUOTABLE, and no command is given."""
    if word and all(c.isalnum() or c in "_.:\\/%+=-" for c in word):
        return word
    # PowerShell also ends a quoted word at the typographic single quotes
    if any(c in "'‘’‚‛" or ord(c) < 32 or 127 <= ord(c) < 160 for c in word):
        return UNQUOTABLE
    return f"'{word}'"


def _when(seconds: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(seconds))


def _wiki_names(db: Path) -> list[str]:
    from docwhere.wiki.registry import wikis

    return [w["name"] for w in wikis(db)]


def _estimate(todo: list[tuple]) -> float:
    """Rough seconds to read ``todo``: enough to tell a few files from a folder's worth."""
    office = sum(is_serial(t[1]) for t in todo)
    return READ_STARTUP + office * SECONDS_PER_CONVERSION + (len(todo) - office) * SECONDS_PER_FILE


def _wait_for_reader(index: Index, scans: list, limit: float | None) -> list[tuple]:
    """Hand ``scans`` to the background reader and wait up to ``limit`` seconds (None: until
    they are read). Returns the entries still not read."""
    from docwhere.progress import Reporter

    if not scans:
        return []
    for scan in scans:
        background.request(index, scan.root)
    total = sum(len(s.todo) for s in scans)
    report = Reporter("reading in the background")
    deadline = None if limit is None else time.monotonic() + limit
    while True:
        left = [t for s in scans for t in index.pending(s.todo)]
        report(SyncProgress(total - len(left), total, []))
        if not left or (deadline is not None and time.monotonic() >= deadline):
            return left
        if background.state(index) is None:  # the reader died (or was stopped): start another
            for scan in scans:
                if index.pending(scan.todo):
                    background.request(index, scan.root)
        time.sleep(1)


def _reading(index: Index, updates: list[SyncStats], left: list[tuple]) -> dict:
    """How much of the searched folders this search saw. ``complete`` is false while files are
    still being read, so a missing answer may be in a file not read yet."""
    files = sum(u.files for u in updates)
    out = {"complete": not left, "files": files, "read": files - len(left), "remaining": len(left)}
    if left:
        state = background.state(index)
        estimate = state.seconds_left() if state else None
        out["remaining_types"] = dict(Counter(Path(t[1]).suffix.lower() for t in left).most_common())
        # the reader's own estimate once it has one (see docwhere.eta); until then a guess by file kind
        out["about_seconds_left"] = round(estimate if estimate is not None else _estimate(left))
        out["background"] = state is not None
    return out


def _not_finished(reading: dict) -> str:
    kinds = ", ".join(list(reading["remaining_types"])[:3])
    return (
        f"not finished reading: this searched {reading['read']} of {reading['files']} files; {reading['remaining']} are"
        f" still being read in the background (mostly {kinds}), about {duration(reading['about_seconds_left'])} left.\n"
        "to search every file: search again once reading has finished (docwhere status shows how far it got),"
        " or add --wait-all to wait for it"
    )


def _extract(index: Index, scan) -> SyncStats:
    from docwhere.progress import Reporter

    try:
        stats = index.extract(scan, progress=Reporter(f"indexing {scan.root}"))
    except LowDisk as e:  # a search still answers from what is in the index
        print(f"docwhere: {e}", file=sys.stderr)
        return scan.stats
    for path in stats.timed_out:
        print(f"gave up on (took too long, listed as unreadable): {path}", file=sys.stderr)
    return stats


def _left_out(index: Index, roots: list[Path], updates: list[SyncStats]) -> list[dict]:
    """Each pattern that applies to the searched folders, with the folders and files it left out
    in this search's sync (None when the search skipped the sync)."""
    if not updates:
        return [{**e, "left_out": None} for r in roots for e in index.excludes_applying(r)]
    totals: dict[tuple[str, str], int] = {}
    for u in updates:
        for rule, n in u.left_out.items():
            totals[rule] = totals.get(rule, 0) + n
    return [{"pattern": p, "set_on": folder, "left_out": n} for (folder, p), n in totals.items()]


def cmd_show(args) -> int:
    from docwhere.folio import page_label
    from docwhere.search import CELL_SEP, location_label

    index = Index(args.db)
    if args.id is not None:
        chunk_id = args.id
    elif args.n is not None:
        chunk_id = _last_hit(index, args.n)["chunk_id"]
    else:
        raise Refused("usage", "give a hit number N or --id")
    if args.page:
        chunk_id = _section_on_page(index, chunk_id, args.page)
    rows = index.chunk_with_neighbors(chunk_id, args.context)
    if not rows:
        raise Refused("no_section", f"no section with id {chunk_id}; search again" if args.id is not None
                      else "the index changed since that search; search again")
    wanted = [norm(w).lower() for w in args.grep if norm(w)]
    print(f"# {Path(rows[0]['path']).name}\n# {rows[0]['path']}")

    def label_of(anchor: dict) -> str:
        number = _printed_page(index, rows[0]["path"], anchor)
        return page_label(anchor["page"], number) if number else location_label(anchor)

    for row in rows:
        anchors = json.loads(row["anchors"])
        print(f"\n## {row['crumb'] or row['title'] or '(no heading)'}" + (" ◀ hit" if row["id"] == chunk_id else ""))
        lines = [line.replace(CELL_SEP, " | ") for line in row["body"].split("\n")]
        keep = _around(lines, wanted, args.lines) if wanted else range(len(lines))
        if wanted and not keep:
            print("(no line here has it)")
            continue
        if len(anchors) == 1:
            if label := label_of(anchors[0]):
                print(f"[{label}]")
        previous, last = None, -1
        for n in keep:
            if wanted and n != last + 1:
                print("  …")
            last = n
            label = label_of(anchors[n]) if len(anchors) > 1 and n < len(anchors) else None
            print(f"[{label}] {lines[n]}" if label and label != previous else lines[n])
            previous = label or previous
    return 0


def _around(lines: list[str], wanted: list[str], around: int) -> list[int]:
    """The numbers of the lines holding one of ``wanted`` and of ``around`` lines either side."""
    keep: set[int] = set()
    for n, line in enumerate(lines):
        if any(w in line.lower() for w in wanted):
            keep.update(range(max(0, n - around), min(len(lines), n + around + 1)))
    return sorted(keep)


def _section_on_page(index: Index, chunk_id: int, page: str) -> int:
    """The section on page ``page`` of the PDF section ``chunk_id`` is in. ``page`` is the number
    printed on the page ("5021"), or the page counted from the start of the file ("p5023")."""
    from docwhere.folio import offset_of

    rows = index.chunk_with_neighbors(chunk_id)
    if not rows or not rows[0]["path"].lower().endswith(".pdf"):
        raise LookupError("--page reads a page of a PDF hit; this hit is not in a PDF")
    text = page.strip().lower()
    counted = text.startswith("p")
    try:
        number = int(text.lstrip("p."))
    except ValueError:
        raise LookupError(f"--page takes a page number such as 5021, or p5023: {page}") from None
    if not counted:
        number += offset_of(rows[0]["path"], index.path.with_name("folios.json")) or 0
    found = index.chunk_on_page(chunk_id, number)
    if found is None:
        raise LookupError(f"{Path(rows[0]['path']).name} has no text on p.{number}")
    return found


def cmd_open(args) -> int:
    from docwhere.opener import for_command_line, open_at
    from docwhere.window import pdf_app

    from docwhere.search import section_hit

    index = Index(args.db)
    if args.id is not None:
        rows = index.chunk_with_neighbors(args.id)
        if not rows:
            raise Refused("no_section", f"no section with id {args.id}; search again: ids change when a file is read again")
        hit = section_hit(rows[0], args.term, 1).to_dict()
    elif args.n is not None:
        hit = _last_hit(index, args.n)
    else:
        raise Refused("usage", "give a hit number N or --id")
    print(f"{Path(hit['path']).name}: {for_command_line(open_at(hit['path'], hit['anchor'], pdf_app(index.path)))}")
    return 0


def cmd_link(args) -> int:
    from docwhere import links

    if args.register or args.unregister:
        if sys.platform != "win32":
            raise LookupError("docwhere:// links are registered with Windows only")
        if args.register:
            print(f"docwhere:// links now open the reading view, with: {links.register(args.db)}")
        else:
            print("docwhere:// links no longer open docwhere" if links.unregister() else "docwhere:// links were not registered")
        return 0
    if args.url:
        return _open_link(args)
    if args.id is None:
        raise Refused("usage", "give --id (the section id from search --json), or --register / --unregister")
    from docwhere.search import location_label, section_hit
    from docwhere.viewer import quote_anchor, quote_match

    index = Index(args.db)
    rows = index.chunk_with_neighbors(args.id)
    if not rows:
        raise Refused("no_section", f"no section with id {args.id}; search again: ids change when a file is read again")
    row, quote = rows[0], norm(args.quote)
    state, shared = quote_match(quote, row["body"]) if quote else ("", 0)
    anchor = quote_anchor(row, quote, shared if state == "partial" else None) if state else None
    if anchor:
        anchor = {k: v for k, v in anchor.items() if k != "header"}
    if quote and state != "exact":
        print(f"docwhere: the quote is not word for word in section {args.id}; the link still opens the section, "
              "and the reading view says the quote was not found if it is nowhere in the file", file=sys.stderr)
    if not anchor:
        anchor = section_hit(row, args.term, 1).anchor
    heading = row["crumb"] or row["title"]
    url = links.link_for(row["path"], anchor, quote, args.title, heading, args.term)
    if args.markdown:
        where = location_label(links.place_of(anchor)) or heading.split(" > ")[-1]
        label = f"{Path(row['path']).name} {where}".strip()
        label = "".join(f"\\{c}" if c in "[]\\" else c for c in label)
        print(f"[{label}]({url})")
    else:
        print(url)
    return 0


def _open_link(args) -> int:
    """Open a docwhere:// link: the reading view at its section, with the quote framed.

    Windows starts this without a console when a link is clicked, so nothing printed is seen:
    a link that cannot be opened is then said in a message box."""
    import os

    from docwhere import links
    from docwhere.window import title as window_title

    quiet = sys.stderr is None
    if quiet:
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - kept to the end
    db = Path(args.db) if args.db else default_db_path()
    try:
        link = links.parse_link(args.url)
        if not db.is_file():
            raise links.NotIndexed("インデックスがまだないので、リンクを開けません")
        index = Index(db)
        try:
            found = links.find_section(index, link)
        except links.NotIndexed as e:
            found, link = _moved(index, link, e, quiet, window_title(db))
            if found is None:
                return 2
        hit = links.hit_for(found, link)
        where = hit["location"] or (hit["crumb"] or hit["title"]).split(" > ")[-1]
        options = argparse.Namespace(
            pages=0, quote=[link.quote] if link.quote else [], steps=[("quote", link.quote, "")] if link.quote else [],
            answer="", title=link.title or f"{Path(hit['path']).name} {where}".strip(), browser=False,
        )
        print(_write_view(index, list(link.terms) or hit["terms"], [hit], 1, options, open_it=True))
        return 0
    except Exception as e:
        if isinstance(e, (links.BadLink, links.NotIndexed, LookupError)):
            said = str(e)
        elif isinstance(e, PermissionError):
            said = "このファイルは開けません（インデックスにあるファイルだけを開きます）"
        elif isinstance(e, (OSError, sqlite3.Error, LowDisk, NewerIndex)):
            said = f"インデックスを読めませんでした: {e}"
        elif quiet:
            said = f"思わぬエラーが起きました: {type(e).__name__}: {e}"
        else:
            raise
        if quiet:
            try:
                links.message_box(f"リンクを開けませんでした。\n\n{said}", window_title(db))
            except Exception:
                pass  # no desktop to show it on
        else:
            print(f"docwhere: {said}", file=sys.stderr)
        return 2


def _moved(index: Index, link, error: Exception, quiet: bool, title: str) -> tuple:
    """A link to a file the index no longer holds there (its folder moved or was renamed, or
    was never added): offer the file of the same name the index has, or the index window to add
    the folder. Returns the section found and the link it was found by; (None, link) when
    nothing is to be opened, which has been said."""
    from docwhere import links

    others = links.same_name(index, link.path)
    if others:
        more = f"（ほか {len(others) - 1} か所）" if len(others) > 1 else ""
        where = f"同じ名前の資料がインデックスにあります: {Path(others[0]).parent}{more}"
        if not quiet:
            print(f"docwhere: {error}\n{where}", file=sys.stderr)
            return None, link
        if not links.ask(f"{error}\n\n{where}。そちらで開きますか？", title):
            return None, link
        link = dataclasses.replace(link, path=others[0])
        return links.find_section(index, link), link
    if not quiet:
        print(f"docwhere: {error}\nフォルダを追加・更新してからもう一度開いてください", file=sys.stderr)
    elif links.ask(f"{error}\n\nフォルダを追加・更新してからもう一度押してください。インデックスの窓を開きますか？", title):
        from docwhere import manage

        manage.open_manager(index.path, "folders")
    return None, link


def cmd_view(args) -> int:
    from docwhere.search import section_hit

    index = Index(args.db)
    if args.id:
        if args.n:
            raise Refused("usage", "give hit numbers or --id, not both")
        hits = []
        for chunk_id in args.id:
            rows = index.chunk_with_neighbors(chunk_id)
            if not rows:
                raise Refused("no_section", f"no section with id {chunk_id}; search again: ids change when a file is read again")
            hits.append(section_hit(rows[0], args.term, len(hits) + 1).to_dict())
        terms, reading = args.term or sorted({t for h in hits for t in h["terms"]}), None
    else:
        last = _last_search(index)
        hits = [_last_hit(index, n) for n in args.n] if args.n else last["hits"]
        terms, reading = last["terms"], last.get("reading")
    print(_write_view(index, terms, hits, args.context, args, open_it=not args.no_open, reading=reading))
    return 0


def cmd_snap(args) -> int:
    from docwhere.viewer import SNAP_DPI, SNAP_RETENTION, page_range, prune, render_page

    index = Index(args.db)
    if args.id is not None:
        rows = index.chunk_with_neighbors(args.id)
        if not rows:
            raise Refused("no_section", f"no section with id {args.id}; search again: ids change when a file is read again")
        path, anchors, terms = rows[0]["path"], json.loads(rows[0]["anchors"]), args.term
        anchor = anchors[0] if anchors else {}
    elif args.n is not None:
        hit = _last_hit(index, args.n)
        path, anchor, terms = hit["path"], hit["anchor"], hit["terms"]
    else:
        raise Refused("usage", "give a hit number N or --id")
    if not path.lower().endswith(".pdf") or "page" not in anchor:
        raise LookupError("page images are only available for PDF hits; use docwhere show")
    folder = index.path.with_name("snap")
    folder.mkdir(parents=True, exist_ok=True)
    for page in page_range(anchor["page"], args.pages):
        try:
            data = render_page(path, page, terms, SNAP_DPI, quotes=args.quote)
        except LookupError:
            continue  # past the last page
        out = folder / f"{Path(path).stem}_p{page}.png"
        out.write_bytes(data)
        print(out)
    prune(folder, "*.png", **SNAP_RETENTION)
    return 0


def cmd_pictures(args) -> int:
    from docwhere.settings import count_pictures, save_settings

    index = Index(args.db)
    if args.to != "status":
        save_settings(index.path, count_pictures=args.to == "on")
    if count_pictures(index.path):
        print("pictures: on (a PDF's pictures are counted when it is read; PDFs read while this was off are read"
              " again by the next search or index of their folder)")
    else:
        print("pictures: off (pictures are not counted, and a search does not tell of them; reading PDFs is faster)")
    return 0


def cmd_doc_reader(args) -> int:
    from docwhere.settings import read_without_office, save_settings

    index = Index(args.db)
    if args.to != "status":
        save_settings(index.path, doc_reader=args.to)
    if read_without_office(index.path):
        print("doc-reader: fast (.doc and .ppt files are read without Office, as Word and PowerPoint read them;"
              " a file this reader does not handle the way Office does is still read by Word or PowerPoint)")
    else:
        print("doc-reader: office (.doc and .ppt files are converted by Word and PowerPoint, one at a time;"
              " docwhere doc-check tells whether reading them without Office gives the same text here)")
    return 0


def cmd_doc_check(args) -> int:
    from docwhere import doccheck

    index = Index(args.db)
    if args.folders:
        for folder in args.folders:
            if not folder.is_dir():
                raise NotADirectoryError(f"not a folder: {folder}")
        found = doccheck.doc_files([f.resolve() for f in args.folders])
    else:
        from docwhere.index import MAX_FILE_BYTES

        found = sorted({Path(r["path"]) for r in index.db.execute(
                            "SELECT path FROM files WHERE key LIKE '%.doc' OR key LIKE '%.ppt'")
                        if Path(r["path"]).is_file() and doccheck._size(Path(r["path"])) <= MAX_FILE_BYTES})
    index.close()
    if not found:
        print("no .doc or .ppt files found" + ("" if args.folders else " in the indexed folders; name a folder"), file=sys.stderr)
        return 1
    picked = doccheck.sample(found, args.n)
    print(f"checking {len(picked)} of {len(found)} .doc/.ppt file(s): each read without Office and by Word or"
          " PowerPoint", file=sys.stderr)
    report = doccheck.check(picked, len(found), lambda done, total: print(f"  {done}/{total}", end="\r", file=sys.stderr))
    print(file=sys.stderr)
    enabled = False
    if args.enable and report.same and not report.differ:
        from docwhere.settings import save_settings

        save_settings(index.path, doc_reader="fast")
        enabled = True
    if args.json:
        out = report.as_dict()
        if args.show:
            out["differ"] = report.differ
        out["enabled"] = enabled
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    print(f"checked {report.checked} of {report.total} .doc/.ppt file(s)")
    print(f"  the same as Office: {report.same}")
    left = sum(report.to_office.values())
    print(f"  left to Office by the reader (read by Word or PowerPoint as now): {left}"
          + (" - " + ", ".join(f"{reason} {n}" for reason, n in report.to_office.most_common()) if left else ""))
    print(f"  read differently from Office: {len(report.differ)}")
    for d in report.differ:
        print(f"    {d['path']}: {'slide' if d['path'].lower().endswith('.ppt') else 'section'} {d['section'] + 1}")
        if args.show:
            print(f"      without Office: {d['fast']!r}\n      by Office:      {d['office']!r}")
    if report.office_failed:
        print(f"  Office could not read: {len(report.office_failed)}")
        for d in report.office_failed:
            print(f"    {d['path']}: {d['error']}")
    print(f"time: without Office {report.fast_seconds:.1f}s, by Office {report.office_seconds:.1f}s")
    if report.differ:
        print("some files read differently: keep reading .doc and .ppt by Office (docwhere doc-reader office);"
              " doc-check --show prints the first line that differs in each"
              + ("; not turned on" if args.enable else ""))
    elif enabled:
        print("no file read differently: .doc and .ppt files are now read without Office (doc-reader fast)")
    elif report.same:
        print("no file read differently: read .doc and .ppt without Office with: docwhere doc-reader fast"
              " (or doc-check --enable)")
    return 0


def cmd_viewer(args) -> int:
    from docwhere import window

    index = Index(args.db)
    if args.where == "title":
        if args.value:
            window.set_title(index.path, " ".join(args.value))
        print(f"window title: {window.title(index.path)}")
        return 0
    if args.where == "pdf":
        if args.value:
            window.set_pdf_app(index.path, None if args.value == ["auto"] else args.value)
        command = window.pdf_app(index.path).get("command")
        print("PDF app: " + (subprocess.list2cmdline(command) if command else "auto (Acrobat if installed, else the default PDF app)"))
        return 0
    if args.where != "status":
        window.set_mode(index.path, args.where)
    where = window.mode(index.path)
    note = "" if where == "browser" or window.available() else " (pywebview is not installed: pages will open in the browser)"
    print(f"view pages open in the {'docwhere window' if where == 'window' else 'browser'}{note}")
    return 0


def cmd_reader(args) -> int:
    return background.serve(Index(args.db))


def cmd_window(args) -> int:
    from docwhere import window

    index = Index(args.db)
    path = index.path
    index.close()
    window.run(path, args.page)
    return 0


def cmd_manage(args) -> int:
    from docwhere import manage

    index = Index(args.db)
    path = index.path
    queued: list[Path] = []
    if args.update is not None:
        # handed over before the window opens, so the reading goes on even where no window can
        folders = [Path(f).resolve() for f in args.update] or [Path(p) for p in index.root_paths()]
        for folder in folders:
            if not folder.is_dir():
                raise NotADirectoryError(f"not a folder: {folder}")
        for folder in folders:
            background.request(index, folder)
            index.keep(folder)
        queued = folders
    index.close()
    if queued:
        print(f"updating in the background: {', '.join(str(f) for f in queued)}"
              " (searches meanwhile answer from what is read; docwhere status shows how far it got)")
    tab = "map" if args.map else "search" if args.search else "folders"
    scope = args.scope if not args.scope or args.scope.startswith("kind:") else str(Path(args.scope).resolve())
    asked = [{"text": args.query, "scope": scope}] if args.query else []  # opens on the search, searched
    if not manage.open_manager(path, tab, *asked):
        if sys.stderr is None:  # started from the Start menu, without a console: nothing printed is seen
            from docwhere import links
            from docwhere.window import title

            try:
                links.message_box("ウィンドウを開けませんでした。WebView2 ランタイムが入っていないか、インデックスのフォルダに"
                                  "ほかの人も書き込めるためです。くわしくは docwhere doctor で確かめられます。", title(path))
            except Exception:
                pass  # no desktop to show it on
        print("docwhere: the index window cannot open here (pywebview or WebView2 missing, or the index folder"
              " can be written by others); docwhere doctor tells which, docwhere status follows the reading",
              file=sys.stderr)
        return 0 if queued else 1
    print("opened the index window")
    return 0


def cmd_shortcut(args) -> int:
    from docwhere import appid

    if sys.platform != "win32":
        raise Refused("not_windows", "shortcuts are made on Windows only")
    if args.remove:
        gone = appid.remove_shortcuts(args.folder)
        print("removed: " + ", ".join(str(p) for p in gone) if gone else "no docwhere shortcut was there")
        return 0
    path = appid.create_shortcut(args.folder, args.name or appid.SHORTCUT_NAME, args.db)
    print(f"added: {path} (opens the search window)")
    return 0


def cmd_manage_window(args) -> int:
    from docwhere import manage

    index = Index(args.db)
    path = index.path
    index.close()
    manage.run(path, args.tab, *([{"text": args.query, "scope": args.scope}] if args.query else []))
    return 0


def cmd_clean(args) -> int:
    from docwhere.viewer import VIEW_PATTERN, prune

    everything = {"min_keep": 0, "max_keep": 0, "max_age": 0, "max_bytes": 0}
    index = Index(args.db)
    views, snaps, renditions = (index.path.with_name(n) for n in ("views", "snap", "renditions"))
    targets = ((views, VIEW_PATTERN), (views, "*.sig"), (snaps, "*.png"), (renditions, "*.pdf"), (renditions / "excerpts", "*.pdf"))
    freed = sum(prune(folder, pattern, **everything) for folder, pattern in targets)
    for leftover in (views / "index.html", views / "history.json"):
        leftover.unlink(missing_ok=True)
    print(f"removed saved views, snapshots and PDF exports ({freed / 1024 / 1024:.1f} MB)")
    return 0


def cmd_index(args) -> int:
    index = Index(args.db)
    if args.stop:
        print("background reading stopped (what it read is kept)" if background.stop(index)
              else "no background reading was running")
        return 0
    if not args.roots:
        raise Refused("usage", "give the folders to index")
    for root in args.roots:
        if args.rebuild:
            index.forget(root, keep_excludes=True)
        started = time.perf_counter()
        s = _sync(index, root, workers=args.workers, timeout=args.timeout)
        index.keep(root)
        print(
            f"{Path(root).resolve()}: {s.files} files, {s.updated - s.unchanged} extracted,"
            + (f" {s.unchanged} only re-dated (content unchanged, not read again)," if s.unchanged else "")
            + f" {s.removed} removed,"
            f" {s.failed} unreadable ({time.perf_counter() - started:.1f}s)"
        )
    return 0


def cmd_status(args) -> int:
    index = Index(args.db)
    background.expire(index)
    roots = index.roots()
    errors = index.errors() if args.errors else []
    reader = background.state(index)
    reading = None if reader is None else {
        "folder": reader.current, "read": reader.done, "files": reader.total, "queued": reader.queued,
        "about_seconds_left": None if reader.seconds_left() is None else round(reader.seconds_left()),
    }
    times = index.read_times()
    if args.json:
        # exists: false for a folder gone or a drive not connected, which a search passes over
        roots = [{**r, "exists": Path(r["path"]).is_dir()} for r in roots]
        print(json.dumps({"db": str(index.path), "roots": roots, "errors": errors, "background": reading,
                          "read_times": times}, ensure_ascii=False, separators=(",", ":")))
        return 0
    print(f"index: {index.path}")
    if reader is not None:
        where = f"{reader.current}: {reader.done}/{reader.total} files" if reader.current else "starting"
        if reader.current and reader.seconds_left() is not None and reader.done < reader.total:
            where += f", about {duration(reader.seconds_left())} left"
        print(f"reading in the background: {where}" + (f", then {len(reader.queued)} more folder(s)" if reader.queued else "")
              + " (docwhere index --stop to stop it)")
    stale = []
    for r in roots:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["synced_at"])) if r["synced_at"] else "-"
        note = ""
        if not Path(r["path"]).is_dir():
            note = "  ! folder no longer exists"
        elif r["synced_at"] and time.time() - r["synced_at"] > STALE_DAYS * 86400:
            note = f"  ! not searched for over {STALE_DAYS} days"
        if note:
            stale.append(r["path"])
        elif r["once_until"]:
            note = f"  (searched with --once: dropped after {_when(r['once_until'])})"
        partly = f" / {r['partly']} with pages not searchable" if r["partly"] else ""
        print(f"  {r['path']}  {r['files']} files / {r['chunks']} sections / {r['errors']} unreadable{partly}"
              f"  (synced {when}){note}")
        if r["excludes"]:
            print("    excluding: " + ", ".join(_described(e) for e in r["excludes"]))
    for path, error in errors:
        print(f"  ! {path}: {error}")
    if times:
        # where indexing spends its time on this PC, the slowest kind first
        print("reading time by kind: " + ", ".join(
            f"{ext or '(none)'} {t['files']} files {duration(t['seconds'])} (avg {t['average']:.2f}s)"
            for ext, t in list(times.items())[:6]
        ))
    if stale:
        # never removed automatically: the next search there would have to rebuild it
        print("\nto free their space: docwhere forget " + " ".join(f'"{p}"' for p in stale))
    return 0


def cmd_exclude(args) -> int:
    index = Index(args.db)
    root = Path(args.root).resolve()
    status = 0
    try:
        if args.remove or args.clear:
            if args.remove and not args.patterns:
                print("docwhere: --remove needs the patterns to stop excluding", file=sys.stderr)
                return 2
            removed, unknown = index.remove_excludes(root, None if args.clear else args.patterns)
            for p in unknown:
                print(f"{root}: was not excluding {p}", file=sys.stderr)
                status = 1
            if removed:
                print(f"{root}: no longer excluding {', '.join(removed)}; the next search or index reads their files")
        elif args.patterns:
            added, dropped = index.add_excludes(root, args.patterns)
            if added:
                print(f"{root}: now excluding {', '.join(added)} ({dropped} indexed files removed)")
    except ValueError as e:
        print(f"docwhere: {e}", file=sys.stderr)
        return 2
    rows = {r["path"]: r for r in index.roots()}
    own = rows[str(root)]["excludes"] if str(root) in rows else []
    print(f"{root}: excluding " + ", ".join(_described(e) for e in own) if own else f"{root}: nothing excluded here")
    for e in index.excludes_applying(root):
        if e["set_on"] != str(root):
            print(f"  also applies here: {e['pattern']} (set on {e['set_on']})")
    return status


def cmd_forget(args) -> int:
    index = Index(args.db)
    known = set(index.root_paths())
    for root in args.roots:
        path = str(Path(root).resolve())
        if path not in known:
            print(f"{path}: not indexed")
            continue
        excludes = index.excludes(Path(path))
        gone = index.forget(Path(path))
        stopped = f", and no longer excluding {', '.join(excludes)}" if excludes else ""
        if gone["kept_by"]:
            print(f"{path}: no longer listed on its own{stopped}; its files stay searchable as part of {gone['kept_by']}")
        else:
            print(f"{path}: index removed{stopped}")
        if inner := [p for p in gone["inside"] if p != path]:
            print("  also forgotten, being inside it: " + ", ".join(inner))
        known -= set(gone["inside"])
    index.db.execute("VACUUM")  # give the space back to the disk; deleting rows alone does not
    return 0


# ---- helpers ---------------------------------------------------------------------------


def _printed_page(index: Index, path: str, anchor: dict) -> int | None:
    """The number printed on a PDF hit's page, when it is not the page index (see folio)."""
    if "page" not in anchor or not path.lower().endswith(".pdf"):
        return None
    from docwhere.folio import offset_of, printed

    return printed(offset_of(path, index.path.with_name("folios.json")), anchor["page"])


def _write_whole(path: Path, text: str) -> None:
    """Write ``path`` in one step, so a command reading it at that moment (show N while another
    search ends) gets the old file or the new one, never half of one."""
    import os

    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _last_path(index: Index) -> Path:
    return index.path.with_name("last_search.json")


def _last_search(index: Index) -> dict:
    path = _last_path(index)
    if not path.exists():
        raise Refused("no_previous_search", "no previous search; run docwhere search first")
    return json.loads(path.read_text(encoding="utf-8"))


def _last_hit(index: Index, n: int) -> dict:
    hits = _last_search(index)["hits"]
    if not 1 <= n <= len(hits):
        raise Refused("no_such_hit", f"hit {n} does not exist (last search had {len(hits)})")
    return hits[n - 1]


def _write_view(
    index: Index, terms: list[str], hits: list[dict], context: int, options, open_it: bool, reading: dict | None = None
) -> str:
    """Save the page and open it: in the docwhere window (an interactive reader) unless the
    browser was chosen or the window cannot start. Returns the saved page's path.
    ``options``: the parsed --pages, --quote, --answer, --title and --browser. ``reading``: how
    much of the folders the search saw, so the page says when it was not everything."""
    from docwhere.viewer import build_html

    found: list = []
    out = show_page(
        index.path,
        lambda in_window: build_html(index, terms, hits, context, options.pages, options.quote, options.answer,
                                     options.title, cut_excerpts=not in_window, reading=reading,
                                     steps=getattr(options, "steps", None), found=found),
        options.title or " ".join(terms), options, open_it,
    )
    # on stderr, so stdout stays the page's path alone
    for kind in ("quote", "figure"):
        given = [(text, state) for k, text, state in found if k == kind]
        if given:
            # partly found: a section starts as the quote does, but does not go on as quoted
            labels = {"missing": "not found", "partly": "partly found (differs from the document after its start)"}
            missing = "".join(f"\n  {labels[state]}: {text}" for text, state in given if state != "found")
            print(f"{kind}s found: {sum(state == 'found' for _, state in given)}/{len(given)}{missing}", file=sys.stderr)
    return out


def _sync(index: Index, root: Path, **options) -> SyncStats:
    from docwhere.progress import Reporter

    stats = index.sync(root, progress=Reporter(f"indexing {root}"), **options)
    for path in stats.timed_out:
        print(f"gave up on (took too long, listed as unreadable): {path}", file=sys.stderr)
    _note_excluded(root, stats)
    return stats


def _note_excluded(root: Path, stats: SyncStats) -> None:
    if stats.excluded_by:
        folder, pattern = stats.excluded_by
        print(f"{Path(root).resolve()} is excluded by {pattern} set on {folder}, so nothing in it is searched"
              f' (to include it: docwhere exclude "{folder}" --remove "{pattern}")', file=sys.stderr)


def _described(exclude: dict) -> str:
    matched = exclude["matched"]
    return f"{exclude['pattern']} ({'not counted until this folder is indexed' if matched is None else f'{matched} left out'})"

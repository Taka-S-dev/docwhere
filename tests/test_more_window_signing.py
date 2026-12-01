"""Only pages docwhere signed get the reading script and the bridge; the window process keeps
its place on screen and takes later pages over its pipe."""

from __future__ import annotations

import sys
import time
import types
from pathlib import Path

import pytest

from docwhere import window
from docwhere.settings import load_settings, save_settings


def _page(folder: Path, name: str = "20260101-000000.html", text: str = "<p>食パンの焼き時間</p>") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    page = folder / name
    page.write_text(text, encoding="utf-8")
    return page


# ---- signatures -------------------------------------------------------------------------------


def test_a_signature_made_with_another_key_does_not_count(tmp_path):
    mine, theirs = tmp_path / "mine" / "index.db", tmp_path / "theirs" / "index.db"
    page = _page(tmp_path / "mine" / "views")
    window.sign_page(theirs, page)  # signed by someone holding another key file
    assert not window.page_signed(mine, page)
    window.sign_page(mine, page)
    assert window.page_signed(mine, page) and not window.page_signed(theirs, page)


def test_a_signature_copied_from_another_page_does_not_count(tmp_path):
    db = tmp_path / "index.db"
    good = _page(tmp_path / "views", "20260101-000000.html")
    evil = _page(tmp_path / "views", "20260102-000000.html", "<p>x</p><img src=x onerror=alert(1)>")
    window.sign_page(db, good)
    (evil.with_name(evil.name + ".sig")).write_bytes(good.with_name(good.name + ".sig").read_bytes())
    assert window.page_signed(db, good) and not window.page_signed(db, evil)


@pytest.mark.parametrize("signature", [b"", b"0" * 64, "署名".encode(), b"\xff\xfe\x00", b"zz" * 32])
def test_a_missing_or_garbled_signature_does_not_count(tmp_path, signature):
    db = tmp_path / "index.db"
    page = _page(tmp_path / "views")
    (page.with_name(page.name + ".sig")).write_bytes(signature)
    assert window.page_signed(db, page) is False


def test_a_signature_with_a_trailing_newline_still_counts(tmp_path):
    db = tmp_path / "index.db"
    page = _page(tmp_path / "views")
    window.sign_page(db, page)
    sig = page.with_name(page.name + ".sig")
    sig.write_text(sig.read_text(encoding="ascii") + "\r\n", encoding="ascii")
    assert window.page_signed(db, page)


def test_a_page_that_is_gone_is_not_signed(tmp_path):
    db = tmp_path / "index.db"
    page = _page(tmp_path / "views")
    window.sign_page(db, page)
    page.unlink()
    assert window.page_signed(db, page) is False


def test_a_single_changed_byte_breaks_the_signature(tmp_path):
    db = tmp_path / "index.db"
    page = _page(tmp_path / "views", text="<p>強力粉 250g</p>")
    window.sign_page(db, page)
    page.write_bytes(page.read_bytes().replace(b"250", b"350"))
    assert not window.page_signed(db, page)


def test_a_key_file_of_the_wrong_size_is_not_trusted(tmp_path):
    db = tmp_path / "index.db"
    (tmp_path / "window.key").write_bytes(b"short")
    with pytest.raises(PermissionError, match="not a docwhere key"):
        window.pipe_key(db)
    with pytest.raises(PermissionError):
        window.sign_page(db, _page(tmp_path / "views"))


def test_a_key_file_someone_else_owns_is_not_used(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    (tmp_path / "window.key").write_bytes(b"k" * window.KEY_BYTES)
    monkeypatch.setattr(window, "_owned_by_me", lambda path: False)
    with pytest.raises(PermissionError, match="another user"):
        window.pipe_key(db)
    page = _page(tmp_path / "views")
    assert window.page_signed(db, page) is False  # nor can it make a page pass as signed


def test_a_new_key_is_made_once_and_kept(tmp_path):
    db = tmp_path / "deep" / "folder" / "index.db"
    key = window.pipe_key(db)
    assert len(key) == window.KEY_BYTES and (tmp_path / "deep" / "folder" / "window.key").read_bytes() == key
    assert window.pipe_key(db) == key
    assert window.pipe_key(tmp_path / "other" / "index.db") != key


# ---- the window process -----------------------------------------------------------------------


class _Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self, *args):
        for handler in self.handlers:
            handler(*args)


class _Window:
    def __init__(self, title, url, js_api, **options):
        self.title, self.url, self.api, self.options = title, url, js_api, options
        self.scripts, self.loaded = [], []
        self.events = types.SimpleNamespace(**{name: _Event() for name in
                                               ("before_load", "loaded", "shown", "closing", "moved", "resized")})

    def get_current_url(self):
        return self.url

    def evaluate_js(self, script):
        self.scripts.append(script)

    def load_url(self, url):
        self.loaded.append(url)

    def navigate(self, url):
        """What a page load does: the page is distrusted, loaded, then checked."""
        self.events.before_load.fire()
        self.url = url
        self.events.loaded.fire()


@pytest.fixture
def webview(monkeypatch):
    """A stand-in for pywebview: no real window is opened. ``scenario(window)`` runs while the
    window would be showing."""
    made: dict = {"scenario": lambda w: None}

    def create_window(title, url=None, js_api=None, **options):
        made["window"] = _Window(title, url, js_api, **options)
        return made["window"]

    def start(**options):
        made["start"] = options
        made["scenario"](made["window"])

    fake = types.SimpleNamespace(create_window=create_window, start=start, FileDialog=types.SimpleNamespace(OPEN=0))
    monkeypatch.setitem(sys.modules, "webview", fake)
    monkeypatch.setattr(window, "setup_log", lambda db: None)  # no log file handler left behind
    monkeypatch.setattr(window, "bring_to_front", lambda pinned: None)
    monkeypatch.setattr(window, "announce", lambda how, pinned: made.setdefault("announced", []).append((how, pinned)))
    monkeypatch.setattr(window, "give_back", lambda previous, pinned: made.setdefault("given_back", []).append(previous))
    monkeypatch.setattr(window, "_foreground", lambda: 4242)
    monkeypatch.setattr(window, "usable_geometry", lambda geometry: geometry)
    return made


def _until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_the_reader_and_the_bridge_go_only_to_signed_pages_of_the_views_folder(tmp_path, webview):
    from docwhere.viewer import APP_JS

    db = tmp_path / "index.db"
    views = tmp_path / "views"
    signed = _page(views, "20260101-000000.html")
    window.sign_page(db, signed)
    tampered = _page(views, "20260102-000000.html")
    window.sign_page(db, tampered)
    tampered.write_text("<p>changed after signing</p>", encoding="utf-8")
    unsigned = _page(views, "20260103-000000.html")
    elsewhere = _page(tmp_path / "Downloads", "20260101-000000.html")
    window.sign_page(db, elsewhere)  # signed, but not where docwhere keeps its pages
    seen = []

    def scenario(w):
        assert w.url == signed.resolve().as_uri() and w.api._trusted is False  # nothing trusted before the check
        w.events.loaded.fire()
        seen.append(("first", w.api._trusted, len(w.scripts)))
        for name, page in (("tampered", tampered), ("unsigned", unsigned), ("elsewhere", elsewhere)):
            w.navigate(page.resolve().as_uri())
            seen.append((name, w.api._trusted, len(w.scripts)))
        w.navigate("https://example.com/20260101-000000.html")
        seen.append(("web", w.api._trusted, len(w.scripts)))
        w.navigate(signed.resolve().as_uri())
        seen.append(("back", w.api._trusted, len(w.scripts)))
        w.navigate("")
        seen.append(("blank", w.api._trusted, len(w.scripts)))
        w.events.closing.fire()

    webview["scenario"] = scenario
    window.run(db, signed)
    assert seen == [("first", True, 1), ("tampered", False, 1), ("unsigned", False, 1), ("elsewhere", False, 1),
                    ("web", False, 1), ("back", True, 2), ("blank", False, 2)]
    assert webview["window"].scripts == [APP_JS, APP_JS]


def test_an_untrusted_page_loaded_after_a_trusted_one_cannot_call_python(tmp_path, webview):
    db = tmp_path / "index.db"
    signed = _page(tmp_path / "views")
    window.sign_page(db, signed)
    unsigned = _page(tmp_path / "views", "20260102-000000.html")
    results = []

    def scenario(w):
        w.events.loaded.fire()
        results.append(w.api.zoom())
        w.navigate(unsigned.resolve().as_uri())
        with pytest.raises(PermissionError):
            w.api.save_settings({"title": "hijacked", "viewer": "browser"})
        results.append("refused")

    webview["scenario"] = scenario
    window.run(db, signed)
    assert results == [{"mode": "width", "scale": 1.0}, "refused"]
    assert window.mode(db) == "window" and window.title(db) == window.DEFAULT_TITLE


def test_the_window_opens_where_and_as_it_was_left(tmp_path, webview):
    db = tmp_path / "index.db"
    page = _page(tmp_path / "views")
    save_settings(db, title="製パン資料", pinned=True,
                  window={"width": 1000, "height": 700, "x": 120, "y": 80, "maximized": True})
    window.run(db, page)
    w = webview["window"]
    assert w.title == "製パン資料" and w.url == page.resolve().as_uri()
    assert {k: w.options[k] for k in ("width", "height", "x", "y", "maximized", "on_top")} == \
        {"width": 1000, "height": 700, "x": 120, "y": 80, "maximized": True, "on_top": True}
    assert w.api._pinned is True
    # no profile kept: private mode, with WebView2's files in one folder next to the index
    assert webview["start"]["private_mode"] is True and Path(webview["start"]["storage_path"]) == tmp_path / "webview"


def test_a_first_window_gets_the_default_size_and_no_position(tmp_path, webview):
    db = tmp_path / "index.db"
    window.run(db, _page(tmp_path / "views"))
    options = webview["window"].options
    assert (options["width"], options["height"]) == window.DEFAULT_SIZE
    assert options["x"] is None and options["y"] is None and options["maximized"] is False and options["on_top"] is False


def test_closing_the_window_saves_its_place(tmp_path, webview, monkeypatch):
    db = tmp_path / "index.db"
    monkeypatch.setattr(window, "own_window", lambda: 77)
    monkeypatch.setattr(window, "placement", lambda hwnd: {"width": 900, "height": 600, "x": 10, "y": 20, "maximized": False})
    webview["scenario"] = lambda w: w.events.closing.fire()
    window.run(db, _page(tmp_path / "views"))
    assert load_settings(db)["window"] == {"width": 900, "height": 600, "x": 10, "y": 20, "maximized": False}


def test_a_failure_saving_the_place_does_not_stop_the_window_closing(tmp_path, webview, monkeypatch):
    db = tmp_path / "index.db"

    def broken():
        raise OSError("no window")

    monkeypatch.setattr(window, "own_window", broken)
    webview["scenario"] = lambda w: w.events.closing.fire()
    window.run(db, _page(tmp_path / "views"))
    assert "window" not in load_settings(db)


def test_moving_the_window_saves_its_place_once_it_stays_put(tmp_path, webview, monkeypatch):
    db = tmp_path / "index.db"
    saved = []
    monkeypatch.setattr(window, "own_window", lambda: 77)
    monkeypatch.setattr(window, "placement", lambda hwnd: saved.append(hwnd) or {"width": 800, "height": 600})

    class QuickTimer:
        """Runs at once instead of after a second; a cancelled one never runs."""
        made: list = []

        def __init__(self, delay, action):
            self.action, self.cancelled, self.daemon = action, False, False
            QuickTimer.made.append(self)

        def cancel(self):
            self.cancelled = True

        def start(self):
            pass

    monkeypatch.setattr(window.threading, "Timer", QuickTimer)

    def scenario(w):
        w.events.moved.fire(10, 10)
        w.events.resized.fire(800, 600)
        w.events.moved.fire(20, 20)

    webview["scenario"] = scenario
    window.run(db, _page(tmp_path / "views"))
    assert [t.cancelled for t in QuickTimer.made] == [True, True, False]  # only the last move counts
    QuickTimer.made[-1].action()
    assert saved == [77] and load_settings(db)["window"] == {"width": 800, "height": 600}


def test_later_pages_reach_the_window_only_from_the_views_folder(tmp_path, webview):
    db = tmp_path / "index.db"
    views = tmp_path / "views"
    first = _page(views, "20260101-000000.html")
    later = _page(views, "20260102-000000.html")
    stranger = _page(tmp_path / "Downloads", "20260103-000000.html")
    script = _page(views, "20260104-000000.hta")
    answers = []

    def scenario(w):
        for target in (stranger, script, "C:/Windows/win.ini", later):
            answers.append(window.send(db, {"page": str(target)}))
        answers.append(window.send(db, {"ping": True}))
        assert _until(lambda: w.loaded)
        w.events.closing.fire()

    webview["scenario"] = scenario
    window.run(db, first)
    assert answers == [True] * 5  # every sender gets its answer at once
    assert webview["window"].loaded == [later.resolve().as_uri()]


def test_a_window_in_a_folder_others_can_write_to_is_not_started(tmp_path, webview, monkeypatch):
    monkeypatch.setattr(window, "private", lambda folder: False)
    window.run(tmp_path / "index.db", _page(tmp_path / "views"))
    assert "window" not in webview


def test_a_second_window_hands_its_page_to_the_first(tmp_path, webview, monkeypatch):
    sent = []

    def taken(*args, **kwargs):
        raise OSError("pipe busy")

    monkeypatch.setattr(window, "Listener", taken)
    monkeypatch.setattr(window, "send", lambda db, message, kind="": sent.append(message) or True)
    page = _page(tmp_path / "views")
    window.run(tmp_path / "index.db", page)
    assert "window" not in webview and sent == [{"page": str(page)}]


def test_show_hands_the_page_to_a_running_window_without_starting_another(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    sent = []
    monkeypatch.setattr(window, "allow_foreground", lambda: None)
    monkeypatch.setattr(window, "send", lambda db, message, kind="": sent.append(message) or True)
    monkeypatch.setattr(window.subprocess, "Popen", lambda *a, **k: pytest.fail("a second window was started"))
    assert window.show(db, tmp_path / "views" / "20260101-000000.html") is True
    assert sent == [{"page": str(tmp_path / "views" / "20260101-000000.html")}]


def test_show_starts_a_window_and_waits_until_it_answers(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    answers = iter([False, False, True])  # the page, then a ping before the window is up, then one after
    started = []
    monkeypatch.setattr(window, "allow_foreground", lambda: None)
    monkeypatch.setattr(window, "send", lambda db, message, kind="": next(answers))
    monkeypatch.setattr(window.time, "sleep", lambda s: None)
    monkeypatch.setattr(window.subprocess, "Popen", lambda command, **options: started.append((command, options)))
    page = tmp_path / "views" / "20260101-000000.html"
    assert window.show(db, page) is True
    command, options = started[0]
    assert command[1:] == ["-P", "-m", "docwhere", "--db", str(db), "window", str(page)]
    assert options["stdin"] == window.subprocess.DEVNULL and options["close_fds"] is True


def test_show_gives_up_when_the_window_never_answers(tmp_path, monkeypatch):
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(window, "allow_foreground", lambda: None)
    monkeypatch.setattr(window, "send", lambda db, message, kind="": False)
    monkeypatch.setattr(window.time, "sleep", lambda s: None)
    monkeypatch.setattr(window.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(window.subprocess, "Popen", lambda *a, **k: None)
    assert window.show(tmp_path / "index.db", tmp_path / "views" / "x.html") is False


# ---- placement on screen ----------------------------------------------------------------------


def test_a_maximized_window_is_saved_with_its_restored_size(monkeypatch):
    import win32con

    fake = types.SimpleNamespace(GetWindowPlacement=lambda hwnd: (0, win32con.SW_SHOWMAXIMIZED, None, None, (0, 0, 1280, 900)))
    monkeypatch.setitem(sys.modules, "win32gui", fake)
    monkeypatch.setattr(window, "_scale_of", lambda hwnd=None: 1.0)
    assert window.placement(5) == {"width": 1280, "height": 900, "x": 0, "y": 0, "maximized": True, "rect": [0, 0, 1280, 900]}


def test_a_saved_size_without_a_position_is_used_as_it_is(monkeypatch):
    import win32api

    monkeypatch.setattr(win32api, "MonitorFromPoint", lambda *a: pytest.fail("no position to check"))
    assert window.usable_geometry({"width": 800, "height": 600}) == {"width": 800, "height": 600}
    assert window.usable_geometry({}) == {}


def test_a_saved_position_that_cannot_be_checked_is_dropped(monkeypatch):
    import win32api

    def broken(*args):
        raise RuntimeError("no monitors")

    monkeypatch.setattr(win32api, "MonitorFromPoint", broken)
    assert window.usable_geometry({"width": 800, "height": 600, "x": 10, "y": 10}) == {"width": 800, "height": 600}
    assert window.usable_geometry({"width": 800, "x": "left", "y": 0}) == {"width": 800}


def test_the_display_scale_is_one_when_windows_cannot_say(monkeypatch):
    import ctypes

    monkeypatch.setattr(ctypes.windll.user32, "GetDpiForWindow", lambda hwnd: 0)
    assert window._scale_of(123) == 1.0
    monkeypatch.setattr(ctypes.windll.user32, "GetDpiForWindow", lambda hwnd: 144)
    assert window._scale_of(123) == 1.5


def test_raising_the_window_attaches_to_the_foreground_and_lets_go_after(monkeypatch):
    import win32gui
    import win32process

    calls = []
    monkeypatch.setattr(window, "own_window", lambda: 10)
    monkeypatch.setattr(window, "_set_topmost", lambda on: calls.append(("topmost", on)))
    monkeypatch.setattr(window.time, "sleep", lambda s: None)
    monkeypatch.setattr(win32gui, "IsIconic", lambda hwnd: False)
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: 20)
    monkeypatch.setattr(win32gui, "BringWindowToTop", lambda hwnd: calls.append(("top", hwnd)))

    def refuse(hwnd):
        raise OSError("refused")  # Windows may refuse the focus: the window stays on top regardless

    monkeypatch.setattr(win32gui, "SetForegroundWindow", refuse)
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda hwnd: (hwnd * 100, 1))
    monkeypatch.setattr(win32process, "AttachThreadInput", lambda a, b, on: calls.append(("attach", a, b, on)) or 1)
    window.bring_to_front(True)
    assert calls == [("topmost", True), ("topmost", True), ("attach", 1000, 2000, True), ("top", 10),
                     ("attach", 1000, 2000, False)]


def test_nothing_is_raised_when_the_window_cannot_be_found(monkeypatch):
    monkeypatch.setattr(window, "own_window", lambda: None)
    monkeypatch.setattr(window, "_set_topmost", lambda on: pytest.fail("no window to raise"))
    window.bring_to_front(False)


def test_the_own_window_is_the_first_visible_one_of_this_process(monkeypatch):
    import os

    import win32gui
    import win32process

    windows = {1: (False, os.getpid()), 2: (True, os.getpid() + 1), 3: (True, os.getpid()), 4: (True, os.getpid())}
    monkeypatch.setattr(win32gui, "EnumWindows", lambda visit, extra: [visit(h, extra) for h in windows])
    monkeypatch.setattr(win32gui, "IsWindowVisible", lambda hwnd: windows[hwnd][0])
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda hwnd: (0, windows[hwnd][1]))
    assert window.own_window() == 3
    windows.pop(3), windows.pop(4)
    assert window.own_window() is None


def test_keeping_on_top_and_the_title_are_posted_to_the_window_without_waiting(monkeypatch):
    import win32con
    import win32gui

    calls = []
    monkeypatch.setattr(window, "own_window", lambda: 9)
    monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args: calls.append(args))
    monkeypatch.setattr(win32gui, "SetWindowText", lambda hwnd, text: calls.append((hwnd, text)))
    window._set_topmost(True)
    window._set_topmost(False)
    window._set_window_title("製パン資料")
    assert calls[0][:2] == (9, win32con.HWND_TOPMOST) and calls[1][:2] == (9, win32con.HWND_NOTOPMOST)
    assert calls[0][-1] & win32con.SWP_ASYNCWINDOWPOS and calls[0][-1] & win32con.SWP_NOACTIVATE
    assert calls[2] == (9, "製パン資料")
    monkeypatch.setattr(window, "own_window", lambda: None)
    window._set_topmost(True)
    window._set_window_title("x")
    assert len(calls) == 3


def test_bridge_problems_go_to_a_small_log_next_to_the_index(tmp_path):
    import logging

    db = tmp_path / "index.db"
    before = list(window._log.handlers)
    try:
        window.setup_log(db)
        handler = window._log.handlers[-1]
        window._log.warning("save_zoom took 4.0s")
        handler.flush()
        assert handler.maxBytes == 200_000 and window._log.level == logging.INFO
        assert "save_zoom took 4.0s" in (tmp_path / "window.log").read_text(encoding="utf-8")
    finally:
        for extra in window._log.handlers[len(before):]:
            extra.close()
            window._log.removeHandler(extra)


# ---- a new answer, and the window's first showing ------------------------------------------------


def test_a_later_page_comes_up_as_the_setting_says_before_it_loads(tmp_path, webview):
    db = tmp_path / "index.db"
    views = tmp_path / "views"
    later = _page(views, "20260102-000000.html")
    save_settings(db, arrival="flash", pinned=True)
    seen = []

    def scenario(w):
        window.send(db, {"page": str(later)})
        assert _until(lambda: w.loaded)
        seen.append(list(webview["announced"]))
        w.events.closing.fire()

    webview["scenario"] = scenario
    window.run(db, _page(views))
    assert seen == [[("flash", True)]]


def test_a_slow_page_is_announced_on_the_page_showing(tmp_path, webview):
    db = tmp_path / "index.db"
    views = tmp_path / "views"
    first = _page(views)
    window.sign_page(db, first)

    def scenario(w):
        w.events.loaded.fire()
        window.send(db, {"notice": "Word を PDF にしています…（2 件中 1 件）</script>"})
        assert _until(lambda: len(w.scripts) == 2)
        w.events.closing.fire()

    webview["scenario"] = scenario
    window.run(db, first)
    w = webview["window"]
    said = w.scripts[1]
    assert said.startswith("(() => {") and '"Word を PDF にしています…（2 件中 1 件）</script>"' in said
    assert "textContent" in said and "innerHTML" not in said  # set as text, never as markup
    assert w.loaded == [] and webview["announced"] == [("show", False)]  # shown, but the page is still the old one


def test_the_first_window_hands_the_keys_back_and_goes_back_where_it_was(tmp_path, webview, monkeypatch):
    db = tmp_path / "index.db"
    saved = {"width": 1000, "height": 700, "x": 120, "y": 80, "maximized": True, "rect": [180, 120, 1680, 1170]}
    save_settings(db, window=saved)
    restored, flashed = [], []
    monkeypatch.setattr(window, "saved_rect", lambda geometry: tuple(geometry["rect"]) if geometry.get("rect") else None)
    monkeypatch.setattr(window, "restore_placement", lambda geometry: restored.append(geometry) or True)
    monkeypatch.setattr(window, "own_window", lambda: 77)
    monkeypatch.setattr(window, "flash", lambda hwnd, until_seen: flashed.append((hwnd, until_seen)))
    monkeypatch.setattr(window.time, "sleep", lambda s: None)
    webview["scenario"] = lambda w: w.events.shown.fire()
    window.run(db, _page(tmp_path / "views"))
    # made at its place but not maximized there: maximized once put back, on the monitor it was on
    assert webview["window"].options["maximized"] is False
    assert restored == [saved] and webview["given_back"] == [4242] and flashed == [(77, False)]


def test_with_focus_chosen_the_first_window_keeps_the_keys(tmp_path, webview, monkeypatch):
    db = tmp_path / "index.db"
    save_settings(db, arrival="focus", window={"width": 1000, "height": 700, "maximized": True})
    raised = []
    monkeypatch.setattr(window, "bring_to_front", lambda pinned: raised.append(pinned))
    webview["scenario"] = lambda w: w.events.shown.fire()
    window.run(db, _page(tmp_path / "views"))
    assert raised == [False] and "given_back" not in webview
    assert webview["window"].options["maximized"] is True  # saved by an older version: maximized as before


def test_no_notice_is_said_on_a_page_docwhere_did_not_sign(tmp_path, webview):
    db = tmp_path / "index.db"
    views = tmp_path / "views"
    later = _page(views, "20260102-000000.html")

    def scenario(w):
        w.events.loaded.fire()  # unsigned: not trusted
        window.send(db, {"notice": "Word を PDF にしています…"})
        window.send(db, {"page": str(later)})  # handled after the notice
        assert _until(lambda: w.loaded)
        w.events.closing.fire()

    webview["scenario"] = scenario
    window.run(db, _page(views))
    assert webview["window"].scripts == [] and webview["announced"] == [("show", False)]  # only the page came up

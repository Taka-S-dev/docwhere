"""The index window's own process, with pywebview and the pipe stood in for: the manager script
reaches only the signed page, a request to show a tab is followed only while that page shows,
the window keeps its place, and closing over unsaved map edits asks first."""

from __future__ import annotations

import json
import queue
import sys
import threading
from types import SimpleNamespace

import pytest

from docwhere import background, manage
from docwhere import window as viewer_window
from docwhere.settings import load_settings


class _Event:
    def __init__(self) -> None:
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self):
        return [h() for h in self.handlers]


class _Window:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.url = kwargs["url"]
        self.scripts: list[str] = []
        self.events = SimpleNamespace(before_load=_Event(), loaded=_Event(), shown=_Event(), closing=_Event())

    def get_current_url(self):
        return self.url

    def evaluate_js(self, script):
        self.scripts.append(script)


class _Conn:
    def __init__(self, data: bytes) -> None:
        self.data, self.sent, self.closed = data, [], False

    def recv_bytes(self, limit):
        return self.data

    def send_bytes(self, data):
        self.sent.append(data)

    def close(self):
        self.closed = True


class _Listener:
    """A pipe that hands over the connections put in ``waiting``, and fails once closed."""

    instances: list[_Listener] = []

    def __init__(self, address, family=None, authkey=None) -> None:
        self.address, self.waiting, self.closed = address, queue.Queue(), threading.Event()
        _Listener.instances.append(self)

    def accept(self):
        while not self.closed.is_set():
            try:
                return self.waiting.get(timeout=0.02)
            except queue.Empty:
                continue
        raise OSError("closed")

    def close(self):
        self.closed.set()


@pytest.fixture
def stage(tmp_path, monkeypatch):
    """Runs the window process with ``scenario(win, listener)`` in place of the GUI loop."""
    _Listener.instances.clear()
    made: list[_Window] = []
    started = {}
    raised = []

    def start(**options):
        started.update(options)
        started["scenario"](made[-1], _Listener.instances[-1])

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(
        create_window=lambda title, **k: made.append(_Window(title=title, **k)) or made[-1], start=start))
    monkeypatch.setattr(manage, "Listener", _Listener)
    monkeypatch.setattr(viewer_window, "setup_log", lambda db: None)
    monkeypatch.setattr(viewer_window, "usable_geometry", lambda geometry: geometry)
    monkeypatch.setattr(viewer_window, "fresh_storage", lambda db, name: tmp_path / name)
    monkeypatch.setattr(viewer_window, "bring_to_front", lambda pinned: raised.append(pinned))
    monkeypatch.setattr(viewer_window, "own_window", lambda: None)
    db = tmp_path / "db" / "index.db"
    db.parent.mkdir()

    def run(scenario, tab="folders"):
        started["scenario"] = scenario
        before = len(made)
        manage.run(db, tab)
        return made[-1] if len(made) > before else None

    return SimpleNamespace(db=db, run=run, started=started, raised=raised)


def _api(win) -> manage.ManageApi:
    return win.kwargs["js_api"]


def test_the_script_is_injected_only_into_the_signed_page_and_trust_ends_when_it_leaves(stage):
    seen = {}

    def scenario(win, listener):
        win.events.before_load.fire()
        win.events.loaded.fire()
        seen["trusted"], seen["scripts"] = _api(win)._trusted, list(win.scripts)
        win.events.before_load.fire()  # another page starts to load
        seen["after"] = _api(win)._trusted
        win.url = "https://example.com/manage.html"  # not the page docwhere wrote
        win.events.loaded.fire()
        seen["foreign"] = (_api(win)._trusted, len(win.scripts))

    stage.run(scenario)
    assert seen["trusted"] is True and seen["scripts"] == [manage.MANAGE_JS]
    assert seen["after"] is False and seen["foreign"] == (False, 1)
    assert stage.started["private_mode"] is True


def test_a_page_changed_after_it_was_signed_gets_no_script(stage):
    seen = {}

    def scenario(win, listener):
        page = manage.page_path(stage.db)
        page.write_text(page.read_text(encoding="utf-8") + "<!-- planted -->", encoding="utf-8")
        win.events.loaded.fire()
        seen["state"] = (_api(win)._trusted, win.scripts)

    stage.run(scenario)
    assert seen["state"] == (False, [])


def test_the_window_opens_on_the_tab_asked_for(stage):
    win = stage.run(lambda win, listener: None, tab="search")
    assert win.url.endswith("manage.html#search") and win.kwargs["title"].endswith(" - 検索")
    assert _api(win)._tab == "search"


def test_an_unknown_tab_opens_the_folders(stage):
    win = stage.run(lambda win, listener: None, tab="bogus")
    assert win.url.endswith("manage.html") and win.kwargs["title"].endswith(" - フォルダ")
    assert _api(win)._tab == "folders"


def test_a_request_to_show_a_tab_is_followed_only_while_the_signed_page_shows(stage):
    conns = []

    def deliver(listener, message):
        conn = _Conn(json.dumps(message).encode())
        conns.append(conn)
        listener.waiting.put(conn)
        deadline = threading.Event()
        for _ in range(250):  # handed over within the next moments
            if conn.closed and len(stage.raised) >= len(conns):
                return
            deadline.wait(0.02)

    seen = {}

    def scenario(win, listener):
        deliver(listener, {"show": True, "tab": "map"})  # not trusted yet: only raised
        seen["before"] = list(win.scripts)
        win.events.loaded.fire()
        deliver(listener, {"show": True, "tab": "search"})
        deliver(listener, {"show": True, "tab": "'); alert(1); ('"})  # not a tab: nothing run
        seen["after"] = list(win.scripts)

    stage.run(scenario)
    assert seen["before"] == []
    assert seen["after"] == [manage.MANAGE_JS, "window.__docwhereTab && window.__docwhereTab('search')"]
    assert all(c.sent == [b"ok"] and c.closed for c in conns)
    assert stage.raised == [False, False, False]


def test_a_garbled_request_is_answered_without_acting_on_it(stage):
    def scenario(win, listener):
        win.events.loaded.fire()
        conn = _Conn(b"\xff not json")
        listener.waiting.put(conn)
        for _ in range(250):
            if conn.closed and stage.raised:
                break
            threading.Event().wait(0.02)
        assert conn.closed and conn.sent == []

    win = stage.run(scenario)
    assert win.scripts == [manage.MANAGE_JS]


def test_closing_over_unsaved_map_edits_asks_and_no_keeps_the_window_open(stage, monkeypatch):
    answers = []
    monkeypatch.setattr(manage, "ask_discard", lambda hwnd: answers.pop(0))
    seen = {}

    def scenario(win, listener):
        _api(win)._map_unsaved = True  # as the page says through map_unsaved
        answers.extend([False, True])
        seen["no"] = win.events.closing.fire()
        seen["yes"] = win.events.closing.fire()

    stage.run(scenario)
    assert seen == {"no": [False], "yes": [None]}


def test_the_windows_place_is_kept_for_the_next_start(stage, monkeypatch):
    monkeypatch.setattr(viewer_window, "own_window", lambda: 4242)
    monkeypatch.setattr(viewer_window, "placement", lambda hwnd: {"x": 10, "y": 20, "width": 900, "height": 700, "maximized": False})
    stage.run(lambda win, listener: win.events.closing.fire())
    assert load_settings(stage.db)["manage_window"] == {"x": 10, "y": 20, "width": 900, "height": 700, "maximized": False}
    again = stage.run(lambda win, listener: None)
    assert {k: again.kwargs[k] for k in ("x", "y", "width", "height", "maximized")} == {
        "x": 10, "y": 20, "width": 900, "height": 700, "maximized": False}


def test_a_first_window_has_the_default_size_and_no_place(stage):
    win = stage.run(lambda win, listener: None)
    assert (win.kwargs["width"], win.kwargs["height"]) == manage.DEFAULT_SIZE
    assert win.kwargs["x"] is None and win.kwargs["y"] is None and win.kwargs["maximized"] is False


def test_a_second_window_hands_over_to_the_first_and_stops(stage, monkeypatch):
    sent = []

    def taken(*a, **k):
        raise OSError("pipe busy")

    monkeypatch.setattr(manage, "Listener", taken)
    monkeypatch.setattr(viewer_window, "send", lambda db, message, kind="": sent.append((message, kind)) or True)
    assert stage.run(lambda win, listener: pytest.fail("no window")) is None
    assert sent == [({"show": True}, "manage")]


def test_no_window_is_made_for_an_index_folder_others_can_write_to(stage, monkeypatch):
    monkeypatch.setattr(manage, "private", lambda folder: False)
    assert stage.run(lambda win, listener: pytest.fail("no window")) is None
    assert not manage.page_path(stage.db).exists()


# ---- starting the window from a command


def test_open_manager_hands_the_tab_to_a_running_window(tmp_path, monkeypatch):
    sent, spawned = [], []
    monkeypatch.setattr(viewer_window, "available", lambda: True)
    monkeypatch.setattr(viewer_window, "allow_foreground", lambda: None)
    monkeypatch.setattr(viewer_window, "send", lambda db, message, kind="": sent.append(message) or True)
    monkeypatch.setattr(background, "spawn_detached", spawned.append)
    assert manage.open_manager(tmp_path / "index.db", "map") is True
    assert sent == [{"show": True, "tab": "map"}] and spawned == []
    assert viewer_window.page_signed(tmp_path / "index.db", manage.page_path(tmp_path / "index.db"))


def test_open_manager_starts_the_window_and_waits_for_it_to_answer(tmp_path, monkeypatch):
    answers, spawned = [False, False, True], []
    monkeypatch.setattr(viewer_window, "available", lambda: True)
    monkeypatch.setattr(viewer_window, "allow_foreground", lambda: None)
    monkeypatch.setattr(viewer_window, "send", lambda db, message, kind="": answers.pop(0))
    monkeypatch.setattr(background, "spawn_detached", spawned.append)
    monkeypatch.setattr(manage.time, "sleep", lambda s: None)
    db = tmp_path / "index.db"
    assert manage.open_manager(db, "search") is True
    assert spawned == [["--db", str(db), "manage-window", "--tab", "search"]]


def test_open_manager_gives_up_when_the_window_never_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(viewer_window, "available", lambda: True)
    monkeypatch.setattr(viewer_window, "allow_foreground", lambda: None)
    monkeypatch.setattr(viewer_window, "send", lambda db, message, kind="": False)
    monkeypatch.setattr(background, "spawn_detached", lambda args: None)
    monkeypatch.setattr(manage, "START_TIMEOUT", 0.05)
    monkeypatch.setattr(manage.time, "sleep", lambda s: None)
    assert manage.open_manager(tmp_path / "index.db") is False


def test_open_manager_refuses_without_pywebview_or_in_a_shared_index_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(viewer_window, "send", lambda *a, **k: pytest.fail("nothing is sent"))
    monkeypatch.setattr(viewer_window, "available", lambda: False)
    assert manage.open_manager(tmp_path / "index.db") is False
    monkeypatch.setattr(viewer_window, "available", lambda: True)
    monkeypatch.setattr(manage, "private", lambda folder: False)
    assert manage.open_manager(tmp_path / "index.db") is False


def test_the_discard_question_defaults_to_keeping_the_edits(monkeypatch):
    import ctypes

    asked = []

    def box(hwnd, text, title, flags):
        asked.append((hwnd, text, flags))
        return 7  # IDNO

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(MessageBoxW=box)), raising=False)
    assert manage.ask_discard(None) is False
    hwnd, text, flags = asked[0]
    assert hwnd == 0 and "保存していない変更" in text and flags & 0x100  # the second button, "no", is the default
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(MessageBoxW=lambda *a: 6)), raising=False)
    assert manage.ask_discard(99) is True


# ---- a search asked for, and the zoom kept


def test_a_search_asked_for_at_start_runs_once_after_the_script(stage, monkeypatch):
    seen = {}

    def scenario(win, listener):
        win.events.loaded.fire()
        win.events.loaded.fire()  # the page shown again: the search is not asked again
        seen["scripts"] = list(win.scripts)

    started = stage.started
    started["scenario"] = scenario
    manage.run(stage.db, "search", {"text": "dough", "scope": ""})
    assert seen["scripts"] == [manage.MANAGE_JS, manage._search_script({"text": "dough", "scope": ""}), manage.MANAGE_JS]


def test_a_search_sent_to_a_running_window_is_run_there(stage):
    seen = {}

    def scenario(win, listener):
        win.events.loaded.fire()
        conn = _Conn(json.dumps({"show": True, "tab": "search", "search": {"text": "proof", "scope": "kind:x"}}).encode())
        listener.waiting.put(conn)
        for _ in range(250):
            if conn.closed and stage.raised:
                break
            threading.Event().wait(0.02)
        seen["scripts"] = list(win.scripts)

    stage.run(scenario)
    assert seen["scripts"] == [manage.MANAGE_JS, manage._search_script({"text": "proof", "scope": "kind:x"})]


def test_the_zoom_left_is_put_back_and_every_change_is_kept(stage, monkeypatch):
    from docwhere.settings import save_settings

    class Control:
        def __init__(self):
            self.ZoomFactor, self.ZoomFactorChanged = 1.0, _Event()

    control = Control()
    monkeypatch.setattr(manage, "_on_ui", lambda form, run: run())
    save_settings(stage.db, manage_zoom=1.25)
    seen = {}

    def scenario(win, listener):
        win.native = SimpleNamespace(webview=control)
        win.events.loaded.fire()
        win.events.loaded.fire()  # hooked once
        seen["zoom"], seen["hooks"] = control.ZoomFactor, len(control.ZoomFactorChanged.handlers)
        control.ZoomFactor = 1.75  # Ctrl+wheel
        control.ZoomFactorChanged.handlers[0](control, None)

    stage.run(scenario)
    assert seen == {"zoom": 1.25, "hooks": 1}
    assert load_settings(stage.db)["manage_zoom"] == 1.75

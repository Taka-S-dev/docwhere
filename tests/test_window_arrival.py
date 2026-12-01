"""How the reading window shows a new answer without taking the keys from where the user types,
and how it comes back where it was left on any monitor."""

from __future__ import annotations

import ctypes
import sys
import types

import pytest
import win32con
import win32gui

from docwhere import window


@pytest.fixture
def screen(monkeypatch):
    """A stand-in for the Win32 calls: records what was asked of the window (10), which is not
    the foreground one (20) unless a test says so."""
    calls = []
    state = {"foreground": 20, "iconic": False}
    monkeypatch.setattr(window, "own_window", lambda: 10)
    monkeypatch.setattr(window, "_set_topmost", lambda on: calls.append(("topmost", on)))
    monkeypatch.setattr(window.time, "sleep", lambda s: None)
    monkeypatch.setattr(window, "bring_to_front", lambda pinned: calls.append(("focus", pinned)))
    monkeypatch.setattr(win32gui, "IsIconic", lambda hwnd: state["iconic"])
    monkeypatch.setattr(win32gui, "IsWindow", lambda hwnd: hwnd in (10, 20, 30))
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: state["foreground"])
    monkeypatch.setattr(win32gui, "SetForegroundWindow", lambda hwnd: calls.append(("foreground", hwnd)))
    monkeypatch.setattr(win32gui, "FlashWindowEx", lambda hwnd, flags, count, timeout: calls.append(("flash", hwnd, flags, count)))
    monkeypatch.setattr(ctypes.windll.user32, "ShowWindowAsync", lambda hwnd, how: calls.append(("show", hwnd, how)))
    return types.SimpleNamespace(calls=calls, state=state)


def test_a_new_answer_comes_up_over_the_others_without_taking_the_keys(screen):
    window.announce("show", False)
    assert screen.calls == [("topmost", True), ("topmost", False), ("flash", 10, win32con.FLASHW_TRAY, window.FLASHES)]
    assert not any(c[0] in ("foreground", "focus") for c in screen.calls)


def test_a_minimized_window_is_shown_again_without_being_activated(screen):
    screen.state["iconic"] = True
    window.announce("show", True)
    assert screen.calls[0] == ("show", 10, win32con.SW_SHOWNOACTIVATE)  # maximized again if it was
    assert screen.calls[1:3] == [("topmost", True), ("topmost", True)]  # a pinned window stays pinned


def test_flashing_only_leaves_the_window_where_it_is_until_it_is_switched_to(screen):
    screen.state["iconic"] = True
    window.announce("flash", False)
    assert screen.calls == [("flash", 10, win32con.FLASHW_ALL | win32con.FLASHW_TIMERNOFG, 0)]


def test_focus_raises_and_activates_as_before(screen):
    window.announce("focus", True)
    assert screen.calls == [("focus", True)]


def test_a_window_already_in_front_does_not_blink(screen):
    screen.state["foreground"] = 10
    window.announce("show", False)
    assert not any(c[0] == "flash" for c in screen.calls)


def test_nothing_is_done_without_a_window(screen, monkeypatch):
    monkeypatch.setattr(window, "own_window", lambda: None)
    window.announce("show", False)
    window.announce("flash", False)
    window.give_back(20, False)
    assert screen.calls == []


def test_a_window_opened_for_the_first_answer_hands_the_keys_back(screen):
    screen.state["foreground"] = 10  # a new window is activated as it is shown
    window.give_back(20, False)
    assert screen.calls == [("foreground", 20), ("topmost", True), ("topmost", False)]  # and stays in view


@pytest.mark.parametrize("previous, foreground", [(0, 10), (10, 10), (99, 10), (20, 30)])
def test_the_keys_are_handed_back_only_from_this_window_to_one_still_there(screen, previous, foreground):
    screen.state["foreground"] = foreground  # 30: the user has already moved on to another window
    window.give_back(previous, False)
    assert screen.calls == []


def test_handing_the_keys_back_may_be_refused(screen, monkeypatch):
    def refuse(hwnd):
        raise OSError("refused")

    screen.state["foreground"] = 10
    monkeypatch.setattr(win32gui, "SetForegroundWindow", refuse)
    window.give_back(20, False)
    assert screen.calls == []


# ---- placement on screen ----------------------------------------------------------------------


def _placed(monkeypatch, flags, show, rect=(100, 50, 1100, 850)):
    fake = types.SimpleNamespace(GetWindowPlacement=lambda hwnd: (flags, show, (-1, -1), (-1, -1), rect))
    monkeypatch.setitem(sys.modules, "win32gui", fake)
    monkeypatch.setattr(window, "_scale_of", lambda hwnd=None: 1.0)
    return window.placement(1)


def test_a_window_closed_while_minimized_remembers_it_was_maximized(monkeypatch):
    assert _placed(monkeypatch, win32con.WPF_RESTORETOMAXIMIZED, win32con.SW_SHOWMINIMIZED)["maximized"] is True
    assert _placed(monkeypatch, 0, win32con.SW_SHOWMINIMIZED)["maximized"] is False
    assert _placed(monkeypatch, win32con.WPF_RESTORETOMAXIMIZED, win32con.SW_SHOWNORMAL)["maximized"] is False
    assert _placed(monkeypatch, 0, win32con.SW_SHOWMAXIMIZED)["maximized"] is True


def test_the_saved_rectangle_is_used_only_on_a_connected_monitor(monkeypatch):
    import win32api

    asked = []
    monkeypatch.setattr(win32api, "MonitorFromPoint", lambda point, flags: asked.append(point) or 1)
    assert window.saved_rect({"rect": [-1900, 10, -700, 900]}) == (-1900, 10, -700, 900)  # a monitor on the left
    assert asked == [(-1860, 25)]  # inside the title bar
    for bad in ({}, {"rect": [0, 0, 50, 50]}, {"rect": [0, 0, 1000]}, {"rect": [0.5, 0, 1000, 800]},
                {"rect": "0,0,1000,800"}, {"rect": [True, 0, 1000, 800]}):
        assert window.saved_rect(bad) is None
    monkeypatch.setattr(win32api, "MonitorFromPoint", lambda point, flags: None)  # unplugged since
    assert window.saved_rect({"rect": [3000, 0, 4000, 800]}) is None


def test_the_window_is_put_back_in_the_pixels_windows_gave(monkeypatch):
    import win32api

    placed = []
    monkeypatch.setattr(win32api, "MonitorFromPoint", lambda point, flags: 1)
    monkeypatch.setattr(window, "own_window", lambda: 10)
    monkeypatch.setattr(win32gui, "SetWindowPlacement", lambda hwnd, values: placed.append((hwnd, values)))
    assert window.restore_placement({"rect": [10, 20, 1010, 820], "maximized": True}) is True
    assert window.restore_placement({"rect": [10, 20, 1010, 820], "maximized": False}) is True
    assert placed == [(10, (0, win32con.SW_SHOWMAXIMIZED, (-1, -1), (-1, -1), (10, 20, 1010, 820))),
                      (10, (0, win32con.SW_SHOWNOACTIVATE, (-1, -1), (-1, -1), (10, 20, 1010, 820)))]
    assert window.restore_placement({"width": 900}) is False  # saved by an older version: as before

    def refuse(hwnd, values):
        raise OSError("refused")

    monkeypatch.setattr(win32gui, "SetWindowPlacement", refuse)
    assert window.restore_placement({"rect": [10, 20, 1010, 820]}) is False


def test_notices_reach_only_a_window_already_running(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(window, "send", lambda db, message, kind="": sent.append(message) or False)
    assert window.notify(tmp_path / "index.db", "Word を PDF にしています…" + "x" * 1000) is False
    assert sent == [{"notice": ("Word を PDF にしています…" + "x" * 1000)[:window.MAX_NOTICE]}]


# ---- what the scripts do with it ----------------------------------------------------------------


def test_both_settings_dialogs_offer_every_way_a_new_answer_arrives_and_save_it():
    import re

    from docwhere.manage import BODY, MANAGE_JS
    from docwhere.viewer import APP_JS

    for form, script in ((APP_JS, APP_JS), (BODY, MANAGE_JS)):
        assert re.findall(r'name="arrival" value="(\w+)"', form) == list(window.ARRIVAL_MODES)
        assert "新しい回答が届いたとき" in form and "前に出す（入力は奪わない）" in form
        assert 'arrival: ' in script and 'input[name=arrival]:checked' in script


def test_keys_pressed_as_a_page_arrives_do_nothing_for_a_moment():
    from docwhere.viewer import APP_JS

    keys = APP_JS[APP_JS.index('document.addEventListener("keydown", (event) => {\n    const typing'):]
    guard = keys.index("Date.now() - loadedAt < 1000")
    assert guard < keys.index('event.key === "n"') and guard < keys.index('event.key === "Backspace"')
    assert '["n", "p", "c", "0", "Backspace"]' in keys[guard:guard + 120]

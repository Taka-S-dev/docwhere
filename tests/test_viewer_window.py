"""What the reading window adds to a page: moving between questions, coming back to where a page
was read, and its place on screen."""

from __future__ import annotations

import json

from docwhere import window


def _history(views, *names):
    views.mkdir(parents=True, exist_ok=True)
    for name in names:
        (views / name).write_text("<p>x</p>", encoding="utf-8")
    entries = [{"file": n, "title": f"q{i}", "answer": "", "when": ""} for i, n in enumerate(names)]  # newest first
    (views / "history.json").write_text(json.dumps(entries), encoding="utf-8")


def test_the_questions_before_and_after_a_page_come_from_the_history(tmp_path):
    views = tmp_path / "views"
    _history(views, "20260103-000000.html", "20260102-000000.html", "20260101-000000.html")
    older, newer = window.history_neighbours(views, "20260102-000000.html")
    assert older["file"] == "20260101-000000.html" and newer["file"] == "20260103-000000.html"
    assert window.history_neighbours(views, "20260103-000000.html")[1] is None  # the newest has none after it
    assert window.history_neighbours(views, "20260101-000000.html")[0] is None
    # a page that is not listed (written with --no-open) comes after the newest question
    assert window.history_neighbours(views, "20260104-000000.html") == ({"file": "20260103-000000.html", "title": "q0"}, None)


def test_the_history_cannot_send_the_window_elsewhere(tmp_path):
    views = tmp_path / "views"
    views.mkdir()
    (views / "20260101-000000.html").write_text("x", encoding="utf-8")
    entries = [{"file": "../../evil.html", "title": "x"}, {"file": "20260101-000000.html", "title": "ok"},
               {"file": "https://example.com/a.html", "title": "y"}]
    (views / "history.json").write_text(json.dumps(entries), encoding="utf-8")
    assert window.history_neighbours(views, "20260102-000000.html") == ({"file": "20260101-000000.html", "title": "ok"}, None)


def test_a_page_comes_back_where_it_was_left(tmp_path):
    api = window.Api(tmp_path / "index.db")
    api._trusted = True
    api.remember_scroll("20260101-000000.html", 1234.5)
    api.remember_scroll("../x.html", 9)  # not a page of the history: ignored
    assert api.questions("20260101-000000.html")["scroll"] == 1234.5
    assert "../x.html" not in api._scroll


def test_the_window_is_saved_in_the_pixels_it_is_opened_in(monkeypatch):
    import types

    fake = types.SimpleNamespace(GetWindowPlacement=lambda hwnd: (0, 1, None, None, (150, 300, 1650, 1500)))
    monkeypatch.setitem(__import__("sys").modules, "win32gui", fake)
    monkeypatch.setattr(window, "_scale_of", lambda hwnd=None: 1.5)
    # physical pixels at 150% back to the logical ones pywebview scales up again
    assert window.placement(1) == {"width": 1000, "height": 800, "x": 100, "y": 200, "maximized": False,
                                   "rect": [150, 300, 1650, 1500]}  # and as Windows gave them, to give back


def test_long_quotes_reach_the_page_renderer_whole():
    quote = "あ" * 1500
    assert window._texts([quote]) == [quote]

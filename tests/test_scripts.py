"""The windows' scripts against the Python they talk to.

The search window and the reading view run scripts embedded as Python strings. A script that
calls a bridge method that was renamed, or looks up an element that is no longer on the page,
fails only when a person presses that button, so these checks read the scripts as text.
"""

from __future__ import annotations

import inspect
import re
import shutil
import subprocess

import pytest

from docwhere import manage, viewer, window

API_CALL = re.compile(r"\bapi\.([A-Za-z_]\w*)\(")
ID_LOOKUP = re.compile(r"""\$\(\s*["']#([\w-]+)["']\s*\)|getElementById\(\s*["']([\w-]+)["']\s*\)""")


def _calls(script: str) -> set[str]:
    return set(API_CALL.findall(script))


BRIDGE_CODE = window.bridge_method(lambda self: None).__code__


def _bridged(cls) -> set[str]:
    return {name for name, value in vars(cls).items() if getattr(value, "__code__", None) is BRIDGE_CODE}


def test_patterns_find_what_they_are_meant_to():
    assert _calls('x = api.search({a: 1}); api.open_file(n).then(f)') == {"search", "open_file"}
    found = {a or b for a, b in ID_LOOKUP.findall('$("#conds") document.getElementById("toast")')}
    assert found == {"conds", "toast"}


def test_every_call_of_the_search_window_script_is_a_bridge_method():
    calls = _calls(manage.MANAGE_JS)
    assert len(calls) > 30  # the pattern still finds the calls
    missing = calls - _bridged(manage.ManageApi)
    assert not missing, f"the search window calls bridge methods that do not exist: {sorted(missing)}"


def test_every_call_of_the_reading_view_script_is_a_bridge_method():
    calls = _calls(viewer.APP_JS)
    assert len(calls) > 5
    missing = calls - _bridged(window.Api)
    assert not missing, f"the reading view calls bridge methods that do not exist: {sorted(missing)}"


def test_bridge_methods_refuse_a_page_docwhere_did_not_sign():
    for cls in (manage.ManageApi, window.Api):
        for name in _bridged(cls):
            method = getattr(cls, name)

            class Untrusted:
                _trusted = False

            with pytest.raises(PermissionError):
                method(Untrusted())


def test_every_element_the_search_window_script_looks_up_is_on_its_page():
    ids = {a or b for a, b in ID_LOOKUP.findall(manage.MANAGE_JS)}
    assert len(ids) > 20
    # the window puts BODY into the reading view's page; elements the script makes name their id as a string
    page = viewer.PAGE_TEMPLATE + manage.BODY
    missing = sorted(i for i in ids if f'id="{i}"' not in page and f'"{i}"' not in manage.MANAGE_JS)
    assert not missing, f"the search window looks up elements that are not on its page: {missing}"


def test_every_element_the_reading_view_script_looks_up_is_on_its_page():
    ids = {a or b for a, b in ID_LOOKUP.findall(viewer.APP_JS)}
    page = inspect.getsource(viewer)  # the page is put together in Python around the template
    missing = sorted(i for i in ids if f'id="{i}"' not in page and f'"{i}"' not in viewer.APP_JS)
    assert not missing, f"the reading view looks up elements that are not on its page: {missing}"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("name, script", [("manage", manage.MANAGE_JS), ("viewer", viewer.APP_JS)])
def test_scripts_parse(tmp_path, name, script):
    path = tmp_path / f"{name}.js"
    path.write_text(script, encoding="utf-8")
    done = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr

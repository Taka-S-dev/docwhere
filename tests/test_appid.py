"""The Start-menu shortcut to the search window, its icon and the taskbar id."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from docwhere import appid
from docwhere.cli import main

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="shortcuts are Windows'")


def test_the_icon_is_shipped_beside_the_code():
    data = appid.ICON.read_bytes()
    assert data[:4] == b"\x00\x00\x01\x00" and int.from_bytes(data[4:6], "little") >= 4  # an .ico with several sizes


def test_the_shortcut_runs_this_python_without_a_console_or_the_start_folder(tmp_path):
    target, arguments = appid.command()
    assert Path(target).name.lower() in ("pythonw.exe", Path(sys.executable).name.lower())
    assert arguments == ["-P", "-m", "docwhere", "manage", "--search"]
    assert appid.command(tmp_path / "index.db")[1][3:5] == ["--db", str((tmp_path / "index.db").resolve())]


def test_identify_never_fails(monkeypatch):
    appid.identify()


@windows_only
def test_a_shortcut_is_made_found_by_its_id_and_removed(tmp_path, capsys):
    folder = tmp_path / "Programs"
    (folder).mkdir()
    (folder / "ほか.lnk").write_bytes(b"not a shortcut")  # another program's, or a broken one: left alone
    assert main(["shortcut", "--folder", str(folder)]) == 0
    made = folder / f"{appid.SHORTCUT_NAME}.lnk"
    assert made.is_file() and str(made) in capsys.readouterr().out

    import pythoncom
    from win32com.shell import shell

    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
    link.QueryInterface(pythoncom.IID_IPersistFile).Load(str(made), 0)
    assert link.GetArguments() == "-P -m docwhere manage --search"
    assert link.GetIconLocation()[0] == str(appid.ICON)

    assert main(["shortcut", "--folder", str(folder), "--name", "検索"]) == 0
    assert sorted(p.name for p in appid.shortcuts(folder)) == sorted([made.name, "検索.lnk"])
    assert main(["shortcut", "--folder", str(folder), "--remove"]) == 0
    assert [p.name for p in folder.iterdir()] == ["ほか.lnk"]
    capsys.readouterr()
    assert main(["shortcut", "--folder", str(folder), "--remove"]) == 0
    assert capsys.readouterr().out.strip() == "no docwhere shortcut was there"


def test_the_start_menu_is_this_users(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert appid.start_menu() == tmp_path / "Microsoft" / "Windows" / "Start Menu" / "Programs"

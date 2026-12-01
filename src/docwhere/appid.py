"""docwhere's own place on the desktop: a Start-menu shortcut to the search window, its icon, and
the id that makes Windows show docwhere's windows as one app on the taskbar (not as Python).

The shortcut and the windows carry the same AppUserModelID, so a window opened from it groups
under its icon, and pinning a window pins the shortcut."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_ID = "docwhere.search"
ICON = Path(__file__).with_name("docwhere.ico")
SHORTCUT_NAME = "資料を探す (docwhere)"
SHORTCUT_ARGUMENTS = ["manage", "--search"]


def identify() -> None:
    """Show this process's windows as docwhere on the taskbar. Called before a window opens;
    does nothing off Windows or when the call is not there."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (AttributeError, OSError):
        pass


def start_menu() -> Path:
    """This user's Start-menu programs folder (no administrator needed)."""
    return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def command(db: Path | None = None) -> tuple[str, list[str]]:
    """The program and arguments the shortcut runs: this Python without a console window,
    not taking modules from the folder it starts in (as the link handler does)."""
    exe = Path(sys.executable)
    quiet = exe.with_name("pythonw.exe")
    arguments = ["-P", "-m", "docwhere"]
    if db is not None:
        arguments += ["--db", str(Path(db).resolve())]
    return str(quiet if quiet.is_file() else exe), [*arguments, *SHORTCUT_ARGUMENTS]


def create_shortcut(folder: Path | None = None, name: str = SHORTCUT_NAME, db: Path | None = None) -> Path:
    """Write ``<folder>\\<name>.lnk`` (the Start menu by default), replacing one of the same name."""
    import subprocess

    import pythoncom
    from win32com.propsys import propsys, pscon
    from win32com.shell import shell

    folder = Path(folder) if folder else start_menu()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.lnk"
    target, arguments = command(db)
    pythoncom.CoInitialize()
    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
    link.SetPath(target)
    link.SetArguments(subprocess.list2cmdline(arguments))
    link.SetWorkingDirectory(str(Path.home()))
    link.SetDescription("PDF・Word・Excel・PowerPoint の資料を探す")
    if ICON.is_file():
        link.SetIconLocation(str(ICON), 0)
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(APP_ID, pythoncom.VT_LPWSTR))
    store.Commit()
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(path), 0)
    return path


def shortcuts(folder: Path | None = None) -> list[Path]:
    """The shortcuts in ``folder`` (the Start menu by default) that carry docwhere's id, whatever
    they were named."""
    import pythoncom
    from win32com.propsys import propsys, pscon
    from win32com.shell import shell

    folder = Path(folder) if folder else start_menu()
    if not folder.is_dir():
        return []
    pythoncom.CoInitialize()
    found = []
    for path in folder.glob("*.lnk"):
        link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
        try:
            link.QueryInterface(pythoncom.IID_IPersistFile).Load(str(path), 0)
            value = link.QueryInterface(propsys.IID_IPropertyStore).GetValue(pscon.PKEY_AppUserModel_ID).GetValue()
        except pythoncom.com_error:
            continue
        if value == APP_ID:
            found.append(path)
    return found


def remove_shortcuts(folder: Path | None = None) -> list[Path]:
    """Delete docwhere's shortcuts from ``folder``; the ones deleted."""
    gone = shortcuts(folder)
    for path in gone:
        path.unlink(missing_ok=True)
    return gone

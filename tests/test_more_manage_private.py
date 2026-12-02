"""Whether an index folder outside the user's profile counts as the user's own: the settings,
the window's key and its pages are trusted only there. Each folder's rights are set here
explicitly, so the answer does not depend on the machine the tests run on."""

from __future__ import annotations

import sys

import pytest

from docwhere import settings

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows access control lists")


@pytest.fixture
def outside(tmp_path, monkeypatch):
    """A fresh folder, judged as one outside the user's profile."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile-elsewhere"))
    folder = tmp_path / "共有 索引"
    folder.mkdir()
    return folder


def _me():
    import win32api
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    return win32security.GetTokenInformation(token, win32security.TokenUser)[0]


def _set_rights(folder, grants) -> None:
    """Give ``folder`` exactly ``grants`` [(sid, mask)], nothing inherited."""
    import win32security

    dacl = win32security.ACL()
    for sid, mask in grants:
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, mask, sid)
    win32security.SetNamedSecurityInfo(
        str(folder), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, dacl, None)


def _sid(text):
    import win32security

    return win32security.ConvertStringSidToSid(text)


def test_a_folder_only_the_user_system_and_administrators_may_write_to_is_private(outside):
    import ntsecuritycon as nc

    _set_rights(outside, [(_me(), nc.FILE_ALL_ACCESS), (_sid("S-1-5-18"), nc.FILE_ALL_ACCESS),
                          (_sid("S-1-5-32-544"), nc.FILE_ALL_ACCESS)])
    assert settings.private(outside) is True


def test_others_may_read_a_private_folder(outside):
    import ntsecuritycon as nc

    _set_rights(outside, [(_me(), nc.FILE_ALL_ACCESS), (_sid("S-1-5-32-545"), nc.FILE_GENERIC_READ)])  # Users
    assert settings.private(outside) is True


def test_a_folder_everyone_may_write_to_is_not_private_and_no_settings_are_read_there(outside, monkeypatch):
    import ntsecuritycon as nc

    db = outside / "index.db"
    settings.settings_path(db).write_text('{"pdf_app": {"command": ["planted.exe"]}}', encoding="utf-8")
    _set_rights(outside, [(_me(), nc.FILE_ALL_ACCESS), (_sid("S-1-1-0"), nc.FILE_APPEND_DATA)])  # Everyone may add
    assert settings.private(outside) is False
    assert settings.load_settings(db) == {}
    with pytest.raises(PermissionError, match="ほかの人も書き込める"):
        settings.save_settings(db, title="x")


def test_a_folder_with_no_access_list_at_all_is_not_private(outside):
    import win32security

    win32security.SetNamedSecurityInfo(
        str(outside), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, None, None)  # a NULL DACL: everyone may do everything
    assert settings.private(outside) is False


def test_the_same_folder_inside_the_profile_is_trusted_as_the_users_own(outside, monkeypatch):
    import ntsecuritycon as nc

    _set_rights(outside, [(_me(), nc.FILE_ALL_ACCESS), (_sid("S-1-1-0"), nc.FILE_ALL_ACCESS)])
    assert settings.private(outside) is False
    monkeypatch.setenv("USERPROFILE", str(outside.parent))
    assert settings.private(outside) is True  # granted by the machine's owner, in a per-user folder

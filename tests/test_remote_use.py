"""Remote use (user_docs/doc_18_remote_use.md): X forwarding warning, dialog
environment without a D-Bus session, built-in file dialog fallback."""

import os
import subprocess
from unittest.mock import patch

import pytest

from vvv.cli import x_forwarding_warning
from vvv.ui import file_dialog as fd


# --- X forwarding warning -------------------------------------------------


@pytest.mark.parametrize(
    "display, expected",
    [
        ("localhost:10.0", True),
        ("myhost:11", True),
        (":0", False),
        (":123", False),  # Xvfb
        ("unix:0", False),
        ("", False),
    ],
)
def test_x_forwarding_warning_display(display, expected):
    env = {"SSH_CONNECTION": "1.2.3.4 5 6.7.8.9 22", "DISPLAY": display}
    msg = x_forwarding_warning(env, "linux")
    assert (msg is not None) == expected
    if expected:
        assert display in msg and "doc_18_remote_use.md" in msg


def test_x_forwarding_warning_needs_ssh_and_linux():
    assert x_forwarding_warning({"DISPLAY": "localhost:10.0"}, "linux") is None
    env = {"SSH_CLIENT": "1.2.3.4 5 22", "DISPLAY": "localhost:10.0"}
    assert x_forwarding_warning(env, "linux") is not None
    assert x_forwarding_warning(env, "darwin") is None


# --- Dialog environment ---------------------------------------------------


def test_dialog_env_without_session_bus():
    env = fd._dialog_env({"PATH": "/usr/bin"})
    assert env["NO_AT_BRIDGE"] == "1"
    assert env["GTK_A11Y"] == "none"
    assert env["PATH"] == "/usr/bin"
    # A value set by the user is kept
    assert fd._dialog_env({"NO_AT_BRIDGE": "0"})["NO_AT_BRIDGE"] == "0"


def test_dialog_env_with_session_bus():
    assert fd._dialog_env({"DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"}) is None


def test_dialog_process_gets_the_env_on_linux():
    done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    with patch.object(fd.sys, "platform", "linux"), patch.dict(
        os.environ, {}, clear=False
    ), patch.object(fd.subprocess, "run", return_value=done) as run, patch.object(
        fd.threading, "main_thread", return_value=object()
    ):
        os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        fd._run_dialog_process(["zenity"], capture_output=True)
        assert run.call_args.kwargs["env"]["NO_AT_BRIDGE"] == "1"


# --- Built-in file dialog -------------------------------------------------


def test_selection_to_paths():
    sel = {
        "file_path_name": "/d/a.mha",
        "current_path": "/d",
        "selections": {"a.mha": "/d/a.mha", "b.mha": "/d/b.mha"},
    }
    assert fd.selection_to_paths(sel, multiple=True) == ["/d/a.mha", "/d/b.mha"]
    assert fd.selection_to_paths(sel) == "/d/a.mha"
    # Cancelled
    assert fd.selection_to_paths(None) is None
    assert fd.selection_to_paths(None, multiple=True) == []
    # Nothing selected: the default name "."
    empty = {"file_path_name": "/d/.", "current_path": "/d", "selections": {}}
    assert fd.selection_to_paths(empty) is None
    # Directory
    d = {"file_path_name": "/d/sub/", "current_path": "/d/sub", "selections": {}}
    # normpath: "\\d\\sub" on Windows
    assert fd.selection_to_paths(d, is_directory=True) == os.path.normpath("/d/sub")
    # Save: the typed name, the "all files" filter removed
    s = {"file_path_name": "/d/new.vvw.*", "current_path": "/d", "selections": {}}
    assert fd.selection_to_paths(s, save=True) == "/d/new.vvw"


def _no_dialog_program(cmd, **kwargs):
    raise FileNotFoundError(cmd[0])


def test_open_falls_back_to_builtin_dialog():
    with patch.object(fd.sys, "platform", "linux"), patch.object(
        fd, "_run_dialog_process", side_effect=_no_dialog_program
    ), patch.object(
        fd, "builtin_file_dialog", return_value=["/d/a.mha"]
    ) as builtin:
        assert fd.open_file_dialog("Open", multiple=True) == ["/d/a.mha"]
        kwargs = builtin.call_args.kwargs
        assert kwargs["multiple"] is True
        assert kwargs["filters"] == [fd.BUILTIN_IMAGE_FILTER]

        fd.open_file_dialog("Open", is_workspace=True)
        assert builtin.call_args.kwargs["filters"] == ["Workspaces{.vvw,.json}"]

        fd.open_file_dialog("Open", extensions=["tfm", ".txt"])
        assert builtin.call_args.kwargs["filters"] == ["Supported files{.tfm,.txt}"]

        fd.open_file_dialog("Folder", is_directory=True)
        assert builtin.call_args.kwargs["is_directory"] is True


def test_save_falls_back_to_builtin_dialog():
    with patch.object(fd.sys, "platform", "linux"), patch.object(
        fd, "_run_dialog_process", side_effect=_no_dialog_program
    ), patch.object(fd, "builtin_file_dialog", return_value="/d/w.vvw") as builtin:
        assert fd.save_file_dialog("Save", default_name="w.vvw") == "/d/w.vvw"
        kwargs = builtin.call_args.kwargs
        assert kwargs["save"] is True
        assert kwargs["default_name"] == "w.vvw"
        assert kwargs["filters"] == ["VVV Workspace{.vvw}"]


def test_builtin_dialog_off_main_thread_returns_nothing():
    with patch.object(fd.threading, "main_thread", return_value=object()):
        assert fd.builtin_file_dialog("Open", "/", multiple=True) == []
        assert fd.builtin_file_dialog("Open", "/") is None

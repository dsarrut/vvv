import os
import sys
import threading
import subprocess
import dearpygui.dearpygui as dpg
import logging

logger = logging.getLogger(__name__)

# Global variable to remember the last directory used in this session
_last_visited_dir = None


def _update_last_visited_dir(paths, is_directory=False):
    """Helper to update the cached directory after a successful dialog selection."""
    global _last_visited_dir
    if not paths:
        return
    # Grab the first path if multiple were selected
    first_path = paths[0] if isinstance(paths, list) else paths
    if is_directory:
        _last_visited_dir = first_path
    else:
        _last_visited_dir = os.path.dirname(first_path)


def _dialog_env(environ=None):
    """Environment of the Linux dialog programs (zenity, kdialog).

    Without a D-Bus session (e.g. a virtual display on a remote server), GTK
    waits about 30 s for the accessibility bus before showing zenity: tell it
    not to (readme doc_18). None (inherit) when a session bus exists.
    """
    environ = os.environ if environ is None else environ
    if environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return None
    env = dict(environ)
    env.setdefault("NO_AT_BRIDGE", "1")  # GTK 3
    env.setdefault("GTK_A11Y", "none")  # GTK 4 (zenity 4)
    return env


def _run_dialog_process(cmd, **kwargs):
    """subprocess.run() that keeps the DPG window repainting while the native dialog is open.

    Callbacks run on the main thread, so a plain blocking call would freeze the
    window until the dialog closes. The process runs in a helper thread while
    the main thread renders frames (no ticks: the app is modal meanwhile; clicks
    are queued by DPG and handled after the dialog closes).
    """
    if sys.platform == "linux" and "env" not in kwargs:
        env = _dialog_env()
        if env is not None:
            kwargs["env"] = env
    if threading.current_thread() is not threading.main_thread():
        return subprocess.run(cmd, **kwargs)

    outcome = {}

    def _target():
        try:
            outcome["result"] = subprocess.run(cmd, **kwargs)
        except BaseException as e:
            outcome["error"] = e

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()
    while worker.is_alive():
        if dpg.is_dearpygui_running():
            dpg.render_dearpygui_frame()
        worker.join(1 / 30)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def _clear_keys():
    try:
        from vvv.ui.ui_interaction import clear_modifier_overrides
        clear_modifier_overrides()
    except Exception:
        pass


def open_file_dialog(
    title="Open",
    multiple=False,
    is_workspace=False,
    is_directory=False,
    extensions=None,
):
    _clear_keys()
    try:
        return _open_file_dialog_impl(
            title=title,
            multiple=multiple,
            is_workspace=is_workspace,
            is_directory=is_directory,
            extensions=extensions,
        )
    finally:
        _clear_keys()


def _open_file_dialog_impl(
    title="Open",
    multiple=False,
    is_workspace=False,
    is_directory=False,
    extensions=None,
):
    """
    Native File Dialog wrapper.
    Vendored and adapted from 'crossfiledialog' by maikelwever
    https://github.com/maikelwever/crossfiledialog
    Supports selecting single or multiple files, directories, and custom extensions.
    """
    global _last_visited_dir

    # Determine the starting folder based on history
    if _last_visited_dir and os.path.exists(_last_visited_dir):
        start_dir = _last_visited_dir
    else:
        start_dir = os.getcwd()
        if not os.path.exists(start_dir):
            start_dir = os.path.expanduser("~")

    # --- FILTER LOGIC ---
    if extensions:
        clean_exts = [e.lstrip(".") for e in extensions]
        mac_exts = '{"' + '", "'.join(clean_exts) + '"}'
        space_exts = " ".join([f"*.{e}" for e in clean_exts])
        semi_exts = ";".join([f"*.{e}" for e in clean_exts])

        zenity_filter = f"--file-filter=Supported Files | {space_exts}"
        kdialog_filter = f"{space_exts} | Supported Files"
        win_filter = f"Supported Files|{semi_exts}|All Files (*.*)|*.*"

    elif is_workspace:
        mac_exts = '{"vvw", "json"}'
        zenity_filter = "--file-filter=Workspaces | *.vvw *.json"
        kdialog_filter = "*.vvw *.json | Workspaces"
        win_filter = "Workspaces|*.vvw;*.json|All Files (*.*)|*.*"

    else:
        mac_exts = '{"nii", "gz", "mhd", "mha", "nrrd", "dcm", "tif", "tiff", "png", "jpg", "jpeg", "his", "SCAN"}'
        zenity_filter = "--file-filter=Medical Images | *.nii *.nii.gz *.mhd *.mha *.nrrd *.dcm *.tif *.tiff *.png *.jpg *.jpeg *.his *SCAN"
        kdialog_filter = "*.nii *.nii.gz *.mhd *.mha *.nrrd *.dcm *.tif *.png *.jpg *.his *SCAN| Medical Images"
        win_filter = "Medical Images|*.nii;*.nii.gz;*.mhd;*.mha;*.nrrd;*.dcm;*.tif;*.tiff;*.png;*.jpg;*.jpeg;*.his;*SCAN|All Files (*.*)|*.*"
    # --------------------

    if sys.platform == "darwin":  # macOS
        script = (
            f"tell application (path to frontmost application as text)\n"
            f"  activate\n"
            f"  try\n"
            f'    set defaultLoc to POSIX file "{start_dir}" as alias\n'
        )

        if is_directory:
            script += (
                f'    set theFile to choose folder with prompt "{title}" default location defaultLoc\n'
                f"    return POSIX path of theFile\n"
            )
        else:
            script += f"    set allowedExts to {mac_exts}\n"
            if multiple:
                script += (
                    f'    set theFiles to choose file with prompt "{title}" default location defaultLoc of type allowedExts with multiple selections allowed\n'
                    f"    set pathList to {{}}\n"
                    f"    repeat with aFile in theFiles\n"
                    f"      set end of pathList to POSIX path of aFile\n"
                    f"    end repeat\n"
                    f"    set AppleScript's text item delimiters to linefeed\n"
                    f"    return pathList as text\n"
                )
            else:
                script += (
                    f'    set theFile to choose file with prompt "{title}" default location defaultLoc of type allowedExts\n'
                    f"    return POSIX path of theFile\n"
                )

        script += f"  end try\n" f"end tell"

        try:
            result = _run_dialog_process(
                ["osascript", "-e", script], capture_output=True, text=True
            )
            path = result.stdout.strip()
            if not path:
                return [] if multiple else None

            final_paths = path.splitlines() if multiple else path
            _update_last_visited_dir(final_paths, is_directory)
            return final_paths
        except Exception:
            return [] if multiple else None

    elif sys.platform == "linux":  # Linux
        if not start_dir.endswith(os.sep):
            start_dir += os.sep

        try:
            cmd = [
                "zenity",
                "--file-selection",
                f"--title={title}",
                f"--filename={start_dir}",
            ]
            if is_directory:
                cmd.append("--directory")
            else:
                cmd.append(zenity_filter)
                cmd.append("--file-filter=All Files | *")

            if multiple:
                cmd.append("--multiple")
                cmd.append("--separator=\n")

            result = _run_dialog_process(cmd, capture_output=True, text=True)
            if result.returncode != 0 and result.stderr.strip():
                logger.debug(f"Zenity failed with exit code {result.returncode}: {result.stderr.strip()}")
            path = result.stdout.strip()
            if path:
                final_paths = path.splitlines() if multiple else path
                _update_last_visited_dir(final_paths, is_directory)
                return final_paths
        except FileNotFoundError:
            logger.debug("Zenity not found. Falling back to kdialog.")
            try:
                if is_directory:
                    cmd = [
                        "kdialog",
                        "--getexistingdirectory",
                        start_dir,
                        f"--title={title}",
                    ]
                else:
                    cmd = [
                        "kdialog",
                        "--getopenfilename",
                        start_dir,
                        kdialog_filter,
                        f"--title={title}",
                    ]
                if multiple:
                    cmd.append("--multiple")
                    cmd.append("--separate-output")

                result = _run_dialog_process(cmd, capture_output=True, text=True)
                if result.returncode != 0 and result.stderr.strip():
                    logger.debug(f"Kdialog failed with exit code {result.returncode}: {result.stderr.strip()}")
                path = result.stdout.strip()
                if path:
                    final_paths = path.splitlines() if multiple else path
                    _update_last_visited_dir(final_paths, is_directory)
                    return final_paths
            except FileNotFoundError:
                logger.debug("Neither zenity nor kdialog found: built-in file dialog.")
                if extensions:
                    filters = [f"Supported files{{{','.join('.' + e.lstrip('.') for e in extensions)}}}"]
                elif is_workspace:
                    filters = ["Workspaces{.vvw,.json}"]
                else:
                    filters = [BUILTIN_IMAGE_FILTER]
                return builtin_file_dialog(
                    title,
                    start_dir,
                    multiple=multiple,
                    is_directory=is_directory,
                    filters=filters,
                )

    elif sys.platform == "win32":  # Windows
        start_dir_esc = start_dir.replace("'", "''")
        title_esc = title.replace("'", "''")

        if is_directory:
            script = (
                f"Add-Type -AssemblyName System.Windows.Forms;"
                f"$f = New-Object System.Windows.Forms.FolderBrowserDialog;"
                f"$f.Description = '{title_esc}';"
                f"$f.SelectedPath = '{start_dir_esc}';"
                f"$form = New-Object System.Windows.Forms.Form;"
                f"$form.TopMost = $true;"
                f"if ($f.ShowDialog($form) -eq 'OK') {{ $f.SelectedPath }}"
            )
        else:
            mult_str = "$true" if multiple else "$false"
            out_str = (
                "$f.FileNames -join [Environment]::NewLine"
                if multiple
                else "$f.FileName"
            )

            script = (
                f"Add-Type -AssemblyName System.Windows.Forms;"
                f"$f = New-Object System.Windows.Forms.OpenFileDialog;"
                f"$f.Title = '{title_esc}';"
                f"$f.InitialDirectory = '{start_dir_esc}';"
                f"$f.Filter = '{win_filter}';"
                f"$f.Multiselect = {mult_str};"
                f"$f.ShowHelp = $true;"
                f"$form = New-Object System.Windows.Forms.Form;"
                f"$form.TopMost = $true;"
                f"if ($f.ShowDialog($form) -eq 'OK') {{ {out_str} }}"
            )

        try:
            result = _run_dialog_process(
                ["powershell", "-Command", script],
                capture_output=True,
                text=True,
                creationflags=0x08000000,
            )
            path = result.stdout.strip()
            if not path:
                return [] if multiple else None

            final_paths = path.splitlines() if multiple else path
            _update_last_visited_dir(final_paths, is_directory)
            return final_paths
        except Exception:
            return [] if multiple else None

    return [] if multiple else None


def save_file_dialog(title="Save File", default_name="workspace.vvw", start_dir=None):
    _clear_keys()
    try:
        return _save_file_dialog_impl(
            title=title,
            default_name=default_name,
            start_dir=start_dir,
        )
    finally:
        _clear_keys()


def _save_file_dialog_impl(title="Save File", default_name="workspace.vvw", start_dir=None):
    """
    Native 'Save As' File Dialog wrapper.
    """
    global _last_visited_dir

    # Determine the starting folder based on history
    if not start_dir or not os.path.exists(start_dir):
        if _last_visited_dir and os.path.exists(_last_visited_dir):
            start_dir = _last_visited_dir
        else:
            start_dir = os.getcwd()
            if not os.path.exists(start_dir):
                start_dir = os.path.expanduser("~")

    # Extract the extension from the default name dynamically
    ext_parts = default_name.split(".")
    if len(ext_parts) > 1:
        ext = ext_parts[-1]
        if default_name.endswith(".nii.gz") or default_name.endswith(".tar.gz"):
            ext = ext_parts[-2] + "." + ext_parts[-1]
    else:
        ext = "*"

    filter_map = {
        "vvw": "VVV Workspace",
        "tfm": "ITK Transform",
        "nii.gz": "NIfTI Image",
        "png": "PNG Image",
        "json": "JSON File",
        "csv": "CSV File",
    }
    filter_name = filter_map.get(ext.lower(), "File")

    if sys.platform == "darwin":  # macOS
        script = (
            f"tell application (path to frontmost application as text)\n"
            f"  activate\n"
            f"  try\n"
            f'    set defaultLoc to POSIX file "{start_dir}" as alias\n'
            f'    set theFile to choose file name with prompt "{title}" default name "{default_name}" default location defaultLoc\n'
            f"    return POSIX path of theFile\n"
            f"  end try\n"
            f"end tell"
        )
        try:
            result = _run_dialog_process(
                ["osascript", "-e", script], capture_output=True, text=True
            )
            path = result.stdout.strip()
            if path:
                _update_last_visited_dir(path, is_directory=False)
            return path if path else None
        except Exception:
            return None

    elif sys.platform == "linux":  # Linux
        if not start_dir.endswith(os.sep):
            start_dir += os.sep

        full_default = os.path.join(start_dir, default_name)
        try:
            # Zenity
            cmd = [
                "zenity",
                "--file-selection",
                "--save",
                "--confirm-overwrite",
                f"--title={title}",
                f"--filename={full_default}",
                f"--file-filter={filter_name} | *.{ext}",
            ]
            result = _run_dialog_process(cmd, capture_output=True, text=True)
            if result.returncode != 0 and result.stderr.strip():
                logger.debug(f"Zenity save dialog failed with exit code {result.returncode}: {result.stderr.strip()}")
            path = result.stdout.strip()
            if path:
                _update_last_visited_dir(path, is_directory=False)
            return path if path else None
        except FileNotFoundError:
            logger.debug("Zenity not found. Falling back to kdialog.")
            try:
                # Kdialog
                cmd = [
                    "kdialog",
                    "--getsavefilename",
                    full_default,
                    f"*.{ext} | {filter_name}",
                    f"--title={title}",
                ]
                result = _run_dialog_process(cmd, capture_output=True, text=True)
                if result.returncode != 0 and result.stderr.strip():
                    logger.debug(f"Kdialog save dialog failed with exit code {result.returncode}: {result.stderr.strip()}")
                path = result.stdout.strip()
                if path:
                    _update_last_visited_dir(path, is_directory=False)
                return path if path else None
            except FileNotFoundError:
                logger.debug("Neither zenity nor kdialog found: built-in file dialog.")
                filters = [f"{filter_name}{{.{ext}}}"] if ext != "*" else []
                return builtin_file_dialog(
                    title,
                    start_dir,
                    save=True,
                    default_name=default_name,
                    filters=filters,
                )

    elif sys.platform == "win32":  # Windows
        start_dir_esc = start_dir.replace("'", "''")
        title_esc = title.replace("'", "''")
        default_name_esc = default_name.replace("'", "''")

        script = (
            f"Add-Type -AssemblyName System.Windows.Forms;"
            f"$f = New-Object System.Windows.Forms.SaveFileDialog;"
            f"$f.Title = '{title_esc}';"
            f"$f.InitialDirectory = '{start_dir_esc}';"
            f"$f.FileName = '{default_name_esc}';"
            f"$f.Filter = '{filter_name} (*.{ext})|*.{ext}|All Files (*.*)|*.*';"
            f"$form = New-Object System.Windows.Forms.Form;"
            f"$form.TopMost = $true;"
            f"if ($f.ShowDialog($form) -eq 'OK') {{ $f.FileName }}"
        )
        try:
            result = _run_dialog_process(
                ["powershell", "-Command", script],
                capture_output=True,
                text=True,
                creationflags=0x08000000,
            )
            path = result.stdout.strip()
            if path:
                _update_last_visited_dir(path, is_directory=False)
            return path if path else None
        except Exception:
            return None

    return None


# --- Built-in dialog --------------------------------------------------------

BUILTIN_IMAGE_FILTER = (
    "Medical images{.nii,.gz,.mhd,.mha,.nrrd,.dcm,.tif,.tiff,.png,.jpg,.jpeg,.his}"
)
_BUILTIN_DIALOG_TAG = "vvv_builtin_file_dialog"


def selection_to_paths(app_data, multiple=False, is_directory=False, save=False):
    """Paths chosen in the built-in dialog, from the app_data of its callback
    (None when cancelled): a list if multiple, else one path or None."""
    paths = []
    if app_data:
        name = app_data.get("file_path_name") or ""
        selected = list((app_data.get("selections") or {}).values())
        if is_directory:
            name = name or app_data.get("current_path") or ""
            paths = [os.path.normpath(name)] if name else []
        elif save:
            paths = [name]
        else:
            paths = selected or [name]
    # The "all files" filter can be appended to a typed name
    paths = [p[:-2] if p.endswith(".*") else p for p in paths]
    # No file name (the default name is ".")
    if not is_directory:
        paths = [p for p in paths if os.path.basename(p) not in ("", ".")]
    if multiple:
        return paths
    return paths[0] if paths else None


def builtin_file_dialog(
    title,
    start_dir,
    multiple=False,
    is_directory=False,
    save=False,
    default_name="",
    filters=(),
):
    """File dialog drawn by vvv itself (DearPyGui), for Linux systems with
    neither zenity nor kdialog, e.g. a remote server (readme doc_18).

    Modal: frames are rendered until the dialog is closed, then the paths are
    returned as open_file_dialog / save_file_dialog do. The other callbacks
    queued meanwhile are dropped: keys typed in the dialog must not act on the
    viewers. A save does not ask before overwriting a file.
    """
    empty = [] if multiple else None
    if threading.current_thread() is not threading.main_thread():
        logger.warning("No file dialog available (install zenity or kdialog).")
        return empty

    outcome = {}

    def _on_ok(sender, app_data, user_data=None):
        outcome["app_data"] = app_data

    def _on_cancel(sender, app_data, user_data=None):
        outcome["app_data"] = None

    if dpg.does_item_exist(_BUILTIN_DIALOG_TAG):
        dpg.delete_item(_BUILTIN_DIALOG_TAG)
    try:
        width = max(400, min(900, dpg.get_viewport_client_width() - 40))
        height = max(300, min(600, dpg.get_viewport_client_height() - 40))
    except Exception:
        width, height = 800, 500

    kwargs = {}
    if save and default_name:
        kwargs["default_filename"] = default_name
    with dpg.file_dialog(
        label=title,
        tag=_BUILTIN_DIALOG_TAG,
        directory_selector=is_directory,
        modal=True,
        show=True,
        callback=_on_ok,
        cancel_callback=_on_cancel,
        default_path=start_dir,
        file_count=100 if multiple else 1,
        width=width,
        height=height,
        **kwargs,
    ):
        if not is_directory:
            # The first filter is the one selected: all files when opening,
            # the file type when saving (its extension is added to the name)
            if save:
                for f in filters:
                    dpg.add_file_extension(f)
            dpg.add_file_extension(".*")
            if not save:
                for f in filters:
                    dpg.add_file_extension(f)

    try:
        while (
            "app_data" not in outcome
            and dpg.is_dearpygui_running()
            and dpg.does_item_exist(_BUILTIN_DIALOG_TAG)
            and dpg.is_item_shown(_BUILTIN_DIALOG_TAG)
        ):
            dpg.render_dearpygui_frame()
            # With manual_callback_management the callbacks are queued
            for job in dpg.get_callback_queue() or []:
                if job and job[0] in (_on_ok, _on_cancel):
                    job[0](job[1], job[2])
    finally:
        if dpg.does_item_exist(_BUILTIN_DIALOG_TAG):
            dpg.delete_item(_BUILTIN_DIALOG_TAG)

    paths = selection_to_paths(
        outcome.get("app_data"), multiple=multiple, is_directory=is_directory, save=save
    )
    if paths:
        _update_last_visited_dir(paths, is_directory)
    return paths if paths else empty

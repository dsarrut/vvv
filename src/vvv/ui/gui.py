import sys
from typing import Any
import os

import time
import inspect
import threading
import traceback
import collections
import numpy as np
from vvv.utils import fmt, ViewMode, format_pixel_value
import dearpygui.dearpygui as dpg
from vvv.ui.ui_fusion import FusionUI
from vvv.ui.ui_contours import ContoursUI
from vvv.ui.ui_settings import SettingsWindow
from vvv.plugins.plugin_api import PluginAPI
from vvv.plugins import discover_plugins
from vvv.ui.ui_interaction import InteractionManager
from vvv.core.background_job import wait_for_must_finish
from vvv.ui.ui_components import (
    build_section_title,
    build_help_button,
    build_renamable_input,
    build_beginner_tooltip,
    build_tooltip,
    apply_help_field_widths,
    LIST_BOTTOM_H,
    build_collapsible_title,
    set_title_folded,
    click_menu,
)
from vvv.ui.ui_sync import build_tab_sync, refresh_sync_ui
from vvv.ui.file_dialog import open_file_dialog, save_file_dialog
from vvv.ui.ui_theme import build_ui_config, register_dynamic_themes, load_fonts, setup_themes
from vvv.ui.ui_notifications import (
    show_message,
    show_status_message,
    hide_loading_modal,
)
from vvv.ui.ui_image_list import (
    build_tab_images,
    refresh_image_list_ui,
    highlight_active_image_in_list,
    sync_image_list_ui,
)
from vvv.ui.ui_sequences import (
    load_single_image_sequence,
    load_batch_images_sequence,
    load_workspace_sequence,
    create_boot_sequence,
)
from vvv.ui.ui_drop import install_os_drop, cleanup_os_drop
from vvv.ui.ui_workspace import build_workspace_nav_icons
from vvv.ui.ui_debug import DebugOverlay
from vvv.ui.ui_help import show_help_window
from vvv.ui.ui_menu import build_menu_bar, refresh_recent_menu, refresh_rendering_menu
from vvv.maths.image import fast_colorize_compiling_for
from vvv.ui.ui_capture import (
    capture_framebuffer_async,
    capture_whole_window,
    copy_image_to_clipboard,
    save_screenshot_to_file,
)
import logging

logger = logging.getLogger(__name__)

# Side panels: height of a folded panel (its title line), and the window
# height below which the Crosshair panel starts folded (no choice saved yet)
FOLDED_PANEL_H = 34
AUTO_FOLD_BELOW_H = 800
NAV_BTN_MIN_H = 26  # nav buttons shrink down to this on a short window

_POSITIONAL_KINDS = (
    inspect.Parameter.POSITIONAL_ONLY,
    inspect.Parameter.POSITIONAL_OR_KEYWORD,
)



def info_voxel_type_text(vol):
    """Type of the Active viewer panel: for a vector image shown as 4D
    (is_vector), its number of components, e.g. "3x32-bit float"."""
    if getattr(vol, "is_vector", False):
        return f"{vol.num_timepoints}x{vol.pixel_type}"
    return f"{vol.pixel_type}"


def info_size_text(vol):
    """Size of the Active viewer panel: X x Y x Z, then the number of frames
    of a 4D image, not of a vector image (its components, see the Type)."""
    size_str = f"{vol.shape3d[2]} x {vol.shape3d[1]} x {vol.shape3d[0]}"
    if vol.num_timepoints > 1 and not getattr(vol, "is_vector", False):
        size_str += f" x {vol.num_timepoints}"
        if getattr(vol, "is_dvf", False):
            size_str += " (DVF)"
    return size_str

class MainGUI:
    """
    Manages the DearPyGui user interface for VVV.
    """

    ui_cfg: Any

    # ==========================================
    # 1. INITIALIZATION & CONFIGURATION
    # ==========================================

    def __init__(self, controller):
        self.controller = controller

        # State variables
        self.icon_font = None
        self.context_viewer = None
        self.last_window_size = None
        self.tasks = []
        self._main_thread_callbacks = collections.deque()
        self._main_thread_lock = threading.Lock()
        self.status_message_expire_time = float("inf")
        self.image_label_tags = {}
        # Folded side panels ("av": Active Viewer, "ch": Crosshair); None in the
        # settings = no choice made yet (see auto_fold_panels)
        saved = self.controller.settings.data.get("layout", {}).get("folded_panels")
        self.folded_panels = set(saved or [])
        self.sync_label_tags = {}
        self.current_workspace_path: str | None = None
        # Images loaded (or saved) by the current workspace: a reload replaces them
        self.workspace_image_ids: set = set()
        self.is_beginner_mode = bool(
            self.controller.settings.data.get("behavior", {}).get("beginner_mode", False)
        )
        self.beginner_tags = []
        self.icon_tooltip_tags = []
        self.tooltip_parent_map = {}
        self.active_tab = "tab_images"
        self.active_layout = "4"
        self.last_tab_for_image: dict[str, str] = {}
        self._active_image_path_full = ""

        # internal states
        self._is_roi_tab_active = None
        self._hide_av_panel = None
        self.nav_items = []  # (label, tag), built by build_main_layout
        self._window_short = None  # set by the layout fit (short window: panels folded)
        self._ch_auto_folded = False
        self._last_interaction_time = 0.0
        self._last_mouse_pos = (0.0, 0.0)
        self.active_viewer_show_fusion: bool = False

        # --- DATA BINDING DICTIONARY ---
        # Maps DPG tag -> ViewState property name
        self.bindings = {
            "check_axis": "camera.show_axis",
            "check_grid": "camera.show_grid",
            "check_tracker": "camera.show_tracker",
            "check_crosshair": "camera.show_crosshair",
            "check_legend": "camera.show_legend",
            "check_profiles": "camera.show_profiles",
            "check_scalebar": "camera.show_scalebar",
            "check_filename": "camera.show_filename",
            "drag_ww": "display.ww",
            "drag_wl": "display.wl",
            "combo_colormap": "display.colormap",
            "slider_fusion_opacity": "display.overlay.opacity",
            "combo_fusion_mode": "display.overlay.mode",
            "slider_fusion_chk_size": "display.overlay.checkerboard_size",
            "check_fusion_chk_swap": "display.overlay.swap",
            "check_show_contour": "camera.show_contour",
        }

        # Initialization pipeline
        self.ui_cfg = build_ui_config(self.controller)
        self.icon_font = load_fonts()
        setup_themes()
        register_dynamic_themes(self.ui_cfg, self.controller)
        self.settings_window = SettingsWindow(self.controller)
        self.interaction = InteractionManager(self, self.controller)
        self.fusion_ui = FusionUI(self, self.controller)
        self.contours_ui = ContoursUI(self, self.controller)

        # Initialize plugin list before building layout to avoid AttributeErrors
        self.plugins = []
        self._plugin_map = {}
        self._plugin_errors: set[tuple[str, str]] = set()
        self._frame_errors: set[tuple[str, str]] = set()
        self.ui_dirty_this_frame = False
        self._fast_render_notice = False
        self._memory_check_time = 0.0
        self._memory_level = None
        self.plugin_api = PluginAPI(self)
        self._init_plugins()

        # Go
        self.build_main_layout()
        self.refresh_rendering_menu()
        self.register_handlers()
        self._update_viewer_help_texts()  # Initial update for viewer help texts

        # Force UI into the empty/disabled state on boot
        self.on_nav_clicked("nav_btn_tab_images", None, "tab_images")
        self.refresh_recent_menu()
        self.controller.ui_needs_refresh = True

    def _init_plugins(self):
        """Discover and load plugins dynamically."""
        self.plugins = discover_plugins()
        for p in self.plugins:
            if hasattr(p, "bind"):
                p.bind(self.plugin_api)
        self._plugin_map = {p.plugin_id: p for p in self.plugins}

    def get_plugin(self, plugin_id: str) -> Any | None:
        """Get plugin by its ID."""
        if len(self._plugin_map) != len(
            self.plugins
        ):
            self._plugin_map = {p.plugin_id: p for p in self.plugins}
        return self._plugin_map.get(plugin_id)

    def schedule_main_thread(self, callback):
        """Schedule a callback to be run on the main thread during the next frame tick."""
        with self._main_thread_lock:
            self._main_thread_callbacks.append(callback)

    def step_callbacks(self):
        """Drain and run scheduled main-thread callbacks (e.g. for testing or outside the render loop)."""
        callbacks_to_run = []
        with self._main_thread_lock:
            while self._main_thread_callbacks:
                callbacks_to_run.append(self._main_thread_callbacks.popleft())
        for cb in callbacks_to_run:
            cb()

    def _run_dpg_callbacks(self):
        """Run DPG callbacks queued since the last frame, on the main thread.

        With manual_callback_management, DPG queues callbacks instead of running
        them on its own thread, so handlers never race the render loop.
        Replaces dpg.run_callbacks() so that one failing callback neither drops
        the rest of the queue nor kills the main loop.
        """
        jobs = dpg.get_callback_queue()
        if not jobs:
            return
        for job in jobs:
            cb = job[0]
            if cb is None:
                continue
            try:
                kinds = [p.kind for p in inspect.signature(cb).parameters.values()]
                if inspect.Parameter.VAR_POSITIONAL in kinds:
                    n = 3
                else:
                    n = min(3, sum(k in _POSITIONAL_KINDS for k in kinds))
                cb(*job[1 : 1 + n])
            except Exception:
                traceback.print_exc()

    def _step_task(self, task):
        """Advance a generator task (loading sequence) by one step.

        Returns False once the task is finished or has failed. A failing task is
        dropped with an error message instead of taking the whole app down; the
        UI is refreshed from whatever state it left (no rollback).
        """
        try:
            next(task)
            return True
        except StopIteration:
            return False
        except Exception as e:
            if self.controller.debug_mode:
                raise
            traceback.print_exc()
            hide_loading_modal()
            self.show_message(
                "Task failed",
                f"An operation failed and was stopped:\n\n{type(e).__name__}: {e}"
                "\n\nSee the console for details.",
            )
            self.controller.ui_needs_refresh = True
            return False

    def _update_fast_render_notice(self):
        """Tell the user while the fast colormap kernel compiles (numba, first
        run mainly): rendering uses the slower numpy path meanwhile. Shown only
        if compiling takes a while, so cached runs do not flash a message."""
        elapsed = fast_colorize_compiling_for()
        if elapsed is not None and elapsed > 0.3 and not self._fast_render_notice:
            self._fast_render_notice = True
            self.show_status_message(
                "Preparing fast rendering (first run only)... display may be slower",
                duration=120.0,
                color=self.ui_cfg["colors"]["working"],
            )
        elif elapsed is None and self._fast_render_notice:
            self._fast_render_notice = False
            self.show_status_message("Fast rendering ready")

    def _update_memory_warning(self, now=None):
        """Every 5 s: a warning icon in the status bar while the system is low
        on memory (it swaps, and vvv may freeze for seconds)."""
        now = time.time() if now is None else now
        if now - self._memory_check_time < 5.0:
            return
        self._memory_check_time = now
        from vvv.core.system_memory import WARNING, CRITICAL, pressure, process_memory

        level, swap = pressure()
        shown = level in (WARNING, CRITICAL)
        if shown:
            gb = lambda n: f"{n / 2**30:.1f} GB"
            mine = process_memory()
            text = "System memory is " + ("very low" if level == CRITICAL else "low")
            if swap:
                text += f": {gb(swap)} swapped"
            if mine:
                text += f"; vvv uses {gb(mine)}"
            text += (
                ".\nvvv may freeze for a few seconds: close other applications"
                "\nor some images. Click for the memory used by each image."
            )
            dpg.set_value("memory_warning_tooltip_text", text)
            color = self.ui_cfg["colors"]["warning" if level == CRITICAL else "working"]
            dpg.configure_item("memory_warning_icon", color=color)
        if shown != (self._memory_level in (WARNING, CRITICAL)):
            dpg.configure_item("memory_warning_icon", show=shown)
        self._memory_level = level

    def on_memory_warning_clicked(self, sender=None, app_data=None, user_data=None):
        mem = self.get_plugin("memory_plugin")
        if mem and not (dpg.does_item_exist(mem.window_tag) and dpg.is_item_shown(mem.window_tag)):
            mem.toggle_memory_window()  # open (a shown one is left open)

    def _report_frame_error(self, e):
        """Keep the main loop alive on an unexpected error, reporting each distinct one once."""
        if self.controller.debug_mode:
            raise e
        key = (type(e).__name__, str(e))
        if key in self._frame_errors:
            return
        self._frame_errors.add(key)
        traceback.print_exc()
        self.controller.status_message = (
            f"Internal error: {type(e).__name__}: {e} (see console)"
        )

    def notify_plugins_image_loaded(self, image_id: str) -> None:
        for plugin in self.plugins:
            if hasattr(plugin, "bind"):
                plugin.bind(self.plugin_api)
            self._call_plugin(plugin, "on_image_loaded", image_id)

    def notify_plugins_image_reloading(self, image_id: str) -> None:
        for plugin in self.plugins:
            self._call_plugin(plugin, "on_image_reloading", image_id)

    def notify_plugins_image_reloaded(self, image_id: str) -> None:
        for plugin in self.plugins:
            self._call_plugin(plugin, "on_image_reloaded", image_id)

    def notify_plugins_image_removed(self, image_id: str) -> None:
        self.last_tab_for_image.pop(image_id, None)
        for plugin in self.plugins:
            self._call_plugin(plugin, "on_image_removed", image_id)

    def _call_plugin(self, plugin, method_name: str, *args) -> None:
        """Call a plugin method, printing once per (plugin, method) on error."""
        if not hasattr(plugin, method_name):
            return
        try:
            getattr(plugin, method_name)(*args)
        except Exception as e:
            key = (plugin.plugin_id, method_name)
            if key not in self._plugin_errors:
                self._plugin_errors.add(key)
                logger.exception(
                    f"[Plugin error] {plugin.plugin_id}.{method_name}: {e}",
                )

    # ==========================================
    # 2. LAYOUT BUILDERS
    # ==========================================

    def _safe_set(self, tag, value):
        if dpg.does_item_exist(tag):
            dpg.set_value(tag, value)

    def _safe_configure(self, tag, **kwargs):
        if dpg.does_item_exist(tag):
            dpg.configure_item(tag, **kwargs)
        if "show" in kwargs:
            for tt_tag, p in self.tooltip_parent_map.items():
                if p == tag and dpg.does_item_exist(tt_tag):
                    is_icon = tt_tag in self.icon_tooltip_tags
                    tt_show = kwargs["show"] if is_icon else (self.is_beginner_mode and kwargs["show"])
                    try:
                        dpg.configure_item(tt_tag, show=tt_show)
                    except Exception:
                        logger.debug(f"tooltip {tt_tag}: show not set", exc_info=True)

    def _set_enabled(self, enabled, *tags):
        for tag in tags:
            self._safe_configure(tag, enabled=enabled)

    def build_main_layout(self):
        """Constructs the root window and main subdivisions."""
        with dpg.window(
            tag="PrimaryWindow",
            menubar=False,
            on_close=self.cleanup,
            no_scrollbar=True,
            no_scroll_with_mouse=True,
            no_move=True,
            no_resize=True,
            no_collapse=True,
            no_title_bar=True,
            no_bring_to_front_on_focus=True,
        ):
            build_menu_bar(self)

            with dpg.item_handler_registry(tag="window_resize_handler"):
                dpg.add_item_resize_handler(callback=lambda: self.on_window_resize())
            dpg.bind_item_handler_registry("PrimaryWindow", "window_resize_handler")

            self.build_sidebar()
            self.build_viewer_grid()

        # Bind Global Themes
        dpg.bind_item_theme("PrimaryWindow", "primary_black_theme")
        dpg.bind_item_theme("viewers_container", "black_viewer_theme")
        for tag in ["V1", "V2", "V3", "V4"]:
            dpg.bind_item_theme(f"win_{tag}", "black_viewer_theme")
            if dpg.does_item_exist(f"win_slider_{tag}"):
                dpg.bind_item_theme(f"win_slider_{tag}", "slider_overlay_theme")

    def build_sidebar(self):
        """Constructs the left side panel with the new Vertical Navigation."""
        cfg_l = self.ui_cfg["layout"]
        nav_w = cfg_l["nav_panel_w"]

        with dpg.group(tag="side_panel_outer", horizontal=True, horizontal_spacing=5):
            # --- 1. The Vertical Navigation Column ---
            with dpg.child_window(
                tag="nav_panel", width=nav_w, no_scrollbar=True, border=False
            ):
                pass
            self.build_vertical_nav()

            # --- 2. The Main Tool Panel (Shifted Right) ---
            gap = cfg_l.get("sidebar_gap", 5)
            with dpg.group(tag="sidebar_right_col"):
                self.build_sidebar_top()

                dpg.add_spacer(height=gap, tag="spacer_av")
                self.build_sidebar_active_viewer()

                dpg.add_spacer(height=gap, tag="spacer_ch")
                self.build_sidebar_crosshair()

        # Themes
        dpg.bind_item_theme("sidebar_right_col", "no_spacing_theme")
        dpg.bind_item_theme("nav_panel", "nav_panel_bg_theme")
        dpg.bind_item_theme("top_panel", "sidebar_bg_theme")
        dpg.bind_item_theme("av_panel", "sidebar_bg_theme")
        dpg.bind_item_theme("ch_panel", "sidebar_bg_theme")
        dpg.bind_item_theme("image_info_group", "sleek_readonly_theme")
        dpg.bind_item_theme("image_crosshair_group", "sleek_readonly_theme")

    def build_vertical_nav(self):
        """Creates the vertical tool buttons."""
        cfg_l = self.ui_cfg["layout"]
        btn_h = getattr(self, "_nav_btn_h", cfg_l["nav_btn_h"])  # see _fit_nav_button_height

        if not dpg.does_item_exist("nav_panel"):
            return

        # Clear and rebuild the navigation panel
        dpg.delete_item("nav_panel", children_only=True)

        with dpg.group(parent="nav_panel"):
            with dpg.group(tag="nav_top_group"):
                self.nav_items = [
                    ("Images", "tab_images"),
                    ("Sync", "tab_sync"),
                    ("Fusion", "tab_fusion"),
                    # ("ROIs", "tab_rois"),
                ]

                # Add Registered Plugins to navigation
                for plugin in self.plugins:
                    if getattr(plugin, "show_in_sidebar", True):
                        self.nav_items.append((plugin.label, plugin.plugin_id))

                tooltip_texts = {
                    "tab_images": "Manage loaded images.",
                    "tab_sync": "Synchronize camera movements.",
                    "tab_fusion": "Blend secondary images.",
                    "tab_rois": "Manage regions of interest.",
                }
                for plugin in self.plugins:
                    if getattr(plugin, "show_in_sidebar", True):
                        tooltip_texts[plugin.plugin_id] = plugin.description

                # Verify that active_tab still exists in the nav items
                active_exists = any(
                    tag == self.active_tab
                    for _, tag in self.nav_items
                )
                if not active_exists:
                    old_tab = self.active_tab
                    self.active_tab = "tab_images"
                    if old_tab and dpg.does_item_exist(old_tab):
                        dpg.configure_item(old_tab, show=False)
                    if dpg.does_item_exist("tab_images"):
                        dpg.configure_item("tab_images", show=True)

                for i, (name, tag) in enumerate(self.nav_items):
                    btn = dpg.add_button(
                        label=name,
                        tag=f"nav_btn_{tag}",
                        width=-1,
                        height=btn_h,
                        user_data=tag,
                        callback=self.on_nav_clicked,
                    )
                    self._bind_nav_theme(tag)
                    if tag in tooltip_texts:
                        build_beginner_tooltip(btn, tooltip_texts[tag], self)

                build_workspace_nav_icons(self)
                self.refresh_workspace_bar()

            with dpg.group(tag="nav_bot_group"):
                btn_settings = dpg.add_button(
                    label="\uf013",
                    tag="btn_settings",
                    width=-1,
                    height=btn_h,
                    callback=lambda: self.settings_window.show(),
                )
                dpg.bind_item_theme(btn_settings, "theme_rounded_nav")
                if dpg.does_item_exist("icon_font_tag"):
                    dpg.bind_item_font(btn_settings, "icon_font_tag")
                build_tooltip(btn_settings, "Settings", self, always_on=True)

                with dpg.group(horizontal=True, horizontal_spacing=5):
                    init_theme = (
                        "theme_beginner_active"
                        if self.is_beginner_mode
                        else "theme_beginner_btn"
                    )
                    btn_beginner = dpg.add_button(
                        label="\uf77c",
                        tag="btn_beginner",
                        width=31,
                        height=btn_h,
                        callback=self.on_toggle_beginner_mode,
                    )
                    dpg.bind_item_theme(btn_beginner, init_theme)
                    if dpg.does_item_exist("icon_font_18_tag"):
                        dpg.bind_item_font(btn_beginner, "icon_font_18_tag")
                    elif dpg.does_item_exist("icon_font_tag"):
                        dpg.bind_item_font(btn_beginner, "icon_font_tag")
                    build_tooltip(btn_beginner, "Toggle Beginner Mode", self, always_on=True)

                    btn_help = dpg.add_button(
                        label="\uf059",
                        tag="btn_help",
                        width=-1,
                        height=btn_h,
                        callback=self.show_help_window,
                    )
                    dpg.bind_item_theme(btn_help, "theme_rounded_nav")
                    if dpg.does_item_exist("icon_font_tag"):
                        dpg.bind_item_font(btn_help, "icon_font_tag")
                    build_tooltip(btn_help, "Help & Documentation (?)", self, always_on=True)

    def build_sidebar_top(self):
        """Builds the content containers without the native tab_bar."""
        cfg_l = self.ui_cfg["layout"]
        with dpg.child_window(
            tag="top_panel", border=True, no_scrollbar=True, no_scroll_with_mouse=True
        ):
            with dpg.group(indent=cfg_l["left_inner_m"]):
                dpg.add_spacer(height=5)
                build_tab_images(self)
                build_tab_sync(self)
                self.fusion_ui.build_tab_fusion(self)
                pass

                # Hidden dummy container for plugins that should not show in sidebar
                dpg.add_group(tag="hidden_plugin_parent", show=False)

                # Render Plugins
                for plugin in self.plugins:
                    show_sidebar = getattr(plugin, "show_in_sidebar", True)
                    parent_tag = 0 if show_sidebar else "hidden_plugin_parent"
                    plugin.create_ui(parent=parent_tag, api=self.plugin_api)
                    plugin.load_settings(self.plugin_api)

    def build_sidebar_active_viewer(self):
        cfg_c = self.ui_cfg["colors"]
        cfg_l = self.ui_cfg["layout"]

        # --- Panel 1: Active Viewer ---
        with dpg.child_window(
            tag="av_panel", border=True, no_scrollbar=True, no_scroll_with_mouse=True
        ):
            with dpg.group(indent=cfg_l["left_inner_m"]):
                dpg.add_spacer(height=5)
                build_collapsible_title(
                    "Active Viewer",
                    cfg_c["text_header"],
                    "av_fold_arrow",
                    lambda: self.toggle_panel_folded("av"),
                    folded="av" in self.folded_panels,
                )
                with dpg.group(tag="image_info_group"):
                    # Store input tag with prefix 'input_info_name' so shortcuts are automatically suppressed by ui_interaction.py
                    def on_info_name_rename(sender, app_data, user_data):
                        target_id = self._get_active_viewer_info_target_id()
                        if target_id:
                            val = dpg.get_value(sender)
                            if val is None:
                                return
                            new_name = val.strip()  # the field holds the name only
                            vol = self.controller.volumes.get(target_id)
                            if vol and new_name:
                                vol.name = new_name
                                # Immediately update the filename overlay text in all viewports using this volume
                                for viewer in self.controller.viewers.values():
                                    if viewer.image_id == target_id:
                                        viewer.update_filename_overlay()
                                # Immediately update the list view text field as well
                                input_name_tag = f"input_name_{target_id}"
                                if dpg.does_item_exist(input_name_tag):
                                    dpg.set_value(input_name_tag, new_name)
                                self.controller.ui_needs_refresh = True

                    dim_col = self.ui_cfg["colors"]["text_dim"]
                    with dpg.group(horizontal=True):
                        dpg.add_text("", tag="info_name_label", color=dim_col)
                        btn_toggle = dpg.add_button(
                            label="\uf0ec",
                            tag="btn_toggle_info_fusion",
                            width=22,
                            callback=self.on_toggle_active_viewer_fusion,
                            enabled=False,
                        )
                        if dpg.does_item_exist("icon_font_tag"):
                            dpg.bind_item_font(btn_toggle, "icon_font_tag")
                        build_tooltip(
                            btn_toggle,
                            "Toggle between Base and Fusion image info",
                            self,
                            text_tag="text_tooltip_info_fusion",
                            always_on=True,
                        )
                        dpg.add_text("", tag="info_name_number")
                        dpg.add_input_text(
                            tag="input_info_name",
                            width=-1,
                            on_enter=True,
                            callback=on_info_name_rename,
                        )
                        handler_tag = "handler_input_info_name"
                        if not dpg.does_item_exist(handler_tag):
                            with dpg.item_handler_registry(tag=handler_tag):
                                dpg.add_item_deactivated_after_edit_handler(
                                    callback=lambda s, a, u: on_info_name_rename(
                                        "input_info_name", None, None
                                    )
                                )
                        dpg.bind_item_handler_registry("input_info_name", handler_tag)
                    self.create_labeled_field("Type", tag="info_voxel_type")

                    STANDARD_UNITS = [
                        ("? (Unknown)", None),
                        ("HU (CT)", "HU"),
                        ("SUV (PET)", "SUV"),
                        ("SUL (PET)", "SUL"),
                        ("Bq/mL (Activity)", "Bq/mL"),
                        ("kBq/mL", "kBq/mL"),
                        ("Bq (per voxel)", "Bq"),
                        ("Gy (Dose)", "Gy"),
                        ("counts", "counts"),
                        ("a.u. (Arbitrary)", "a.u."),
                        ("Gy/h (Dose rate)", "Gy/h"),
                        ("Gy/s (Dose rate)", "Gy/s"),
                    ]

                    def on_info_unit_change(sender, app_data, user_data):
                        target_id = self._get_active_viewer_info_target_id()
                        if target_id:
                            vol = self.controller.volumes.get(target_id)
                            if not vol:
                                return
                            val = dpg.get_value(sender)
                            new_unit = val.strip() if val else None
                            if new_unit == "?":
                                new_unit = None
                            if getattr(vol, "unit", None) != new_unit:
                                vol.unit = new_unit
                                vol.unit_source = "modified, unsaved"  # saved alone (save icon) or with the image
                                if dpg.does_item_exist("info_unit_source"):
                                    dpg.set_value(
                                        "info_unit_source", "(modified, unsaved)"
                                    )
                                for v in self.controller.viewers.values():
                                    v.is_geometry_dirty = True
                                    v.drawer._last_leg_state = None
                                    if v.show_legend:
                                        v.drawer.draw_legend()
                                self.controller.ui_needs_refresh = True

                    def on_select_unit_preset(sender, app_data, user_data):
                        target_id = self._get_active_viewer_info_target_id()
                        if target_id:
                            vol = self.controller.volumes.get(target_id)
                            if not vol:
                                return
                            new_unit = user_data
                            if getattr(vol, "unit", None) != new_unit:
                                vol.unit = new_unit
                                vol.unit_source = "modified, unsaved"  # saved alone (save icon) or with the image
                                if dpg.does_item_exist("input_info_unit"):
                                    dpg.set_value(
                                        "input_info_unit",
                                        new_unit if new_unit else "?",
                                    )
                                if dpg.does_item_exist("info_unit_source"):
                                    dpg.set_value(
                                        "info_unit_source", "(modified, unsaved)"
                                    )
                                for v in self.controller.viewers.values():
                                    v.is_geometry_dirty = True
                                    v.drawer._last_leg_state = None
                                    if v.show_legend:
                                        v.drawer.draw_legend()
                                self.controller.ui_needs_refresh = True

                    with dpg.group(horizontal=True):
                        dpg.add_text("Unit:", tag="info_unit_label", color=dim_col)
                        build_renamable_input(
                            tag="input_info_unit",
                            default_value="?",
                            callback=on_info_unit_change,
                            width=60,
                            tooltip="Voxel intensity unit. Edit directly or click the dropdown arrow for presets.",
                            gui=self,
                        )
                        btn_preset = dpg.add_button(
                            label="\uf0d7",
                            tag="btn_info_unit_preset",
                            width=20,
                        )
                        if dpg.does_item_exist("icon_font_tag"):
                            dpg.bind_item_font(btn_preset, "icon_font_tag")
                        with click_menu(btn_preset):
                            dpg.add_text("Standard Presets", color=dim_col)
                            dpg.add_separator()
                            for label, u_val in STANDARD_UNITS:
                                dpg.add_selectable(
                                    label=label,
                                    callback=on_select_unit_preset,
                                    user_data=u_val,
                                )
                        build_tooltip(
                            btn_preset, "Select a standard unit preset", self, always_on=True
                        )
                        btn_unit_save = dpg.add_button(
                            label="\uf0c7",
                            tag="btn_info_unit_save",
                            width=20,
                            show=False,
                            callback=lambda: self.save_unit_sidecar(
                                self._get_active_viewer_info_target_id()
                            ),
                        )
                        if dpg.does_item_exist("icon_font_tag"):
                            dpg.bind_item_font(btn_unit_save, "icon_font_tag")
                        dpg.bind_item_theme(btn_unit_save, "icon_button_theme")
                        with dpg.tooltip(btn_unit_save):
                            dpg.add_text("", tag="info_unit_save_tooltip")
                        dpg.add_text("", tag="info_unit_source", color=dim_col)
                        with dpg.tooltip("info_unit_source"):
                            dpg.add_text("", tag="info_unit_source_tooltip")

                    self.create_labeled_field("Size", tag="info_size")
                    self.create_labeled_field("Spacing", tag="info_spacing")
                    self.create_labeled_field("Origin", tag="info_origin")
                    self.create_labeled_field("Matrix", tag="info_matrix")
                    with dpg.tooltip("info_matrix"):
                        dpg.add_text("...", tag="info_matrix_tooltip")
                    dpg.add_input_text(tag="info_memory", readonly=True, width=-1)
                dpg.add_spacer(height=5)
                self.build_visibility_controls()

    def _nav_applicable(self, tag):
        """False for a tool (plugin with is_applicable) that does not apply to
        the current image: its nav button is muted, still clickable."""
        plugin = next((p for p in self.plugins if p.plugin_id == tag), None)
        check = getattr(plugin, "is_applicable", None)
        if check is None:
            return True
        try:
            return bool(check(self.plugin_api))
        except Exception:
            # A plugin bug: keep its button normal, but tell it
            logger.warning(f"{tag}.is_applicable failed", exc_info=True)
            return True

    def _bind_nav_theme(self, tag):
        btn = f"nav_btn_{tag}"
        if not dpg.does_item_exist(btn):
            return
        if tag == self.active_tab:
            theme = "active_nav_button_theme"
        elif not self._nav_applicable(tag):
            theme = "theme_rounded_nav_muted"
        else:
            theme = "theme_rounded_nav"
        if dpg.does_item_exist(theme):
            dpg.bind_item_theme(btn, theme)

    def _fit_nav_button_height(self, column_h):
        """Nav button height so the tool buttons, the workspace icons and the
        bottom buttons fit the column: nav_btn_h, down to NAV_BTN_MIN_H on a
        short window. Measured from the last frame (0 before the first one)."""
        cfg_h = self.ui_cfg["layout"]["nav_btn_h"]
        cur = getattr(self, "_nav_btn_h", cfg_h)
        top_now = dpg.get_item_rect_size("nav_top_group")[1] if dpg.does_item_exist("nav_top_group") else 0
        n = len(self.nav_items)
        if not top_now or not n:
            return cur
        fixed = top_now - n * cur  # spacing + workspace icons
        # top group + bottom group (2 rows + 8 px) + 8 px gap between them
        fit = int((column_h - fixed - 16) // (n + 2))
        h = max(NAV_BTN_MIN_H, min(cfg_h, fit))
        if h != cur:
            self._nav_btn_h = h
            tags = [f"nav_btn_{t}" for _, t in self.nav_items]
            for tag in tags + ["btn_settings", "btn_beginner", "btn_help"]:
                if dpg.does_item_exist(tag):
                    dpg.set_item_height(tag, h)
        return h

    def set_panel_folded(self, key, folded, save=True):
        """Fold ("av" / "ch") a side panel to its title line; the tools panel
        above gets the freed height."""
        if folded:
            self.folded_panels.add(key)
        else:
            self.folded_panels.discard(key)
        set_title_folded(f"{key}_fold_arrow", folded)
        if save:
            self.controller.settings.data.setdefault("layout", {})["folded_panels"] = sorted(
                self.folded_panels
            )
            self.controller.save_settings()
        self.on_window_resize()

    def toggle_panel_folded(self, key):
        if key == "ch":
            self._ch_auto_folded = False  # a manual choice: resizing leaves it
        self.set_panel_folded(key, key not in self.folded_panels)

    def auto_fold_panels(self, window_h, relayout=True):
        """The Crosshair panel follows the window height: it folds when the
        window becomes shorter than AUTO_FOLD_BELOW_H (the tools panel is not
        squeezed) and unfolds when it grows back, if it was folded that way.
        At start, a short window folds it unless a fold choice is saved.
        Called on every resize; the automatic folds are not saved."""
        short = window_h < AUTO_FOLD_BELOW_H
        was_short = self._window_short
        self._window_short = short
        if short == was_short:
            return
        if was_short is None:  # start
            saved = self.controller.settings.data.get("layout", {}).get("folded_panels")
            fold = short and saved is None
        elif short:
            fold = "ch" not in self.folded_panels
        else:
            fold = False
            if not self._ch_auto_folded:
                return
        if fold:
            self._ch_auto_folded = True
            self.folded_panels.add("ch")
        elif short:
            return
        else:
            self._ch_auto_folded = False
            self.folded_panels.discard("ch")
        set_title_folded("ch_fold_arrow", "ch" in self.folded_panels)
        if relayout:
            self.on_window_resize()

    def build_sidebar_crosshair(self):
        cfg_c = self.ui_cfg["colors"]
        cfg_l = self.ui_cfg["layout"]

        with dpg.child_window(
            tag="ch_panel", border=True, no_scrollbar=True, no_scroll_with_mouse=True
        ):
            with dpg.group(indent=cfg_l["left_inner_m"]):
                dpg.add_spacer(height=5)
                build_collapsible_title(
                    "Crosshair",
                    cfg_c["text_header"],
                    "ch_fold_arrow",
                    lambda: self.toggle_panel_folded("ch"),
                    folded="ch" in self.folded_panels,
                )
                with dpg.group(tag="image_crosshair_group"):
                    self.create_labeled_field("Value", tag="info_val")
                    self.create_labeled_field("Voxel", tag="info_vox")
                    self.create_labeled_field("Coord", tag="info_phys")
                    self.create_labeled_field(
                        "ppm",
                        tag="info_ppm",
                        help_text="Pixels Per Millimeter: Current zoom scale.",
                    )
                    self.create_labeled_field(
                        "FOV",
                        tag="info_scale",
                        help_text="Field of View: Physical dimensions (mm) currently visible.",
                    )

    def create_labeled_field(self, label, tag, help_text=None):
        """Helper to create a labeled read-only input field."""
        dim_col = self.ui_cfg["colors"]["text_dim"]
        with dpg.group(horizontal=True):
            dpg.add_text(
                f"{label}:" if label else "", tag=f"{tag}_label", color=dim_col
            )
            if help_text:
                dpg.add_input_text(tag=tag, readonly=True, width=-28)
                build_help_button(help_text, self)
            else:
                dpg.add_input_text(tag=tag, readonly=True, width=-1)

    def build_visibility_controls(self):
        dim_col = self.ui_cfg["colors"]["text_dim"]
        with dpg.group(tag="visibility_controls"):
            with dpg.table(header_row=False, policy=dpg.mvTable_SizingFixedFit):
                dpg.add_table_column()
                dpg.add_table_column()
                with dpg.table_row():
                    dpg.add_checkbox(
                        label="Slice axis",
                        tag="check_axis",
                        callback=self.on_visibility_toggle,
                        user_data="axis",
                        default_value=True,
                    )
                    dpg.add_checkbox(
                        label="Profiles",
                        tag="check_profiles",
                        callback=self.on_visibility_toggle,
                        user_data="profiles",
                        default_value=True,
                        show=False,
                    )

                    build_help_button(
                        "Toggle display elements: Axis, Grid, Tracker, Crosshair, Scale Bar, Legend.",
                        self,
                    )
                    dpg.add_checkbox(
                        label="Pixels grid",
                        tag="check_grid",
                        callback=self.on_visibility_toggle,
                        user_data="grid",
                        default_value=False,
                    )
                with dpg.table_row():
                    dpg.add_checkbox(
                        label="Mouse tracker",
                        tag="check_tracker",
                        callback=self.on_visibility_toggle,
                        user_data="tracker",
                        default_value=True,
                    )
                    dpg.add_checkbox(
                        label="Crosshair",
                        tag="check_crosshair",
                        callback=self.on_visibility_toggle,
                        user_data="crosshair",
                        default_value=True,
                    )
                with dpg.table_row():
                    dpg.add_checkbox(
                        label="Scale bar",
                        tag="check_scalebar",
                        callback=self.on_visibility_toggle,
                        user_data="scalebar",
                        default_value=False,
                    )
                    dpg.add_checkbox(
                        label="Legend",
                        tag="check_legend",
                        callback=self.on_visibility_toggle,
                        user_data="legend",
                        default_value=False,
                    )
                for item, text, action in (
                    ("check_axis", "Slice axis on / off", "toggle_axis"),
                    ("check_grid", "Voxel grid on / off", "toggle_grid"),
                    ("check_scalebar", "Scale bar on / off", "toggle_scalebar"),
                    ("check_legend", "Color legend (off / two styles)", "toggle_legend"),
                ):
                    build_tooltip(item, text, self, shortcut=action)
                with dpg.table_row():
                    with dpg.group(horizontal=True):
                        dpg.add_text("Filename:", color=dim_col)
                        dpg.add_selectable(
                            label="Off",
                            tag="check_filename",
                            callback=self.on_visibility_toggle,
                            user_data="filename",
                            width=45,
                        )
                        build_help_button("Toggle filename text overlay.", self)
                    with dpg.group(horizontal=True):
                        dpg.add_text("Interp:", color=dim_col)
                        dpg.add_selectable(
                            label="Linear",
                            tag="check_interpolation",
                            callback=self.on_visibility_toggle,
                            user_data="interpolation",
                            width=55,
                        )
                        build_tooltip(
                            "check_interpolation",
                            "Pixelated zoom (nearest neighbor) on / off",
                            self,
                            shortcut="toggle_interp",
                        )
                        build_help_button(
                            "Interpolation: Linear (smooth), NN (pixelated), or Stripe (extreme zoom).",
                            self,
                        )

    def build_viewer_grid(self):
        """Creates the grid of slice viewers."""
        with dpg.child_window(
            tag="viewers_container",
            border=False,
            no_scrollbar=True,
            no_scroll_with_mouse=True,
        ):
            self.build_viewer_widget("V1")
            self.build_viewer_widget("V2")
            self.build_viewer_widget("V3")
            self.build_viewer_widget("V4")

    def build_viewer_widget(self, tag):
        viewer = self.controller.viewers[tag]
        with dpg.child_window(
            tag=f"win_{tag}", border=True, no_scrollbar=True, no_scroll_with_mouse=True
        ):
            with dpg.drawlist(tag=f"drawlist_{tag}", width=-1, height=-1):
                with dpg.draw_node(tag=viewer.img_node_tag):
                    dpg.draw_image(
                        viewer.texture_tag, [0, 0], [1, 1], tag=viewer.image_tag
                    )

                dpg.add_draw_node(tag=viewer.strips_a_tag)
                dpg.add_draw_node(tag=viewer.strips_b_tag)
                viewer.active_strips_node = viewer.strips_a_tag

                dpg.add_draw_node(tag=viewer.grid_a_tag)
                dpg.add_draw_node(tag=viewer.grid_b_tag)
                viewer.active_grid_node = viewer.grid_a_tag

                dpg.add_draw_node(tag=viewer.axis_a_tag)
                dpg.add_draw_node(tag=viewer.axis_b_tag)
                viewer.axes_nodes = [viewer.axis_a_tag, viewer.axis_b_tag]
                viewer.active_axes_idx = 0

                dpg.add_draw_node(tag=viewer.scale_bar_tag)
                dpg.add_draw_node(tag=viewer.crosshair_tag)
                dpg.add_draw_node(tag=viewer.legend_tag)
                dpg.add_draw_node(tag=viewer.contour_node_tag)
                dpg.add_draw_node(tag=viewer.profile_node_tag)
                dpg.add_draw_node(tag=viewer.landmark_node_tag)
                dpg.add_draw_node(tag=viewer.roi_handle_node_tag)
                dpg.add_draw_node(tag=viewer.vector_field_node_tag)
                dpg.add_draw_node(tag=viewer.tracker_tag)

            # Separate overlay child window for the slider + text, positioned absolutely
            with dpg.child_window(
                tag=f"win_slider_{tag}",
                width=58,
                height=-1,
                border=False,
                no_scrollbar=True,
                no_scroll_with_mouse=True,
                show=False,
            ) as slider_win_item:
                dpg.bind_item_theme(slider_win_item, "slider_overlay_theme")
                dpg.add_spacer(height=4)
                with dpg.group(horizontal=True, horizontal_spacing=4):
                    dpg.add_spacer(width=4)
                    # Column 1: Slice Slider
                    with dpg.group(horizontal=False, width=18):
                        dpg.add_slider_int(
                            vertical=True,
                            tag=f"slider_slice_{tag}",
                            width=18,
                            height=-35,
                            format="",
                            callback=self.on_viewer_slider_changed,
                            user_data=tag,
                        )
                        dpg.add_button(
                            label="+",
                            tag=f"btn_slice_inc_{tag}",
                            width=18,
                            height=18,
                            callback=self.on_viewer_slider_increment,
                            user_data=tag,
                        )
                        dpg.add_button(
                            label="-",
                            tag=f"btn_slice_dec_{tag}",
                            width=18,
                            height=18,
                            callback=self.on_viewer_slider_decrement,
                            user_data=tag,
                        )
                        txt_slice = dpg.add_text(
                            "", tag=f"slider_txt_{tag}", show=False
                        )
                        if dpg.does_item_exist("small_font_tag"):
                            dpg.bind_item_font(txt_slice, "small_font_tag")

                    # Column 2: Zoom Slider
                    with dpg.group(horizontal=False, width=18):
                        dpg.add_slider_float(
                            vertical=True,
                            tag=f"slider_zoom_{tag}",
                            width=18,
                            height=-35,
                            min_value=-3.0,
                            max_value=5.0,
                            format="",
                            callback=self.on_viewer_zoom_slider_changed,
                            user_data=tag,
                        )
                        dpg.add_button(
                            label="+",
                            tag=f"btn_zoom_inc_{tag}",
                            width=18,
                            height=18,
                            callback=self.on_viewer_zoom_increment,
                            user_data=tag,
                        )
                        dpg.add_button(
                            label="-",
                            tag=f"btn_zoom_dec_{tag}",
                            width=18,
                            height=18,
                            callback=self.on_viewer_zoom_decrement,
                            user_data=tag,
                        )
                        txt_zoom = dpg.add_text(
                            "", tag=f"slider_zoom_txt_{tag}", show=False
                        )
                        if dpg.does_item_exist("small_font_tag"):
                            dpg.bind_item_font(txt_zoom, "small_font_tag")

            # --- ORIGINAL TRUNCATED CODES PRESERVED BELOW ---
            # (tracker readout is drawn into viewer.tracker_tag, a draw_node
            # inside the drawlist above, alongside the legend/landmark/etc.
            # overlays - see SliceViewer._draw_tracker_text())
            col = self.controller.settings.data["colors"]["tracker_text"]

            # Beginner mode help text for non-active viewers
            viewer_help_tag = f"viewer_help_text_{tag}"
            mod = "Cmd" if sys.platform == "darwin" else "Ctrl"
            help_text = (
                "Scroll: Slice"
                f"\n{mod}+Scroll or key I & O: Zoom"
                f"\n{mod}+Drag: Pan"
                "\nShift + Move: win/level"
            )
            help_col = self.ui_cfg["colors"]["text_dim"]
            help_item = dpg.add_text(
                help_text, tag=viewer_help_tag, color=help_col, show=False
            )
            self.beginner_tags.append(viewer_help_tag)

            # filename
            dpg.add_text("", tag=f"filename_text_{tag}", color=col, show=False)

    def register_handlers(self):
        with dpg.handler_registry():
            dpg.add_mouse_wheel_handler(callback=self.interaction.on_mouse_scroll)
            dpg.add_mouse_drag_handler(callback=self.interaction.on_mouse_drag)
            dpg.add_mouse_release_handler(callback=self.interaction.on_mouse_release)
            dpg.add_key_press_handler(callback=self.interaction.on_key_press)
            dpg.add_key_release_handler(callback=self.interaction.on_key_release)
            dpg.add_mouse_click_handler(callback=self.interaction.on_mouse_click)
            dpg.add_mouse_move_handler(callback=self.interaction.on_mouse_move)
            # The wheel and the keys (held keys too) count as activity for the
            # frame throttle, like a mouse move: slicing with a still mouse
            # dropped to the 10 fps idle rate after 2 s
            dpg.add_mouse_wheel_handler(callback=self._mark_activity)
            dpg.add_key_down_handler(callback=self._mark_activity)

    def _mark_activity(self, sender=None, app_data=None):
        self._last_interaction_time = time.perf_counter()

    def cleanup(self, sender=None, app_data=None, user_data=None):
        # Terminate UI.
        # Note: History and Settings are automatically safely saved at the end of run()
        # when is_dearpygui_running() evaluates to False.
        dpg.stop_dearpygui()

    # ==========================================
    # 3. UI UPDATERS / SYNC LOGIC
    # ==========================================

    def sync_bound_ui(self):
        """Automatically pushes backend state to the UI based on the bindings dictionary."""
        viewer = self.context_viewer
        if not viewer or not viewer.view_state:
            return

        vs = viewer.view_state

        for tag, prop_name in self.bindings.items():
            if not dpg.does_item_exist(tag):
                continue

            # Safeguard: Do not overwrite text inputs if the user is currently typing in them
            if dpg.get_item_type(
                tag
            ) == "mvAppItemType::mvInputText" and dpg.is_item_focused(tag):
                continue

            if dpg.get_item_type(
                tag
            ) == "mvAppItemType::mvDragFloat" and dpg.is_item_active(tag):
                continue

            parts = prop_name.split(".")
            val = vs
            for p in parts:
                val = getattr(val, p, None)
                if val is None:
                    break

            if val is not None:
                current_ui_val = dpg.get_value(tag)

                # Format floats to clean strings for text boxes (like Window/Level)
                if isinstance(current_ui_val, str) and isinstance(val, (float, int)):
                    # Skip WW/WL if the image is RGB
                    if getattr(viewer.volume, "is_rgb", False) and prop_name in [
                        "display.ww",
                        "display.wl",
                        "display.min_threshold",
                    ]:
                        continue

                    formatted_val = f"{val:g}"
                    if current_ui_val != formatted_val:
                        dpg.set_value(tag, formatted_val)

                # Direct assignment for sliders, checkboxes, and combos
                else:
                    # TRI-STATE
                    if tag == "check_filename":
                        states = ["Off", "Short", "Full"]
                        dpg.configure_item(tag, label=states[val])
                    else:
                        # SAFEGUARD: If UI is a boolean checkbox but the value is an int, coerce to bool
                        if isinstance(current_ui_val, bool) and not isinstance(
                            val, bool
                        ):
                            val = bool(val)

                        if current_ui_val != val:
                            dpg.set_value(tag, val)

        # Sync the Fusion overlay values
        self.fusion_ui.sync_fusion_ui()
        sync_image_list_ui(self)

        # Sync Interpolation mode text
        if vs.display.use_voxel_strips:
            self._safe_configure("check_interpolation", label="Stripe")
        elif vs.display.pixelated_zoom:
            self._safe_configure("check_interpolation", label="NN")
        else:
            self._safe_configure("check_interpolation", label="Linear")

        self._safe_set("menu_item_pixelated", vs.display.pixelated_zoom)

    def refresh_rois_ui(self):
        """Pass-through bridge to the delegated ROI UI."""
        roi_plugin = next(
            (p for p in self.plugins if p.plugin_id == "roi_plugin"), None
        )
        if roi_plugin:
            roi_plugin._ui.refresh_rois_ui()

    def refresh_recent_menu(self):
        refresh_recent_menu(self)

    def refresh_rendering_menu(self):
        refresh_rendering_menu(self)

    def pan_viewers_by_delta(self, vs_id, dtx, dty, dtz):
        """Translates the 2D cameras to perfectly match the physical 3D shift."""
        for v in self.controller.viewers.values():
            if v.image_id == vs_id:
                ppm = v.get_pixels_per_mm()
                if v.orientation == ViewMode.AXIAL:
                    v.pan_offset[0] += dtx * ppm
                    v.pan_offset[1] += dty * ppm
                elif v.orientation == ViewMode.SAGITTAL:
                    v.pan_offset[0] += -dty * ppm
                    v.pan_offset[1] += -dtz * ppm
                elif v.orientation == ViewMode.CORONAL:
                    v.pan_offset[0] += dtx * ppm
                    v.pan_offset[1] += -dtz * ppm

    def _get_active_viewer_info_target_id(self) -> str | None:
        if not self.context_viewer:
            return None
        if self.active_viewer_show_fusion:
            vs = self.context_viewer.view_state
            ov_id = vs.display.overlay.image_id if vs else None
            if ov_id and ov_id in self.controller.volumes:
                return ov_id
        return self.context_viewer.image_id

    def on_toggle_active_viewer_fusion(self, sender=None, app_data=None, user_data=None):
        if not self.context_viewer or not self.context_viewer.view_state:
            return
        ov_id = self.context_viewer.view_state.display.overlay.image_id
        if ov_id and ov_id in self.controller.volumes:
            self.active_viewer_show_fusion = not self.active_viewer_show_fusion
            self.update_sidebar_info(self.context_viewer)
            self.controller.ui_needs_refresh = True

    def update_sidebar_info(self, viewer):
        has_image = (
            viewer is not None and viewer.view_state is not None
        )
        has_rois = (
            has_image
            and viewer is not None
            and viewer.view_state is not None
            and len(viewer.view_state.rois) > 0
        )

        self._set_enabled(
            has_image,
            "check_axis",
            "check_grid",
            "check_tracker",
            "check_crosshair",
            "check_scalebar",
            "check_legend",
            "check_filename",
            "check_interpolation",
            "check_show_contour",
        )

        # Profile Visibility Toggle
        has_profiles = (
            has_image and len(viewer.view_state.profiles) > 0
            if has_image and viewer is not None and viewer.view_state is not None
            else False
        )
        self._safe_configure("check_profiles", show=has_profiles)

        if not has_image:
            self._set_enabled(
                False,
                "combo_fusion_select",
                "slider_fusion_opacity",
                "input_fusion_threshold",
                "combo_fusion_mode",
                "btn_toggle_info_fusion",
            )

        # Handle early exit UI clearing
        if not has_image:
            self._safe_configure("btn_toggle_info_fusion", label="\uf0ec", enabled=False)
            if dpg.does_item_exist("btn_toggle_info_fusion"):
                dpg.bind_item_theme("btn_toggle_info_fusion", 0)
            if dpg.does_item_exist("text_tooltip_info_fusion"):
                dpg.set_value("text_tooltip_info_fusion", "No active image")
            for t in (
                "input_info_name",
                "input_info_unit",
                "info_unit_source",
                "info_size",
                "info_spacing",
                "info_origin",
                "info_memory",
                "info_voxel_type",
                "info_matrix",
                "info_val",
                "info_vox",
                "info_phys",
                "info_ppm",
                "info_scale",
            ):
                self._safe_set(t, "")

            self.fusion_ui.refresh_fusion_ui()
            self._active_image_path_full = ""
            self._refresh_active_image_path_bar()
            self._update_window_title()
            return

        assert viewer is not None

        ov_id = viewer.view_state.display.overlay.image_id if viewer.view_state else None
        has_overlay = bool(ov_id and ov_id in self.controller.volumes)

        if not has_overlay:
            self.active_viewer_show_fusion = False

        show_fusion = self.active_viewer_show_fusion and has_overlay
        target_id = ov_id if show_fusion else viewer.image_id
        vol = self.controller.volumes.get(target_id, viewer.volume)

        btn_tag = "btn_toggle_info_fusion"
        if dpg.does_item_exist(btn_tag):
            dpg.configure_item(btn_tag, label="\uf0ec", enabled=has_overlay)
            if show_fusion and dpg.does_item_exist("active_nav_button_theme"):
                dpg.bind_item_theme(btn_tag, "active_nav_button_theme")
            else:
                dpg.bind_item_theme(btn_tag, 0)
        if dpg.does_item_exist("text_tooltip_info_fusion"):
            if not has_overlay:
                tip = "No fusion image in active viewer"
            elif show_fusion:
                tip = "Showing Fusion image info (click to show Base image)"
            else:
                tip = "Showing Base image info (click to show Fusion image)"
            dpg.set_value("text_tooltip_info_fusion", tip)

        path = getattr(vol, "path", None)
        if isinstance(path, list):
            path = path[0] if path else None
        self._active_image_path_full = self._format_home_relative_abs_path(path)
        self._refresh_active_image_path_bar()
        self._update_window_title()
        if dpg.does_item_exist("input_info_name"):
            if not dpg.is_item_focused("input_info_name") and not dpg.is_item_active(
                "input_info_name"
            ):
                dpg.set_value("input_info_name", self.controller.get_image_name(target_id))
        if dpg.does_item_exist("info_name_number"):
            dpg.set_value(
                "info_name_number", f"({self.controller.image_number(target_id) or '?'})"
            )
        dpg.set_value("info_name_label", viewer.tag)
        dpg.set_value("info_voxel_type", info_voxel_type_text(vol))
        if dpg.does_item_exist("input_info_unit"):
            if not dpg.is_item_focused("input_info_unit") and not dpg.is_item_active(
                "input_info_unit"
            ):
                unit_val = getattr(vol, "unit", None)
                dpg.set_value("input_info_unit", unit_val if unit_val else "?")
        if dpg.does_item_exist("info_unit_source"):
            source_val = getattr(vol, "unit_source", None)
            dpg.set_value(
                "info_unit_source",
                f"({source_val})" if source_val and source_val != "Unknown" else "",
            )
            self._refresh_unit_sidecar_ui(vol)
        dpg.set_value("info_size", info_size_text(vol))
        dpg.set_value("info_spacing", fmt(vol.spacing, 4))
        dpg.set_value("info_origin", fmt(vol.origin, 2))
        dpg.set_value("info_matrix", vol.matrix_display_str)
        self._safe_set("info_matrix_tooltip", vol.matrix_tooltip_str)

        num_pixels = (
            vol.sitk_image.GetNumberOfPixels()
            if getattr(vol, "sitk_image", None)
            else getattr(vol.data, "size", 0)
        )
        dpg.set_value(
            "info_memory",
            f"{num_pixels:,} voxels    {vol.memory_mb:g} MB",
        )

        # 1. Update Fusion tab base image name
        self.fusion_ui.refresh_fusion_ui()

    def _reset_crosshair_info(self):
        for tag in ("info_phys", "info_vox", "info_val"):
            dpg.set_value(tag, "---")

    def update_sidebar_crosshair(self, viewer):
        if not viewer or not viewer.view_state:
            return
        vs, vol = viewer.view_state, viewer.volume
        phys = vs.camera.crosshair_phys_coord

        # Bulletproof Validation (Rule 2)
        if (
            phys is None
            or np.isscalar(phys)
            or len(np.shape(phys)) == 0
            or len(phys) < 3
        ):
            self._reset_crosshair_info()
            return

        try:
            # 1. Update Voxel & Physical Coords
            if vs.camera.crosshair_voxel is not None:
                if vol.num_timepoints > 1:
                    t_val = int(vs.camera.crosshair_voxel[3])
                    t_str = str(t_val)
                    if getattr(vol, "is_dvf", False):
                        t_str = ["dx", "dy", "dz"][t_val] if t_val < 3 else t_str
                    dpg.set_value(
                        "info_vox",
                        f"{vs.camera.crosshair_voxel[0]:.1f} {vs.camera.crosshair_voxel[1]:.1f} "
                        f"{vs.camera.crosshair_voxel[2]:.1f} {t_str}",
                    )
                else:
                    dpg.set_value("info_vox", fmt(vs.camera.crosshair_voxel[:3], 1))

            dpg.set_value("info_phys", fmt(phys, 1))

            # 2. Update Pixel Value (The Consolidated Call)
            info = self.controller.get_pixel_values_at_phys(
                viewer.image_id, phys, vs.camera.time_idx
            )

            if info is not None:
                time_idx = vs.camera.time_idx
                val_str = format_pixel_value(info["base_val"], vol, time_idx)

                if info["overlay_val"] is not None:
                    ov_vol = self.controller.volumes.get(vs.display.overlay.image_id)
                    val_str += f" ({format_pixel_value(info['overlay_val'], ov_vol, time_idx)})"

                if info["rois"]:
                    val_str += f"  {', '.join(info['rois'])}"

                dpg.set_value("info_val", val_str)
            else:
                dpg.set_value("info_val", "---")

            # 3. Update FOV and PPM
            ppm = vs.camera.target_ppm
            if ppm is None:
                ppm = viewer.get_pixels_per_mm()

            win_w, win_h = dpg.get_item_width(f"win_{viewer.tag}"), dpg.get_item_height(
                f"win_{viewer.tag}"
            )

            if ppm and ppm > 0 and win_w and win_h:
                dpg.set_value("info_scale", f"{win_w / ppm:.0f} x {win_h / ppm:.0f} mm")

            if ppm is not None:
                dpg.set_value("info_ppm", f"{round(ppm, 2):g} px/mm")

        except Exception:
            # If ANY math fails during rapid mouse manipulation, safely default to "---"
            logger.debug("crosshair info not updated", exc_info=True)
            self._reset_crosshair_info()

    def set_context_viewer(self, viewer):
        """Centralized helper to switch the Active Menu/Sidebar target."""
        if self.context_viewer == viewer:
            return

        if self.context_viewer:
            dpg.bind_item_theme(f"win_{self.context_viewer.tag}", "black_viewer_theme")

        # Safely deselect ROI if it doesn't belong to the new image
        roi_plugin = next(
            (p for p in self.plugins if p.plugin_id == "roi_plugin"), None
        )
        if roi_plugin:
            ctrl = roi_plugin._controller
            if ctrl.active_roi_id:
                if (
                    viewer.view_state
                    and ctrl.active_roi_id not in viewer.view_state.rois
                ):
                    ctrl.active_roi_id = None

        self.context_viewer = viewer

        if self.context_viewer:
            self._restore_or_seed_tab_for_image(viewer.image_id)

            show_xh = (
                self.context_viewer.view_state.camera.show_crosshair
                if self.context_viewer.view_state
                else False
            )
            theme = "active_black_viewer_theme" if show_xh else "black_viewer_theme"

            dpg.bind_item_theme(f"win_{self.context_viewer.tag}", theme)

            highlight_active_image_in_list(self, viewer.image_id)
            self.update_sidebar_info(viewer)
            self.update_sidebar_crosshair(viewer)
            self._update_viewer_help_texts()  # Update help texts when context viewer changes

            # Defer full panel refresh to next frame loop
            self.controller.ui_needs_refresh = True

    # ==========================================
    # 4. EVENT HANDLERS
    # ==========================================

    def _restore_or_seed_tab_for_image(self, image_id: str | None) -> None:
        """Switch to the tool tab last used on this image, or seed it with the
        currently active tab if this is the first time we're seeing it."""
        if not image_id:
            return
        last_tab = self.last_tab_for_image.get(image_id)
        if last_tab and last_tab != self.active_tab:
            self.on_nav_clicked(None, None, last_tab)
        else:
            self.last_tab_for_image.setdefault(image_id, self.active_tab)

    def on_toggle_beginner_mode(self, sender, app_data, user_data):
        self.is_beginner_mode = not self.is_beginner_mode
        valid_tags = []
        for tag in self.beginner_tags:
            if dpg.does_item_exist(tag):
                parent = self.tooltip_parent_map.get(tag)
                p_show = (
                    bool(dpg.get_item_configuration(parent).get("show", True))
                    if (parent and dpg.does_item_exist(parent))
                    else True
                )
                self._safe_configure(tag, show=(self.is_beginner_mode and p_show))
                valid_tags.append(tag)
        self.beginner_tags = valid_tags

        self.update_tooltip_delays()

        apply_help_field_widths(self.is_beginner_mode)

        if self.is_beginner_mode:
            dpg.bind_item_theme(sender, "theme_beginner_active")
        else:
            dpg.bind_item_theme(sender, "theme_beginner_btn")
        self._update_viewer_help_texts()  # Update help texts when beginner mode changes

        self.controller.ui_needs_refresh = True
        for plugin in self.plugins:
            self._call_plugin(plugin, "update", self.plugin_api)

        # Persist beginner mode in settings
        self.controller.settings.data.setdefault("behavior", {})[
            "beginner_mode"
        ] = self.is_beginner_mode
        self.controller.settings.save()

        self.show_status_message(
            f"Beginner Mode {'ON' if self.is_beginner_mode else 'OFF'}"
        )

    def update_tooltip_delays(self):
        """Updates activation delays on all registered icon tooltips."""
        from vvv.ui.ui_components import get_tooltip_delay

        delay = get_tooltip_delay(self, always_on=True)
        valid_icon_tags = []
        for tag in self.icon_tooltip_tags:
            if dpg.does_item_exist(tag):
                try:
                    parent = self.tooltip_parent_map.get(tag)
                    if parent and dpg.does_item_exist(parent):
                        p_show = bool(
                            dpg.get_item_configuration(parent).get("show", True)
                        )
                        dpg.configure_item(tag, delay=delay, show=p_show)
                    else:
                        dpg.configure_item(tag, delay=delay)
                except Exception:
                    logger.debug(f"tooltip {tag}: delay not set", exc_info=True)
                valid_icon_tags.append(tag)
        self.icon_tooltip_tags = valid_icon_tags

    def on_nav_clicked(self, sender, app_data, user_data):
        """Replaces on_tab_changed. Handles hiding/showing the content groups."""
        target_tab_tag = user_data
        self.active_tab = target_tab_tag

        if self.context_viewer and self.context_viewer.image_id:
            self.last_tab_for_image[self.context_viewer.image_id] = target_tab_tag

        # 1. Update Button Highlighting & Show/Hide Content
        for name, tag in self.nav_items:
            self._bind_nav_theme(tag)
            self._safe_configure(tag, show=(tag == target_tab_tag))

        # 2. Trigger the old UI layout logic
        is_roi = target_tab_tag in ["tab_rois", "roi_plugin"]
        self._is_roi_tab_active = is_roi

        hide_av = target_tab_tag in [
            "tab_rois",
            "registration_plugin",
            "roi_plugin",
            "dose_plugin",
            "intensity_plugin",
        ]
        self._hide_av_panel = hide_av

        if dpg.does_item_exist("av_panel"):
            dpg.configure_item("av_panel", show=not hide_av)

        self.controller.ui_needs_refresh = True
        self.on_window_resize()

    @staticmethod
    def _format_home_relative_abs_path(path):
        """Absolute path with the user's home directory collapsed to '~'.
        Works the same way on macOS/Linux/Windows since it relies on
        os.path.expanduser/abspath rather than a hardcoded separator."""
        if not path:
            return ""
        abs_path = os.path.abspath(path)
        home = os.path.expanduser("~")
        if home and (abs_path == home or abs_path.startswith(home + os.sep)):
            abs_path = "~" + abs_path[len(home) :]
        return abs_path

    def on_active_image_path_clicked(self, sender, app_data, user_data):
        if not self._active_image_path_full:
            return
        dpg.set_clipboard_text(self._active_image_path_full)
        self.show_status_message("Image path copied to clipboard")

    def on_copy_window_screenshot_clicked(self, sender, app_data, user_data):
        img = capture_whole_window()
        if img is not None:
            self._deliver_window_screenshot(img)
            return
        # OS screen grab failed (e.g. Wayland denies X11 grabs): read back
        # DearPyGui's own framebuffer instead (delivered on the next frame).
        try:
            capture_framebuffer_async(self._deliver_window_screenshot)
        except Exception:
            logger.debug("framebuffer capture failed", exc_info=True)
            self._deliver_window_screenshot(None)

    def _deliver_window_screenshot(self, img):
        if img is None:
            self.show_status_message("Could not capture window", color=[255, 100, 100])
            return
        if copy_image_to_clipboard(img):
            self.show_status_message("Screenshot copied to clipboard")
            return
        try:
            save_path = save_screenshot_to_file(img)
            self.show_status_message(f"Clipboard unavailable. Saved screenshot to {save_path.name}")
        except Exception:
            self.show_status_message("Failed to copy screenshot to clipboard", color=[255, 100, 100])

    def _refresh_active_image_path_bar(self):
        """Keeps the centered image-path label in the top menu bar in sync with
        the active viewer's full file path, truncating (with a full-path
        tooltip) it to fit between the menus and the layout buttons."""
        tag = "active_image_path_text"
        if not dpg.does_item_exist(tag) or not dpg.does_item_exist("menu_container"):
            return

        full_path = self._active_image_path_full
        tooltip_text = f"{full_path}\n(click to copy)" if full_path else ""
        self._safe_set("active_image_path_tooltip_text", tooltip_text)

        menu_w = dpg.get_item_width("menu_container") or 0
        status_w = 0
        if dpg.does_item_exist("global_status_text"):
            st_text = dpg.get_value("global_status_text")
            if st_text:
                st_size = dpg.get_text_size(st_text)
                if st_size:
                    status_w = st_size[0] + 15
        left_bound = 230 + status_w
        right_bound = menu_w - 128
        avail = right_bound - left_bound

        if not full_path or avail < 40:
            dpg.set_value(tag, "")
            return

        def text_width(s):
            size = dpg.get_text_size(s)
            return size[0] if size else None

        display_text = full_path
        while True:
            w = text_width(display_text)
            if w is None or w <= avail or len(display_text) <= 4:
                break
            display_text = "..." + display_text[4:]
        dpg.set_value(tag, display_text)

        text_w = text_width(display_text)
        x = left_bound if text_w is None else left_bound + max(0, (avail - text_w) / 2)
        dpg.set_item_pos(tag, [x, 6])

    def get_window_title(self) -> str:
        """Constructs the dynamic window title based on loaded images and the active viewer."""
        num_images = len(self.controller.view_states)
        img_word = "image" if num_images == 1 else "images"
        title_parts = [f"VVV --- {num_images} loaded {img_word}"]

        viewer = self.context_viewer
        if viewer and viewer.image_id and viewer.image_id in self.controller.volumes:
            vol = self.controller.volumes[viewer.image_id]
            path = vol.path
            if isinstance(path, list):
                path = path[0] if path else None
            base_name = self._format_home_relative_abs_path(path) if path else vol.name

            active_str = base_name
            ov_id = (
                viewer.view_state.display.overlay.image_id
                if viewer.view_state
                else None
            )
            if ov_id and ov_id in self.controller.volumes:
                ov_vol = self.controller.volumes[ov_id]
                active_str += f" + {ov_vol.name}"

            title_parts.append(f"Active: {active_str}")

        return " --- ".join(title_parts)

    def _update_window_title(self):
        """Updates the OS viewport window title."""
        try:
            if not dpg.is_viewport_ok():
                return
            dpg.set_viewport_title(self.get_window_title())
        except Exception:
            logger.debug("window title not set", exc_info=True)

    def on_window_resize(self):
        try:
            window_w = dpg.get_viewport_client_width()
            window_h = dpg.get_viewport_client_height()
        except Exception:
            return  # no viewport yet (the GUI is built before it is created)
        try:
            if not window_w or not window_h:
                return

            cfg = self.ui_cfg["layout"]
            m_t, m_l, m_r = cfg["menu_m_top"], cfg["menu_m_left"], cfg["menu_m_right"]
            self.auto_fold_panels(window_h, relayout=False)  # before the layout below

            if dpg.does_item_exist("menu_container"):
                dpg.set_item_pos("menu_container", [m_l, m_t])
                menu_w = window_w - m_l - m_r
                dpg.set_item_width("menu_container", menu_w)
                btn_y = 2
                if dpg.does_item_exist("btn_layout_1"):
                    dpg.set_item_pos("btn_layout_1", [menu_w - 30, btn_y])
                if dpg.does_item_exist("btn_layout_2"):
                    dpg.set_item_pos("btn_layout_2", [menu_w - 58, btn_y])
                if dpg.does_item_exist("btn_layout_4"):
                    dpg.set_item_pos("btn_layout_4", [menu_w - 86, btn_y])
                if dpg.does_item_exist("btn_screenshot"):
                    dpg.set_item_pos("btn_screenshot", [menu_w - 114, btn_y])

                self._refresh_active_image_path_bar()

            panels_y = m_t + cfg["menu_h"] + cfg["menu_m_bottom"]
            nav_w = cfg["nav_panel_w"]  # MUST match the width defined in build_sidebar

            l_x, l_w, l_h = (
                cfg["left_m_left"],
                cfg["side_panel_w"],
                window_h - panels_y - cfg["left_m_bottom"],
            )

            if dpg.does_item_exist("side_panel_outer"):
                dpg.set_item_pos("side_panel_outer", [l_x, panels_y])

                # --- Size the Nav Column ---
                if dpg.does_item_exist("nav_panel"):
                    dpg.set_item_height("nav_panel", l_h)
                    dpg.set_item_width("nav_panel", nav_w)

                    if dpg.does_item_exist("nav_top_group"):
                        dpg.set_item_pos(
                            "nav_top_group", [4, 1]
                        )  # 1px perfect nudge down

                    btn_h = self._fit_nav_button_height(l_h)
                    bot_h = 2 * btn_h + 8  # 2 rows of buttons + 1 gap (8px)
                    if dpg.does_item_exist("nav_bot_group"):
                        dpg.set_item_pos("nav_bot_group", [4, l_h - bot_h])

                # --- THE COMPUTED LAYOUT ENGINE ---
                hide_av = self._hide_av_panel
                folded = self.folded_panels
                ch_h = FOLDED_PANEL_H if "ch" in folded else cfg["panel_ch_h"]
                av_h = FOLDED_PANEL_H if "av" in folded else cfg["panel_av_h"]
                gap = cfg.get("sidebar_gap", 5)

                # Size the Tool Column
                col_w = l_w - nav_w - 2

                if hide_av:
                    if dpg.does_item_exist("av_panel"):
                        dpg.configure_item("av_panel", show=False)
                    if dpg.does_item_exist("spacer_av"):
                        dpg.configure_item("spacer_av", show=False)
                    top_h = l_h - ch_h - gap - 4
                else:
                    if dpg.does_item_exist("av_panel"):
                        dpg.configure_item("av_panel", show=True)
                        dpg.set_item_height("av_panel", av_h)
                    if dpg.does_item_exist("spacer_av"):
                        dpg.configure_item("spacer_av", show=True, height=gap)
                    top_h = l_h - av_h - ch_h - (gap * 2) - (4 + 5)

                if dpg.does_item_exist("spacer_ch"):
                    dpg.configure_item("spacer_ch", height=gap)

                top_h = max(100, int(top_h))

                if dpg.does_item_exist("top_panel"):
                    dpg.set_item_width("top_panel", col_w)
                    dpg.set_item_height("top_panel", top_h)

                if dpg.does_item_exist("av_panel"):
                    dpg.set_item_width("av_panel", col_w)

                if dpg.does_item_exist("ch_panel"):
                    dpg.set_item_width("ch_panel", col_w)
                    dpg.set_item_height("ch_panel", ch_h)

                # Recalculate inner width for all the sliders to adapt!
                inner_w = col_w - cfg["left_inner_m"] - cfg["right_inner_m"]

                if dpg.does_item_exist("roi_plugin_roi_list_window"):
                    detail_shown = dpg.does_item_exist(
                        "roi_plugin_roi_detail_header_group"
                    ) and dpg.is_item_shown("roi_plugin_roi_detail_header_group")
                    detail_h = cfg.get("roi_detail_h", 300) if detail_shown else 0

                    # Negative height: the list fills the panel down to its
                    # bottom, minus the detail panel and the separator below
                    # the list (whatever the rows above it)
                    dpg.set_item_width("roi_plugin_roi_list_window", inner_w)
                    dpg.set_item_height(
                        "roi_plugin_roi_list_window", -(detail_h + LIST_BOTTOM_H)
                    )

                    if dpg.does_item_exist("roi_plugin_roi_detail_window"):
                        dpg.set_item_height(
                            "roi_plugin_roi_detail_window", max(10, detail_h - 30)
                        )

            r_x = l_x + l_w + cfg["gap_center"]
            avail_w = window_w - r_x - cfg["right_m_right"]
            avail_h = window_h - panels_y - cfg["right_m_bottom"]
            quad_w, quad_h = avail_w // 2, avail_h // 2

            if dpg.does_item_exist("viewers_container"):
                dpg.set_item_pos("viewers_container", [r_x, panels_y])
                dpg.set_item_width("viewers_container", avail_w)
                dpg.set_item_height("viewers_container", avail_h)

            layout = self.active_layout
            visible_viewers = getattr(self, "visible_viewers", ["V1", "V2", "V3", "V4"])

            for tag in ["V1", "V2", "V3", "V4"]:
                if dpg.does_item_exist(f"win_{tag}"):
                    if layout == "4":
                        if tag == "V1":
                            x, y = 0, 0
                            w, h = quad_w, quad_h
                        elif tag == "V2":
                            x, y = quad_w, 0
                            w, h = avail_w - quad_w, quad_h
                        elif tag == "V3":
                            x, y = 0, quad_h
                            w, h = quad_w, avail_h - quad_h
                        else:  # tag == "V4"
                            x, y = quad_w, quad_h
                            w, h = avail_w - quad_w, avail_h - quad_h
                    elif layout == "2":
                        if len(visible_viewers) >= 2:
                            first_tag, second_tag = (
                                visible_viewers[0],
                                visible_viewers[1],
                            )
                        else:
                            first_tag, second_tag = "V1", "V2"

                        if tag == first_tag:
                            x, y = 0, 0
                            w, h = avail_w // 2, avail_h
                        elif tag == second_tag:
                            x, y = avail_w // 2, 0
                            w, h = avail_w - (avail_w // 2), avail_h
                        else:
                            x, y = 0, 0
                            w, h = 10, 10
                    else:  # layout == "1"
                        active_tag = visible_viewers[0] if visible_viewers else "V1"
                        if tag == active_tag:
                            x, y = 0, 0
                            w, h = avail_w, avail_h
                        else:
                            x, y = 0, 0
                            w, h = 10, 10

                    dpg.set_item_pos(f"win_{tag}", [x, y])
                    dpg.set_item_width(f"win_{tag}", w)
                    dpg.set_item_height(f"win_{tag}", h)

                    # Synchronize the viewer object's internal dimensions with the actual UI size.
                    # This is critical for accurate coordinate mapping during zoom/pan operations.
                    v_obj = self.controller.viewers[tag]
                    v_obj.quad_w, v_obj.quad_h = w, h

            self._update_viewer_help_texts()  # Recalculate positions for viewer help texts
        except Exception as e:
            # A layout bug must not stop the app, but must not be silent either
            self._report_frame_error(e)

    def _update_viewer_help_texts(self):
        """Manages visibility and positioning of help text in non-active viewers."""
        for tag in ["V1", "V2", "V3", "V4"]:
            viewer_help_tag = f"viewer_help_text_{tag}"
            if not dpg.does_item_exist(viewer_help_tag):
                continue

            viewer_obj = self.controller.viewers[tag]
            viewer_w = viewer_obj.quad_w
            viewer_h = viewer_obj.quad_h

            is_active_viewer = self.context_viewer and self.context_viewer.tag == tag

            win_tag = f"win_{tag}"
            is_win_shown = (
                dpg.is_item_shown(win_tag) if dpg.does_item_exist(win_tag) else True
            )

            should_show = (
                self.is_beginner_mode and not is_active_viewer and is_win_shown
            )

            dpg.configure_item(viewer_help_tag, show=should_show)
            if should_show:
                txt_val = dpg.get_value(viewer_help_tag) or ""
                help_text_size = dpg.get_text_size(txt_val)
                if help_text_size:
                    dpg.set_item_pos(
                        viewer_help_tag,
                        [
                            max(5, int((viewer_w - help_text_size[0]) / 2)),
                            max(5, int(viewer_h - help_text_size[1] - 10)),
                        ],
                    )

    def set_viewport_layout(self, layout, visible_viewers=None):
        self.active_layout = layout

        active_tag = self.context_viewer.tag if self.context_viewer else "V1"

        if visible_viewers and len(visible_viewers) > 0:
            self.visible_viewers = list(visible_viewers)
        elif layout == "4":
            self.visible_viewers = ["V1", "V2", "V3", "V4"]
        elif layout == "2":
            if active_tag in ("V3", "V4"):
                self.visible_viewers = ["V3", "V4"]
            else:
                self.visible_viewers = ["V1", "V2"]
        else:  # layout == "1"
            self.visible_viewers = [active_tag]

        show_map = {}
        for tag in ["V1", "V2", "V3", "V4"]:
            show = tag in self.visible_viewers
            show_map[f"win_{tag}"] = show

        for tag, show in show_map.items():
            if dpg.does_item_exist(tag):
                dpg.configure_item(tag, show=show)

        # Trigger layout size recalculation
        self.on_window_resize()

        # Set viewers dirty to redraw them
        for v_tag, show in show_map.items():
            viewer_tag = v_tag.replace("win_", "")
            if show:
                viewer = self.controller.viewers.get(viewer_tag)
                if viewer:
                    viewer.is_geometry_dirty = True
                    viewer.is_viewer_data_dirty = True

        self.controller.ui_needs_refresh = True

    def on_viewer_slider_changed(self, sender, app_data, user_data):
        tag = user_data
        viewer = self.controller.viewers.get(tag)
        if viewer and viewer.view_state:
            viewer._slider_active = True
            viewer.slice_idx = app_data
            viewer._slider_active = False

    def on_viewer_slider_increment(self, sender, app_data, user_data):
        tag = user_data
        viewer = self.controller.viewers.get(tag)
        if viewer and viewer.view_state:
            max_slices = viewer.get_display_num_slices()
            new_val = min(max_slices - 1, viewer.slice_idx + 1)
            viewer._slider_active = True
            viewer.slice_idx = new_val
            viewer._slider_active = False
            slider_tag = f"slider_slice_{tag}"
            if dpg.does_item_exist(slider_tag):
                dpg.set_value(slider_tag, new_val)

    def on_viewer_slider_decrement(self, sender, app_data, user_data):
        tag = user_data
        viewer = self.controller.viewers.get(tag)
        if viewer and viewer.view_state:
            new_val = max(0, viewer.slice_idx - 1)
            viewer._slider_active = True
            viewer.slice_idx = new_val
            viewer._slider_active = False
            slider_tag = f"slider_slice_{tag}"
            if dpg.does_item_exist(slider_tag):
                dpg.set_value(slider_tag, new_val)

    def on_viewer_zoom_slider_changed(self, sender, app_data, user_data):
        tag = user_data
        viewer = self.controller.viewers.get(tag)
        if viewer and viewer.view_state:
            new_zoom = 2.0**app_data

            canvas_w, canvas_h = viewer._get_canvas_size()
            cx = (canvas_w - viewer.mapper.margin_left * 2.0) / 2.0
            cy = (canvas_h - viewer.mapper.margin_top * 2.0) / 2.0

            oz = viewer.zoom
            viewer.zoom = new_zoom

            # Zoom from the center of the viewport window
            dx, dy = viewer.mapper.calculate_zoom_pan_delta(cx, cy, oz, new_zoom)
            viewer.pan_offset[0] += dx
            viewer.pan_offset[1] += dy

            win_w, win_h = viewer._get_window_dims()
            if win_w and viewer.volume:
                shape = viewer.get_slice_shape()
                sw, sh = viewer.volume.get_physical_aspect_ratio(viewer.orientation)
                viewer.mapper.update(
                    win_w,
                    win_h,
                    shape[1],
                    shape[0],
                    sw,
                    sh,
                    new_zoom,
                    viewer.pan_offset,
                )

            viewer.is_geometry_dirty = True
            viewer._mark_lazy_interaction()
            self.controller.sync.propagate_camera(viewer)

            # Prevent self-snapping
            viewer.last_consumed_ppm = viewer.get_pixels_per_mm()
            cent = viewer.get_center_physical_coord()
            if cent is not None:
                viewer.last_consumed_center = list(cent)

            # propagate_camera and get_center_physical_coord both call
            # mapper.update() with canvas dims, leaving mapper in wrong state.
            # Restore it so rapid successive zoom events use correct pmin.
            canvas_w, canvas_h = viewer._get_canvas_size()
            if canvas_w > 1 and viewer.volume:
                shape = viewer.get_slice_shape()
                sw, sh = viewer.volume.get_physical_aspect_ratio(viewer.orientation)
                viewer.mapper.update(
                    canvas_w,
                    canvas_h,
                    shape[1],
                    shape[0],
                    sw,
                    sh,
                    new_zoom,
                    viewer.pan_offset,
                )

            self.controller.ui_needs_refresh = True

    def on_viewer_zoom_increment(self, sender, app_data, user_data):
        tag = user_data
        viewer = self.controller.viewers.get(tag)
        if viewer and viewer.view_state:
            slider_zoom_tag = f"slider_zoom_{tag}"
            max_val = 5.0
            if dpg.does_item_exist(slider_zoom_tag):
                config = dpg.get_item_configuration(slider_zoom_tag)
                max_val = config.get("max_value", 5.0)
            current_s = np.log2(max(1e-5, viewer.zoom))
            new_s = min(max_val, current_s + 0.25)
            self.on_viewer_zoom_slider_changed(None, new_s, tag)
            if dpg.does_item_exist(slider_zoom_tag):
                dpg.set_value(slider_zoom_tag, new_s)

    def on_viewer_zoom_decrement(self, sender, app_data, user_data):
        tag = user_data
        viewer = self.controller.viewers.get(tag)
        if viewer and viewer.view_state:
            slider_zoom_tag = f"slider_zoom_{tag}"
            min_val = -3.0
            if dpg.does_item_exist(slider_zoom_tag):
                config = dpg.get_item_configuration(slider_zoom_tag)
                min_val = config.get("min_value", -3.0)
            current_s = np.log2(max(1e-5, viewer.zoom))
            new_s = max(min_val, current_s - 0.25)
            self.on_viewer_zoom_slider_changed(None, new_s, tag)
            if dpg.does_item_exist(slider_zoom_tag):
                dpg.set_value(slider_zoom_tag, new_s)

    def on_image_viewer_toggle(self, sender, value, user_data):
        img_id, v_tag = user_data["img_id"], user_data["v_tag"]

        if not value and self.controller.layout[v_tag] == img_id:
            # Checkbox was already active. Keep it checked and loop orientation.
            dpg.set_value(sender, True)

            viewer = self.controller.viewers.get(v_tag)
            if viewer:
                _cycle = {
                    ViewMode.AXIAL: ViewMode.SAGITTAL,
                    ViewMode.SAGITTAL: ViewMode.CORONAL,
                    ViewMode.CORONAL: ViewMode.AXIAL,
                }
                viewer.set_orientation(_cycle.get(viewer.orientation, ViewMode.AXIAL))
            return

        if value:
            self.controller.layout[v_tag] = img_id
            self.controller.ui_needs_refresh = True

    def on_set_all_viewers_image(self, img_id):
        for v_tag in ["V1", "V2", "V3", "V4"]:
            self.controller.layout[v_tag] = img_id
        self.controller.ui_needs_refresh = True

    def on_open_file_clicked(self, sender=None, app_data=None, user_data=None):
        file_paths = open_file_dialog("Open Medical Image(s)", multiple=True)
        if not file_paths:
            return

        if isinstance(file_paths, str):
            file_paths = [file_paths]

        # Route the whole list to the batch loader!
        self.tasks.append(load_batch_images_sequence(self, self.controller, file_paths))

    def on_file_drop(self, sender, app_data, user_data):
        if not app_data:
            return
        file_paths = list(app_data) if not isinstance(app_data, list) else app_data
        workspace_files = [p for p in file_paths if p.lower().endswith(".vvw")]
        image_files = [p for p in file_paths if not p.lower().endswith(".vvw")]
        # Images first, then each workspace in order (tasks run one after the
        # other): the last workspace takes precedence, the others keep their images
        if image_files:
            self.tasks.append(
                load_batch_images_sequence(self, self.controller, image_files)
            )
        for path in workspace_files:
            self.tasks.append(self.load_workspace_sequence(path))

    def open_dicom_plugin_window(self):
        dicom_plugin = next(
            (p for p in self.plugins if p.plugin_id == "dicom_plugin"), None
        )
        if dicom_plugin:
            dicom_plugin.show_window()

    def on_open_4d_sequence_clicked(self, sender=None, app_data=None, user_data=None):
        file_paths = open_file_dialog(
            "Select multiple images for 4D Sequence", multiple=True
        )
        if not file_paths:
            return

        if isinstance(file_paths, str):
            file_paths = [file_paths]

        if len(file_paths) > 0:
            # We bundle the files into the "4D:" magic string for the VolumeData parser!
            # Using quotes around each path ensures shlex handles spaces in filenames perfectly.
            magic_path_string = "4D:" + " ".join(f'"{p}"' for p in file_paths)
            self.tasks.append(
                load_single_image_sequence(self, self.controller, magic_path_string)
            )

    def on_visibility_toggle(self, sender, value, user_data):
        viewer = self.context_viewer
        if not viewer or not viewer.view_state:
            return
        vs = viewer.view_state

        if user_data == "legend":
            vs.camera.show_legend = 1 if value else 0
        elif user_data in (
            "axis",
            "grid",
            "tracker",
            "crosshair",
            "scalebar",
            "profiles",
        ):
            setattr(vs.camera, f"show_{user_data}", value)
        elif user_data == "filename":
            current = vs.camera.show_filename
            vs.camera.show_filename = (current + 1) % 3
            dpg.set_value(sender, False)
        elif user_data == "interpolation":
            if vs.display.use_voxel_strips:
                vs.display.use_voxel_strips = False
                vs.display.pixelated_zoom = False
            elif vs.display.pixelated_zoom:
                vs.display.pixelated_zoom = False
                vs.display.use_voxel_strips = True
            else:
                vs.display.pixelated_zoom = True
                vs.display.use_voxel_strips = False
            dpg.set_value(sender, False)

        self.controller.ui_needs_refresh = True

    def on_quick_save_image_clicked(self, vs_id):
        vol = self.controller.volumes.get(vs_id)
        if not vol:
            return
        if vol.file_paths and os.path.exists(vol.file_paths[0]):
            file_path = vol.file_paths[0]
            self.show_status_message(f"Saving {vol.name}...")
            self.controller.save_image_async(vs_id, file_path)
        else:
            self.on_save_image_clicked(vs_id)

    def on_save_image_clicked(self, vs_id):
        vol = self.controller.volumes[vs_id]

        start_dir = None
        if vol.file_paths and os.path.exists(vol.file_paths[0]):
            start_dir = os.path.dirname(os.path.abspath(vol.file_paths[0]))

        default_name = vol.name
        valid_exts = [
            ".nii",
            ".nii.gz",
            ".mhd",
            ".mha",
            ".nrrd",
            ".dcm",
            ".tif",
            ".png",
            ".jpg",
            ".his",
        ]
        if not any(default_name.lower().endswith(ext) for ext in valid_exts):
            default_name += ".nii.gz"

        file_path = save_file_dialog(
            "Save Image As", default_name=default_name, start_dir=start_dir
        )

        if file_path:
            self.show_status_message(f"Saving {vol.name}...")
            # Files written in a background thread (heavy compression)
            self.controller.save_image_async(vs_id, file_path)

    def workspace_view(self):
        """Viewport layout saved in a workspace (see FileManager.save_workspace)."""
        cv = self.context_viewer
        return {
            "layout": str(self.active_layout),
            "active_viewer": cv.tag if cv else None,
            "visible_viewers": list(getattr(self, "visible_viewers", None) or []),
        }

    def on_save_workspace_clicked(self, sender=None, app_data=None, user_data=None):
        file_path = save_file_dialog("Save VVV Workspace", default_name="workspace.vvw")

        if file_path:
            # Ensure it has the correct extension
            if not file_path.endswith(".vvw"):
                file_path += ".vvw"

            self._save_workspace_to(file_path)

    def _save_workspace_to(self, file_path):
        """Save the workspace; on an error (no write access, disk full) a dialog,
        and the current workspace (Save / Reload target) is unchanged."""
        try:
            self.controller.file.save_workspace(file_path, self.workspace_view())
        except Exception as e:
            logger.warning(f"Saving the workspace {file_path} failed", exc_info=True)
            self.show_message("Error", f"The workspace was not saved:\n{file_path}\n{e}")
            return False
        self.current_workspace_path = file_path
        self.workspace_image_ids = set(self.controller.view_states)
        self.refresh_workspace_bar()
        self.show_status_message(f"Workspace saved: {os.path.basename(file_path)}")
        return True

    def on_open_workspace_clicked(self, sender=None, app_data=None, user_data=None):
        file_path = open_file_dialog(
            "Open VVV Workspace", multiple=False, is_workspace=True
        )

        if isinstance(file_path, str):
            # current_workspace_path is set by the sequence, once the workspace is loaded
            self.tasks.append(load_workspace_sequence(self, self.controller, file_path))

    def on_save_workspace_current_clicked(
        self, sender=None, app_data=None, user_data=None
    ):
        if self.current_workspace_path:
            if self._save_workspace_to(self.current_workspace_path):
                self.controller.ui_needs_refresh = True
        else:
            self.on_save_workspace_clicked()

    def _unit_sidecar_path(self, vol):
        """The json side-car that holds the unit of vol, or None (no file)."""
        from vvv.core.sidecar import sidecar_path

        paths = getattr(vol, "file_paths", None) or []
        if not paths or not os.path.isfile(str(paths[0])):
            return None
        return sidecar_path(paths[0])

    def _refresh_unit_sidecar_ui(self, vol):
        """Unit row: the save icon (only for an unsaved unit) and the tooltips
        that tell where the unit is read from / saved to."""
        json_path = self._unit_sidecar_path(vol)
        unsaved = getattr(vol, "unit_source", None) == "modified, unsaved"
        self._safe_configure("btn_info_unit_save", show=bool(unsaved and json_path))
        if json_path:
            name = os.path.basename(json_path)
            self._safe_set(
                "info_unit_save_tooltip",
                f"Save the unit in {name}\n(side-car file next to the image; the image is not rewritten)",
            )
        source = getattr(vol, "sidecar_json_path", None)
        if unsaved:
            tip = "Unit changed in vvv, not saved yet."
            if json_path:
                tip += f"\nSave it alone (save icon) or with the image: it goes to\n{json_path}"
        elif source and getattr(vol, "unit_source", None) == os.path.basename(source):
            tip = f"Unit read from the side-car file next to the image:\n{source}\nSaved there again when the image or the unit is saved."
        else:
            tip = "Where the unit comes from."
        self._safe_set("info_unit_source_tooltip", tip)

    def save_unit_sidecar(self, vs_id):
        """Write only the unit to the image's json side-car (other keys kept)."""
        from vvv.core.sidecar import update_sidecar

        vol = self.controller.volumes.get(vs_id) if vs_id else None
        if vol is None or not self._unit_sidecar_path(vol):
            return
        try:
            path = update_sidecar(vol.file_paths[0], {"unit": getattr(vol, "unit", None)})
        except Exception as e:
            self.show_status_message(f"Unit not saved: {e}", color=[255, 100, 100])
            return
        vol.sidecar_json_path = path
        vol.unit_source = os.path.basename(path) if (path and vol.unit) else "Unknown"
        self.show_status_message(
            f"Unit saved in {os.path.basename(path)}" if path else "Unit removed"
        )
        self.controller.ui_needs_refresh = True

    def on_reload_workspace_clicked(self, sender=None, app_data=None, user_data=None):
        path = self.current_workspace_path
        if not path:
            return
        if not os.path.exists(path):
            self.show_status_message(
                f"Workspace not found: {os.path.basename(path)}",
                color=[255, 100, 100],
            )
            return
        self.reload_workspace()

    def reload_workspace(self):
        """Close the images of the current workspace and load it again; other
        images (another workspace, opened by hand) are kept."""
        path = self.current_workspace_path
        if not path:
            return
        for vs_id in list(self.workspace_image_ids):
            if vs_id in self.controller.view_states:
                self.controller.file.close_image(vs_id)
        self.workspace_image_ids = set()
        self.tasks.append(load_workspace_sequence(self, self.controller, path))

    def refresh_workspace_bar(self):
        """Sync the nav-column workspace icons and the menu item with current state."""
        has_path = bool(self.current_workspace_path)

        # --- Nav: Save / Reload icons only with a workspace file ---
        self._safe_configure("ws_nav_btn_save", show=has_path)
        self._safe_configure("ws_nav_btn_reload", show=has_path)

        # --- Nav: Save / Reload tooltips name the file (path + content summary) ---
        if self.current_workspace_path:
            path = self.current_workspace_path
            name = os.path.basename(path)
            n_images = len(self.controller.volumes)
            n_rois = sum(
                len(vs.rois)
                for vs in self.controller.view_states.values()
            )
            parts = []
            if n_images:
                parts.append(f"{n_images} image{'s' if n_images != 1 else ''}")
            if n_rois:
                parts.append(f"{n_rois} ROI{'s' if n_rois != 1 else ''}")
            summary = "  ·  ".join(parts) if parts else ""
            self._safe_set(
                "ws_save_tooltip_text", f"Save Workspace: {name}\n{path}\n{summary}"
            )
            self._safe_set(
                "ws_reload_tooltip_text",
                f"Reload Workspace: {name}\n{path}\n"
                "back to its last saved state (other images stay open)",
            )
            self._safe_configure(
                "menu_save_workspace", show=True, label=f"Save Workspace ({name})"
            )
            self._safe_configure(
                "menu_reload_workspace", show=True, label=f"Reload Workspace ({name})"
            )
        else:
            self._safe_set(
                "ws_save_tooltip_text", "Save Workspace\n(no workspace open)"
            )
            self._safe_set("ws_reload_tooltip_text", "Reload Workspace")
            self._safe_configure("menu_save_workspace", show=False)
            self._safe_configure("menu_reload_workspace", show=False)

    def on_global_reset_clicked(self, sender=None, app_data=None, user_data=None):
        for vs_id in self.controller.view_states:
            self.controller.reset_image_view(vs_id, hard=False)
        self.controller.ui_needs_refresh = True

    def on_global_center_clicked(self, sender=None, app_data=None, user_data=None):
        if self.context_viewer:
            self.context_viewer.action_center_view()
        else:
            for v in self.controller.viewers.values():
                if v.image_id:
                    v.action_center_view()

    # ==========================================
    # 5. MODALS & POPUPS
    # ==========================================

    def show_message(self, title, message):
        show_message(title, message)

    def show_status_message(self, message, duration=3.0, color=None):
        show_status_message(self, message, duration, color)

    def show_help_window(self):
        show_help_window(self)

    def load_workspace_sequence(self, file_path):
        """Wrapper to pass the CLI workspace request into the external Sequence Manager
        (it sets current_workspace_path once the workspace is loaded)."""
        return load_workspace_sequence(self, self.controller, file_path)

    def create_boot_sequence(
        self, image_tasks, sync=False, link_all=False, link_all_wl=False
    ):
        """Wrapper to pass the CLI boot request into the external Sequence Manager."""
        return create_boot_sequence(
            self, self.controller, image_tasks, sync, link_all, link_all_wl
        )

    def _refresh_all_ui_panels(self):
        """Consolidated handler to rebuild all dynamic side panels."""
        if self.controller.ui_needs_layout_rebuild:
            from vvv.ui.ui_theme import build_ui_config

            self.ui_cfg = build_ui_config(self.controller)
            self.on_window_resize()
            self.controller.ui_needs_layout_rebuild = False

        self.build_vertical_nav()
        refresh_image_list_ui(self)
        refresh_sync_ui(self)
        self.refresh_rois_ui()
        self.fusion_ui.refresh_fusion_ui()
        self.contours_ui.refresh_contours_ui()

        self.refresh_rendering_menu()

        # Safely update the sidebar between frames when the DPG stack is completely empty!
        self.update_sidebar_info(self.context_viewer)

    def run(self, boot_generator=None, debug=False):
        self.controller.debug_mode = debug
        # Callbacks are queued by DPG and run by _run_dpg_callbacks() in the loop
        dpg.configure_app(manual_callback_management=True)
        dpg.setup_dearpygui()

        if not dpg.does_item_exist("global_texture_registry"):
            with dpg.texture_registry(show=False, tag="global_texture_registry"):
                pass

        dpg.show_viewport()
        dpg.set_primary_window("PrimaryWindow", True)
        self._update_window_title()

        # Force the initial layout calculation now that the viewport has physical dimensions!
        self.on_window_resize()

        for _ in range(3):
            dpg.render_dearpygui_frame()
            self._run_dpg_callbacks()

        install_os_drop(self.on_file_drop)
        # Always run the shutdown (save history/settings) even if the loop dies
        try:
            if boot_generator:
                while self._step_task(boot_generator):
                    dpg.render_dearpygui_frame()
                    self._run_dpg_callbacks()

            debug_overlay = DebugOverlay(self.controller) if debug else None
            last_frame_time = time.perf_counter()

            while dpg.is_dearpygui_running():
                try:
                    self._run_dpg_callbacks()
                    last_frame_time = self._throttle_frame(last_frame_time)

                    # Process thread-safe callbacks scheduled from background threads
                    callbacks_to_run = []
                    with self._main_thread_lock:
                        while self._main_thread_callbacks:
                            callbacks_to_run.append(self._main_thread_callbacks.popleft())
                    for cb in callbacks_to_run:
                        try:
                            cb()
                        except Exception as cb_err:
                            import sys

                            logger.exception(
                                f"Error executing scheduled main-thread callback: {cb_err}",
                            )
                    if debug_overlay:
                        debug_overlay.update()

                    if time.time() > self.status_message_expire_time:
                        if dpg.does_item_exist("global_status_text"):
                            dpg.set_value("global_status_text", "")
                        self.status_message_expire_time = float("inf")

                    if self.tasks and not self._step_task(self.tasks[0]):
                        self.tasks.pop(0)

                    # Status messages are polled every frame so they appear immediately
                    # Read and clear in one statement: a message or refresh request
                    # set from now on (this refresh, plugins, a worker thread) is
                    # kept for the next frame instead of being lost.
                    msg, self.controller.status_message = self.controller.status_message, None
                    if msg:
                        text, level = msg if isinstance(msg, tuple) else (msg, None)
                        color = self.ui_cfg["colors"].get(level) if level else None
                        self.show_status_message(text, color=color)
                    self._update_fast_render_notice()
                    self._update_memory_warning()

                    ui_dirty, self.controller.ui_needs_refresh = (
                        self.controller.ui_needs_refresh,
                        False,
                    )
                    self.ui_dirty_this_frame = ui_dirty  # what plugins see this frame
                    if ui_dirty:
                        self._refresh_all_ui_panels()

                    self.interaction.update_trackers()
                    self.sync_bound_ui()

                    # Update Plugins (only when state has changed)
                    if self.plugin_api.is_dirty:
                        for plugin in self.plugins:
                            self._call_plugin(plugin, "update", self.plugin_api)

                    # Call tick on plugins (e.g. for high-frequency progress indicators)
                    for plugin in self.plugins:
                        if hasattr(plugin, "tick"):
                            self._call_plugin(plugin, "tick")

                    self.controller.tick()
                except Exception as e:
                    self._report_frame_error(e)

                dpg.render_dearpygui_frame()
        finally:
            self._shutdown()

    def _throttle_frame(self, last_frame_time):
        """Sleep to the frame rate the activity needs: 60 fps while working or
        interacting, 10 fps when idle in the window, 5 fps outside it.
        Returns the new frame start time."""
        t_now = time.perf_counter()

        # Detect activity/necessity to run at full speed
        has_active_tasks = (
            len(self.tasks) > 0
            or len(self._main_thread_callbacks) > 0
            or len(self.controller._main_commits) > 0
            or self.controller.ui_needs_refresh
        )

        # Get mouse position and viewport boundaries
        mx, my = dpg.get_mouse_pos(local=False)
        vw = dpg.get_viewport_width()
        vh = dpg.get_viewport_height()

        # Check if mouse is inside the window
        mouse_in_viewport = (0 <= mx <= vw) and (0 <= my <= vh)

        # Did mouse position change?
        mouse_moved = (mx, my) != self._last_mouse_pos
        if mouse_moved:
            self._last_mouse_pos = (mx, my)

        # Check if any mouse button is down
        mouse_clicked = False
        for btn in range(3):
            if dpg.is_mouse_button_down(btn):
                mouse_clicked = True
                break

        if mouse_moved or mouse_clicked or has_active_tasks:
            self._last_interaction_time = t_now

        # Set dynamic FPS target
        if has_active_tasks:
            target_fps = 60.0
        elif not mouse_in_viewport:
            # Hovering outside or window minimized/backgrounded: extremely low rate to save CPU
            target_fps = 5.0
        elif t_now - self._last_interaction_time > 2.0:
            # Inside viewport but completely inactive/idle: low rate
            target_fps = 10.0
        else:
            target_fps = 60.0

        frame_budget = 1.0 / target_fps
        t_elapsed = t_now - last_frame_time
        t_sleep = frame_budget - t_elapsed
        if t_sleep > 0.001:
            time.sleep(t_sleep)
        return time.perf_counter()

    def _shutdown(self):
        wait_for_must_finish()  # a save cut at exit leaves a truncated file
        for plugin in self.plugins:
            self._call_plugin(plugin, "save_settings", self.plugin_api)
            self._call_plugin(plugin, "destroy")

        cleanup_os_drop()  # null GLFW drop callback before DPG destroys the window

        auto_save = self.controller.settings.data.get("behavior", {}).get(
            "auto_save_history", True
        )

        if auto_save:
            for vs_id in list(self.controller.view_states.keys()):
                try:
                    self.controller.history.save_image_state(
                        self.controller, vs_id, save=False
                    )
                except Exception:
                    traceback.print_exc()
            try:
                self.controller.history.save()  # once, not once per image
            except Exception:
                traceback.print_exc()

        self.controller.save_settings()
        dpg.destroy_context()

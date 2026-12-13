import logging
import math
import numpy as np
from vvv.utils import (
    ProfileInteractionMode,
    RoiInteractionMode,
    LandmarkInteractionMode,
    ViewMode,
    voxel_to_slice,
    slice_to_voxel,
)
from vvv.ui.drawing import world_to_screen_pos
import dearpygui.dearpygui as dpg
from vvv.ui.ui_components import REGISTERED_INPUT_FILTER_TAGS

logger = logging.getLogger(__name__)

# Keys forced up: a key whose release vvv never gets (a native file dialog, an
# app switch with Cmd+Tab) stays down for ImGui; it is read as up until it is
# pressed again (on_key_press)
_overridden_keys = {}


def key_down(key):
    """dpg.is_key_down, except for the keys forced up. vvv reads the keyboard
    here only: the modifiers once a frame (InteractionManager.modifiers, also
    PluginAPI.get_modifiers)."""
    if key in _overridden_keys:
        return _overridden_keys[key]
    return dpg.is_key_down(key)


# ImGui's key codes (ImGuiKey_NamedKey_BEGIN = 512, below the 4096 modifier
# flags): is_key_down on any other number reads outside ImGui's key table (it
# crashed CI runs on Windows). A few DPG names keep old GLFW codes, below 512
# (mvKey_LWin 343, mvKey_Prior 266, ...): they are not keys for is_key_down.
IMGUI_KEY_MIN, IMGUI_KEY_MAX = 512, 4095

# Left / Right Super (Cmd on macOS, Win on Windows) in ImGui's key codes: DPG
# has no name for them, and its mvKey_LWin / mvKey_RWin (343 / 347) are GLFW
# codes, outside the key table
KEY_LSUPER = dpg.mvKey_LControl + 3  # ImGuiKey_LeftSuper (530)
KEY_RSUPER = dpg.mvKey_RControl + 3  # ImGuiKey_RightSuper (534)

# Every key code, for clear_modifier_overrides: the named ones and the Super
# keys (unnamed: a Cmd stuck after a native file dialog must be cleared too)
_ALL_KEYS = sorted(
    {
        v
        for n, v in vars(dpg).items()
        if n.startswith("mvKey_") and isinstance(v, int) and IMGUI_KEY_MIN <= v <= IMGUI_KEY_MAX
    }
    | {KEY_LSUPER, KEY_RSUPER}
)


def is_super_down():
    return key_down(KEY_LSUPER) or key_down(KEY_RSUPER)


def clear_modifier_overrides():
    for k in _ALL_KEYS:
        try:
            if dpg.is_key_down(k):
                _overridden_keys[k] = False
        except Exception:
            pass


def clear_pan_modifier_overrides():
    for k in [KEY_LSUPER, KEY_RSUPER, dpg.mvKey_LControl, dpg.mvKey_RControl]:
        try:
            if dpg.is_key_down(k):
                _overridden_keys[k] = False
        except Exception:
            pass


class NavigationTool:
    """The default tool for panning, zooming, Window/Level, and crosshair navigation."""

    def __init__(self, manager):
        self.manager = manager
        self.drag_viewer = None
        # Profile drag state
        self.profile_drag_start_p1 = None
        self.profile_drag_start_p2 = None
        self.profile_drag_start_mouse_phys = None
        self.is_pan_drag = False
        self.last_pan_time = 0.0
        # ROI drag state
        self.roi_drag_start_center = None
        self.roi_drag_start_origin = None
        self.roi_drag_start_bbox = None
        self.roi_drag_start_mouse_phys = None
        self.roi_drag_id = None
        self.roi_drag_was_contour = False
        self.roi_drag_action = None
        self.roi_drag_start_radius = None

    def on_click(self, button):
        # Allow Left, Middle, and Right clicks to lock the viewer for dragging
        if button not in (
            dpg.mvMouseButton_Left,
            dpg.mvMouseButton_Middle,
            dpg.mvMouseButton_Right,
        ):
            return

        viewer = self.manager.get_hovered_viewer()
        if not viewer:
            return

        # Lock in the target for dragging
        self.drag_viewer = viewer
        self.manager.gui.set_context_viewer(viewer)

        # Handle Profile Manipulation Grab
        if (
            button == dpg.mvMouseButton_Left
            and viewer.profile_mode == ProfileInteractionMode.IDLE
        ):
            p_id, handle_key = self.manager._check_profile_handle_hover(viewer)
            if p_id:
                viewer.profile_mode = ProfileInteractionMode.MANIPULATING
                viewer.active_profile_id, viewer.active_handle = p_id, handle_key

                # Initialize delta-drag state for segment movement
                if handle_key == "middle":
                    p = viewer.view_state.profiles[p_id]
                    self.profile_drag_start_p1 = p.pt1_phys.copy()
                    self.profile_drag_start_p2 = p.pt2_phys.copy()

                    px, py = viewer.get_mouse_slice_coords(ignore_hover=True)
                    if px is not None:
                        shape = viewer.get_slice_shape()
                        v = slice_to_voxel(
                            px, py, viewer.slice_idx, viewer.orientation, shape
                        )
                        self.profile_drag_start_mouse_phys = (
                            viewer.view_state.display_to_world(
                                np.array(v), is_buffered=viewer._is_buffered()
                            )
                        )
                # Trigger the viewer's anchor
                self.drag_viewer.on_mouse_down()
                return

        # Handle ROI Spheroid Grab
        if (
            button == dpg.mvMouseButton_Left
            and hasattr(viewer, "roi_mode")
            and viewer.roi_mode == RoiInteractionMode.IDLE
        ):
            roi_res = self.manager._check_roi_hover(viewer)
            if roi_res:
                roi_id, part = roi_res
                viewer.roi_mode = RoiInteractionMode.MANIPULATING
                self.roi_drag_id = roi_id
                self.roi_drag_action = part

                vs = viewer.view_state
                roi_state = vs.rois[roi_id]
                is_spheroid = getattr(roi_state, "is_spheroid", False)
                is_box = getattr(roi_state, "is_box", False)
                if is_spheroid:
                    self.roi_drag_start_radius_x = getattr(roi_state, "spheroid_radius_x", None) or getattr(roi_state, "spheroid_radius", None) or 10.0
                    self.roi_drag_start_radius_y = getattr(roi_state, "spheroid_radius_y", None) or getattr(roi_state, "spheroid_radius", None) or 10.0
                    self.roi_drag_start_radius_z = getattr(roi_state, "spheroid_radius_z", None) or getattr(roi_state, "spheroid_radius", None) or 10.0
                    self.roi_drag_start_center = np.array(roi_state.spheroid_center)
                else: # is_box
                    self.roi_drag_start_radius_x = getattr(roi_state, "box_size_x", 20.0) / 2.0
                    self.roi_drag_start_radius_y = getattr(roi_state, "box_size_y", 20.0) / 2.0
                    self.roi_drag_start_radius_z = getattr(roi_state, "box_size_z", 20.0) / 2.0
                    self.roi_drag_start_center = np.array(roi_state.box_center)

                roi_vol = self.manager.controller.volumes.get(roi_id)
                self.roi_drag_start_origin = np.array(roi_vol.origin)
                self.roi_drag_start_bbox = tuple(roi_vol.roi_bbox)

                # Check if it was contour mode
                self.roi_drag_was_contour = getattr(roi_state, "is_contour", False)
                if self.roi_drag_was_contour:
                    roi_state.is_contour = False

                px, py = viewer.get_mouse_slice_coords(ignore_hover=True)
                if px is not None:
                    shape = viewer.get_slice_shape()
                    v = slice_to_voxel(
                        px, py, viewer.slice_idx, viewer.orientation, shape
                    )
                    self.roi_drag_start_mouse_phys = viewer.view_state.display_to_world(
                        np.array(v), is_buffered=viewer._is_buffered()
                    )
                self.drag_viewer = viewer
                self.drag_viewer.on_mouse_down()
                return

        # Handle Landmark Grab
        if (
            button == dpg.mvMouseButton_Left
            and hasattr(viewer, "landmark_mode")
            and viewer.landmark_mode == LandmarkInteractionMode.IDLE
        ):
            lm_id = self.manager._check_landmark_hover(viewer)
            if lm_id:
                viewer.landmark_mode = LandmarkInteractionMode.MANIPULATING
                viewer.active_landmark_id = lm_id
                self.drag_viewer = viewer
                self.drag_viewer.on_mouse_down()
                return

        # Trigger the viewer's anchor
        self.drag_viewer.on_mouse_down()

        mods = self.manager.modifiers
        is_pan_mod = mods["cmd"] or mods["ctrl"]
        self.is_pan_drag = (is_pan_mod and button == dpg.mvMouseButton_Left) or (
            button == dpg.mvMouseButton_Middle
        )

        # Crosshair snap ONLY on un-modified Left Click
        if button == dpg.mvMouseButton_Left and not mods["shift"] and not is_pan_mod:
            px, py = viewer.get_mouse_slice_coords(ignore_hover=True)
            if px is not None:
                viewer.update_crosshair_data(px, py)
                self.manager.controller.sync.propagate_sync(viewer.image_id)

    def on_drag(self, drag_data):
        if self.drag_viewer:
            if self.drag_viewer.profile_mode == ProfileInteractionMode.MANIPULATING:
                px, py = self.drag_viewer.get_mouse_slice_coords(
                    ignore_hover=True, allow_outside=True
                )
                if px is not None:
                    vs = self.drag_viewer.view_state
                    p = vs.profiles[self.drag_viewer.active_profile_id]

                    # Calculate physical position directly from slice coords for smoother manipulation
                    shape = self.drag_viewer.get_slice_shape()
                    v = slice_to_voxel(
                        px,
                        py,
                        self.drag_viewer.slice_idx,
                        self.drag_viewer.orientation,
                        shape,
                    )
                    phys = vs.display_to_world(
                        np.array(v), is_buffered=self.drag_viewer._is_buffered()
                    )

                    if phys is None:
                        return

                    if self.drag_viewer.active_handle == "start":
                        p.pt1_phys = phys
                    elif self.drag_viewer.active_handle == "end":
                        p.pt2_phys = phys
                    elif self.drag_viewer.active_handle == "middle":
                        if (
                            self.profile_drag_start_mouse_phys is not None
                            and self.profile_drag_start_p1 is not None
                            and self.profile_drag_start_p2 is not None
                        ):
                            delta = phys - self.profile_drag_start_mouse_phys
                            p.pt1_phys = self.profile_drag_start_p1 + delta
                            p.pt2_phys = self.profile_drag_start_p2 + delta

                    # Trigger real-time plot update
                    self._update_profile_plot(p)
                    vs.is_geometry_dirty = True
                return

            if (
                hasattr(self.drag_viewer, "roi_mode")
                and self.drag_viewer.roi_mode == RoiInteractionMode.MANIPULATING
            ):
                px, py = self.drag_viewer.get_mouse_slice_coords(
                    ignore_hover=True, allow_outside=True
                )
                if px is not None:
                    vs = self.drag_viewer.view_state
                    roi_id = self.roi_drag_id
                    if roi_id in vs.rois:
                        roi_state = vs.rois[roi_id]
                        roi_vol = self.manager.controller.volumes.get(roi_id)
                        base_vol = self.manager.controller.volumes.get(
                            self.drag_viewer.image_id
                        )

                        if roi_vol and base_vol:
                            shape = self.drag_viewer.get_slice_shape()
                            v = slice_to_voxel(
                                px,
                                py,
                                self.drag_viewer.slice_idx,
                                self.drag_viewer.orientation,
                                shape,
                            )
                            curr_mouse_phys = vs.display_to_world(
                                np.array(v), is_buffered=self.drag_viewer._is_buffered()
                            )
                            if (
                                curr_mouse_phys is None
                                or self.roi_drag_start_mouse_phys is None
                                or self.roi_drag_start_center is None
                            ):
                                return

                            is_spheroid = getattr(roi_state, "is_spheroid", False)
                            if getattr(self, "roi_drag_action", "center") == "border":
                                diff_phys_start = self.roi_drag_start_mouse_phys - self.roi_drag_start_center
                                d_start = max(1.0, float(np.linalg.norm(diff_phys_start)))
                                diff_phys_curr = curr_mouse_phys - self.roi_drag_start_center
                                d_curr = float(np.linalg.norm(diff_phys_curr))
                                scale = d_curr / d_start
                                new_r_x = max(0.5, getattr(self, "roi_drag_start_radius_x", 10.0) * scale)
                                new_r_y = max(0.5, getattr(self, "roi_drag_start_radius_y", 10.0) * scale)
                                new_r_z = max(0.5, getattr(self, "roi_drag_start_radius_z", 10.0) * scale)
                                if is_spheroid:
                                    roi_state.spheroid_radius_x = new_r_x
                                    roi_state.spheroid_radius_y = new_r_y
                                    roi_state.spheroid_radius_z = new_r_z
                                    roi_state.spheroid_radius = new_r_x
                                else: # is_box
                                    roi_state.box_size_x = new_r_x * 2.0
                                    roi_state.box_size_y = new_r_y * 2.0
                                    roi_state.box_size_z = new_r_z * 2.0

                                # Find roi_plugin to update sliders and mask
                                roi_plugin = next(
                                    (
                                        p
                                        for p in self.manager.gui.plugins
                                        if p.plugin_id == "roi_plugin"
                                    ),
                                    None,
                                )
                                if roi_plugin and hasattr(roi_plugin, "_ui"):
                                    if is_spheroid:
                                        slider_x_tag = roi_plugin._ui._t(f"slider_roi_radius_x_{roi_id}")
                                        slider_y_tag = roi_plugin._ui._t(f"slider_roi_radius_y_{roi_id}")
                                        slider_z_tag = roi_plugin._ui._t(f"slider_roi_radius_z_{roi_id}")
                                        if dpg.does_item_exist(slider_x_tag):
                                            dpg.set_value(slider_x_tag, new_r_x)
                                        if dpg.does_item_exist(slider_y_tag):
                                            dpg.set_value(slider_y_tag, new_r_y)
                                        if dpg.does_item_exist(slider_z_tag):
                                            dpg.set_value(slider_z_tag, new_r_z)
                                    else: # is_box
                                        slider_x_tag = roi_plugin._ui._t(f"slider_roi_box_size_x_{roi_id}")
                                        slider_y_tag = roi_plugin._ui._t(f"slider_roi_box_size_y_{roi_id}")
                                        slider_z_tag = roi_plugin._ui._t(f"slider_roi_box_size_z_{roi_id}")
                                        if dpg.does_item_exist(slider_x_tag):
                                            dpg.set_value(slider_x_tag, new_r_x * 2.0)
                                        if dpg.does_item_exist(slider_y_tag):
                                            dpg.set_value(slider_y_tag, new_r_y * 2.0)
                                        if dpg.does_item_exist(slider_z_tag):
                                            dpg.set_value(slider_z_tag, new_r_z * 2.0)

                                # Hybrid update: update mask in real-time ONLY if size is small enough
                                if max(new_r_x, new_r_y, new_r_z) < 100.0:
                                    if roi_plugin:
                                        if is_spheroid:
                                            roi_plugin._controller.update_spheroid_mask(
                                                base_vol, roi_vol, roi_state, new_r_x, new_r_y, new_r_z
                                            )
                                        else: # is_box
                                            roi_plugin._controller.update_box_mask(
                                                base_vol, roi_vol, roi_state, new_r_x * 2.0, new_r_y * 2.0, new_r_z * 2.0
                                            )

                                roi_state.invalidate()

                                self.manager.controller.update_all_viewers_of_image(
                                    self.drag_viewer.image_id, data_dirty=True
                                )
                            else:
                                delta_phys = (
                                    curr_mouse_phys - self.roi_drag_start_mouse_phys
                                )

                                target_center_vox = (
                                    base_vol.physic_coord_to_voxel_coord(
                                        self.roi_drag_start_center + delta_phys
                                    )
                                )
                                initial_center_vox = (
                                    base_vol.physic_coord_to_voxel_coord(
                                        self.roi_drag_start_center
                                    )
                                )
                                delta_vox = np.round(
                                    target_center_vox - initial_center_vox
                                ).astype(int)

                                base_sz, base_sy, base_sx = base_vol.shape3d
                                # pyrefly: ignore [not-iterable]
                                z0, z1, y0, y1, x0, x1 = self.roi_drag_start_bbox

                                max_delta_z = base_sz - z1
                                min_delta_z = -z0
                                max_delta_y = base_sy - y1
                                min_delta_y = -y0
                                max_delta_x = base_sx - x1
                                min_delta_x = -x0

                                delta_vox[2] = np.clip(
                                    delta_vox[2], min_delta_z, max_delta_z
                                )
                                delta_vox[1] = np.clip(
                                    delta_vox[1], min_delta_y, max_delta_y
                                )
                                delta_vox[0] = np.clip(
                                    delta_vox[0], min_delta_x, max_delta_x
                                )

                                new_center = base_vol.voxel_coord_to_physic_coord(
                                    initial_center_vox + delta_vox
                                )
                                new_mask_origin = base_vol.voxel_coord_to_physic_coord(
                                    base_vol.physic_coord_to_voxel_coord(
                                        self.roi_drag_start_origin
                                    )
                                    + delta_vox
                                )
                                new_bbox = (
                                    z0 + delta_vox[2],
                                    z1 + delta_vox[2],
                                    y0 + delta_vox[1],
                                    y1 + delta_vox[1],
                                    x0 + delta_vox[0],
                                    x1 + delta_vox[0],
                                )

                                roi_vol.sitk_image.SetOrigin(new_mask_origin.tolist())
                                roi_vol.origin = new_mask_origin
                                roi_vol.roi_bbox = new_bbox

                                if is_spheroid:
                                    roi_state.spheroid_center = new_center.tolist()
                                else: # is_box
                                    roi_state.box_center = new_center.tolist()

                                roi_state.invalidate()

                                self.manager.controller.update_all_viewers_of_image(
                                    self.drag_viewer.image_id, data_dirty=True
                                )
                return

            if (
                hasattr(self.drag_viewer, "landmark_mode")
                and self.drag_viewer.landmark_mode == LandmarkInteractionMode.MANIPULATING
            ):
                px, py = self.drag_viewer.get_mouse_slice_coords(
                    ignore_hover=True, allow_outside=True
                )
                if px is not None:
                    vs = self.drag_viewer.view_state
                    lm_id = self.drag_viewer.active_landmark_id
                    if lm_id and getattr(vs, "landmarks", None) and lm_id in vs.landmarks:
                        shape = self.drag_viewer.get_slice_shape()
                        v = slice_to_voxel(
                            px,
                            py,
                            self.drag_viewer.slice_idx,
                            self.drag_viewer.orientation,
                            shape,
                        )
                        phys = vs.display_to_world(
                            np.array(v), is_buffered=self.drag_viewer._is_buffered()
                        )
                        if phys is not None:
                            vs.landmarks[lm_id].pt_phys = list(phys)
                            vs.is_geometry_dirty = True
                            self.manager.controller.update_all_viewers_of_image(
                                self.drag_viewer.image_id, data_dirty=False
                            )
                return

            self.drag_viewer.on_drag(drag_data)

    def on_release(self, button):
        if self.drag_viewer:
            # Cleanup anchors
            self.drag_viewer.drag_start_mouse = None
            self.drag_viewer.drag_start_pan = None
            self.drag_viewer.last_dx, self.drag_viewer.last_dy = 0, 0
            self.drag_viewer.is_pan_drag = False

            if self.is_pan_drag:
                import time

                self.last_pan_time = time.time()
                self.is_pan_drag = False

            if self.drag_viewer.profile_mode == ProfileInteractionMode.MANIPULATING:
                self.drag_viewer.profile_mode = ProfileInteractionMode.IDLE
                self.profile_drag_start_p1 = None
                self.profile_drag_start_p2 = None
                self.profile_drag_start_mouse_phys = None

            if (
                hasattr(self.drag_viewer, "landmark_mode")
                and self.drag_viewer.landmark_mode == LandmarkInteractionMode.MANIPULATING
            ):
                self.drag_viewer.landmark_mode = LandmarkInteractionMode.IDLE
                self.drag_viewer.active_landmark_id = None
                self.manager.controller.ui_needs_refresh = True

            if (
                hasattr(self.drag_viewer, "roi_mode")
                and self.drag_viewer.roi_mode == RoiInteractionMode.MANIPULATING
            ):
                self.drag_viewer.roi_mode = RoiInteractionMode.IDLE

                # Restore contour mode if it was active
                roi_id = self.roi_drag_id
                vs = self.drag_viewer.view_state
                if roi_id in vs.rois:
                    roi_state = vs.rois[roi_id]

                    # If we were resizing, regenerate the 3D mask now on release
                    if getattr(self, "roi_drag_action", "center") == "border":
                        roi_vol = self.manager.controller.volumes.get(roi_id)
                        base_vol = self.manager.controller.volumes.get(
                            self.drag_viewer.image_id
                        )
                        if roi_vol and base_vol:
                            roi_plugin = next(
                                (
                                    p
                                    for p in self.manager.gui.plugins
                                    if p.plugin_id == "roi_plugin"
                                ),
                                None,
                            )
                            if roi_plugin:
                                is_spheroid = getattr(roi_state, "is_spheroid", False)
                                if is_spheroid:
                                    roi_plugin._controller.update_spheroid_mask(
                                        base_vol,
                                        roi_vol,
                                        roi_state,
                                        getattr(roi_state, "spheroid_radius_x", None),
                                        getattr(roi_state, "spheroid_radius_y", None),
                                        getattr(roi_state, "spheroid_radius_z", None),
                                    )
                                else: # is_box
                                    roi_plugin._controller.update_box_mask(
                                        base_vol,
                                        roi_vol,
                                        roi_state,
                                        getattr(roi_state, "box_size_x", None),
                                        getattr(roi_state, "box_size_y", None),
                                        getattr(roi_state, "box_size_z", None),
                                    )
                                if hasattr(roi_plugin, "_ui"):
                                    roi_plugin._ui.refresh_all_open_stats_windows()

                    if getattr(self, "roi_drag_was_contour", False):
                        roi_state.is_contour = True
                        roi_state.invalidate()

                self.roi_drag_start_center = None
                self.roi_drag_start_origin = None
                self.roi_drag_start_bbox = None
                self.roi_drag_start_mouse_phys = None
                self.roi_drag_id = None
                self.roi_drag_was_contour = False
                self.roi_drag_action = None
                self.roi_drag_start_radius = None

                # Force updates
                self.manager.controller.update_all_viewers_of_image(
                    self.drag_viewer.image_id, data_dirty=True
                )

                roi_plugin = next(
                    (
                        p
                        for p in self.manager.gui.plugins
                        if p.plugin_id == "roi_plugin"
                    ),
                    None,
                )
                if roi_plugin and hasattr(roi_plugin, "_ui"):
                    roi_plugin._ui.update_roi_stats_ui()
                    roi_plugin._ui.refresh_rois_ui()

            self.drag_viewer = None

    def _update_profile_plot(self, profile):
        if self.drag_viewer is None:
            return
        plugin_win_tag = f"profile_plugin_plot_win_{profile.id}"
        if dpg.does_item_exist(plugin_win_tag):
            profile_plugin = next(
                (
                    p
                    for p in self.manager.gui.plugins
                    if p.plugin_id == "profile_plugin"
                ),
                None,
            )
            if profile_plugin:
                profile_plugin._ui.refresh_plot_series(profile)
                profile_plugin._ui.update_plot_info(profile)

    def on_scroll(self, delta):
        if self.drag_viewer is not None:
            return
        import time

        if time.time() - getattr(self, "last_pan_time", 0.0) < 0.25:
            return
        target = self.manager.get_hovered_viewer()
        if target:
            mods = self.manager.modifiers
            is_zoom_mod = mods["cmd"] or mods["ctrl"]
            if is_zoom_mod:
                target.on_zoom("in" if delta > 0 else "out")
            else:
                target.on_scroll(int(delta))

    def on_key_press(self, key):
        target = self.manager.get_interaction_target()
        if target:
            target.on_key_press(key)


class InteractionManager:
    """Central hub routing mouse and keyboard events to the currently active tool."""

    def __init__(self, gui, controller):
        self.gui = gui
        self.controller = controller

        # --- TOOL STATE MACHINE ---
        self.tools = {
            "navigation": NavigationTool(self)
            # Phase 5: "roi_draw": RoiDrawingTool(self),
        }
        self.active_tool_id = "navigation"
        self.modifiers = {"shift": False, "ctrl": False, "cmd": False}
        self._prev_modifiers = {"shift": False, "ctrl": False, "cmd": False}

    @property
    def active_tool(self):
        return self.tools[self.active_tool_id]

    def set_tool(self, tool_id):
        if tool_id in self.tools:
            self.active_tool_id = tool_id
            self.gui.show_status_message(f"Tool changed: {tool_id.capitalize()}")

    def get_hovered_viewer(self):
        for viewer in self.controller.viewers.values():
            if dpg.is_item_hovered(f"win_{viewer.tag}"):
                return viewer
        return None

    def get_interaction_target(self):
        mode = self.controller.settings.data["interaction"].get(
            "active_viewer_mode", "hybrid"
        )
        if mode == "click":
            return self.gui.context_viewer
        return self.get_hovered_viewer() or self.gui.context_viewer

    # ==========================================
    # DPG event routers
    # ==========================================

    def _check_profile_handle_hover(self, viewer):
        """Returns (profile_id, handle_key) if mouse is near an endpoint, else (None, None)."""
        if not viewer or not viewer.view_state:
            return None, None

        win_tag = f"win_{viewer.tag}"
        if not dpg.does_item_exist(win_tag):
            return None, None

        try:
            m_pos = dpg.get_drawing_mouse_pos()
        except Exception:
            return None, None

        vs = viewer.view_state
        shape = viewer.get_slice_shape()
        real_h, real_w = max(1, shape[0]), max(1, shape[1])
        pmin, pmax = viewer.current_pmin, viewer.current_pmax
        disp_w, disp_h = pmax[0] - pmin[0], pmax[1] - pmin[1]

        v_idx, _, _, _ = viewer._ORIENTATION_MAP.get(
            viewer.orientation, (None, 0, None, None)
        )
        if v_idx is None:
            return None, None

        curr_z = viewer.slice_idx

        for p_id, p in vs.profiles.items():
            if not p.visible:
                continue

            # Map points to display voxel space
            v1 = vs.world_to_display(p.pt1_phys, is_buffered=viewer._is_buffered())
            v2 = vs.world_to_display(p.pt2_phys, is_buffered=viewer._is_buffered())
            if v1 is None or v2 is None:
                continue

            # Project endpoints to screen pixels
            tx1, ty1 = voxel_to_slice(v1[0], v1[1], v1[2], viewer.orientation, shape)
            px1 = (tx1 / real_w) * disp_w + pmin[0]
            py1 = (ty1 / real_h) * disp_h + pmin[1]

            tx2, ty2 = voxel_to_slice(v2[0], v2[1], v2[2], viewer.orientation, shape)
            px2 = (tx2 / real_w) * disp_w + pmin[0]
            py2 = (ty2 / real_h) * disp_h + pmin[1]

            # 1. Handle Proximity Check (Depth-first)
            if abs(curr_z - v1[v_idx]) <= 0.5:
                if math.hypot(m_pos[0] - px1, m_pos[1] - py1) < 12.0:
                    return p_id, "start"

            if abs(curr_z - v2[v_idx]) <= 0.5:
                if math.hypot(m_pos[0] - px2, m_pos[1] - py2) < 12.0:
                    return p_id, "end"

            # 2. Segment Draggable Middle (Center 50% of the line)
            # Check if segment is in-plane enough to be draggable
            if abs(curr_z - v1[v_idx]) <= 0.5 and abs(curr_z - v2[v_idx]) <= 0.5:
                dx, dy = px2 - px1, py2 - py1
                seg_len_sq = dx * dx + dy * dy
                if seg_len_sq > 1e-5:
                    # Projection parameter t [0..1]
                    t = ((m_pos[0] - px1) * dx + (m_pos[1] - py1) * dy) / seg_len_sq

                    if 0.25 <= t <= 0.75:
                        # Perpendicular distance check
                        proj_x = px1 + t * dx
                        proj_y = py1 + t * dy
                        if math.hypot(m_pos[0] - proj_x, m_pos[1] - proj_y) < 10.0:
                            return p_id, "middle"

        return None, None

    def _check_landmark_hover(self, viewer):
        """Returns landmark_id if mouse is near a visible in-plane landmark, else None."""
        if not viewer or not viewer.view_state:
            return None

        win_tag = f"win_{viewer.tag}"
        if not dpg.does_item_exist(win_tag):
            return None

        try:
            m_pos = dpg.get_drawing_mouse_pos()
        except Exception:
            return None

        vs = viewer.view_state
        if not getattr(vs, "landmarks", None):
            return None

        v_idx, _, _, _ = viewer._ORIENTATION_MAP.get(
            viewer.orientation, (None, 0, None, None)
        )
        if v_idx is None:
            return None

        curr_z = viewer.slice_idx

        for lm_id, lm in vs.landmarks.items():
            if not lm or not lm.visible or lm.pt_phys is None:
                continue

            v_disp = vs.world_to_display(lm.pt_phys, is_buffered=viewer._is_buffered())
            if v_disp is None:
                continue

            # Only allow grabbing in-plane landmarks
            if abs(curr_z - v_disp[v_idx]) <= 0.5:
                screen_pos = world_to_screen_pos(viewer, lm.pt_phys)
                if screen_pos:
                    if math.hypot(m_pos[0] - screen_pos[0], m_pos[1] - screen_pos[1]) < 12.0:
                        return lm_id

        return None

    def _check_roi_hover(self, viewer):
        """Returns (roi_id, part) if mouse is near a spheroid ROI center/border on the current slice, else None."""
        if not viewer or not viewer.view_state:
            return None

        win_tag = f"win_{viewer.tag}"
        if not dpg.does_item_exist(win_tag):
            return None

        try:
            m_pos = dpg.get_drawing_mouse_pos()
        except Exception:
            return None

        vs = viewer.view_state
        shape = viewer.get_slice_shape()
        real_h, real_w = max(1, shape[0]), max(1, shape[1])
        pmin, pmax = viewer.current_pmin, viewer.current_pmax
        disp_w, disp_h = pmax[0] - pmin[0], pmax[1] - pmin[1]

        v_idx, _, _, _ = viewer._ORIENTATION_MAP.get(
            viewer.orientation, (None, 0, None, None)
        )
        if v_idx is None:
            return None

        # Check all visible spheroid or box ROIs
        for roi_id, roi_state in list(vs.rois.items()):
            is_spheroid = getattr(roi_state, "is_spheroid", False)
            is_box = getattr(roi_state, "is_box", False)
            if not roi_state.visible or (not is_spheroid and not is_box):
                continue

            if is_spheroid:
                if roi_state.spheroid_center is None:
                    continue
                r_x = getattr(roi_state, "spheroid_radius_x", None) or getattr(roi_state, "spheroid_radius", None) or 10.0
                r_y = getattr(roi_state, "spheroid_radius_y", None) or getattr(roi_state, "spheroid_radius", None) or 10.0
                r_z = getattr(roi_state, "spheroid_radius_z", None) or getattr(roi_state, "spheroid_radius", None) or 10.0
                center = roi_state.spheroid_center
            else: # is_box
                if roi_state.box_center is None:
                    continue
                r_x = (getattr(roi_state, "box_size_x", 20.0) / 2.0)
                r_y = (getattr(roi_state, "box_size_y", 20.0) / 2.0)
                r_z = (getattr(roi_state, "box_size_z", 20.0) / 2.0)
                center = roi_state.box_center

            # Calculate physical center and projected slice position
            v_center = vs.world_to_display(
                center, is_buffered=viewer._is_buffered()
            )
            if v_center is None:
                continue

            # Project to current slice plane
            v_proj = v_center.copy()
            v_proj[v_idx] = viewer.slice_idx

            proj_phys = vs.display_to_world(v_proj, is_buffered=viewer._is_buffered())
            if proj_phys is None:
                continue

            d_mm = abs(proj_phys[v_idx] - center[v_idx])
            if v_idx == 2:
                R_depth = r_z
                r_h_base = r_x
                r_v_base = r_y
            elif v_idx == 1:
                R_depth = r_y
                r_h_base = r_x
                r_v_base = r_z
            else:
                R_depth = r_x
                r_h_base = r_y
                r_v_base = r_z

            if is_spheroid:
                F = 1.0 - (d_mm ** 2) / (R_depth ** 2)
                if F < 0.0:
                    continue
                r_h = r_h_base * math.sqrt(F)
                r_v = r_v_base * math.sqrt(F)
            else: # is_box
                if d_mm > R_depth:
                    continue
                r_h = r_h_base
                r_v = r_v_base

            # Project center to screen pixels
            tx, ty = voxel_to_slice(
                v_center[0], v_center[1], v_center[2], viewer.orientation, shape
            )
            px = (tx / real_w) * disp_w + pmin[0]
            py = (ty / real_h) * disp_h + pmin[1]

            # Hover check: mouse within 12 pixels of center
            dist_to_center_px = math.hypot(m_pos[0] - px, m_pos[1] - py)
            if dist_to_center_px < 12.0:
                return roi_id, "center"

            # Hover check: mouse within 12 pixels of projected slice border
            ppm = viewer.get_pixels_per_mm()
            r_h_px = r_h * ppm
            r_v_px = r_v * ppm

            if is_box:
                mx, my = m_pos[0], m_pos[1]
                x_left = px - r_h_px
                x_right = px + r_h_px
                y_top = py - r_v_px
                y_bottom = py + r_v_px

                d1 = abs(mx - x_left) if (y_top - 12 <= my <= y_bottom + 12) else 1e9
                d2 = abs(mx - x_right) if (y_top - 12 <= my <= y_bottom + 12) else 1e9
                d3 = abs(my - y_top) if (x_left - 12 <= mx <= x_right + 12) else 1e9
                d4 = abs(my - y_bottom) if (x_left - 12 <= mx <= x_right + 12) else 1e9

                if min(d1, d2, d3, d4) < 12.0:
                    return roi_id, "border"
            else:
                dx = m_pos[0] - px
                dy = m_pos[1] - py
                angle = math.atan2(dy, dx)
                ex = r_h_px * math.cos(angle)
                ey = r_v_px * math.sin(angle)
                r_slice_px = math.hypot(ex, ey)

                if abs(dist_to_center_px - r_slice_px) < 12.0:
                    return roi_id, "border"

        return None

    def _is_mouse_on_slice_slider(self, viewer):
        """Whether the mouse is currently on `viewer`'s own slice slider.

        Must only check `viewer`'s slider, not every viewer's: this gates
        whether a click/drag on `viewer` gets treated as slider interaction
        vs. viewer-focus/crosshair navigation, so checking unrelated viewers'
        sliders could swallow clicks on `viewer` because some OTHER viewer's
        slider was left hovered/active.
        """
        if not viewer:
            return False
        slider_win = f"win_slider_{viewer.tag}"
        slider_tag = f"slider_slice_{viewer.tag}"
        if dpg.does_item_exist(slider_win) and dpg.is_item_shown(slider_win):
            if dpg.is_item_hovered(slider_win) or dpg.is_item_active(slider_tag) or dpg.is_item_hovered(slider_tag):
                return True
        return False

    def on_mouse_click(self, sender, app_data, user_data):
        hover_viewer = self.get_hovered_viewer()
        if hover_viewer and self._is_mouse_on_slice_slider(hover_viewer):
            return
        self.active_tool.on_click(app_data)

    def on_mouse_move(self, sender, app_data, user_data):
        # Track mouse delta for Window/Level dragging
        if not hasattr(self, "last_mouse_pos"):
            self.last_mouse_pos = app_data
            return

        dx = app_data[0] - self.last_mouse_pos[0]
        dy = app_data[1] - self.last_mouse_pos[1]
        self.last_mouse_pos = app_data

        # Check profile hover state on mouse move
        hover_viewer = self.get_hovered_viewer()
        for viewer in self.controller.viewers.values():
            old_hovered_id = getattr(viewer, "hovered_profile_id", None)
            old_hovered_handle = getattr(viewer, "hovered_handle_key", None)

            p_id, handle_key = None, None
            if viewer == hover_viewer:
                p_id, handle_key = self._check_profile_handle_hover(viewer)

            if p_id != old_hovered_id or handle_key != old_hovered_handle:
                viewer.hovered_profile_id = p_id
                viewer.hovered_handle_key = handle_key
                viewer.is_geometry_dirty = True

            # Check spheroid ROI hover state
            old_hovered_roi_id = getattr(viewer, "hovered_roi_id", None)
            old_hovered_roi_part = getattr(viewer, "hovered_roi_part", None)

            roi_id_hover = None
            roi_part_hover = None
            if viewer == hover_viewer and (
                not hasattr(viewer, "roi_mode")
                or viewer.roi_mode == RoiInteractionMode.IDLE
            ):
                roi_res = self._check_roi_hover(viewer)
                if roi_res:
                    roi_id_hover, roi_part_hover = roi_res

            if (
                roi_id_hover != old_hovered_roi_id
                or roi_part_hover != old_hovered_roi_part
            ):
                viewer.hovered_roi_id = roi_id_hover
                viewer.hovered_roi_part = roi_part_hover
                viewer.is_geometry_dirty = True

        # W/L Drag: Shift + Move or Right-Click Drag
        is_wl_drag = self.modifiers["shift"] or dpg.is_mouse_button_down(
            dpg.mvMouseButton_Right
        )

        if is_wl_drag:
            # Use the locked drag target if available so it doesn't break if the mouse leaves the viewer
            viewer = (
                getattr(self.active_tool, "drag_viewer", None)
                or self.get_hovered_viewer()
            )
            if not viewer or not viewer.view_state:
                return

            viewer._mark_lazy_interaction()

            vs = viewer.view_state

            base_sens = self.controller.settings.data["interaction"].get(
                "wl_drag_sensitivity", 1.0
            )

            # Get the image dynamic range as a baseline for level sensitivity.
            dyn_range = 1.0
            if viewer.volume:
                min_v, max_v = viewer.volume.get_data_range()
                dyn_range = max(1e-5, max_v - min_v)

            # Exponential scaling for Window Width (Prevents "dead zones" at small widths)
            ww_multiplier = math.exp(dx * base_sens * 0.007)
            new_ww = max(1e-5, vs.display.ww * ww_multiplier)

            # Linear scaling for Level, proportional to the newly calculated width or dynamic range fraction
            ref_width = max(new_ww, dyn_range * 0.05)
            new_wl = vs.display.wl - (dy * ref_width * base_sens * 0.005)

            viewer.update_window_level(new_ww, new_wl)

    def on_mouse_drag(self, sender, app_data, user_data):
        if isinstance(app_data, int):
            return
        drag_viewer = getattr(self.active_tool, "drag_viewer", None)
        hover_viewer = self.get_hovered_viewer()
        target_viewer = drag_viewer or hover_viewer
        if target_viewer and self._is_mouse_on_slice_slider(target_viewer):
            return
        self.active_tool.on_drag(app_data)

    def on_mouse_release(self, sender, app_data, user_data):
        self.active_tool.on_release(app_data)
        clear_pan_modifier_overrides()

    def on_mouse_scroll(self, sender, app_data, user_data):
        self.active_tool.on_scroll(app_data)

    def on_key_release(self, sender, app_data, user_data):
        _overridden_keys[app_data] = False

    def on_key_press(self, sender, app_data, user_data):
        if app_data in _overridden_keys:
            del _overridden_keys[app_data]

        # Prevent keyboard shortcuts from triggering while typing in ANY input text/number field or filter bar
        try:
            for tag in REGISTERED_INPUT_FILTER_TAGS:
                if tag and dpg.does_item_exist(tag):
                    if dpg.is_item_focused(tag) or dpg.is_item_active(tag):
                        return
            for item in [dpg.get_focused_item(), dpg.get_active_window()]:
                if item and dpg.does_item_exist(item):
                    itype = dpg.get_item_type(item)
                    if any(x in itype for x in ["mvInputText", "mvInputInt", "mvInputFloat"]):
                        return
            aliases = dpg.get_aliases()
            for alias in aliases:
                if "input_" in alias and dpg.does_item_exist(alias):
                    if dpg.is_item_focused(alias) or dpg.is_item_active(alias):
                        return
        except Exception:
            logger.debug("on_key_press: ignored error", exc_info=True)

        # ROI list window arrow key navigation
        roi_plugin = (
            next((p for p in self.gui.plugins if p.plugin_id == "roi_plugin"), None)
            if self.gui
            else None
        )
        if roi_plugin and hasattr(roi_plugin, "_ui"):
            ui = roi_plugin._ui
            list_win = ui._t("roi_list_window")
            is_hovering_list = False
            if dpg.does_item_exist(list_win):
                try:
                    state = dpg.get_item_state(list_win)
                    pos = state.get("pos")
                    size = state.get("rect_size")
                    m_pos = dpg.get_mouse_pos(local=False)
                    if pos and size and m_pos:
                        is_hovering_list = (
                            pos[0] <= m_pos[0] <= pos[0] + size[0]
                            and pos[1] <= m_pos[1] <= pos[1] + size[1]
                        )
                except Exception:
                    logger.debug("on_key_press: ignored error", exc_info=True)
            if is_hovering_list:
                if app_data in (dpg.mvKey_Up, dpg.mvKey_Down):
                    roi_plugin._controller.move_roi_selection(
                        -1 if app_data == dpg.mvKey_Up else 1
                    )
                    return

        # Global Application shortcuts using centralized modifiers
        if app_data == dpg.mvKey_O and (
            self.modifiers["ctrl"] or self.modifiers["cmd"]
        ):
            self.gui.on_open_file_clicked()
            return

        # "?" toggles the help window. DPG gives the key, not the character:
        # "?" is Shift + "/" on QWERTY and Shift + "," on AZERTY.
        if self.modifiers["shift"] and app_data in (dpg.mvKey_Slash, dpg.mvKey_Comma):
            self.gui.show_help_window()
            return

        # Plugin DICOM Browser Arrow Keys
        dicom_plugin = next(
            (p for p in self.gui.plugins if p.plugin_id == "dicom_plugin"), None
        )
        if (
            dicom_plugin
            and hasattr(dicom_plugin, "_ui")
            and dpg.does_item_exist(dicom_plugin._ui.window_tag)
            and dpg.is_item_shown(dicom_plugin._ui.window_tag)
        ):
            if app_data == dpg.mvKey_Up:
                dicom_plugin._ui.move_selection(-1)
                return
            elif app_data == dpg.mvKey_Down:
                dicom_plugin._ui.move_selection(1)
                return

        # Pass everything else to the Active Tool
        self.active_tool.on_key_press(app_data)

    def update_trackers(self):
        """Continuously called by the render loop to update hover states and UI text."""
        if not hasattr(self, "startup_cleared"):
            clear_modifier_overrides()
            self.startup_cleared = True

        mode = self.controller.settings.data["interaction"].get(
            "active_viewer_mode", "hybrid"
        )
        hover_viewer = self.get_hovered_viewer()

        # 0. Update Modifiers (Safe on Main Thread)
        self.modifiers["shift"] = key_down(dpg.mvKey_LShift) or key_down(dpg.mvKey_RShift)
        self.modifiers["ctrl"] = key_down(dpg.mvKey_LControl) or key_down(dpg.mvKey_RControl)

        self.modifiers["cmd"] = is_super_down()

        # Rising-edge hints: show once when a modifier key is first pressed
        if self.modifiers["shift"] and not self._prev_modifiers["shift"]:
            self.gui.show_status_message("W/L: drag to adjust", duration=2.0)
        pan_now = self.modifiers["cmd"] or self.modifiers["ctrl"]
        pan_prev = self._prev_modifiers["cmd"] or self._prev_modifiers["ctrl"]
        if pan_now and not pan_prev:
            self.gui.show_status_message("Pan: drag to pan", duration=2.0)
        self._prev_modifiers = dict(self.modifiers)

        # Safely check if the active tool is currently dragging something
        is_dragging = getattr(self.active_tool, "drag_viewer", None) is not None

        if mode == "hover":
            if (
                hover_viewer
                and hover_viewer != self.gui.context_viewer
                and not is_dragging
            ):
                self.gui.set_context_viewer(hover_viewer)

        # 1. Update viewer text individually
        for viewer in self.controller.viewers.values():
            viewer.update_tracker()

        # 2. OUTSIDE THE LOOP: Update the master UI state safely
        if self.gui.context_viewer:
            if not is_dragging:
                # Re-derive EVERY viewer's border theme from context_viewer each
                # frame (self-healing) instead of only touching the active one -
                # guarantees exactly one viewer stays highlighted even if some
                # transient glitch elsewhere left a stale binding on another window.
                for viewer in self.controller.viewers.values():
                    win_tag = f"win_{viewer.tag}"
                    if not dpg.does_item_exist(win_tag):
                        continue
                    if viewer == self.gui.context_viewer:
                        show_xh = (
                            viewer.view_state.camera.show_crosshair
                            if viewer.view_state
                            else False
                        )
                        theme = (
                            "active_black_viewer_theme"
                            if show_xh
                            else "black_viewer_theme"
                        )
                    else:
                        theme = "black_viewer_theme"
                    dpg.bind_item_theme(win_tag, theme)

            # High-frequency 60fps text updates MUST be done directly, not via the heavy UI refresh flag!
            self.gui.update_sidebar_crosshair(self.gui.context_viewer)

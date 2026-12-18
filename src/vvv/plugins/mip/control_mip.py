import logging
from typing import Optional, Dict
import threading
import time
import numpy as np
import dearpygui.dearpygui as dpg
from vvv.plugins.plugin_api import PluginAPI, PluginTagMixin
from vvv.utils import ViewMode

logger = logging.getLogger(__name__)


def normalize_mip_angle(angle: float) -> float:
    """Normalize angle to (-180.0, 180.0] rounded to 1 decimal place."""
    a = float(angle)
    while a <= -180.0:
        a += 360.0
    while a > 180.0:
        a -= 360.0
    return round(a, 1)


class MIPViewerState:
    def __init__(self):
        self.mip_enabled = False
        self.projection_axis = "Y"
        self.depth_cueing = 1.0
        self.invert_contrast = False
        self.rotation_angles = {"X": 0.0, "Y": 0.0, "Z": 0.0}
        self.rotation_step = 10.0


class MIPPluginController(PluginTagMixin):
    def __init__(self, plugin_id: str):
        self._plugin_id = plugin_id
        self._api: Optional[PluginAPI] = None
        self._ui = None
        self._states: Dict[str, Dict[str, MIPViewerState]] = {}
        self._caches: Dict[str, dict] = {}
        self._cache_locks: Dict[str, threading.Lock] = {}
        self._precompute_stops: Dict[str, threading.Event] = {}
        self._precompute_threads: list = []  # joined in destroy (see there)
        self._precompute_params: Dict[str, tuple] = {}
        # Debounced precompute: viewer tag -> due time (time.monotonic()). No timer
        # thread: tick() (main thread) re-renders the viewer when due, and that
        # render starts the precompute from the data of that frame.
        self._precompute_due: Dict[str, float] = {}
        self._precompute_ready: set = set()

    def bind(self, api: PluginAPI) -> None:
        self._api = api

    def bind_ui(self, ui) -> None:
        self._ui = ui

    def get_viewer_state(self, image_id: str, viewer_tag: str) -> MIPViewerState:
        tag = viewer_tag.upper()
        if image_id not in self._states:
            self._states[image_id] = {}
        if tag not in self._states[image_id]:
            self._states[image_id][tag] = MIPViewerState()
        return self._states[image_id][tag]

    def get_image_state(self, image_id: str) -> MIPViewerState:
        # Compatibility wrapper returning state for "V1"
        return self.get_viewer_state(image_id, "V1")

    def update(self, api: PluginAPI) -> None:
        if self._ui:
            self._ui.update_ui(api)

    def on_image_loaded(self, image_id: str) -> None:
        # Pre-initialize states for standard viewer tags
        for tag in ["V1", "V2", "V3", "V4"]:
            _ = self.get_viewer_state(image_id, tag)

    def clear_image_cache(self, image_id: str) -> None:
        """Clear cached projections for a specific image across all viewer tags."""
        for tag, cache_dict in self._caches.items():
            lock = self._cache_locks.get(tag)
            if lock:
                with lock:
                    keys = [k for k in cache_dict if k[0] == image_id]
                    for k in keys:
                        cache_dict.pop(k, None)
            else:
                keys = [k for k in cache_dict if k[0] == image_id]
                for k in keys:
                    cache_dict.pop(k, None)

        for tag, params in list(self._precompute_params.items()):
            if params and params[0] == image_id:
                self._precompute_params.pop(tag, None)

    def on_image_reloading(self, image_id: str) -> None:
        # Immediately abort precompute threads/timers for this image
        for tag in list(self._precompute_stops.keys()):
            params = self._precompute_params.get(tag)
            if params is None or params[0] == image_id:
                stop_ev = self._precompute_stops.get(tag)
                if stop_ev:
                    stop_ev.set()
                self._precompute_due.pop(tag, None)
                self._precompute_ready.discard(tag)

        self.clear_image_cache(image_id)

    def on_image_reloaded(self, image_id: str) -> None:
        self.clear_image_cache(image_id)

    def on_image_removed(self, image_id: str) -> None:
        self._states.pop(image_id, None)
        self.clear_image_cache(image_id)

    def serialize_image_state(self, image_id: str, context: str = "history") -> dict:
        states_dict = self._states.get(image_id)
        if not states_dict:
            return {}
        serialized = {}
        for tag, state in states_dict.items():
            serialized[tag] = {
                "mip_enabled": state.mip_enabled if context != "history" else False,
                "projection_axis": state.projection_axis,
                "depth_cueing": state.depth_cueing,
                "invert_contrast": state.invert_contrast,
                "rotation_angles": state.rotation_angles.copy(),
                "rotation_step": state.rotation_step,
            }
        # For backward compatibility, include V1 values at the root level
        if "V1" in states_dict:
            v1_state = states_dict["V1"]
            serialized.update(
                {
                    "mip_enabled": (
                        v1_state.mip_enabled if context != "history" else False
                    ),
                    "projection_axis": v1_state.projection_axis,
                    "depth_cueing": v1_state.depth_cueing,
                    "invert_contrast": v1_state.invert_contrast,
                    "rotation_angles": v1_state.rotation_angles.copy(),
                    "rotation_step": v1_state.rotation_step,
                }
            )
        return serialized

    def restore_image_state(
        self, image_id: str, data: dict, context: str = "history"
    ) -> None:
        has_viewer_keys = any(tag in data for tag in ["V1", "V2", "V3", "V4"])
        if has_viewer_keys:
            for tag in ["V1", "V2", "V3", "V4"]:
                if tag in data:
                    state = self.get_viewer_state(image_id, tag)
                    self._restore_single_state(state, data[tag], context=context)
        else:
            # Old format flat dictionary. Restore across all standard viewers.
            for tag in ["V1", "V2", "V3", "V4"]:
                state = self.get_viewer_state(image_id, tag)
                self._restore_single_state(state, data, context=context)

    def _restore_single_state(
        self, state: MIPViewerState, data: dict, context: str = "history"
    ) -> None:
        if context != "history":
            state.mip_enabled = data.get("mip_enabled", state.mip_enabled)
        else:
            state.mip_enabled = False
        state.projection_axis = data.get("projection_axis", state.projection_axis)

        raw_depth = data.get("depth_cueing", state.depth_cueing)
        if isinstance(raw_depth, bool):
            state.depth_cueing = 0.5 if raw_depth else 0.0
        else:
            state.depth_cueing = float(raw_depth)

        state.invert_contrast = data.get("invert_contrast", state.invert_contrast)
        if "rotation_angles" in data:
            restored = data["rotation_angles"]
            if isinstance(restored, dict):
                for axis in ["X", "Y", "Z"]:
                    state.rotation_angles[axis] = float(
                        restored.get(axis, state.rotation_angles[axis])
                    )
        elif "rotation_angle" in data:
            val = float(data["rotation_angle"])
            for axis in ["X", "Y", "Z"]:
                state.rotation_angles[axis] = val
        state.rotation_step = float(data.get("rotation_step", state.rotation_step))

    def save_settings(self, api: PluginAPI) -> None:
        pass

    def load_settings(self, api: PluginAPI) -> None:
        pass

    def clear_viewer_cache(self, viewer_tag: str) -> None:
        tag = viewer_tag.upper()
        if tag in self._precompute_stops:
            self._precompute_stops[tag].set()
        if tag in self._precompute_params:
            self._precompute_params.pop(tag, None)
        if tag in self._caches:
            with self._cache_locks[tag]:
                self._caches[tag].clear()

    def get_cache_size(self, viewer_tag: str) -> int:
        tag = viewer_tag.upper()
        if tag in self._caches and tag in self._cache_locks:
            with self._cache_locks[tag]:
                return len(self._caches[tag])
        return 0

    def destroy(self) -> None:
        self._precompute_due.clear()
        self._precompute_ready.clear()
        for stop_event in self._precompute_stops.values():
            stop_event.set()
        self._precompute_stops.clear()
        # A worker stops between two projections only: wait for the running
        # one. A numba / OpenMP kernel still running at interpreter exit
        # aborts the process (libomp "Thread identifier invalid").
        end = time.monotonic() + 5.0
        for t in self._precompute_threads:
            t.join(max(0.0, end - time.monotonic()))
        self._precompute_threads.clear()
        self._precompute_params.clear()
        for lock, cache in zip(self._cache_locks.values(), self._caches.values()):
            with lock:
                cache.clear()
        self._caches.clear()
        self._cache_locks.clear()

    def _mark_viewer_dirty(self, viewer):
        if viewer:
            if viewer.view_state:
                viewer.view_state.is_data_dirty = True
            viewer.is_viewer_data_dirty = True
            viewer.is_geometry_dirty = True

    def _sync_to_group(self, source_image_id, apply_fn) -> None:
        """Call apply_fn(state, viewer) for every MIP-enabled viewer in the sync group."""
        if not self._api:
            return
        sync_ids = self._api.get_sync_group_vs_ids(source_image_id, active_only=True)
        viewers = self._api.get_viewers()
        for img_id in sync_ids:
            if img_id == source_image_id:
                continue
            for viewer in viewers.values():
                if viewer.image_id == img_id:
                    target_state = self.get_viewer_state(img_id, viewer.tag)
                    if target_state.mip_enabled:
                        apply_fn(target_state, viewer)
                        self._mark_viewer_dirty(viewer)

    def propagate_rotation(self, source_image_id, rotation_angles: dict) -> None:
        self._sync_to_group(
            source_image_id,
            lambda s, _v: s.rotation_angles.update(rotation_angles),
        )

    def _propagate_display_state(
        self, source_image_id, depth_cueing, invert_contrast
    ) -> None:
        def apply(s, _v):
            if depth_cueing is not None:
                s.depth_cueing = depth_cueing
            if invert_contrast is not None:
                s.invert_contrast = invert_contrast

        self._sync_to_group(source_image_id, apply)

    def on_mip_toggle(self, sender, app_data, user_data):
        if not self._api:
            return
        viewer = self._api.get_active_viewer()
        if viewer and viewer.image_id:
            state = self.get_viewer_state(viewer.image_id, viewer.tag)
            state.mip_enabled = app_data

            # Sync orientation to match projection axis when turning MIP on
            if app_data:
                try:
                    from vvv.plugins.mip.math_mip import warmup_mip_kernels

                    warmup_mip_kernels(async_warmup=True)
                except Exception:
                    pass
                axis_map = {
                    "Z": ViewMode.AXIAL,
                    "Y": ViewMode.CORONAL,
                    "X": ViewMode.SAGITTAL,
                }
                target_orientation = axis_map.get(state.projection_axis.upper())
                if target_orientation and viewer.orientation != target_orientation:
                    viewer.set_orientation(target_orientation)

            self._mark_viewer_dirty(viewer)
            self._api.request_refresh()

    def on_depth_cueing_changed(self, sender, app_data, user_data):
        if not self._api:
            return
        viewer = self._api.get_active_viewer()
        if viewer and viewer.image_id:
            state = self.get_viewer_state(viewer.image_id, viewer.tag)
            state.depth_cueing = float(app_data)
            self._mark_viewer_dirty(viewer)
            self._propagate_display_state(
                viewer.image_id, depth_cueing=float(app_data), invert_contrast=None
            )
            self._api.request_refresh()

    def on_invert_toggle(self, sender, app_data, user_data):
        if not self._api:
            return
        viewer = self._api.get_active_viewer()
        if viewer and viewer.image_id:
            state = self.get_viewer_state(viewer.image_id, viewer.tag)
            state.invert_contrast = app_data
            self._mark_viewer_dirty(viewer)
            self._api.request_refresh()

    def on_rotation_changed(self, sender, app_data, user_data):
        if not self._api:
            return
        viewer = self._api.get_active_viewer()
        if viewer and viewer.image_id:
            state = self.get_viewer_state(viewer.image_id, viewer.tag)
            orientation_map = {
                ViewMode.AXIAL: "Z",
                ViewMode.CORONAL: "Y",
                ViewMode.SAGITTAL: "X",
            }
            active_axis = orientation_map.get(viewer.orientation, "Y")
            state.rotation_angles[active_axis] = normalize_mip_angle(app_data)
            self._mark_viewer_dirty(viewer)
            self.propagate_rotation(viewer.image_id, state.rotation_angles)
            self._api.request_refresh()

    def on_step_changed(self, sender, app_data, user_data):
        if not self._api:
            return
        viewer = self._api.get_active_viewer()
        if viewer and viewer.image_id:
            state = self.get_viewer_state(viewer.image_id, viewer.tag)
            state.rotation_step = round(max(0.1, float(app_data)), 1)
            self._api.request_refresh()

    def on_rotation_step_button(self, _sender, _app_data, user_data):
        if not self._api:
            return
        viewer = self._api.get_active_viewer()
        if not viewer or not viewer.image_id:
            return
        state = self.get_viewer_state(viewer.image_id, viewer.tag)
        orientation_map = {
            ViewMode.AXIAL: "Z",
            ViewMode.CORONAL: "Y",
            ViewMode.SAGITTAL: "X",
        }
        active_axis = orientation_map.get(viewer.orientation, "Y")
        current = state.rotation_angles.get(active_axis, 0.0)
        new_val = normalize_mip_angle(current + state.rotation_step * user_data["dir"])
        state.rotation_angles[active_axis] = new_val
        if user_data and "tag" in user_data:
            try:
                dpg.set_value(user_data["tag"], new_val)
            except Exception:
                logger.debug("on_rotation_step_button: ignored error", exc_info=True)
        self._mark_viewer_dirty(viewer)
        self.propagate_rotation(viewer.image_id, state.rotation_angles)
        self._api.request_refresh()

    def on_step_size_button(self, _sender, _app_data, user_data):
        if not self._api:
            return
        viewer = self._api.get_active_viewer()
        if not viewer or not viewer.image_id:
            return
        state = self.get_viewer_state(viewer.image_id, viewer.tag)
        new_val = max(1.0, min(45.0, state.rotation_step + user_data["dir"]))
        state.rotation_step = round(new_val, 1)
        if user_data and "tag" in user_data:
            try:
                dpg.set_value(user_data["tag"], new_val)
            except Exception:
                logger.debug("on_step_size_button: ignored error", exc_info=True)
        self._api.request_refresh()

    def get_mip_projection(
        self,
        viewer,
        data_3d,
        time_idx,
        orientation,
        depth_cueing,
        current_angle,
        proj_axis,
        mip_state,
        extra_layers=None,
        image_id=None,
    ) -> Optional[np.ndarray]:
        tag = viewer.tag.upper()
        if tag not in self._caches:
            self._caches[tag] = {}
            self._cache_locks[tag] = threading.Lock()
            self._precompute_stops[tag] = threading.Event()

        cache_dict = self._caches[tag]
        cache_lock = self._cache_locks[tag]

        norm_angle = normalize_mip_angle(current_angle)
        norm_depth = round(float(depth_cueing), 2)

        # Build cache key
        img_id = image_id or viewer.image_id
        cache_key = (
            img_id,
            time_idx,
            orientation,
            norm_depth,
            norm_angle,
            id(data_3d),
        )

        with cache_lock:
            preview = cache_dict.get(cache_key)

        if preview is None:
            # Miss: compute projection synchronously
            from vvv.plugins.mip.math_mip import compute_mip_projection

            if data_3d.ndim == 4:
                t = min(time_idx, data_3d.shape[0] - 1)
                d3d = data_3d[t]
            else:
                d3d = np.asarray(data_3d)  # a cropped overlay: the full grid

            if d3d.ndim == 3:
                mip_raw = compute_mip_projection(
                    d3d,
                    axis=proj_axis,
                    depth_cueing=norm_depth > 0.0,
                    depth_cueing_strength=norm_depth,
                    rotation_angle=norm_angle,
                )
                preview = (
                    np.ascontiguousarray(mip_raw)
                    if orientation == ViewMode.AXIAL
                    else np.ascontiguousarray(np.flipud(mip_raw))
                )

                with cache_lock:
                    if len(cache_dict) >= 400:  # _MIP_CACHE_MAX
                        cache_dict.pop(next(iter(cache_dict)), None)
                    cache_dict[cache_key] = preview

        # Start background precomputation for other angles if parameters changed
        if extra_layers is not None:
            extra_layers_tuple = tuple((l_id, l_t) for _, l_id, l_t in extra_layers)
            rot_step = round(float(mip_state.rotation_step), 1)
            params_key = (
                img_id,
                time_idx,
                orientation,
                norm_depth,
                norm_angle,
                rot_step,
                extra_layers_tuple,
            )
            if self._precompute_params.get(tag) != params_key:
                self._precompute_params[tag] = params_key
                self._schedule_mip_precompute(
                    viewer=viewer,
                    data_3d=data_3d,
                    proj_axis=proj_axis,
                    depth_cueing=norm_depth,
                    center_angle=norm_angle,
                    rotation_step=rot_step,
                    time_idx=time_idx,
                    orientation=orientation,
                    extra_layers=extra_layers,
                )
            elif tag in self._precompute_ready:
                # Debounce over (tick): start with this frame's arrays
                self._precompute_ready.discard(tag)
                self._start_mip_precompute(
                    viewer=viewer,
                    data_3d=data_3d,
                    proj_axis=proj_axis,
                    depth_cueing=norm_depth,
                    center_angle=norm_angle,
                    rotation_step=rot_step,
                    time_idx=time_idx,
                    orientation=orientation,
                    extra_layers=extra_layers,
                )

        return preview

    def _schedule_mip_precompute(
        self,
        viewer,
        data_3d,
        proj_axis,
        depth_cueing,
        center_angle,
        rotation_step,
        time_idx,
        orientation,
        extra_layers=None,
        delay: float = 0.25,
    ):
        """Main thread. With a delay (rotation drag), only record when to start:
        the arrays are not kept, a display view must not outlive its frame."""
        tag = viewer.tag.upper()
        self._precompute_ready.discard(tag)
        if delay > 0:
            self._precompute_due[tag] = time.monotonic() + delay
            return
        self._precompute_due.pop(tag, None)
        self._start_mip_precompute(
            viewer=viewer,
            data_3d=data_3d,
            proj_axis=proj_axis,
            depth_cueing=depth_cueing,
            center_angle=center_angle,
            rotation_step=rotation_step,
            time_idx=time_idx,
            orientation=orientation,
            extra_layers=extra_layers,
        )

    def tick(self) -> None:
        """Main thread, every frame: re-render the viewers whose debounced
        precompute is due; get_mip_projection then starts it."""
        if not self._precompute_due:
            return
        now = time.monotonic()
        due = [tag for tag, t in self._precompute_due.items() if t <= now]
        if not due:
            return
        viewers = self._api.get_viewers() if self._api else {}
        for tag in due:
            del self._precompute_due[tag]
            viewer = viewers.get(tag)
            if viewer is not None:
                self._precompute_ready.add(tag)
                self._mark_viewer_dirty(viewer)

    def _start_mip_precompute(
        self,
        viewer,
        data_3d,
        proj_axis,
        depth_cueing,
        center_angle,
        rotation_step,
        time_idx,
        orientation,
        extra_layers=None,
    ):
        tag = viewer.tag.upper()
        stop_event = self._precompute_stops.get(tag)
        if stop_event:
            stop_event.set()

        new_stop = threading.Event()
        self._precompute_stops[tag] = new_stop

        image_id = viewer.image_id
        if not image_id or tag not in self._caches:
            return

        cache_lock = self._cache_locks[tag]
        cache_dict = self._caches[tag]
        step = max(0.1, round(float(rotation_step), 1))
        norm_center = normalize_mip_angle(center_angle)
        extra_layers = extra_layers or []

        # Build all angles in the full rotation ordered by distance from current
        n = max(1, round(360.0 / step))
        all_angles = []
        for i in range(1, n + 1):
            for sign in (1, -1):
                a = normalize_mip_angle(norm_center + sign * i * step)
                if a not in all_angles:
                    all_angles.append(a)

        base_data_id = id(data_3d)

        # Quick check: are all base angles already cached?
        with cache_lock:
            all_cached = True
            for a in all_angles:
                k = (
                    image_id,
                    time_idx,
                    orientation,
                    depth_cueing,
                    a,
                    base_data_id,
                )
                if k not in cache_dict:
                    all_cached = False
                    break
        if all_cached and not extra_layers:
            return

        # Snapshot 3D arrays on the calling thread (main thread) so the background worker
        # never accesses display views or buffers that may be retired or replaced.
        if data_3d.ndim == 4:
            t = min(time_idx, data_3d.shape[0] - 1)
            base_3d = np.array(data_3d[t], copy=True)
        else:
            base_3d = np.array(data_3d, copy=True)

        layers_snapshot = []
        for layer_data, layer_id, layer_time_idx in extra_layers:
            if layer_data.ndim == 4:
                t = min(layer_time_idx, layer_data.shape[0] - 1)
                l_arr = np.array(layer_data[t], copy=True)
            else:
                l_arr = np.array(layer_data, copy=True)
            layers_snapshot.append((l_arr, layer_id, layer_time_idx, id(layer_data)))

        def _compute_and_cache(d3d, key):
            from vvv.plugins.mip.math_mip import compute_mip_projection

            try:
                mip_raw = compute_mip_projection(
                    d3d,
                    axis=proj_axis,
                    depth_cueing=key[3] > 0.0,
                    depth_cueing_strength=key[3],
                    rotation_angle=key[4],
                )
                preview = (
                    np.ascontiguousarray(mip_raw)
                    if orientation == ViewMode.AXIAL
                    else np.ascontiguousarray(np.flipud(mip_raw))
                )
                with cache_lock:
                    if not new_stop.is_set():
                        if key not in cache_dict:
                            if len(cache_dict) >= 400:
                                cache_dict.pop(next(iter(cache_dict)), None)
                            cache_dict[key] = preview
                            # Only trigger UI refresh if viewer is actively looking at this angle
                            try:
                                state = self.get_viewer_state(
                                    viewer.image_id, viewer.tag
                                )
                                axis_map = {
                                    ViewMode.AXIAL: "Z",
                                    ViewMode.CORONAL: "Y",
                                    ViewMode.SAGITTAL: "X",
                                }
                                current_axis = axis_map.get(orientation, "Y")
                                current_active_angle = normalize_mip_angle(
                                    state.rotation_angles.get(current_axis, 0.0)
                                )
                                if (
                                    key[4] == current_active_angle
                                    and hasattr(viewer, "controller")
                                    and hasattr(viewer.controller, "ui_needs_refresh")
                                ):
                                    viewer.controller.ui_needs_refresh = True
                            except Exception:
                                logger.debug("_compute_and_cache: ignored error", exc_info=True)
            except Exception as e:
                import traceback

                traceback.print_exc()

        def _run():
            for angle in all_angles:
                if new_stop.is_set():
                    return

                # Base layer
                base_key = (
                    image_id,
                    time_idx,
                    orientation,
                    depth_cueing,
                    angle,
                    base_data_id,
                )
                with cache_lock:
                    base_cached = base_key in cache_dict
                if not base_cached:
                    if new_stop.is_set():
                        return
                    _compute_and_cache(base_3d, base_key)

                # Extra/overlay layers
                for layer_arr, layer_id, layer_time_idx, layer_orig_id in layers_snapshot:
                    if new_stop.is_set():
                        return
                    # Overlays always use 0.0 depth cueing
                    layer_key = (
                        layer_id,
                        layer_time_idx,
                        orientation,
                        0.0,
                        angle,
                        layer_orig_id,
                    )
                    with cache_lock:
                        layer_cached = layer_key in cache_dict
                    if not layer_cached:
                        if new_stop.is_set():
                            return
                        _compute_and_cache(layer_arr, layer_key)

        self._precompute_threads = [t for t in self._precompute_threads if t.is_alive()]
        worker = threading.Thread(target=_run, daemon=True, name=f"mip_precompute_{tag}")
        self._precompute_threads.append(worker)
        worker.start()

    def on_save_movie_clicked(self, sender, app_data, user_data):
        if not self._api:
            return
        viewer = self._api.get_active_viewer()
        if not viewer or not viewer.image_id:
            return

        from vvv.ui.file_dialog import save_file_dialog

        from vvv.utils import image_file_stem

        image_name = self._api.get_image_name(viewer.image_id)
        default_name = f"mip_rotation_{image_file_stem(image_name)}.gif"
        file_path = save_file_dialog(
            title="Save MIP Rotation Movie", default_name=default_name
        )
        if not file_path:
            return

        # Ensure it has a .gif extension
        if not file_path.lower().endswith(".gif"):
            file_path += ".gif"

        # Add the generator sequence to the GUI tasks list
        self._api._gui.tasks.append(self._save_movie_sequence(viewer, file_path))

    def _save_movie_sequence(self, viewer, filepath):
        from vvv.ui.ui_notifications import show_loading_modal, hide_loading_modal

        # Save original state parameters
        state = self.get_viewer_state(viewer.image_id, viewer.tag)
        orientation_map = {
            ViewMode.AXIAL: "Z",
            ViewMode.CORONAL: "Y",
            ViewMode.SAGITTAL: "X",
        }
        proj_axis = orientation_map.get(viewer.orientation, "Y")
        original_angle = state.rotation_angles.get(proj_axis, 0.0)

        # Use the configured rotation step. If step is too small or large, bound it.
        step = max(1.0, min(45.0, state.rotation_step))
        angles = np.arange(-180.0, 180.0, step)
        total_frames = len(angles)

        frames = []

        try:
            for idx, angle in enumerate(angles):
                # Update progress modal
                show_loading_modal(
                    "Generating Movie",
                    f"Rendering frame {idx+1} of {total_frames}...",
                    progress=(idx / total_frames),
                )
                yield

                # Update state rotation temporarily to generate projection
                state.rotation_angles[proj_axis] = float(angle)

                # Retrieve layers
                base_layer = viewer._package_base_layer()
                overlay_layer = viewer._package_overlay_layer()

                # Generate RGBA slice
                from vvv.maths.image import SliceRenderer

                flat, shape = SliceRenderer.get_slice_rgba(
                    base=base_layer,
                    overlay=overlay_layer,
                    overlay_opacity=(
                        viewer.view_state.display.overlay.opacity
                        if (viewer.view_state and viewer.view_state.display.overlay)
                        else 0.0
                    ),
                    overlay_mode=(
                        viewer.view_state.display.overlay.mode
                        if (viewer.view_state and viewer.view_state.display.overlay)
                        else "Alpha"
                    ),
                    slice_idx=viewer.slice_idx,
                    orientation=viewer.orientation,
                )

                h, w = shape
                rgba_2d = np.asarray(flat).reshape(h, w, 4)

                # Convert to uint8 RGBA [0, 255]
                rgba_uint8 = (np.clip(rgba_2d, 0.0, 1.0) * 255.0).astype(np.uint8)

                # Blend transparency with the background color (invert_contrast check)
                bg_color = np.array(
                    [255, 255, 255] if state.invert_contrast else [0, 0, 0],
                    dtype=np.uint8,
                )
                alpha = rgba_uint8[..., 3:4] / 255.0
                rgb = (rgba_uint8[..., :3] * alpha + bg_color * (1.0 - alpha)).astype(
                    np.uint8
                )

                # Convert to PIL Image
                from PIL import Image

                img = Image.fromarray(rgb)

                # Resize to respect physical voxel spacing (aspect ratio)
                if viewer.volume:
                    spacing_w, spacing_h = viewer.volume.get_physical_aspect_ratio(
                        viewer.orientation
                    )
                    if spacing_w != spacing_h:
                        if spacing_w > spacing_h:
                            new_w = int(round(w * (spacing_w / spacing_h)))
                            new_h = h
                        else:
                            new_w = w
                            new_h = int(round(h * (spacing_h / spacing_w)))
                        img = img.resize((new_w, new_h), Image.Resampling.BILINEAR)

                frames.append(img)

            if frames:
                show_loading_modal(
                    "Generating Movie", "Saving animated GIF...", progress=0.99
                )
                yield
                frames[0].save(
                    filepath,
                    save_all=True,
                    append_images=frames[1:],
                    duration=100,  # 100ms per frame
                    loop=0,
                )

        except Exception as e:
            import traceback

            traceback.print_exc()
            if self._api:
                self._api.show_message(
                    "Error Saving Movie", f"An error occurred while exporting: {str(e)}"
                )
        finally:
            # Restore original rotation angle
            state.rotation_angles[proj_axis] = original_angle
            self._mark_viewer_dirty(viewer)
            if self._api:
                self._api.request_refresh()
            hide_loading_modal()

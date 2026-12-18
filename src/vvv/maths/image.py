import os
import glob
import json
import shlex
import time
import threading
import numpy as np
from vvv.utils import ViewMode
from vvv.config import COLORMAPS
from typing import Any
from dataclasses import dataclass, field
from vvv.utils import get_history_path_key
from vvv.maths.image_utils import (
    extract_orientation_strings,
    is_rgb_pixel,
    pad_2d_to_3d,
    straighten_image,
    vector_image_to_4d,
)
from vvv.core.overlay_resampler import CroppedOverlay
import logging

logger = logging.getLogger(__name__)


@dataclass
class RenderLayer:
    """Bundles all necessary rendering parameters for a single image layer."""

    data: np.ndarray
    is_rgb: bool
    num_components: int
    ww: float
    wl: float
    cmap_name: str
    threshold: float | None
    time_idx: int
    spacing_2d: tuple
    # offset: used to move the image when associated matrix is modified
    offset_x: int = 0
    offset_y: int = 0
    offset_slice: int = 0
    dvf_mode: str = "4D"
    preview_override: "np.ndarray | None" = (
        None  # 2D fast preview slice, bypasses extraction
    )
    colorwash: Any = None  # Optional list of (threshold, [r, g, b, a])
    data_4d: np.ndarray = field(init=False)

    def __post_init__(self):
        if isinstance(self.data, CroppedOverlay):  # 3D, indexed as the full grid
            self.data_4d = self.data
        elif self.is_rgb:
            if self.data.ndim == 4:
                self.data_4d = self.data[np.newaxis, ...]
            else:
                self.data_4d = self.data
        else:
            if self.data.ndim == 3:
                self.data_4d = self.data[np.newaxis, ...]
            else:
                self.data_4d = self.data


@dataclass
class ROILayer:
    """Bundles a 2D mask slice with its display properties for rendering."""

    data: np.ndarray  # The 2D slice of the mask
    color: list  # [R, G, B] (0-255)
    opacity: float  # 0.0 to 1.0
    is_contour: bool = False  # Placeholder for Phase 5.
    # Position on the screen
    offset_x: int = 0
    offset_y: int = 0


def build_roi_mask_buffer(active_rois, h, w):
    """Computes a composite roi_mask and roi_color_buf from active_rois."""
    roi_mask = np.zeros((h, w), dtype=np.float32)
    roi_color_buf = np.zeros((h, w, 3), dtype=np.float32)

    for roi in active_rois:
        if roi.opacity <= 0.0 or roi.data.size == 0:
            continue

        rh, rw = roi.data.shape
        ox, oy = roi.offset_x, roi.offset_y

        # Skip if completely out of bounds (safety check)
        if ox >= w or oy >= h or ox + rw <= 0 or oy + rh <= 0:
            continue

        src_x0, src_y0 = max(0, -ox), max(0, -oy)
        src_x1, src_y1 = min(rw, w - ox), min(rh, h - oy)
        dst_x0, dst_y0 = max(0, ox), max(0, oy)
        dst_x1, dst_y1 = min(w, ox + rw), min(h, oy + rh)

        if src_x1 > src_x0 and src_y1 > src_y0:
            roi_sub = roi.data[src_y0:src_y1, src_x0:src_x1]
            mask = roi_sub > 0
            if np.any(mask):
                dst_mask = roi_mask[dst_y0:dst_y1, dst_x0:dst_x1]
                dst_color = roi_color_buf[dst_y0:dst_y1, dst_x0:dst_x1]
                roi_color_f = np.array(
                    [roi.color[0] / 255.0, roi.color[1] / 255.0, roi.color[2] / 255.0],
                    dtype=np.float32,
                )
                np.maximum(
                    dst_mask, np.where(mask, roi.opacity, dst_mask), out=dst_mask
                )
                for c in range(3):
                    dst_color[:, :, c] = np.where(
                        mask, roi_color_f[c], dst_color[:, :, c]
                    )

    return roi_mask, roi_color_buf


def _cached_roi_mask_buffer(active_rois, h, w, cache_holder, cache_attr):
    """Like build_roi_mask_buffer, but skips the rebuild when `cache_holder`
    already holds a buffer for the same (h, w, roi-signature) key."""
    if cache_holder is None:
        return build_roi_mask_buffer(active_rois, h, w)

    key = (
        h,
        w,
        tuple(
            (id(r.data), r.color, r.opacity, r.offset_x, r.offset_y)
            for r in active_rois
        ),
    )
    cached = getattr(cache_holder, cache_attr, None)
    if cached is not None and cached[0] == key:
        return cached[1], cached[2]

    roi_mask, roi_color_buf = build_roi_mask_buffer(active_rois, h, w)
    setattr(cache_holder, cache_attr, (key, roi_mask, roi_color_buf))
    return roi_mask, roi_color_buf


# ---------------------------------------------------------------------------
# Optional numba fast path for W/L + clip + colormap + threshold (one pass).
# Bit-identical to the numpy path in SliceRenderer._colorize_layer (no fastmath,
# true division, float32 like numpy; tests/test_fast_colorize.py). Each input
# signature (dtype, memory layout) is compiled in a background thread on first
# sight; until it is ready, or without numba / a thread-safe threading layer,
# the numpy path is used. Called on the main thread only.
# ---------------------------------------------------------------------------
_fast_lock = threading.Lock()
_fast = {
    "kernel": None,
    "ready": set(),
    "pending": set(),
    "disabled": False,
    "compiling": 0,  # signatures being built right now
    "compiling_since": None,
}
# The first build waits a bit: importing numba (~150 ms of GIL) during the boot
# delays the first frame by ~100 ms; the numpy path is used meanwhile.
_FAST_FIRST_BUILD_DELAY_S = 2.0


def _fast_signature_key(slice_data):
    return slice_data.dtype.str, ("C" if slice_data.flags.c_contiguous else "A")


def _fast_colorize(slice_data, ww, wl, lut, threshold):
    """(rgba, norm) from the numba kernel, or None to use the numpy path."""
    if (
        _fast["disabled"]
        or ww <= 0
        or slice_data.ndim != 2
        or slice_data.dtype.kind not in "iuf"
        or lut.dtype != np.float32
        or lut.ndim != 2
        or lut.shape[1] != 4
        or not lut.flags.c_contiguous
    ):
        return None
    key = _fast_signature_key(slice_data)
    if key not in _fast["ready"]:
        _request_fast_compile(key, slice_data.dtype)
        return None
    thr_type = np.float32 if slice_data.dtype == np.float32 else np.float64
    norm = np.empty(slice_data.shape, np.float32)
    rgba = np.empty(slice_data.shape + (4,), np.float32)
    _fast["kernel"](
        slice_data,
        np.float32(wl - ww / 2.0),
        np.float32(ww),
        lut,
        thr_type(0.0 if threshold is None else threshold),
        threshold is not None,
        norm,
        rgba,
    )
    return rgba, norm


def _request_fast_compile(key, dtype):
    with _fast_lock:
        if key in _fast["pending"] or _fast["disabled"]:
            return
        _fast["pending"].add(key)
    threading.Thread(
        target=_compile_fast_signature,
        args=(key, dtype, _FAST_FIRST_BUILD_DELAY_S),
        daemon=True,
    ).start()


def fast_colorize_compiling_for():
    """Seconds the fast colormap kernel has been compiling, or None.

    Lets the UI tell the user why the first renders are slower."""
    since = _fast["compiling_since"]
    return None if since is None or not _fast["compiling"] else time.time() - since


def _compile_fast_signature(key, dtype, delay=0.0):
    if delay and _fast["kernel"] is None:
        time.sleep(delay)
    try:
        with _fast_lock:
            if _fast["kernel"] is None:
                _fast["kernel"] = _build_fast_kernel()  # numba import: every run
        kernel = _fast["kernel"]
        if kernel is None:
            return
        import numba

        layout = key[1]
        thr = numba.float32 if np.dtype(dtype) == np.float32 else numba.float64
        signature = (
            numba.types.Array(numba.from_dtype(np.dtype(dtype)), 2, layout),
            numba.float32,
            numba.float32,
            numba.types.Array(numba.float32, 2, "C"),
            thr,
            numba.boolean,
            numba.types.Array(numba.float32, 2, "C"),
            numba.types.Array(numba.float32, 3, "C"),
        )
        # Only the compile is reported to the UI: from numba's disk cache it
        # takes milliseconds, a real compile (first run) a fraction of a second
        with _fast_lock:
            if not _fast["compiling"]:
                _fast["compiling_since"] = time.time()
            _fast["compiling"] += 1
        try:
            kernel.compile(signature)
        finally:
            with _fast_lock:
                _fast["compiling"] -= 1
        _fast["ready"].add(key)
    except Exception as e:  # numba missing or failing: stay on the numpy path
        _fast["disabled"] = True
        logger.warning(f"fast colormap path disabled ({type(e).__name__}: {e})")


def _build_fast_kernel():
    """Import numba and define the kernel, or None (numpy path) if numba is
    missing or only its non-thread-safe 'workqueue' layer is available: another
    parallel kernel may run concurrently (e.g. MIP in a background thread)."""
    try:
        import numba
    except ImportError:
        _fast["disabled"] = True
        return None
    safe_layer = False
    for mod in ("numba.np.ufunc.omppool", "numba.np.ufunc.tbbpool"):
        try:
            __import__(mod)
            safe_layer = True
        except Exception:
            pass
    if not safe_layer:
        _fast["disabled"] = True
        return None

    @numba.njit(parallel=True, cache=True)
    def _wl_lut_kernel(sl, lo, ww, lut, thr, use_thr, norm_out, rgba_out):
        H, W = sl.shape
        for y in numba.prange(H):
            for x in range(W):
                s = sl[y, x]
                v = (np.float32(s) - lo) / ww
                if v < 0.0:
                    v = np.float32(0.0)
                elif v > 1.0:
                    v = np.float32(1.0)
                norm_out[y, x] = v  # NaN stays NaN, as np.clip
                i = 0 if v != v else int(v * np.float32(255.0))
                if use_thr and s <= thr:
                    for c in range(4):
                        rgba_out[y, x, c] = 0.0
                else:
                    for c in range(4):
                        rgba_out[y, x, c] = lut[i, c]

    return _wl_lut_kernel


class SliceRenderer:
    """Pure utility to generate renderable RGBA arrays using a streamlined pipeline."""

    _index_buffer = None

    @staticmethod
    def lut_lookup(lut, norm):
        """Maps normalized [0,1] values to RGBA via the LUT.

        `norm` must not be mutated: `_colorize_layer()` returns this same array
        back to its caller as `base_norm`/`over_norm`, and `_blend_registration()`
        depends on those staying in [0,1]. Scale into the preallocated uint8
        index buffer directly instead of scaling `norm` in place first.
        """
        shape = norm.shape
        if (
            SliceRenderer._index_buffer is None
            or SliceRenderer._index_buffer.shape != shape
        ):
            SliceRenderer._index_buffer = np.empty(shape, dtype=np.uint8)
        np.multiply(norm, 255.0, out=SliceRenderer._index_buffer, casting="unsafe")
        # np.take into a fresh buffer: same result as lut[idx], ~40 % faster.
        # Fresh (not reused): base and overlay are both mapped in one frame.
        return np.take(
            lut,
            SliceRenderer._index_buffer,
            axis=0,
            out=np.empty(shape + lut.shape[1:], dtype=lut.dtype),
        )

    _AXIS_MAP = {
        ViewMode.AXIAL: (1, 2, 3),
        ViewMode.SAGITTAL: (3, 1, 2),
        ViewMode.CORONAL: (2, 1, 3),
    }

    @staticmethod
    def _blend_registration(
        base_rgba,
        base_norm,
        over_rgba,
        over_norm,
        base_is_rgb,
        over_is_rgb,
        opacity,
    ):
        base_reg = np.mean(base_norm[..., :3], axis=-1) if base_is_rgb else base_norm
        over_reg = np.mean(over_norm[..., :3], axis=-1) if over_is_rgb else over_norm

        # Extract threshold mask directly from the pre-computed alpha channel.
        W = over_rgba[..., 3] * opacity
        m1 = W <= 0.5

        # --- IN-PLACE OPTIMIZATION ---
        # Multiply W by 2.0 in-place. W is now equivalent to the old "W2" variable.
        np.multiply(W, 2.0, out=W)

        res_rgba = np.zeros((*base_reg.shape, 4), dtype=np.float32)

        # Red & Green channel math (using W which is now scaled by 2)
        res_rgba[..., 0] = np.where(
            m1, base_reg, base_reg * (2.0 - W) + over_reg * (W - 1.0)
        )
        res_rgba[..., 1] = np.where(m1, base_reg * (1.0 - W) + over_reg * W, over_reg)
        res_rgba[..., 2] = res_rgba[..., 0]
        res_rgba[..., 3] = 1.0

        # Apply base threshold directly (assigning a scalar 0.0 is highly optimized in NumPy)
        if not base_is_rgb:
            mask = base_rgba[..., 3] == 0.0
            res_rgba[mask] = 0.0

        return res_rgba

    @staticmethod
    def _blend_alpha(base_rgba, over_rgba, opacity):
        # Alpha channel of over_rgba already contains 0.0 where thresholded, and 1.0 otherwise.
        op_mask = over_rgba[..., 3:4]
        if opacity != 1.0:
            np.multiply(op_mask, opacity, out=op_mask)

        # --- THE IN-PLACE OPTIMIZATION ---
        # Instead of: base_rgba = base_rgba * (1.0 - op_mask) + over_rgba * op_mask

        # 1. Scale overlay image down (modifies over_rgba memory directly)
        np.multiply(over_rgba, op_mask, out=over_rgba)

        # 2. Convert op_mask to (1.0 - alpha) IN PLACE to prevent any hidden array allocations
        np.subtract(1.0, op_mask, out=op_mask)

        # 3. Scale base image down (modifies base_rgba memory directly)
        np.multiply(base_rgba, op_mask, out=base_rgba)

        # 4. Add them together (writes final result into base_rgba)
        np.add(base_rgba, over_rgba, out=base_rgba)

        return base_rgba

    @staticmethod
    def _blend_checkerboard(
        base_rgba,
        over_rgba,
        spacing_2d,
        chk_size,
        swap,
        is_base_rgb,
        is_over_rgb,
    ):
        h, w = base_rgba.shape[:2]
        grid_y, grid_x = np.ogrid[:h, :w]
        space_w, space_h = spacing_2d

        chk_size = max(0.1, float(chk_size))
        chk_y = ((grid_y * space_h) / chk_size).astype(np.int32)
        chk_x = ((grid_x * space_w) / chk_size).astype(np.int32)

        mask = (chk_y + chk_x) % 2 == 0
        if swap:
            mask = ~mask
        mask_rgba = mask[..., None]

        # --- IN-PLACE OPTIMIZATION ---
        # 1. Allocate the canvas exactly ONCE (using the overlay as the base)
        res_rgba = np.copy(over_rgba)

        # 2. Paste the base image over it where the checkerboard mask is True
        np.copyto(res_rgba, base_rgba, where=mask_rgba)

        # 3. Apply Thresholds via in-place overwriting
        if not is_over_rgb:
            o_mask = over_rgba[..., 3:4] == 0.0
            np.copyto(res_rgba, base_rgba, where=(~mask_rgba & o_mask))

        if not is_base_rgb:
            # Drop the trailing dimension so the mask is purely 2D (H, W).
            # NumPy will now successfully apply it across all 4 RGBA channels!
            b_mask = base_rgba[..., 3] == 0.0
            res_rgba[mask & b_mask] = 0.0

        return res_rgba

    @staticmethod
    def _shift_2d_array(arr, dx, dy):
        """Translate a 2D array by pixel offsets, replicating the border for out-of-bounds pixels.

        Uses np.pad(mode='edge') so pixels that shift outside the image show the nearest
        border value rather than zero — avoids the artificial black/zero border that
        appears when a CT overlay is translated far from the fixed image.
        """
        if dx == 0 and dy == 0:
            return arr

        h, w = arr.shape[:2]
        pad_y, pad_x = abs(dy), abs(dx)
        pad_spec = (
            ((pad_y, pad_y), (pad_x, pad_x))
            if arr.ndim == 2
            else ((pad_y, pad_y), (pad_x, pad_x), (0, 0))
        )
        padded = np.pad(arr, pad_spec, mode="edge")
        y0, x0 = pad_y - dy, pad_x - dx
        return np.ascontiguousarray(padded[y0 : y0 + h, x0 : x0 + w])

    @staticmethod
    def _apply_rois(base_rgba, rois, cache_holder=None, cache_attr="_roi_mask_cache"):
        """Rapidly composites binary ROI masks using 2D Bounding Boxes.

        `cache_holder`/`cache_attr` let the caller (a SliceViewer) reuse the
        composited mask/color buffers across calls where the ROI set, and
        canvas size, haven't actually changed (e.g. W/L drag, which forces a
        reblend but doesn't touch the ROI) instead of rebuilding them from
        scratch on every call.
        """
        bh, bw = base_rgba.shape[:2]
        roi_mask, roi_color_buf = _cached_roi_mask_buffer(
            rois, bh, bw, cache_holder, cache_attr
        )

        has_roi = roi_mask > 0.0
        rows = has_roi.any(axis=1)
        if rows.any():
            # Restrict the blend to the ROI's own bounding box instead of the
            # full canvas — has_roi is mostly False outside it, so this skips
            # blending pixels that would just no-op through np.where anyway.
            cols = has_roi.any(axis=0)
            y0, y1 = np.nonzero(rows)[0][[0, -1]]
            x0, x1 = np.nonzero(cols)[0][[0, -1]]
            y1 += 1
            x1 += 1

            sub_base = base_rgba[y0:y1, x0:x1]
            sub_mask = roi_mask[y0:y1, x0:x1]
            sub_color = roi_color_buf[y0:y1, x0:x1]
            sub_has = has_roi[y0:y1, x0:x1]

            alpha = sub_mask[:, :, np.newaxis]  # (bh, bw, 1)
            mask3 = sub_has[:, :, np.newaxis]  # (bh, bw, 1)
            blended_rgb = sub_base[:, :, :3] * (1.0 - alpha) + sub_color * alpha
            sub_base[:, :, :3] = np.where(mask3, blended_rgb, sub_base[:, :, :3])
            blended_a = sub_base[:, :, 3] * (1.0 - sub_mask) + sub_mask
            sub_base[:, :, 3] = np.where(sub_has, blended_a, sub_base[:, :, 3])

        return base_rgba

    @staticmethod
    def extract_slice(data, is_rgb, time_idx, slice_idx, orientation):
        try:
            if not isinstance(data, CroppedOverlay):  # 3D, no time axis
                if is_rgb:
                    if data.ndim == 4:
                        data = data[np.newaxis, ...]
                else:
                    if data.ndim == 3:
                        data = data[np.newaxis, ...]
                data = data[min(time_idx, data.shape[0] - 1)]

            # COUPLING: the flip applied per orientation determines the sign
            # conventions in ViewState.compute_overlay_pixel_shift(). If you
            # change a flip here you must update the matching sign there.
            if orientation == ViewMode.AXIAL:
                return np.ascontiguousarray(data[slice_idx, ...])
            elif orientation == ViewMode.SAGITTAL:
                # flipud (axis 0 of slice) inverts Z, fliplr (axis 1 of slice) inverts Y
                return np.ascontiguousarray(data[::-1, ::-1, slice_idx, ...])
            elif orientation == ViewMode.CORONAL:
                # flipud (axis 0 of slice) inverts Z
                return np.ascontiguousarray(data[::-1, slice_idx, ...])
            return None
        except IndexError:
            return None  # Safe fallback if UI requests a slice out of bounds

    @staticmethod
    def get_raw_slice(data, is_rgb, time_idx, slice_idx, orientation):
        if is_rgb:
            return np.zeros((1, 1))
        res = SliceRenderer.extract_slice(
            data, is_rgb, time_idx, slice_idx, orientation
        )
        return res if res is not None else np.zeros((1, 1))

    @staticmethod
    def normalize_wl(slice_data, ww, wl):
        if ww <= 0:
            return np.zeros_like(slice_data, dtype=np.float32)

        min_val = wl - ww / 2.0
        norm = slice_data.astype(np.float32)
        norm -= min_val
        norm /= ww

        # Clip and return as [0.0, 1.0] float for math, OR...
        np.clip(norm, 0.0, 1.0, out=norm)
        return norm

    @staticmethod
    def _extract_layer(
        layer_data,
        is_rgb,
        time_idx,
        slice_idx,
        orientation,
        max_s,
        offset_x=0,
        offset_y=0,
    ):
        """Safely pads dimensions, extracts the 2D slice, and applies 2D shifts."""
        if slice_idx < 0 or slice_idx >= max_s:
            return None

        # 1. Pad dimensions to ensure 4D (Time, Z, Y, X)
        if isinstance(layer_data, CroppedOverlay):
            pass  # 3D, no time axis (extract_slice)
        elif is_rgb and layer_data.ndim == 4:
            layer_data = layer_data[np.newaxis, ...]
        elif not is_rgb and layer_data.ndim == 3:
            layer_data = layer_data[np.newaxis, ...]

        # 2. Extract
        sliced = SliceRenderer.extract_slice(
            layer_data, is_rgb, time_idx, slice_idx, orientation
        )

        # 3. Apply optional 2D Pan/Shift
        if offset_x != 0 or offset_y != 0:
            sliced = SliceRenderer._shift_2d_array(sliced, offset_x, offset_y)

        return sliced

    @staticmethod
    def _colorize_layer(
        slice_data, is_rgb, num_components, ww, wl, cmap_name, threshold, colorwash=None
    ):
        """Applies Window/Level, Colormaps, and Alpha channels."""
        if colorwash is not None and len(colorwash) > 0:
            h, w = slice_data.shape[:2]
            rgba = np.zeros((h, w, 4), dtype=np.float32)
            # colorwash is list of (raw_thr, [r, g, b, a]) in ascending order
            for thr, col in colorwash:
                mask = slice_data >= thr
                rgba[mask] = col

            if threshold is not None:
                rgba[slice_data <= threshold] = [0.0, 0.0, 0.0, 0.0]

            norm = SliceRenderer.normalize_wl(slice_data, ww, wl)
            return rgba, norm

        if is_rgb:
            norm = np.clip(slice_data.astype(np.float32) / 255.0, 0.0, 1.0)
            if num_components == 3:
                alpha = np.ones((*norm.shape[:-1], 1), dtype=np.float32)
                rgba = np.concatenate([norm, alpha], axis=-1)
            else:
                rgba = norm
            return rgba, norm
        else:
            lut = COLORMAPS.get(cmap_name, COLORMAPS["Grayscale"])
            fast = _fast_colorize(slice_data, ww, wl, lut, threshold)
            if fast is not None:
                return fast

            norm = SliceRenderer.normalize_wl(slice_data, ww, wl)
            rgba = SliceRenderer.lut_lookup(lut, norm)

            if threshold is not None:
                rgba[slice_data <= threshold] = [0.0, 0.0, 0.0, 0.0]

            return rgba, norm

    @staticmethod
    def get_slice_rgba(
        base: RenderLayer,
        overlay: RenderLayer | None,
        overlay_opacity: float,
        overlay_mode: str,
        slice_idx: int,
        orientation: ViewMode,
        checkerboard_size: float = 20.0,
        checkerboard_swap: bool = False,
        rois=(),
        roi_above_overlay: bool = False,
        roi_cache_holder=None,
        roi_cache_attr="_roi_mask_cache",
    ):
        if orientation not in SliceRenderer._AXIS_MAP:
            return np.zeros(4, dtype=np.float32), (1, 1)

        # Calculate max slices based on base image orientation
        s_ax, h_ax, w_ax = SliceRenderer._AXIS_MAP[orientation]

        # Account for RGB padding when calculating dimensions
        base_shape = base.data.shape
        if base.is_rgb and len(base_shape) == 4:
            base_shape = (1,) + base_shape
        elif not base.is_rgb and len(base_shape) == 3:
            base_shape = (1,) + base_shape

        max_s, h, w = base_shape[s_ax], base_shape[h_ax], base_shape[w_ax]

        # --- 1. BASE LAYER ---
        if getattr(base, "dvf_mode", "4D") == "Vector Field":
            base_rgba = np.zeros((h, w, 4), dtype=np.float32)
            base_rgba[:, :, 3] = 1.0  # Solid black
            base_norm = np.zeros((h, w), dtype=np.float32)
        elif getattr(base, "dvf_mode", "4D") == "RGB":
            r = SliceRenderer._extract_layer(
                base.data_4d, False, 0, slice_idx, orientation, max_s
            )
            g = SliceRenderer._extract_layer(
                base.data_4d, False, 1, slice_idx, orientation, max_s
            )
            b = SliceRenderer._extract_layer(
                base.data_4d, False, 2, slice_idx, orientation, max_s
            )

            if r is None or g is None or b is None:
                base_rgba = np.zeros((h, w, 4), dtype=np.float32)
                base_rgba[:, :, 3] = 1.0
                base_norm = np.zeros((h, w), dtype=np.float32)
            else:
                r_n = SliceRenderer.normalize_wl(r, base.ww, base.wl)
                g_n = SliceRenderer.normalize_wl(g, base.ww, base.wl)
                b_n = SliceRenderer.normalize_wl(b, base.ww, base.wl)
                base_rgba = np.stack([r_n, g_n, b_n, np.ones_like(r_n)], axis=-1)
                base_norm = (r_n + g_n + b_n) / 3.0
        else:
            if base.preview_override is not None:
                base_slice = base.preview_override
            else:
                base_slice = SliceRenderer._extract_layer(
                    base.data_4d,
                    base.is_rgb,
                    base.time_idx,
                    slice_idx,
                    orientation,
                    max_s,
                )

            if base_slice is None:  # Out of bounds
                black_slice = np.zeros((h, w, 4), dtype=np.float32)
                black_slice[:, :, 3] = 1.0
                return black_slice.ravel(), (h, w)

            base_rgba, base_norm = SliceRenderer._colorize_layer(
                base_slice,
                base.is_rgb,
                base.num_components,
                base.ww,
                base.wl,
                base.cmap_name,
                base.threshold,
                getattr(base, "colorwash", None),
            )

        if rois and not roi_above_overlay:
            base_rgba = SliceRenderer._apply_rois(
                base_rgba.copy(), rois, roi_cache_holder, roi_cache_attr
            )

        res_rgba = base_rgba

        # --- 2. OVERLAY LAYER ---
        if overlay is not None and overlay.data is not None and overlay_opacity > 0.0:
            target_slice = slice_idx - overlay.offset_slice

            if overlay.preview_override is not None:
                over_slice = overlay.preview_override
                if overlay.offset_x != 0 or overlay.offset_y != 0:
                    over_slice = SliceRenderer._shift_2d_array(
                        over_slice, overlay.offset_x, overlay.offset_y
                    )
            else:
                over_slice = SliceRenderer._extract_layer(
                    overlay.data_4d,
                    overlay.is_rgb,
                    overlay.time_idx,
                    target_slice,
                    orientation,
                    max_s,
                    overlay.offset_x,
                    overlay.offset_y,
                )

            if over_slice is None:
                # Overlay is out of bounds, but base is visible. Render transparent space.
                over_slice = np.zeros((h, w), dtype=np.float32)

            over_rgba, over_norm = SliceRenderer._colorize_layer(
                over_slice,
                overlay.is_rgb,
                overlay.num_components,
                overlay.ww,
                overlay.wl,
                overlay.cmap_name,
                overlay.threshold,
                getattr(overlay, "colorwash", None),
            )

            # --- Compositing Router ---
            if overlay_mode == "Registration":
                res_rgba = SliceRenderer._blend_registration(
                    base_rgba,
                    base_norm,
                    over_rgba,
                    over_norm,
                    base.is_rgb,
                    overlay.is_rgb,
                    overlay_opacity,
                )
            elif overlay_mode == "Alpha":
                res_rgba = SliceRenderer._blend_alpha(
                    base_rgba,
                    over_rgba,
                    overlay_opacity,
                )
            elif overlay_mode == "Checkerboard":
                res_rgba = SliceRenderer._blend_checkerboard(
                    base_rgba,
                    over_rgba,
                    base.spacing_2d,
                    checkerboard_size,
                    checkerboard_swap,
                    base.is_rgb,
                    overlay.is_rgb,
                )
            elif overlay_mode == "DVF":
                res_rgba = base_rgba  # DPG OverlayDrawer handles rendering the vectors

        # --- 3. ROIs & FINAL EXPORT ---
        if rois and roi_above_overlay:
            res_rgba = SliceRenderer._apply_rois(
                res_rgba, rois, roi_cache_holder, roi_cache_attr
            )

        return res_rgba.astype(np.float32, copy=False).ravel(), (h, w)


_NOT_DICOM_EXTENSIONS = (
    ".nii", ".nii.gz", ".mhd", ".mha", ".nrrd", ".nhdr", ".hdr", ".img",
    ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".vtk", ".json",
)


class VolumeData:
    """Stores the medical image data and physical metadata.

    `data` is replaced (not edited in place) on reload, bake, save and
    rescale; each replacement drops the caches computed from it.
    """

    _DATA_CACHES = ("_data_range_cache", "_nonzero_bbox_cache")

    SEQUENCE_PREFIXES = (
        "4D:",
        "4D",
        "3D:",
        "3D",
        "SEQ:",
        "SEQ",
        "SEQUENCE:",
        "SEQUENCE",
    )

    def __init__(
        self,
        path,
        is_roi=False,
        roi_mode="Ignore BG (val)",
        roi_target_val=0.0,
        preloaded_sitk=None,
    ):
        self.path = path
        self.file_paths = []
        # Kept so that reload() reads the file again the same way
        self._load_kwargs = {
            "is_roi": is_roi,
            "roi_mode": roi_mode,
            "roi_target_val": roi_target_val,
        }

        if isinstance(path, list):
            self.file_paths = path
            # Use the folder name as the volume name
            self.name = os.path.basename(os.path.dirname(self.file_paths[0]))
        else:
            is_4d = False
            if isinstance(path, str) and path.upper().startswith(
                self.SEQUENCE_PREFIXES
            ):
                is_4d = True
                path = path[3:].strip()

            if is_4d:
                if os.path.isdir(path):
                    valid_exts = (
                        ".mhd",
                        ".nii",
                        ".nii.gz",
                        ".nrrd",
                        ".dcm",
                        ".hdr",
                        ".img",
                    )
                    self.file_paths = sorted(
                        [
                            os.path.join(path, f)
                            for f in os.listdir(path)
                            if f.lower().endswith(valid_exts)
                        ]
                    )
                elif "*" in path or "?" in path:
                    self.file_paths = sorted(glob.glob(path))
                else:
                    # shlex.split strips backslashes by default (POSIX mode). Double escape them for Windows!
                    path_for_shlex = (
                        path.replace("\\", "\\\\") if os.name == "nt" else path
                    )
                    tokens = shlex.split(path_for_shlex)
                    valid_files = [f for f in tokens if os.path.isfile(f)]
                    if valid_files:
                        self.file_paths = sorted(valid_files)
                    else:
                        self.file_paths = [path]
            else:
                if isinstance(path, str) and os.path.isdir(path):
                    import SimpleITK as sitk

                    reader = sitk.ImageSeriesReader()
                    try:
                        series_ids = reader.GetGDCMSeriesIDs(path)
                        if series_ids:
                            file_names = reader.GetGDCMSeriesFileNames(
                                path, series_ids[0]
                            )
                            if file_names:
                                self.file_paths = list(file_names)
                            else:
                                self.file_paths = [path]
                        else:
                            self.file_paths = [path]
                    except Exception:
                        self.file_paths = [path]
                else:
                    self.file_paths = [path]

            if not self.file_paths:
                raise FileNotFoundError(f"No files found for path: {self.path}")

            # path expansion
            self.file_paths = [os.path.expanduser(p) for p in self.file_paths]

        # Load, Straighten, then Extract
        if preloaded_sitk is not None:
            raw_sitk_image = preloaded_sitk
        else:
            raw_sitk_image = self.read_image_from_disk(self.file_paths)
        # Dimension of the image as read, restored when saving
        self.dimension = raw_sitk_image.GetDimension()
        raw_sitk_image = pad_2d_to_3d(raw_sitk_image)

        # Crop before straightening
        if is_roi:
            raw_sitk_image = self._crop_raw_sitk_image(
                raw_sitk_image, roi_mode, roi_target_val
            )

        self.matrix_display_str, self.matrix_tooltip_str = extract_orientation_strings(
            raw_sitk_image
        )

        import SimpleITK as sitk

        straight_sitk = straighten_image(
            raw_sitk_image,
            os.path.basename(self.file_paths[0]),
            is_label_map=is_roi,
        )
        self.sitk_image = vector_image_to_4d(straight_sitk)
        # Vector image shown as 4D: saved back as a vector image
        self.is_vector = self.sitk_image is not straight_sitk
        self.data = sitk.GetArrayViewFromImage(self.sitk_image)
        is_rgb = self.sitk_image.GetNumberOfComponentsPerPixel() > 1
        if is_rgb:
            if self.data.ndim == 4:
                self.data_4d = self.data[np.newaxis, ...]
            else:
                self.data_4d = self.data
        else:
            if self.data.ndim == 3:
                self.data_4d = self.data[np.newaxis, ...]
            else:
                self.data_4d = self.data

        is_4d = self.sitk_image.GetDimension() == 4 and self.data.shape[0] > 1
        self.name = (
            os.path.basename(path)
            if isinstance(path, str) and os.path.isdir(path)
            else os.path.basename(self.file_paths[0])
        )
        if is_4d and len(self.file_paths) > 1:
            self.name += f" ({len(self.file_paths)})"

        self.pixel_type = ""
        self.bytes_per_component = 1
        self.num_components = 1
        self.matrix = np.eye(3)
        self.inverse_matrix = np.eye(3)
        self.spacing = np.ones(3)
        self.origin = np.zeros(3)
        self.memory_mb = 0.0

        self.is_rgb = False
        self.num_timepoints = 1
        self.shape3d = (1, 1, 1)
        self.is_outside = False
        self.scale_factor: float = 1.0
        self.scale_unit: str | None = None
        self.read_image_metadata()

        # Modification tracking
        self.last_mtimes = {}
        self.update_mtime_tracker()
        self._last_check_time: float = 0.0
        self._is_outdated = False

    @property
    def data(self):
        return self._data

    @data.setter
    def data(self, value):
        self._data = value
        for cache in self._DATA_CACHES:
            self.__dict__.pop(cache, None)

    def get_data_range(self):
        if not hasattr(self, "_data_range_cache"):
            if self.data is not None and self.data.size > 0:
                min_v = float(np.min(self.data))
                max_v = float(np.max(self.data))
                self._data_range_cache = (min_v, max_v)
            else:
                self._data_range_cache = (0.0, 1.0)
        return self._data_range_cache

    def read_image_from_disk(self, paths):
        """
        Master router for loading images. Handles standard ITK formats,
        synchrotron/detector formats via fabio, and a custom XDR fallback.
        2D images are returned as 2D (see pad_2d_to_3d).
        """
        import SimpleITK as sitk

        # --- 1. Fabio Format Router (Extensions we KNOW SimpleITK fails on) ---
        filename = os.path.basename(paths[0])
        ext = os.path.splitext(filename.lower())[1]

        if ext in (".edf", ".hst", ".cbf"):
            return self._read_via_fabio(paths)

        # --- 1. Custom HIS Router & Sequence Stacker ---
        if ext == ".his":
            if len(paths) == 1:
                return self._read_custom_his(paths[0])
            else:
                slices = []
            img = None
            for p in paths:
                img = self._read_custom_his(p)
                slices.append(sitk.GetArrayFromImage(img))

            # Stack the (1, Y, X) arrays into a (Z, Y, X) volume.
            stacked_vol = np.concatenate(slices, axis=0)

            final_img = sitk.GetImageFromArray(stacked_vol)
            if img is not None:
                final_img.SetSpacing(img.GetSpacing())
                final_img.SetOrigin(img.GetOrigin())
                return final_img

        # --- 2. Standard Load Logic ---
        if len(paths) == 1:
            # A. SINGLE FILE
            if not os.path.exists(paths[0]):
                raise FileNotFoundError(f"File not found: {paths[0]}")
            try:
                # 99% of images (NIfTI, DICOM, MHD) load perfectly here
                img = sitk.ReadImage(paths[0])
                img = self._apply_dicom_dose_scaling(img)
                return img
            except RuntimeError as sitk_error:
                # ITK threw an error (likely "Could not create IO object")
                # Attempt to salvage the file using our pure Python AVS/XDR parser.
                try:
                    return self._read_custom_avs_xdr(paths[0])
                except Exception as xdr_error:
                    # If XDR also fails, it's truly a bad file. Surface the original ITK error.
                    raise RuntimeError(
                        f"ITK Failed: {sitk_error}\nFallback Failed: {xdr_error}"
                    )
        else:
            # B. MULTIPLE FILES (DICOM Folder or 4D Sequence)
            missing = [p for p in paths if not os.path.exists(p)]
            if missing:
                names = ", ".join(os.path.basename(p) for p in missing[:3])
                suffix = f" (+{len(missing) - 3} more)" if len(missing) > 3 else ""
                raise FileNotFoundError(
                    f"{len(missing)} file(s) not found: {names}{suffix}"
                )
            # SimpleITK has a dedicated reader for cleanly stacking multiple files
            try:
                reader = sitk.ImageSeriesReader()
                reader.SetFileNames(paths)
                reader.ForceOrthogonalDirectionOff()
                img = reader.Execute()
                img = self._apply_dicom_dose_scaling(img)
                return img
            except RuntimeError as sitk_error:
                raise RuntimeError(f"Failed to load image series: {sitk_error}")

    @staticmethod
    def _apply_dicom_dose_scaling(img):
        """If image is a DICOM RTDOSE with DoseGridScaling (3004|000e), scales pixel data to Gy."""
        import SimpleITK as sitk

        if img.HasMetaDataKey("3004|000e"):
            try:
                scale = float(img.GetMetaData("3004|000e"))
                if scale > 0 and scale != 1.0:
                    orig, spc, dirn = (
                        img.GetOrigin(),
                        img.GetSpacing(),
                        img.GetDirection(),
                    )
                    scaled = sitk.Cast(img, sitk.sitkFloat32) * scale
                    scaled.SetOrigin(orig)
                    scaled.SetSpacing(spc)
                    scaled.SetDirection(dirn)
                    return scaled
            except Exception:
                pass
        return img

    def _read_via_fabio(self, paths):
        """
        Lazy-loads fabio to read synchrotron/detector formats,
        stacks the 2D slices, and rebuilds them as a 3D SimpleITK object.
        """
        # 1. Lazy Import (Only happens if a user actually loads an edf file)
        try:
            import fabio
        except ImportError:
            raise ImportError("fabio is required to read edf/cbf files.")

        # 2. Read and collect the raw NumPy arrays
        slices = []
        for path in paths:
            img = fabio.open(path)
            slices.append(img.data)

        # 3. Stack into a 3D numpy array.
        # Fabio data is typically 2D (Y, X).
        # Stacking them gives (Z, Y, X) which matches SimpleITK
        if len(slices) == 1:
            # If it's just one slice, pad it to 3D so VVV's spatial engine doesn't crash
            vol_array = np.expand_dims(slices[0], axis=0)
        else:
            vol_array = np.stack(slices, axis=0)

        # 4. Rebuild as a SimpleITK Image
        import SimpleITK as sitk

        sitk_img = sitk.GetImageFromArray(vol_array)

        # Fabio headers are highly format-dependent (and often lack physical spacing).
        # We default to 1.0 spacing, but the raw pixel geometry is fully preserved.
        sitk_img.SetSpacing((1.0, 1.0, 1.0))
        sitk_img.SetOrigin((0.0, 0.0, 0.0))
        sitk_img.SetDirection(np.eye(3).flatten().tolist())

        return sitk_img

    def _read_custom_avs_xdr(self, path):
        """
        Pure Python parser for AVS Field / open-vv XDR files.
        Features Numba JIT, Endianness swapping, and binary Coordinate extraction.
        """
        import re

        with open(path, "rb") as f:
            chunk = f.read(4096)

        delim_idx = chunk.find(b"\x0c\x0c")
        if delim_idx == -1:
            raise ValueError("Missing AVS form-feed delimiter.")

        header = chunk[:delim_idx].decode("ascii", errors="ignore")

        if "ndim=" not in header:
            raise ValueError("Missing required AVS signature tags.")

        # 1. Extract Dimensions
        m1 = re.search(r"dim1\s*=\s*(\d+)", header)
        m2 = re.search(r"dim2\s*=\s*(\d+)", header)
        m3 = re.search(r"dim3\s*=\s*(\d+)", header)

        if not m1 or not m2 or not m3:
            raise ValueError("Missing dimension tags in AVS header.")

        dim1 = int(m1.group(1))
        dim2 = int(m2.group(1))
        dim3 = int(m3.group(1))
        expected_elements = dim1 * dim2 * dim3

        # 2. Extract Field Type & Binary Coordinates
        field_match = re.search(r"field\s*=\s*(\w+)", header, re.IGNORECASE)
        field_type = field_match.group(1).lower() if field_match else "uniform"

        coord_bytes = 0
        if field_type == "rectilinear":
            coord_bytes = (
                dim1 + dim2 + dim3
            ) * 4  # 32-bit float for every slice/row/col
        elif field_type == "uniform":
            coord_bytes = 6 * 4  # 3 dims * 2 floats (min/max)

        file_size = os.path.getsize(path)

        spacing = [1.0, 1.0, 1.0]
        origin = [0.0, 0.0, 0.0]

        # Sneak to the end of the file to grab the physical coordinates.
        if coord_bytes > 0 and file_size > coord_bytes:
            try:
                # XDR always uses Big-Endian floats (>f4)
                pts = np.fromfile(path, dtype=">f4", offset=file_size - coord_bytes)
                if field_type == "rectilinear" and len(pts) == (dim1 + dim2 + dim3):
                    p_x, p_y, p_z = (
                        pts[0:dim1],
                        pts[dim1 : dim1 + dim2],
                        pts[dim1 + dim2 :],
                    )
                    # AVS stores in cm. Multiply by 10 to convert to ITK's mm.
                    spacing[0] = 10.0 * (p_x[-1] - p_x[0]) / max(1, dim1 - 1)
                    spacing[1] = 10.0 * (p_y[-1] - p_y[0]) / max(1, dim2 - 1)
                    spacing[2] = 10.0 * (p_z[-1] - p_z[0]) / max(1, dim3 - 1)
                    origin = [10.0 * p_x[0], 10.0 * p_y[0], 10.0 * p_z[0]]
                elif field_type == "uniform" and len(pts) == 6:
                    spacing[0] = 10.0 * (pts[1] - pts[0]) / max(1, dim1 - 1)
                    spacing[1] = 10.0 * (pts[3] - pts[2]) / max(1, dim2 - 1)
                    spacing[2] = 10.0 * (pts[5] - pts[4]) / max(1, dim3 - 1)
                    origin = [10.0 * pts[0], 10.0 * pts[2], 10.0 * pts[4]]
            except Exception as e:
                logger.warning(f"Failed to parse AVS coordinates - {e}")

        # Override with explicit spacing if provided in comments (rare but possible)
        spacing_match = re.search(
            r"#.*spacing=\s*([\d\.]+)\s+([\d\.]+)\s+([\d\.]+)", header, re.IGNORECASE
        )
        if spacing_match:
            spacing = [float(spacing_match.group(i)) for i in (1, 2, 3)]

        # 3. Check for NKI Compression
        nki_compression = False
        nki_match = re.search(r"nki_compression\s*=\s*(\d+)", header)
        if nki_match and int(nki_match.group(1)) > 0:
            nki_compression = True

        data_offset = delim_idx + 2

        if nki_compression:
            import struct
            from typing import Any
            from vvv.maths.nki_decompress import nki_private_decompress

            raw_comp_array = np.fromfile(path, dtype=np.uint8, offset=data_offset)
            org_size, nki_mode = struct.unpack("<II", raw_comp_array[:8].tobytes())
            decompress_fn: Any = nki_private_decompress
            decompressed_1d: np.ndarray = decompress_fn(
                raw_comp_array, org_size, nki_mode
            )

            if decompressed_1d.size < expected_elements:
                raise ValueError(
                    f"Decompression yielded {decompressed_1d.size} pixels, expected {expected_elements}"
                )
            vol_array = decompressed_1d[:expected_elements].reshape((dim3, dim2, dim1))
            dtype_str = "NKI Compressed (int16)"
        else:
            # Standard Uncompressed XDR Fallback
            # Subtract coord_bytes so our deduction math remains perfectly accurate.
            data_bytes = file_size - data_offset - coord_bytes

            if expected_elements > 0:
                actual_bytes_per_voxel = data_bytes // expected_elements

                if actual_bytes_per_voxel == 1:
                    dtype_str = ">u1"
                elif actual_bytes_per_voxel == 2:
                    dtype_str = ">i2"
                elif actual_bytes_per_voxel == 4:
                    dtype_str = ">i4" if "int" in header.lower() else ">f4"
                elif actual_bytes_per_voxel == 8:
                    dtype_str = ">f8"
                elif actual_bytes_per_voxel == 0:
                    raise ValueError(
                        f"File truncated! Expected {expected_elements} elements but only have {data_bytes} bytes."
                    )
                else:
                    dtype_str = ">i2"
            else:
                raise ValueError("Calculated dimensions are zero.")

            raw_array = np.fromfile(path, dtype=dtype_str, offset=data_offset)

            if raw_array.size < expected_elements:
                raise ValueError(
                    f"Array missing data! Expected {expected_elements}, got {raw_array.size}"
                )

            vol_array = raw_array[:expected_elements].reshape((dim3, dim2, dim1))

        # 4. Force Native Byte Order
        vol_array = vol_array.astype(vol_array.dtype.newbyteorder("="))

        # 5. Build the SimpleITK Image
        import SimpleITK as sitk

        sitk_img = sitk.GetImageFromArray(vol_array)

        # Cast numpy.float32 to native Python float.
        # pyrefly: ignore [unnecessary-type-conversion]
        sitk_img.SetSpacing([float(s) for s in spacing])
        sitk_img.SetOrigin([float(o) for o in origin])

        return sitk_img

    def _read_custom_his(self, path):
        """
        Pure Python parser for Heimann HIS format (Elekta).
        Instantly maps the 68-byte header and extracts the uncompressed payload.
        """
        import struct

        with open(path, "rb") as f:
            header = f.read(68)

        # 1. Check Magic Signature (0, 112, 68, 0)
        if len(header) < 68 or header[:4] != b"\x00\x70\x44\x00":
            raise ValueError(f"Not a valid Heimann HIS file: {os.path.basename(path)}")

        # 2. Extract Header Info (Strictly Little-Endian '<H' for unsigned short)
        extra_header_size = struct.unpack("<H", header[10:12])[0]

        ulx = struct.unpack("<H", header[12:14])[0]
        uly = struct.unpack("<H", header[14:16])[0]
        brx = struct.unpack("<H", header[16:18])[0]
        bry = struct.unpack("<H", header[18:20])[0]

        nrframes = struct.unpack("<H", header[20:22])[0]

        # ITK dimensions based on C++ source
        dim_x = bry - uly + 1
        dim_y = brx - ulx + 1

        # 3. Calculate Spacing
        spacing_x = 409.6 / dim_x
        spacing_y = 409.6 / dim_y

        # 4. Extract Binary Payload
        data_offset = 68 + extra_header_size
        raw_array = np.fromfile(
            path, dtype="<u2", offset=data_offset
        )  # <u2 = 16-bit uint

        # 5. Reshape and Pad to 3D
        if nrframes > 1:
            vol_array = raw_array.reshape((nrframes, dim_y, dim_x))
        else:
            vol_array = raw_array.reshape(
                (1, dim_y, dim_x)
            )  # Pad 2D projection to 3D for VVV

        # 6. Build SimpleITK Image
        import SimpleITK as sitk

        sitk_img = sitk.GetImageFromArray(vol_array)
        sitk_img.SetSpacing((spacing_x, spacing_y, 1.0))

        origin_x = -0.5 * (dim_x - 1) * spacing_x
        origin_y = -0.5 * (dim_y - 1) * spacing_y
        sitk_img.SetOrigin((origin_x, origin_y, 0.0))

        return sitk_img

    def get_human_readable_file_path(self):
        raw_path = (
            self.file_paths[0]
            if isinstance(self.file_paths, list) and self.file_paths
            else str(self.path)
        )
        n = os.path.abspath(os.path.expanduser(raw_path))
        n = get_history_path_key(n)
        return n

    def _crop_raw_sitk_image(self, sitk_img, mode="Ignore BG (val)", target_val=0.0):
        """Uses ITK's C++ engine to instantly crop empty space before heavy resampling."""
        import SimpleITK as sitk

        # 0. Guard against RGB/Vector images crashing the mathematical threshold filter
        if sitk_img.GetNumberOfComponentsPerPixel() > 1:
            return sitk_img

        # 1. Create a binary mask of the actual data
        if mode == "Target FG (val)":
            binary_mask = sitk_img == float(target_val)
        else:
            binary_mask = sitk_img != float(target_val)

        # 2. Find the bounding box in milliseconds
        stats = sitk.LabelShapeStatisticsImageFilter()
        stats.Execute(binary_mask)

        if stats.HasLabel(1):
            bbox = stats.GetBoundingBox(
                1
            )  # Returns (x_start, y_start, z_start, x_size, y_size, z_size)
            dim = sitk_img.GetDimension()

            # 3. Crop the raw image (this automatically recalculates the physical Origin).
            roi_filter = sitk.RegionOfInterestImageFilter()
            roi_filter.SetIndex(bbox[:dim])
            roi_filter.SetSize(bbox[dim:])
            return roi_filter.Execute(sitk_img)

        return sitk_img

    def read_image_metadata(self):
        self.pixel_type = self.sitk_image.GetPixelIDTypeAsString()
        self.bytes_per_component = self.sitk_image.GetSizeOfPixelComponent()
        self.num_components = self.sitk_image.GetNumberOfComponentsPerPixel()

        raw_matrix = self.sitk_image.GetDirection()
        if len(raw_matrix) == 9:
            self.matrix = np.array(raw_matrix).reshape((3, 3))
        elif len(raw_matrix) == 16:
            m = np.array(raw_matrix)
            self.matrix = np.array(
                [[m[0], m[1], m[2]], [m[4], m[5], m[6]], [m[8], m[9], m[10]]]
            )
        else:
            self.matrix = np.eye(3)

        try:
            self.inverse_matrix = np.linalg.inv(self.matrix)
        except np.linalg.LinAlgError:
            logger.warning(
                f"Singular spatial matrix detected in {self.name}. Falling back to Identity."
            )
            self.matrix = np.eye(3)
            self.inverse_matrix = np.eye(3)

        self.spacing = np.array(self.sitk_image.GetSpacing()[:3])
        self.origin = np.array(self.sitk_image.GetOrigin()[:3])

        self.is_rgb = is_rgb_pixel(self.num_components, self.pixel_type)

        shape = self.data.shape
        self.num_timepoints = 1

        if self.is_rgb:
            if len(shape) == 5:
                self.num_timepoints = shape[0]
                self.shape3d = shape[1:4]
            else:
                self.shape3d = shape[0:3]
        else:
            if len(shape) == 4:
                self.num_timepoints = shape[0]
                self.shape3d = shape[1:4]
            else:
                self.shape3d = shape[0:3]

        bytes_per_pixel = self.bytes_per_component * self.num_components
        self.memory_mb = (
            self.sitk_image.GetNumberOfPixels() * bytes_per_pixel / (1024 * 1024)
        )
        self._detect_unit_and_source()

    def _detect_unit_and_source(self):
        """Detects voxel intensity unit and its provenance from sidecar JSON or DICOM."""
        self.sidecar_json_path = None
        self.sidecar_error = None
        # 1. Check sidecar JSON
        if self.file_paths:
            from vvv.core.sidecar import read_sidecar

            jdata, json_candidate, error = read_sidecar(self.file_paths[0])
            if error:
                self.sidecar_error = error  # shown to the user (unreadable side-car)
                logger.warning(f"Side-car not read: {error}")
            if jdata is not None:
                try:
                    if isinstance(jdata, dict):
                        self.sidecar_json_path = json_candidate
                        if "unit" in jdata and jdata["unit"] is not None:
                            raw_unit = str(jdata["unit"]).strip()
                            mapping = {
                                "hu": "HU",
                                "suv": "SUV",
                                "sul": "SUL",
                                "suvbw": "SUVbw",
                                "suvlbm": "SUVlbm",
                                "suvbsa": "SUVbsa",
                                # bq, kbq, mbq: activity per voxel (the sum
                                # over the image is the total activity)
                                "bq": "Bq",
                                "bq/ml": "Bq/mL",
                                "bqml": "Bq/mL",
                                "kbq": "kBq",
                                "kbq/ml": "kBq/mL",
                                "kbqml": "kBq/mL",
                                "mbq": "MBq",
                                "mbq/ml": "MBq/mL",
                                "gy": "Gy",
                                "cgy": "cGy",
                                "mgy": "mGy",
                                "gy/h": "Gy/h",
                                "gy/s": "Gy/s",
                                "mgy/h": "mGy/h",
                                # time-integrated activity (TIA)
                                "bqs": "Bq·s",
                                "bqsml": "Bq·s/mL",
                                "bqs/ml": "Bq·s/mL",
                                "cnts": "counts",
                                "counts": "counts",
                                "a.u.": "a.u.",
                                "au": "a.u.",
                            }
                            self.unit = mapping.get(raw_unit.lower(), raw_unit)
                            self.unit_source = f"{os.path.basename(json_candidate)}"
                            return
                        elif "modality" in jdata and jdata["modality"] is not None:
                            mod = str(jdata["modality"]).strip().lower()
                            if mod == "ct":
                                self.unit = "HU"
                                self.unit_source = f"{os.path.basename(json_candidate)}"
                                return
                            elif mod in ("pt", "pet"):
                                self.unit = "SUV"
                                self.unit_source = f"{os.path.basename(json_candidate)}"
                                return
                except Exception:
                    logger.debug("_detect_unit_and_source: ignored error", exc_info=True)

        # 2. Check DICOM metadata (force=True parses any file as DICOM: on a
        # NIfTI it never finds a modality, but can take 100+ ms per call)
        if self.file_paths and not self.file_paths[0].lower().endswith(
            _NOT_DICOM_EXTENSIONS
        ):
            fp = self.file_paths[0]
            try:
                import pydicom

                ds = pydicom.dcmread(fp, stop_before_pixels=True, force=True)
                modality = getattr(ds, "Modality", "")
                if modality == "CT":
                    self.unit = "HU"
                    self.unit_source = "DICOM (CT)"
                    return
                elif modality in ("PT", "PET"):
                    units_tag = getattr(ds, "Units", "").strip().upper()
                    if units_tag == "BQML":
                        self.unit = "Bq/mL"
                        self.unit_source = "DICOM (0054,1001: BQML)"
                    elif units_tag == "CNTS":
                        self.unit = "counts"
                        self.unit_source = "DICOM (0054,1001: CNTS)"
                    elif units_tag == "GML":
                        self.unit = "SUV"
                        self.unit_source = "DICOM (0054,1001: GML)"
                    else:
                        self.unit = "SUV" if units_tag == "" else units_tag
                        self.unit_source = f"DICOM ({modality})"
                    return
                elif modality == "RTDOSE":
                    self.unit = "Gy"
                    self.unit_source = "DICOM (RTDOSE)"
                    return
                elif modality == "MR":
                    self.unit = "a.u."
                    self.unit_source = "DICOM (MR)"
                    return
            except Exception:
                pass

        # 3. Fallback
        first_path = self.file_paths[0] if (getattr(self, "file_paths", None) and len(self.file_paths) > 0) else getattr(self, "name", "")
        base_name = os.path.basename(first_path).lower() if first_path else ""
        # A dose rate (dose_rate.mhd, OpenGATE *_dose_rate*) is not in Gy, and
        # its unit (Gy/s, Gy/h) is not known: left unset, the user chooses
        if "dose" in base_name and "rate" not in base_name:
            self.unit = "Gy"
            self.unit_source = "Inferred (Filename)"
            return

        self.unit = None
        self.unit_source = "Unknown"

    def update_mtime_tracker(self):
        self.last_mtimes = {}
        if self.file_paths:
            for p in self.file_paths:
                try:
                    if os.path.exists(p):
                        self.last_mtimes[p] = os.path.getmtime(p)
                except Exception:
                    pass
        self.last_mtime = self._get_latest_mtime()

    def _get_latest_mtime(self):
        max_mtime = 0.0
        if not self.file_paths:
            return 0.0
        for p in self.file_paths:
            try:
                if os.path.exists(p):
                    mtime = os.path.getmtime(p)
                    if mtime > max_mtime:
                        max_mtime = mtime
            except Exception:
                pass
        return max_mtime

    def is_outdated(self):
        now = time.time()
        # Throttled test (every 5 seconds) to guarantee 0 GUI lag.
        if now - self._last_check_time > 5.0:
            self._last_check_time = now
            if not hasattr(self, "last_mtimes") or not self.last_mtimes:
                self.update_mtime_tracker()
            any_updated = False
            for p in self.file_paths:
                try:
                    if os.path.exists(p):
                        curr_mtime = os.path.getmtime(p)
                        prev_mtime = self.last_mtimes.get(p, 0.0)
                        if self.last_mtime == 0.0 or curr_mtime > prev_mtime:
                            any_updated = True
                except Exception:
                    pass
            if any_updated:
                self._is_outdated = True
        return self._is_outdated

    def get_physical_aspect_ratio(self, orientation):
        dx, dy, dz = self.spacing
        if orientation == ViewMode.AXIAL:
            return dx, dy
        elif orientation == ViewMode.SAGITTAL:
            return dy, dz
        else:
            return dx, dz

    def voxel_coord_to_physic_coord(self, voxel):
        return self.origin + self.matrix @ (voxel * self.spacing)

    def physic_coord_to_voxel_coord(self, phys):
        return (self.inverse_matrix @ (phys - self.origin)) / self.spacing

    @property
    def is_dvf(self):
        """Displacement vector field: a vector image (is_vector) of 3 float
        components, held as a 4D image of 3 frames like any vector image."""
        return (
            getattr(self, "is_vector", False)
            and getattr(self, "num_timepoints", 1) == 3
            and not is_rgb_pixel(3, getattr(self, "pixel_type", ""))
        )

    def can_toggle_vector(self):
        """is_vector can be toggled for an image displayed as a 4D scalar image:
        its frames are then saved as the components of a vector image."""
        img = getattr(self, "sitk_image", None)
        return (
            img is not None
            and img.GetDimension() == 4
            and img.GetNumberOfComponentsPerPixel() == 1
        )

    def toggle_vector(self):
        """Toggle is_vector, the dimension of the saved image following: a
        vector image has one dimension less (its frames are its components).
        Returns False if it cannot be toggled. The data does not change."""
        if not self.can_toggle_vector():
            return False
        dimension = getattr(self, "dimension", None) or 4
        if getattr(self, "is_vector", False):
            self.is_vector = False
            self.dimension = dimension + 1
        else:
            self.is_vector = True
            self.dimension = dimension - 1
        return True

    def reload(self):
        import SimpleITK as sitk

        if not getattr(self, "file_paths", None):
            raise RuntimeError(
                f"Cannot reload {self.name}: image was generated in memory and has no file on disk."
            )

        load_kwargs = getattr(self, "_load_kwargs", {})
        try:
            new_sitk = self.read_image_from_disk(self.file_paths)
            dimension = new_sitk.GetDimension()
            new_sitk = pad_2d_to_3d(new_sitk)
            straight_sitk = straighten_image(
                new_sitk,
                os.path.basename(self.file_paths[0]),
                is_label_map=load_kwargs.get("is_roi", False),
            )
            new_sitk = vector_image_to_4d(straight_sitk)
        except Exception as e:
            logger.warning(f"Failed to reload {self.name}. Error: {e}")
            raise e

        # Caches computed from the old data (also dropped by the data setter)
        for cache in self._DATA_CACHES:
            self.__dict__.pop(cache, None)

        new_shape = new_sitk.GetSize()
        current_shape = self.sitk_image.GetSize() if self.sitk_image else None

        if current_shape and new_shape == current_shape:
            # Create the new view FIRST, then swap atomically
            new_data = sitk.GetArrayViewFromImage(new_sitk)

            # Keep a temporary reference to prevent instantaneous C++ free
            old_sitk = self.sitk_image

            self.sitk_image = new_sitk
            self.is_vector = new_sitk is not straight_sitk
            self.dimension = dimension
            self.data = new_data
            is_rgb = self.sitk_image.GetNumberOfComponentsPerPixel() > 1
            if is_rgb:
                if self.data.ndim == 4:
                    self.data_4d = self.data[np.newaxis, ...]
                else:
                    self.data_4d = self.data
            else:
                if self.data.ndim == 3:
                    self.data_4d = self.data[np.newaxis, ...]
                else:
                    self.data_4d = self.data
            self.read_image_metadata()

            self.update_mtime_tracker()
            self._is_outdated = False

            # old_sitk safely drops out of scope here
            return False
        else:
            self.__init__(self.path, **load_kwargs)
            return True

import itertools
import numpy as np
import logging

logger = logging.getLogger(__name__)


def extract_orientation_strings(raw_img):
    """Extracts the original matrix and formats it for the GUI. Handles 3D and 4D."""
    raw_dir = raw_img.GetDirection()

    # Safely extract the 3x3 spatial component regardless of 3D (9) or 4D (16)
    if len(raw_dir) == 16:
        m = np.array(raw_dir)
        orig_mat = np.array(
            [[m[0], m[1], m[2]], [m[4], m[5], m[6]], [m[8], m[9], m[10]]]
        )
    elif len(raw_dir) == 9:
        orig_mat = np.array(raw_dir).reshape(3, 3)
    else:
        orig_mat = np.eye(3)

    # 1. Generate the exact 3x3 tooltip string
    tooltip_str = (
        f"{orig_mat[0,0]:.6g}  {orig_mat[0,1]:.6g}  {orig_mat[0,2]:.6g}\n"
        f"{orig_mat[1,0]:.6g}  {orig_mat[1,1]:.6g}  {orig_mat[1,2]:.6g}\n"
        f"{orig_mat[2,0]:.6g}  {orig_mat[2,1]:.6g}  {orig_mat[2,2]:.6g}"
    )

    # 2. Generate the compact sidebar string
    if np.allclose(orig_mat, np.eye(3), atol=1e-4):
        display_str = "ID"
    elif np.allclose(np.abs(orig_mat).sum(axis=0), 1.0, atol=1e-4) and np.allclose(
        np.abs(orig_mat).sum(axis=1), 1.0, atol=1e-4
    ):

        def fmt_val(v):
            return "1" if v > 0.5 else "-1" if v < -0.5 else "0"

        rows = [" ".join(fmt_val(x) for x in row) for row in orig_mat]
        display_str = " ; ".join(rows)
    else:
        display_str = "Oblique"

    return display_str, tooltip_str


def is_rgb_pixel(num_components, pixel_type):
    """True for RGB(A) pixels: 3 or 4 integer components."""
    pixel_type = pixel_type.lower()
    return (
        num_components in (3, 4)
        and "float" not in pixel_type
        and "double" not in pixel_type
    )


def pad_2d_to_3d(img):
    """2D image as a 3D image with one slice (vvv displays 3D images)."""
    import SimpleITK as sitk

    if img.GetDimension() == 2:
        return sitk.JoinSeries([img])
    return img


def image_to_save(img, dimension=None, is_vector=False):
    """Image as displayed back to the image to save: components of a vector
    image shown as 4D composed back, then, if the image has one dimension more
    than `dimension`, its single slice (3rd axis) removed, e.g. a 2D image
    displayed as 3D, or a 2D vector image saved as a 3D image (its components
    as slices) after is_vector was toggled off."""
    import SimpleITK as sitk

    if is_vector:
        img = image_4d_to_vector(img)
    if (
        dimension is not None
        and img.GetDimension() == dimension + 1
        and img.GetSize()[2] == 1
    ):
        size = list(img.GetSize())
        size[2] = 0  # Extract collapses the 3rd axis
        img = sitk.Extract(img, size, [0] * img.GetDimension())
    return img


def vector_image_to_4d(img):
    """Multi-component 3D image which is neither RGB(A) nor a DVF (3 float
    components) as a 4D scalar image, one component per frame (e.g. spectral
    images with one component per energy bin)."""
    import SimpleITK as sitk

    n = img.GetNumberOfComponentsPerPixel()
    pixel_type = img.GetPixelIDTypeAsString()
    if (
        n <= 1
        or img.GetDimension() != 3
        or is_rgb_pixel(n, pixel_type)
        or n == 3
    ):
        return img
    return sitk.JoinSeries([sitk.VectorIndexSelectionCast(img, i) for i in range(n)])


def image_4d_to_vector(img):
    """Inverse of vector_image_to_4d: 4D scalar image as a 3D vector image,
    one component per frame."""
    import SimpleITK as sitk

    if img.GetDimension() != 4 or img.GetNumberOfComponentsPerPixel() != 1:
        return img
    size = list(img.GetSize())
    n = size[3]
    size[3] = 0  # Extract collapses the 4th dimension
    frames = [sitk.Extract(img, size, [0, 0, 0, t]) for t in range(n)]
    return sitk.Compose(frames)


def _is_signed_permutation(m, atol=1e-4):
    """True if the direction matrix only flips and/or swaps axes (entries 0 or ±1)."""
    p = np.round(m)
    return (
        np.allclose(m, p, atol=atol)
        and np.all(np.abs(p).sum(axis=0) == 1)
        and np.all(np.abs(p).sum(axis=1) == 1)
    )


def straighten_image(img, filename="image", is_label_map=False):
    """
    Intercepts oblique/rotated images and warps them into a perfectly
    straight bounding box aligned with the physical axes.
    """
    import SimpleITK as sitk
    dim = img.GetDimension()

    if dim == 4:
        return img

    identity_dir = np.eye(dim).flatten()
    current_dir = np.array(img.GetDirection())

    # If the image is already perfectly aligned, do nothing.
    if np.allclose(current_dir, identity_dir, atol=1e-4):
        return img

    # Axis flips/permutations only (e.g. RAS NIfTI, sagittal acquisitions):
    # reorder the voxels exactly instead of resampling.
    if dim == 3 and _is_signed_permutation(current_dir.reshape(3, 3)):
        out = sitk.DICOMOrient(img, "LPS")
        if np.allclose(out.GetDirection(), identity_dir, atol=1e-4):
            out.SetDirection(identity_dir.tolist())
            return out

    logger.warning(
        f"Oblique orientation detected in {filename}. Straightening to physical grid..."
    )
    return _resample_axis_aligned(img, is_label_map)


def _resample_axis_aligned(img, is_label_map=False):
    """Linearly resample img onto an identity-direction grid covering all its voxel centres.

    Each output (physical) axis takes the spacing of the index axis that maps
    mostly onto it, so a pure flip/permutation would give back the original grid.
    """
    import SimpleITK as sitk

    dim = img.GetDimension()
    identity_dir = np.eye(dim).flatten()

    # Bounding box of the voxel centres (last index is size - 1)
    size = img.GetSize()
    corners = list(itertools.product(*[(0, s - 1) for s in size]))
    phys_corners = np.array([img.TransformIndexToPhysicalPoint(c) for c in corners])
    min_phys = np.min(phys_corners, axis=0)
    max_phys = np.max(phys_corners, axis=0)

    m = np.array(img.GetDirection()).reshape(dim, dim)
    spacing = np.array(img.GetSpacing())[np.argmax(np.abs(m), axis=1)]
    new_size = np.ceil((max_phys - min_phys) / spacing - 1e-6).astype(int) + 1

    resampler = sitk.ResampleImageFilter()
    resampler.SetOutputDirection(identity_dir.tolist())
    resampler.SetOutputOrigin(min_phys.tolist())
    resampler.SetOutputSpacing(spacing.tolist())
    resampler.SetSize(new_size.tolist())
    if is_label_map:
        resampler.SetInterpolator(sitk.sitkNearestNeighbor)
    else:
        resampler.SetInterpolator(sitk.sitkLinear)

    try:
        bg_val = float(sitk.GetArrayViewFromImage(img).min())
    except Exception:
        bg_val = 0.0
    resampler.SetDefaultPixelValue(bg_val)

    return resampler.Execute(img)


def compute_colorscale_gradient(
    wl: float, ww: float, cmap_name: str, img_min: float, img_max: float
) -> list[float]:
    """Computes a 256-step RGBA gradient list for visualising a colormap colorscale

    under window/level settings. Values below lower bound are mapped to black,
    and values above upper bound are mapped to white.
    """
    from vvv.config import COLORMAPS

    cmap = COLORMAPS.get(cmap_name, COLORMAPS["Grayscale"])
    lower, upper = wl - ww / 2.0, wl + ww / 2.0
    x = np.linspace(img_min, img_max, 256, dtype=np.float32)
    t = np.clip((x - lower) / max(ww, 1e-10), 0.0, 1.0)
    idx = (t * 255).astype(np.int32)
    colors = cmap[idx].copy()
    colors[x < lower] = [0.0, 0.0, 0.0, 1.0]
    colors[x > upper] = [1.0, 1.0, 1.0, 1.0]
    return colors.flatten().tolist()


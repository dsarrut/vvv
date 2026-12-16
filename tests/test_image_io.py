import pytest
import numpy as np
import SimpleITK as sitk
from vvv.maths.image import VolumeData
from vvv.maths.geometry import SpatialEngine


@pytest.mark.parametrize("ext", [".nii", ".nii.gz", ".mha", ".mhd", ".nrrd"])
def test_load_standard_3d_formats(tmp_path, ext):
    """Test that all standard ITK 3D formats can be written and successfully loaded."""
    data = np.zeros((5, 10, 15), dtype=np.float32)
    data.fill(100.0)
    img = sitk.GetImageFromArray(data)
    img.SetSpacing((1.5, 1.5, 2.0))

    path = str(tmp_path / f"test_3d{ext}")
    sitk.WriteImage(img, path)

    vol = VolumeData(path)
    assert vol.shape3d == (5, 10, 15)
    assert np.allclose(vol.spacing, (1.5, 1.5, 2.0))
    assert vol.data[2, 5, 7] == 100.0


@pytest.mark.parametrize("ext", [".png", ".jpg"])
def test_load_standard_2d_formats(tmp_path, ext):
    """Test that standard 2D formats are loaded and safely padded to 3D."""
    data = np.zeros((10, 15), dtype=np.uint8)
    data.fill(50)
    img = sitk.GetImageFromArray(data)
    img.SetSpacing((1.2, 1.2))

    path = str(tmp_path / f"test_2d{ext}")
    sitk.WriteImage(img, path)

    vol = VolumeData(path)
    # 2D images are dynamically padded to 3D with Z=1
    assert vol.shape3d == (1, 10, 15)
    assert vol.data[0, 5, 7] == 50


def test_load_custom_his_format(tmp_path):
    """Test the pure Python Heimann HIS (Elekta) parser with a mock binary payload."""
    import struct

    path = str(tmp_path / "test.his")
    width, height, frames = 15, 10, 3

    header = bytearray(68)
    header[0:4] = b"\x00\x70\x44\x00"
    struct.pack_into("<H", header, 10, 0)  # extra_header_size
    struct.pack_into("<H", header, 12, 0)  # ulx
    struct.pack_into("<H", header, 14, 0)  # uly
    struct.pack_into("<H", header, 16, height - 1)  # brx (Sets ITK dim_y)
    struct.pack_into("<H", header, 18, width - 1)  # bry (Sets ITK dim_x)
    struct.pack_into("<H", header, 20, frames)  # nrframes

    with open(path, "wb") as f:
        f.write(header)
        data = (np.ones((frames, height, width), dtype=np.uint16) * 42).astype("<u2")
        f.write(data.tobytes())

    vol = VolumeData(path)
    assert vol.shape3d == (3, 10, 15)
    assert vol.data[1, 5, 7] == 42


def test_load_custom_avs_xdr_format(tmp_path):
    """Test the fallback AVS Field / open-vv XDR pure Python parser with a mock binary payload."""
    path = str(tmp_path / "test.fld")
    dim1, dim2, dim3 = 15, 10, 5

    header = f"ndim=3\ndim1={dim1}\ndim2={dim2}\ndim3={dim3}\nfield=uniform\n\x0c\x0c"
    with open(path, "wb") as f:
        f.write(header.encode("ascii"))
        data = (np.ones((dim3, dim2, dim1), dtype=np.int16) * 84).astype(">i2")
        f.write(data.tobytes())
        coords = np.array([0, 1, 0, 1, 0, 1], dtype=np.float32).astype(">f4")
        f.write(coords.tobytes())

    # sitk.ReadImage will purposely fail on a .fld file, triggering our custom fallback!
    vol = VolumeData(path)
    assert vol.shape3d == (5, 10, 15)
    assert vol.data[2, 5, 7] == 84


def test_load_2d_rgb_rgba_images(tmp_path):
    """Test that 2D PNG and JPG images (RGB and RGBA) load safely into 3D spaces without dimension mismatch."""

    # 1. Create a 2D RGB image
    data_rgb = np.zeros((20, 30, 3), dtype=np.uint8)
    data_rgb[:, :, 0] = 255  # Red channel
    img_rgb = sitk.GetImageFromArray(data_rgb, isVector=True)

    png_path = str(tmp_path / "test_rgb.png")
    jpg_path = str(tmp_path / "test_rgb.jpg")

    sitk.WriteImage(img_rgb, png_path)
    sitk.WriteImage(img_rgb, jpg_path)

    # Test PNG (RGB)
    vol_png = VolumeData(png_path)
    assert vol_png.is_rgb is True
    assert vol_png.num_components == 3
    assert vol_png.shape3d == (1, 20, 30)
    assert vol_png.data.shape == (1, 20, 30, 3)

    # Test JPG (RGB)
    vol_jpg = VolumeData(jpg_path)
    assert vol_jpg.is_rgb is True
    assert vol_jpg.num_components == 3
    assert vol_jpg.shape3d == (1, 20, 30)
    assert vol_jpg.data.shape == (1, 20, 30, 3)

    # 2. Create a 2D RGBA image
    data_rgba = np.zeros((20, 30, 4), dtype=np.uint8)
    data_rgba[:, :, 3] = 255  # Alpha channel
    img_rgba = sitk.GetImageFromArray(data_rgba, isVector=True)

    rgba_path = str(tmp_path / "test_rgba.png")
    sitk.WriteImage(img_rgba, rgba_path)

    # Test PNG (RGBA)
    vol_rgba = VolumeData(rgba_path)
    assert vol_rgba.is_rgb is True
    assert vol_rgba.num_components == 4
    assert vol_rgba.shape3d == (1, 20, 30)
    assert vol_rgba.data.shape == (1, 20, 30, 4)

    # 3. Verify Spatial Engine Dimension Safety
    # This explicitly tests the fix for the vector dimension mismatch exception
    engine = SpatialEngine(vol_png)
    phys = engine.raw_voxel_to_phys([5.0, 5.0, 0.0])
    assert len(phys) == 3

    vox = engine.phys_to_raw_voxel(phys)
    assert len(vox) == 3


@pytest.mark.parametrize(
    "n, dtype", [(2, np.float32), (5, np.float32), (4, np.float32), (5, np.uint16)]
)
def test_load_vector_image_as_4d(tmp_path, n, dtype):
    """Multi-component images that are neither RGB(A) nor DVF open as 4D
    images, one component per frame."""
    data = np.zeros((4, 5, 6, n), dtype=dtype)
    for c in range(n):
        data[..., c] = 10 * c + 1
    data[1, 2, 3, :] = np.arange(n) + 100
    img = sitk.GetImageFromArray(data, isVector=True)
    img.SetSpacing((1.5, 2.0, 2.5))
    img.SetOrigin((-1.0, 2.0, 3.0))
    path = str(tmp_path / "vector.mha")
    sitk.WriteImage(img, path)

    for vol in (VolumeData(path), VolumeData(path)):
        assert vol.is_rgb is False
        assert vol.is_dvf is False
        assert vol.num_components == 1
        assert vol.num_timepoints == n
        assert vol.shape3d == (4, 5, 6)
        assert vol.data.shape == (n, 4, 5, 6)
        assert np.allclose(vol.spacing, (1.5, 2.0, 2.5))
        assert np.allclose(vol.origin, (-1.0, 2.0, 3.0))
        for c in range(n):
            assert vol.data[c, 0, 0, 0] == 10 * c + 1
            assert vol.data[c, 1, 2, 3] == c + 100

    # Reload keeps the 4D layout
    vol.reload()
    assert vol.data.shape == (n, 4, 5, 6)
    assert vol.num_timepoints == n


def _write_vector_image(path, n=5):
    data = np.random.default_rng(0).random((4, 5, 6, n)).astype(np.float32)
    img = sitk.GetImageFromArray(data, isVector=True)
    img.SetSpacing((1.5, 2.0, 2.5))
    img.SetOrigin((-1.0, 2.0, 3.0))
    sitk.WriteImage(img, path)
    return data


def test_vector_image_is_flagged(tmp_path):
    """A vector image opened as 4D is flagged is_vector, a real 4D image is not."""
    vec_path = str(tmp_path / "vector.mha")
    _write_vector_image(vec_path)
    vol = VolumeData(vec_path)
    assert vol.is_vector is True
    vol.reload()
    assert vol.is_vector is True

    scalar_4d = sitk.JoinSeries([sitk.Image([6, 5, 4], sitk.sitkFloat32)] * 5)
    path_4d = str(tmp_path / "4d.mha")
    sitk.WriteImage(scalar_4d, path_4d)
    assert VolumeData(path_4d).is_vector is False


@pytest.mark.parametrize("use_async", [False, True])
def test_save_vector_image_as_vector(tmp_path, use_async):
    """Saving an image opened from a vector image writes a vector image back."""
    import time
    from vvv.core.controller import Controller

    c = Controller()
    c.use_history = False
    c.save_settings = lambda: None
    in_path = str(tmp_path / "vector.mha")
    data = _write_vector_image(in_path)
    vs_id = c.file.load_image(in_path)

    out_path = str(tmp_path / "saved.mha")
    if use_async:
        c.save_image_async(vs_id, out_path)
        deadline = time.time() + 10
        while not c._main_commits and time.time() < deadline:
            time.sleep(0.005)
        c.run_main_thread_commits()
    else:
        c.save_image(vs_id, out_path)

    saved = sitk.ReadImage(out_path)
    assert saved.GetDimension() == 3
    assert saved.GetNumberOfComponentsPerPixel() == 5
    assert np.allclose(saved.GetSpacing(), (1.5, 2.0, 2.5))
    assert np.allclose(saved.GetOrigin(), (-1.0, 2.0, 3.0))
    assert np.array_equal(sitk.GetArrayFromImage(saved), data)


def test_dimension_is_recorded(tmp_path):
    """VolumeData.dimension is the dimension of the image as read."""
    p2 = str(tmp_path / "2d.mha")
    sitk.WriteImage(sitk.Image([6, 5], sitk.sitkFloat32), p2)
    p3 = str(tmp_path / "3d.mha")
    sitk.WriteImage(sitk.Image([6, 5, 1], sitk.sitkFloat32), p3)
    p4 = str(tmp_path / "4d.mha")
    sitk.WriteImage(sitk.JoinSeries([sitk.Image([6, 5, 4], sitk.sitkFloat32)] * 2), p4)
    pv = str(tmp_path / "vector.mha")
    _write_vector_image(pv)
    for path, dimension in ((p2, 2), (p3, 3), (p4, 4), (pv, 3)):
        vol = VolumeData(path)
        assert vol.dimension == dimension
        vol.reload()
        assert vol.dimension == dimension
    # A 2D image and a 3D image with one slice are displayed the same way
    assert VolumeData(p2).shape3d == VolumeData(p3).shape3d == (1, 5, 6)


@pytest.mark.parametrize(
    "size, components, ext",
    [
        ([6, 5], 1, "mha"),
        ([6, 5, 1], 1, "mha"),
        ([6, 5, 4], 1, "nii"),
        ([6, 5], 5, "mha"),
        ([6, 5], 1, "tif"),
    ],
)
def test_save_keeps_dimension(tmp_path, size, components, ext):
    """Images are saved with the dimension and components they were read with."""
    from vvv.core.controller import Controller

    c = Controller()
    c.use_history = False
    c.save_settings = lambda: None
    shape = tuple(reversed(size)) + ((components,) if components > 1 else ())
    data = np.random.default_rng(0).random(shape).astype(np.float32)
    img = sitk.GetImageFromArray(data, isVector=components > 1)
    in_path = str(tmp_path / f"in.{ext}")
    sitk.WriteImage(img, in_path)
    vs_id = c.file.load_image(in_path)

    out_path = str(tmp_path / f"out.{ext}")
    c.save_image(vs_id, out_path)
    saved = sitk.ReadImage(out_path)
    assert list(saved.GetSize()) == size
    assert saved.GetNumberOfComponentsPerPixel() == components
    assert np.array_equal(sitk.GetArrayFromImage(saved), data)


def test_toggle_vector(tmp_path):
    """Toggling is_vector changes the dimension of the saved image by one."""
    pv = str(tmp_path / "vector.mha")
    _write_vector_image(pv)
    vol = VolumeData(pv)
    assert (vol.is_vector, vol.dimension) == (True, 3)
    assert vol.toggle_vector() is True
    assert (vol.is_vector, vol.dimension) == (False, 4)
    assert vol.toggle_vector() is True
    assert (vol.is_vector, vol.dimension) == (True, 3)

    # Not for a 3D scalar image
    p3 = str(tmp_path / "3d.mha")
    sitk.WriteImage(sitk.Image([6, 5, 4], sitk.sitkFloat32), p3)
    vol = VolumeData(p3)
    assert vol.can_toggle_vector() is False
    assert vol.toggle_vector() is False
    assert vol.is_vector is False


def _write_dvf(path, shape=(4, 5, 6)):
    data = np.random.default_rng(0).random(shape + (3,)).astype(np.float32)
    sitk.WriteImage(sitk.GetImageFromArray(data, isVector=True), path)
    return data


def test_toggle_dvf(tmp_path):
    """A DVF toggles to a 4D image of 3 frames, which is not a DVF, and back.
    The data does not change."""
    pdvf = str(tmp_path / "dvf.mha")
    data = _write_dvf(pdvf)
    vol = VolumeData(pdvf)
    assert (vol.is_dvf, vol.is_vector, vol.dimension) == (True, True, 3)
    assert vol.toggle_vector() is True
    assert (vol.is_dvf, vol.is_vector, vol.dimension) == (False, False, 4)
    assert np.array_equal(vol.data, np.moveaxis(data, -1, 0))
    assert vol.toggle_vector() is True
    assert (vol.is_dvf, vol.is_vector, vol.dimension) == (True, True, 3)


def test_4d_image_of_3_frames_toggled_to_dvf(tmp_path):
    """A 4D image of 3 float frames toggled to a vector image is a DVF; of 3
    integer frames, it is not (it would be an RGB image)."""
    for pixel, is_dvf in ((sitk.sitkFloat32, True), (sitk.sitkInt16, False)):
        p4 = str(tmp_path / "4d.mha")
        sitk.WriteImage(sitk.JoinSeries([sitk.Image([6, 5, 4], pixel)] * 3), p4)
        vol = VolumeData(p4)
        assert vol.is_dvf is False
        assert vol.toggle_vector() is True
        assert (vol.is_vector, vol.dimension, vol.is_dvf) == (True, 3, is_dvf)


def _controller_with(path):
    from vvv.core.controller import Controller

    c = Controller()
    c.use_history = False
    c.save_settings = lambda: None
    return c, c.file.load_image(path)


def test_save_dvf_and_toggled_dvf(tmp_path):
    """A DVF is saved as a vector image of 3 components; toggled, as a 4D
    image. Toggled back, its DVF settings are computed from the data."""
    pdvf = str(tmp_path / "dvf.mha")
    data = _write_dvf(pdvf)
    c, vs_id = _controller_with(pdvf)
    vs = c.view_states[vs_id]

    out = str(tmp_path / "out.mha")
    c.save_image(vs_id, out)
    saved = sitk.ReadImage(out)
    assert (saved.GetDimension(), saved.GetNumberOfComponentsPerPixel()) == (3, 3)
    assert np.array_equal(sitk.GetArrayFromImage(saved), data)

    vs.dvf.display_mode = "Vector Field"
    assert c.toggle_vector(vs_id) is True
    assert c.volumes[vs_id].is_dvf is False
    c.save_image(vs_id, out)
    saved = sitk.ReadImage(out)
    assert (saved.GetDimension(), saved.GetNumberOfComponentsPerPixel()) == (4, 1)
    assert np.array_equal(sitk.GetArrayFromImage(saved), np.moveaxis(data, -1, 0))

    assert c.toggle_vector(vs_id) is True
    assert c.volumes[vs_id].is_dvf is True
    assert vs.dvf.display_mode == "4D"  # New DVF settings
    expected_mag = np.max(np.linalg.norm(data[::2, ::2, ::2], axis=-1))
    assert np.isclose(vs.dvf.vector_color_max_mag, max(0.1, expected_mag))


def _save(tmp_path, in_path, toggle, out_name="out.mha"):
    from vvv.core.controller import Controller

    c = Controller()
    c.use_history = False
    c.save_settings = lambda: None
    vs_id = c.file.load_image(in_path)
    if toggle:
        assert c.volumes[vs_id].toggle_vector()
    out_path = str(tmp_path / out_name)
    c.save_image(vs_id, out_path)
    return sitk.ReadImage(out_path)


def test_save_toggled_vector_image_as_4d(tmp_path):
    """A vector image with is_vector toggled off is saved as a 4D image."""
    pv = str(tmp_path / "vector.mha")
    data = _write_vector_image(pv)  # (z, y, x, c)
    saved = _save(tmp_path, pv, toggle=True)
    assert saved.GetDimension() == 4
    assert saved.GetNumberOfComponentsPerPixel() == 1
    assert saved.GetSize() == (6, 5, 4, 5)
    assert np.array_equal(sitk.GetArrayFromImage(saved), np.moveaxis(data, -1, 0))


def test_save_toggled_2d_vector_image_as_3d(tmp_path):
    """A 2D vector image with is_vector toggled off is saved as a 3D image,
    one slice per component."""
    data = np.random.default_rng(0).random((5, 6, 4)).astype(np.float32)
    pv = str(tmp_path / "vector2d.mha")
    sitk.WriteImage(sitk.GetImageFromArray(data, isVector=True), pv)
    saved = _save(tmp_path, pv, toggle=True)
    assert saved.GetDimension() == 3
    assert saved.GetNumberOfComponentsPerPixel() == 1
    assert saved.GetSize() == (6, 5, 4)
    assert np.array_equal(sitk.GetArrayFromImage(saved), np.moveaxis(data, -1, 0))


def test_save_toggled_4d_image_as_vector(tmp_path):
    """A 4D image with is_vector toggled on is saved as a 3D vector image."""
    frames = [
        sitk.GetImageFromArray(np.full((4, 5, 6), t, dtype=np.float32))
        for t in range(3)
    ]
    p4 = str(tmp_path / "4d.mha")
    sitk.WriteImage(sitk.JoinSeries(frames), p4)
    saved = _save(tmp_path, p4, toggle=True)
    assert saved.GetDimension() == 3
    assert saved.GetNumberOfComponentsPerPixel() == 3
    assert saved.GetSize() == (6, 5, 4)
    assert list(saved[0, 0, 0]) == [0.0, 1.0, 2.0]


def test_load_3_float_components_stays_dvf(tmp_path):
    """3 float components remain a DVF, held as a 4D vector image like the
    other vector images."""
    data = np.zeros((4, 5, 6, 3), dtype=np.float32)
    path = str(tmp_path / "dvf.mha")
    sitk.WriteImage(sitk.GetImageFromArray(data, isVector=True), path)
    vol = VolumeData(path)
    assert vol.is_dvf is True
    assert (vol.is_vector, vol.dimension) == (True, 3)
    assert vol.num_components == 1
    assert vol.data.shape == (3, 4, 5, 6)


def test_load_workspace_relative_path_resolution(tmp_path):
    """Test that workspaces successfully resolve relative paths when absolute paths do not exist."""
    import os
    import json
    from unittest.mock import MagicMock
    from vvv.ui.ui_sequences import load_workspace_sequence

    # 1. Create a dummy image at a relative subpath
    img_dir = tmp_path / "a" / "b" / "c"
    img_dir.mkdir(parents=True, exist_ok=True)
    img_path = img_dir / "titi.mha"

    # Create simple dummy image file
    img = sitk.GetImageFromArray(np.zeros((3, 3, 3), dtype=np.uint8))
    sitk.WriteImage(img, str(img_path))

    # 2. Write a workspace JSON file pointing to a non-existent absolute path
    # originally saved at /home/dsarrut/a/b/toto.vvw
    # with image path /home/dsarrut/a/b/c/titi.mha
    ws_data = {
        "version": 1.0,
        "workspace_path": "/home/dsarrut/a/b/toto.vvw",
        "viewers": {},
        "images": {
            "img_1": {
                "path": "/home/dsarrut/a/b/c/titi.mha",
                "display": {},
                "camera": {},
                "extraction": {},
                "dvf": {},
                "rois": [],
                "profiles": [],
            }
        },
    }

    ws_path = tmp_path / "a" / "b" / "toto.vvw"
    with open(ws_path, "w") as f:
        json.dump(ws_data, f)

    # 3. Call load_workspace_sequence and verify it loads the resolved path
    gui = MagicMock()
    controller = MagicMock()
    # Mock image registration to return a dummy volume ID
    controller.file.register_image.return_value = "img_1_loaded"
    controller.volumes = {"img_1_loaded": MagicMock()}
    controller.view_states = MagicMock()

    # Load generator
    generator = load_workspace_sequence(gui, controller, str(ws_path))
    list(generator)  # Consume the generator

    # Check that it read the image from the resolved local path!
    expected_local_path = str(img_path)
    controller.file.read_image.assert_called_once_with(
        expected_local_path, ignore_history=True
    )


def test_workspace_paths_relative_to_workspace_file(tmp_path, monkeypatch):
    """Saved image paths are relative to the workspace file and are resolved
    against the workspace file, not the current directory, on load."""
    import os
    import json
    from unittest.mock import MagicMock
    from vvv.core.file_manager import FileManager
    from vvv.ui.ui_sequences import load_workspace_sequence

    img_dir = tmp_path / "data" / "images"
    img_dir.mkdir(parents=True)
    img_path = img_dir / "ct.mha"
    sitk.WriteImage(
        sitk.GetImageFromArray(np.zeros((3, 3, 3), dtype=np.uint8)), str(img_path)
    )
    ws_dir = tmp_path / "data" / "ws"
    ws_dir.mkdir()
    ws_path = ws_dir / "test.vvw"

    # Save: the image path is relative to the workspace file
    controller = MagicMock()
    controller.viewers = {}
    controller.gui = None
    vs = MagicMock()
    vs.display.overlay.image_id = None
    vs.rois = {}
    vs.profiles = {}
    controller.view_states = {"img_1": vs}
    vol = MagicMock()
    vol.is_overlay_only = False
    vol.file_paths = [str(img_path)]
    controller.volumes = {"img_1": vol}
    saved_ws = {}
    monkeypatch.setattr(
        "vvv.core.file_manager.write_json_atomic",
        lambda path, data: saved_ws.update(data),
    )
    # The workspace location is stored with ~ for the home folder
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # used by expanduser on Windows
    FileManager(controller).save_workspace(str(ws_path))
    assert saved_ws["workspace_path"] == os.path.join("~", "data", "ws", "test.vvw")
    assert saved_ws["images"]["img_1"]["path"] == os.path.join(
        "..", "images", "ct.mha"
    )

    # Load from another current directory, with the workspace and the images
    # moved together
    moved = tmp_path / "moved"
    (tmp_path / "data").rename(moved)
    moved_ws_path = moved / "ws" / "test.vvw"
    ws_data = {
        "version": 1.0,
        "workspace_path": saved_ws["workspace_path"],
        "viewers": {},
        "images": {
            "img_1": {
                "path": saved_ws["images"]["img_1"]["path"],
                "display": {},
                "camera": {},
                "extraction": {},
                "dvf": {},
                "rois": [],
                "profiles": [],
            }
        },
    }
    with open(moved_ws_path, "w") as f:
        json.dump(ws_data, f)
    monkeypatch.chdir(tmp_path)

    controller = MagicMock()
    controller.file.register_image.return_value = "img_1_loaded"
    controller.volumes = {"img_1_loaded": MagicMock()}
    controller.view_states = MagicMock()
    list(load_workspace_sequence(MagicMock(), controller, str(moved_ws_path)))
    controller.file.read_image.assert_called_once_with(
        str(moved / "images" / "ct.mha"), ignore_history=True
    )


def test_load_workspace_roi_json_filtering(tmp_path):
    """Test that ROI paths containing a .json file are filtered when loaded by SimpleITK."""
    import os
    import json
    from unittest.mock import MagicMock
    from vvv.ui.ui_sequences import load_workspace_sequence

    # 1. Create a dummy image at a relative subpath
    img_dir = tmp_path / "a" / "b" / "c"
    img_dir.mkdir(parents=True, exist_ok=True)
    img_path = img_dir / "titi.mha"

    # Create simple dummy image file
    img = sitk.GetImageFromArray(np.zeros((3, 3, 3), dtype=np.uint8))
    sitk.WriteImage(img, str(img_path))

    # Create dummy label map files
    labels_nii = img_dir / "labels.nii.gz"
    sitk.WriteImage(img, str(labels_nii))
    labels_json = img_dir / "labels.json"
    with open(labels_json, "w") as f:
        json.dump({"test": 123}, f)

    ws_data = {
        "version": 1.0,
        "workspace_path": "/home/dsarrut/a/b/toto.vvw",
        "viewers": {},
        "images": {
            "img_1": {
                "path": "/home/dsarrut/a/b/c/titi.mha",
                "display": {},
                "camera": {},
                "extraction": {},
                "dvf": {},
                "rois": [
                    {
                        "path": [
                            "/home/dsarrut/a/b/c/labels.nii.gz",
                            "/home/dsarrut/a/b/c/labels.json",
                        ],
                        "state": {
                            "volume_id": "1",
                            "name": "Tumor",
                            "color": [255, 0, 0],
                            "opacity": 0.5,
                            "visible": True,
                            "is_contour": False,
                            "source_mode": "Target FG (val)",
                            "source_val": 1.0,
                            "source_type": "Label Map",
                        },
                    }
                ],
                "profiles": [],
            }
        },
    }

    ws_path = tmp_path / "a" / "b" / "toto.vvw"
    with open(ws_path, "w") as f:
        json.dump(ws_data, f)

    # 3. Call load_workspace_sequence and verify it loads the resolved path
    gui = MagicMock()
    controller = MagicMock()
    controller.file.register_image.return_value = "img_1_loaded"
    controller.volumes = {"img_1_loaded": MagicMock()}
    controller.view_states = MagicMock()

    # Consume the generator
    generator = load_workspace_sequence(gui, controller, str(ws_path))
    list(generator)

    # Check that the ROI load did not trigger a DICOM or file load failure warning
    controller.roi.extract_label_from_image.assert_called_once()


def test_load_workspace_paths_with_json_and_tildes(tmp_path, monkeypatch):
    """
    Test loading workspace with relative, absolute and ~ paths.
    Verifies that:
      - Tilde `~` paths are correctly expanded and resolved.
      - A sidecar JSON file that does not exist on disk is resolved relative to the resolved image.
      - The resolved paths (including the non-existent JSON) are correctly saved back into the loaded volume's file_paths.
    """
    import os
    import json
    from unittest.mock import MagicMock
    from vvv.ui.ui_sequences import load_workspace_sequence

    # 1. Create a dummy image at local_dir
    local_dir = tmp_path / "local_workspace"
    local_dir.mkdir(parents=True, exist_ok=True)
    img_path = local_dir / "base.mha"

    # Create simple dummy image file
    img = sitk.GetImageFromArray(np.zeros((3, 3, 3), dtype=np.uint8))
    sitk.WriteImage(img, str(img_path))

    # Create dummy label map file
    labels_nii = local_dir / "labels.nii.gz"
    sitk.WriteImage(img, str(labels_nii))
    # Note: we do NOT create the labels.json file on disk!

    # 2. Mock os.path.expanduser to redirect a dummy home directory `~/my_home` to our temp path
    original_expanduser = os.path.expanduser

    def mock_expanduser(path):
        if path.startswith("~/my_home"):
            return path.replace("~/my_home", str(tmp_path / "mocked_home"))
        return original_expanduser(path)

    monkeypatch.setattr(os.path, "expanduser", mock_expanduser)

    # Set up the mocked home directory path where the workspace originally expected them
    mocked_home_dir = tmp_path / "mocked_home" / "project"
    mocked_home_dir.mkdir(parents=True, exist_ok=True)

    ws_data = {
        "version": 1.0,
        "workspace_path": "~/my_home/project/workspace.vvw",
        "viewers": {},
        "images": {
            "img_1": {
                "path": "~/my_home/project/base.mha",
                "display": {},
                "camera": {},
                "extraction": {},
                "dvf": {},
                "rois": [
                    {
                        "path": [
                            "~/my_home/project/labels.nii.gz",
                            "~/my_home/project/labels.json",
                        ],
                        "state": {
                            "volume_id": "roi_1",
                            "name": "Tumor",
                            "color": [255, 0, 0],
                            "opacity": 0.5,
                            "visible": True,
                            "is_contour": False,
                            "source_mode": "Target FG (val)",
                            "source_val": 1.0,
                            "source_type": "Label Map",
                        },
                    }
                ],
                "profiles": [],
            }
        },
    }

    # Write workspace JSON to the local directory (simulating that the workspace was moved to a new environment)
    ws_path = local_dir / "workspace.vvw"
    with open(ws_path, "w") as f:
        json.dump(ws_data, f)

    # 3. Setup GUI and Controller Mocks
    gui = MagicMock()
    controller = MagicMock()
    controller.file.register_image.return_value = "img_1_loaded"

    loaded_roi_vol = MagicMock()
    # Simulate the initial file_paths set by the loader (which will lack the JSON because it doesn't exist on disk)
    loaded_roi_vol.file_paths = [str(labels_nii)]
    controller.volumes = {"img_1_loaded": MagicMock(), "roi_1_loaded": loaded_roi_vol}

    controller.view_states = MagicMock()

    # Mock ROI creation: computed in the loader thread (pending ROI holding
    # our loaded_roi_vol), then registered on the main thread
    controller.roi.extract_label_from_image.return_value = {"vol": loaded_roi_vol}
    controller.roi.register_roi.return_value = "roi_1_loaded"

    # Consume the generator
    generator = load_workspace_sequence(gui, controller, str(ws_path))
    list(generator)

    # Verify that extract_label_from_image was called
    controller.roi.extract_label_from_image.assert_called_once()

    # Verify that the loaded ROI's file_paths was updated to the resolved paths,
    # including the resolved path of the non-existent JSON file!
    expected_image_resolved = str(labels_nii)
    expected_json_resolved = str(local_dir / "labels.json")

    assert loaded_roi_vol.file_paths == [
        expected_image_resolved,
        expected_json_resolved,
    ]


def test_load_dicom_directory(tmp_path):
    """Test that a directory containing a DICOM series is correctly scanned and loaded as a series."""
    dicom_dir = tmp_path / "my_dicom_series"
    dicom_dir.mkdir()

    # Write a dummy DICOM image inside the folder
    data = np.zeros((3, 5, 5), dtype=np.int16)
    img = sitk.GetImageFromArray(data)
    img.SetSpacing((1.0, 1.0, 1.0))

    # To make it a valid series, write a few slices
    writer = sitk.ImageFileWriter()
    writer.KeepOriginalImageUIDOn()

    for i in range(3):
        slice_img = img[:, :, i]
        slice_img.SetMetaData("0020|000D", "1.2.3.4.5.6.7.8.9")  # Study Instance UID
        slice_img.SetMetaData("0020|000E", "1.2.3.4.5.6.7.8.9.1")  # Series Instance UID
        slice_img.SetMetaData("0020|0013", str(i))  # Instance Number
        writer.SetFileName(str(dicom_dir / f"slice_{i}.dcm"))
        writer.Execute(slice_img)

    # Load the directory directly
    vol = VolumeData(str(dicom_dir))

    assert vol.shape3d == (3, 5, 5)
    assert vol.name == "my_dicom_series"
    assert len(vol.file_paths) == 3


def test_save_workspace_label_maps_grouping(tmp_path):
    """Test that saving a workspace groups multi-label ROIs into a single label_maps entry."""
    import json
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.core.view_state import ViewState
    from vvv.core.roi_manager import ROIState
    from vvv.maths.image import VolumeData

    # Create dummy base image
    base_file = str(tmp_path / "base.nii.gz")
    base_img = sitk.GetImageFromArray(np.zeros((5, 5, 5), dtype=np.uint8))
    sitk.WriteImage(base_img, base_file)
    base_vol = VolumeData(base_file)

    # Create dummy label map volume
    labels_file = str(tmp_path / "labels.nii.gz")
    sitk.WriteImage(base_img, labels_file)

    roi_vol_1 = VolumeData(labels_file)
    roi_vol_1.file_paths = [labels_file]
    roi_vol_2 = VolumeData(labels_file)
    roi_vol_2.file_paths = [labels_file]

    controller = Controller()
    controller.volumes["1"] = base_vol
    controller.volumes["2"] = roi_vol_1
    controller.volumes["3"] = roi_vol_2

    vs = ViewState(base_vol)
    roi_state_1 = ROIState(
        "2",
        "Organ_1",
        [255, 0, 0],
        source_mode="Target FG (val)",
        source_val=1.0,
        source_type="Label Map",
    )
    roi_state_1.opacity = 0.8
    roi_state_1.visible = False

    roi_state_2 = ROIState(
        "3",
        "Organ_2",
        [0, 255, 0],
        source_mode="Target FG (val)",
        source_val=2.0,
        source_type="Label Map",
    )
    roi_state_2.opacity = 0.4
    roi_state_2.visible = True

    vs.rois["2"] = roi_state_1
    vs.rois["3"] = roi_state_2
    controller.view_states["1"] = vs

    ws_file = str(tmp_path / "saved_ws.vvw")
    controller.file.save_workspace(ws_file)

    with open(ws_file, "r") as f:
        saved_ws = json.load(f)

    img_1 = saved_ws["images"]["1"]
    assert "label_maps" in img_1
    assert len(img_1["label_maps"]) == 1
    assert len(img_1["rois"]) == 0

    lm = img_1["label_maps"][0]
    assert "labels" in lm
    assert "1" in lm["labels"]
    assert "2" in lm["labels"]
    assert lm["labels"]["1"]["name"] == "Organ_1"
    assert lm["labels"]["1"]["opacity"] == 0.8
    assert lm["labels"]["1"]["visible"] is False
    assert lm["labels"]["2"]["name"] == "Organ_2"


def test_load_workspace_label_maps_with_sidecar_priority(tmp_path):
    """Test loading a workspace with label_maps format and verifying sidecar JSON takes priority for name and color."""
    import json
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.ui.ui_sequences import load_workspace_sequence

    # 1. Create base image on disk
    base_file = tmp_path / "base.nii.gz"
    base_img = sitk.GetImageFromArray(np.zeros((10, 10, 10), dtype=np.uint8))
    sitk.WriteImage(base_img, str(base_file))

    # 2. Create label map with labels 1 and 2
    label_arr = np.zeros((10, 10, 10), dtype=np.uint8)
    label_arr[2:5, 2:5, 2:5] = 1
    label_arr[6:8, 6:8, 6:8] = 2
    labels_img = sitk.GetImageFromArray(label_arr)
    labels_file = tmp_path / "labels.nii.gz"
    sitk.WriteImage(labels_img, str(labels_file))

    # 3. Create sidecar JSON with name and color for label 1
    sidecar_json = tmp_path / "labels.json"
    with open(sidecar_json, "w") as f:
        json.dump({"1": {"name": "Sidecar_Liver", "color": [10, 20, 30]}}, f)

    # 4. Create workspace JSON pointing to base image and label_maps
    ws_data = {
        "version": 1.0,
        "workspace_path": str(tmp_path / "test.vvw"),
        "viewers": {},
        "images": {
            "1": {
                "path": str(base_file),
                "display": {},
                "camera": {},
                "extraction": {},
                "dvf": {},
                "label_maps": [
                    {
                        "path": str(labels_file),
                        "labels": {
                            "1": {
                                "name": "Old_VVW_Name",
                                "color": [200, 200, 200],
                                "visible": False,
                                "opacity": 0.35,
                                "is_contour": True,
                                "thickness": 2.5,
                            },
                            "2": {
                                "name": "VVW_Kidney",
                                "color": [40, 50, 60],
                                "visible": True,
                                "opacity": 0.6,
                            },
                        },
                    }
                ],
                "rois": [],
                "profiles": [],
            }
        },
    }

    ws_file = tmp_path / "test.vvw"
    with open(ws_file, "w") as f:
        json.dump(ws_data, f)

    # 5. Load workspace
    gui = MagicMock()
    gui.plugins = []
    controller = Controller()

    gen = load_workspace_sequence(gui, controller, str(ws_file))
    list(gen)

    # Verify loaded state
    assert len(controller.view_states) == 1
    base_id = list(controller.view_states.keys())[0]
    vs = controller.view_states[base_id]

    assert len(vs.rois) == 2

    # Find the ROIs corresponding to label 1 and label 2
    r1 = next(r for r in vs.rois.values() if int(r.source_val) == 1)
    r2 = next(r for r in vs.rois.values() if int(r.source_val) == 2)

    # Label 1: Sidecar name and color MUST override VVW, while VVW display preferences are applied
    assert r1.name == "Sidecar_Liver"
    assert r1.color == [10, 20, 30]
    assert r1.visible is False
    assert r1.opacity == 0.35
    assert r1.is_contour is True
    assert r1.thickness == 2.5

    # Label 2: Not in sidecar JSON, so VVW name and color are preserved
    assert r2.name == "VVW_Kidney"
    assert r2.color == [40, 50, 60]
    assert r2.visible is True
    assert r2.opacity == 0.6


def test_load_workspace_label_maps_with_flat_string_sidecar(tmp_path):
    """Test loading a workspace where sidecar JSON has flat string values {'1': 'Liver'}."""
    import json
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.ui.ui_sequences import load_workspace_sequence

    # 1. Base image
    base_file = tmp_path / "base2.nii.gz"
    base_img = sitk.GetImageFromArray(np.zeros((10, 10, 10), dtype=np.uint8))
    sitk.WriteImage(base_img, str(base_file))

    # 2. Label map
    label_arr = np.zeros((10, 10, 10), dtype=np.uint8)
    label_arr[2:5, 2:5, 2:5] = 1
    labels_img = sitk.GetImageFromArray(label_arr)
    labels_file = tmp_path / "labels2.nii.gz"
    sitk.WriteImage(labels_img, str(labels_file))

    # 3. Flat string sidecar JSON: {"1": "Flat_Liver"}
    sidecar_json = tmp_path / "labels2.json"
    with open(sidecar_json, "w") as f:
        json.dump({"1": "Flat_Liver"}, f)

    # 4. Workspace JSON
    ws_data = {
        "version": 1.0,
        "workspace_path": str(tmp_path / "test_flat.vvw"),
        "viewers": {},
        "images": {
            "1": {
                "path": str(base_file),
                "display": {},
                "camera": {},
                "extraction": {},
                "dvf": {},
                "label_maps": [
                    {
                        "path": str(labels_file),
                        "labels": {
                            "1": {
                                "name": "Old_Name",
                                "color": [255, 0, 0],
                            }
                        },
                    }
                ],
                "rois": [],
            }
        },
    }
    ws_file = tmp_path / "test_flat.vvw"
    with open(ws_file, "w") as f:
        json.dump(ws_data, f)

    # 5. Load workspace
    controller = Controller()
    controller.viewers = {
        "V1": MagicMock(image_id=None, view_state=None),
    }
    gui = MagicMock()
    gen = load_workspace_sequence(gui, controller, str(ws_file))
    list(gen)

    base_id = list(controller.view_states.keys())[0]
    vs = controller.view_states[base_id]
    assert len(vs.rois) == 1
    r1 = list(vs.rois.values())[0]
    assert r1.name == "Flat_Liver"


def gui_workspace_view(gui):
    """MainGUI.workspace_view() on a mock GUI."""
    from vvv.ui.gui import MainGUI

    return MainGUI.workspace_view(gui)


def test_save_and_load_workspace_viewport_layout(tmp_path):
    """Test that workspace saving and loading preserves the layout_mode (1, 2, 4) and active_viewer."""
    import json
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.core.view_state import ViewState
    from vvv.ui.ui_sequences import load_workspace_sequence

    # 1. Create a dummy base image
    base_file = tmp_path / "base.nii.gz"
    base_img = sitk.GetImageFromArray(np.zeros((5, 5, 5), dtype=np.uint8))
    sitk.WriteImage(base_img, str(base_file))
    base_vol = VolumeData(str(base_file))

    controller = Controller()
    controller.volumes["1"] = base_vol
    controller.view_states["1"] = ViewState(base_vol)

    for tag in ["V1", "V2", "V3", "V4"]:
        mock_viewer = MagicMock()
        mock_viewer.tag = tag
        mock_viewer.image_id = "1"
        mock_viewer.orientation.name = "AXIAL"
        mock_viewer.zoom = 1.0
        mock_viewer.pan_offset = [0.0, 0.0]
        controller.viewers[tag] = mock_viewer

    # Mock GUI state: 2-viewer mode with active viewer V2
    gui = MagicMock()
    gui.active_layout = "2"
    gui.context_viewer = controller.viewers["V2"]
    controller.gui = gui

    ws_file = tmp_path / "layout_test.vvw"
    controller.file.save_workspace(str(ws_file), gui_workspace_view(gui))

    with open(ws_file, "r") as f:
        saved_ws = json.load(f)

    assert saved_ws["layout_mode"] == "2"
    assert saved_ws["active_viewer"] == "V2"
    assert saved_ws["visible_viewers"] == ["V1", "V2"]

    # 2. Test restoring the workspace
    load_gui = MagicMock()
    load_controller = Controller()
    for tag in ["V1", "V2", "V3", "V4"]:
        load_controller.viewers[tag] = MagicMock()

    gen = load_workspace_sequence(load_gui, load_controller, str(ws_file))
    list(gen)

    load_gui.set_context_viewer.assert_called_with(load_controller.viewers["V2"])
    load_gui.set_viewport_layout.assert_called_with("2", visible_viewers=["V1", "V2"])


def test_save_and_load_workspace_mip_multi_viewer_state(tmp_path):
    """Test saving and loading a workspace with per-viewer MIP plugin configurations."""
    import json
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.core.view_state import ViewState
    from vvv.ui.ui_sequences import load_workspace_sequence
    from vvv.plugins.mip.plugin_mip import MIPPlugin

    # 1. Create a dummy base image
    base_file = tmp_path / "base_mip.nii.gz"
    base_img = sitk.GetImageFromArray(np.zeros((6, 6, 6), dtype=np.uint8))
    sitk.WriteImage(base_img, str(base_file))
    base_vol = VolumeData(str(base_file))

    controller = Controller()
    controller.volumes["1"] = base_vol
    controller.view_states["1"] = ViewState(base_vol)

    for tag in ["V1", "V2", "V3", "V4"]:
        mock_viewer = MagicMock()
        mock_viewer.tag = tag
        mock_viewer.image_id = "1"
        mock_viewer.orientation.name = "SAGITTAL"
        mock_viewer.zoom = 1.0
        mock_viewer.pan_offset = [0.0, 0.0]
        controller.viewers[tag] = mock_viewer

    mip_plugin = MIPPlugin()
    mip_plugin._controller.on_image_loaded("1")

    # Set V1 to MIP at 0 deg, V2 to MIP at 90 deg
    s1 = mip_plugin._controller.get_viewer_state("1", "V1")
    s1.mip_enabled = True
    s1.rotation_angles["X"] = 0.0
    s1.projection_axis = "X"

    s2 = mip_plugin._controller.get_viewer_state("1", "V2")
    s2.mip_enabled = True
    s2.rotation_angles["X"] = 90.0
    s2.projection_axis = "X"

    gui = MagicMock()
    gui.active_layout = "2"
    gui.visible_viewers = ["V1", "V2"]
    gui.context_viewer = controller.viewers["V1"]
    gui.plugins = [mip_plugin]
    controller.gui = gui

    ws_file = tmp_path / "mip_multi_test.vvw"
    controller.file.save_workspace(str(ws_file), gui_workspace_view(gui))

    with open(ws_file, "r") as f:
        saved_ws = json.load(f)

    mip_data = saved_ws["images"]["1"]["plugins"]["mip_plugin"]
    assert mip_data["V1"]["mip_enabled"] is True
    assert mip_data["V1"]["rotation_angles"]["X"] == 0.0
    assert mip_data["V2"]["mip_enabled"] is True
    assert mip_data["V2"]["rotation_angles"]["X"] == 90.0

    # 2. Test restore
    load_mip_plugin = MIPPlugin()
    load_gui = MagicMock()
    load_gui.plugins = [load_mip_plugin]
    load_controller = Controller()
    for tag in ["V1", "V2", "V3", "V4"]:
        load_controller.viewers[tag] = MagicMock()

    gen = load_workspace_sequence(load_gui, load_controller, str(ws_file))
    list(gen)

    # Verify restored MIP states on the new image ID
    restored_id = list(load_controller.view_states.keys())[0]
    restored_s1 = load_mip_plugin._controller.get_viewer_state(restored_id, "V1")
    restored_s2 = load_mip_plugin._controller.get_viewer_state(restored_id, "V2")

    assert restored_s1.mip_enabled is True
    assert restored_s1.rotation_angles["X"] == 0.0
    assert restored_s2.mip_enabled is True
    assert restored_s2.rotation_angles["X"] == 90.0


def test_reload_image_with_mip_and_intensity_plugins(tmp_path):
    """Test reloading an image from disk while MIP and Intensity plugins are active."""
    import time
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.core.view_state import ViewState
    from vvv.plugins.mip.plugin_mip import MIPPlugin
    from vvv.plugins.intensity.plugin_intensity import IntensityPlugin

    # 1. Create dummy image on disk
    img_file = tmp_path / "reload_test.nii.gz"
    arr1 = np.ones((8, 8, 8), dtype=np.float32)
    sitk.WriteImage(sitk.GetImageFromArray(arr1), str(img_file))
    vol = VolumeData(str(img_file))

    controller = Controller()
    controller.volumes["1"] = vol
    vs = ViewState(vol)
    controller.view_states["1"] = vs

    for tag in ["V1", "V2", "V3", "V4"]:
        mock_v = MagicMock()
        mock_v.tag = tag
        mock_v.image_id = "1"
        mock_v.orientation.name = "AXIAL"
        controller.viewers[tag] = mock_v

    mip = MIPPlugin()
    intensity = IntensityPlugin()
    gui = MagicMock()
    gui.controller = controller
    gui.plugins = [mip, intensity]
    controller.gui = gui

    # Initialize plugins with the image
    gui.notify_plugins_image_loaded("1")
    mip._controller.bind(gui.plugin_api)
    intensity._controller.bind(gui.plugin_api)

    # Enable MIP on V1 and V2
    s1 = mip._controller.get_viewer_state("1", "V1")
    s1.mip_enabled = True
    s2 = mip._controller.get_viewer_state("1", "V2")
    s2.mip_enabled = True

    # 2. Overwrite file on disk with new values
    arr2 = np.full((8, 8, 8), 5.0, dtype=np.float32)
    sitk.WriteImage(sitk.GetImageFromArray(arr2), str(img_file))

    # 3. Reload image
    controller.reload_image("1")

    # 4. Verify reload succeeded without errors
    assert controller.volumes["1"].data is not None
    assert np.allclose(controller.volumes["1"].data, 5.0)
    assert mip._controller.get_viewer_state("1", "V1").mip_enabled is True
    assert mip._controller.get_viewer_state("1", "V2").mip_enabled is True


def test_load_workspace_when_label_map_file_changed_on_disk(tmp_path):
    """When workspace saved with labels 1, 2, 3, but the file on disk now only contains labels 1 and 4,
    the restored ROIs must strictly reflect the file on disk (only 1 and 4, not deleted labels 2 and 3).
    """
    import json
    import numpy as np
    import SimpleITK as sitk
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.ui.ui_sequences import load_workspace_sequence

    # 1. Base image
    base_file = tmp_path / "base.nii.gz"
    base_arr = np.zeros((10, 10, 10), dtype=np.float32)
    sitk.WriteImage(sitk.GetImageFromArray(base_arr), str(base_file))

    # 2. Label map file on disk: initially created with labels 1 and 4
    # (e.g. file changed on disk: labels 2 and 3 were removed, label 4 was added)
    lm_file = tmp_path / "labels.nii.gz"
    lm_arr = np.zeros((10, 10, 10), dtype=np.uint8)
    lm_arr[1:3, 1:3, 1:3] = 1
    lm_arr[5:7, 5:7, 5:7] = 4
    sitk.WriteImage(sitk.GetImageFromArray(lm_arr), str(lm_file))

    # 3. Workspace saved earlier when labels were 1, 2, 3
    ws_data = {
        "version": 1.0,
        "workspace_path": str(tmp_path / "test.vvw"),
        "layout_mode": "1",
        "active_viewer": "V1",
        "visible_viewers": ["V1"],
        "viewers": {
            "V1": {
                "image_id": "1",
                "orientation": "AXIAL",
                "zoom": 1.0,
                "pan_offset": [0.0, 0.0],
            }
        },
        "images": {
            "1": {
                "path": str(base_file),
                "is_overlay_only": False,
                "display": {
                    "colormap": "Grayscale",
                    "window_width": 100.0,
                    "window_level": 50.0,
                },
                "camera": {},
                "extraction": {},
                "dvf": {},
                "overlay": None,
                "label_maps": [
                    {
                        "path": str(lm_file),
                        "labels": {
                            "1": {
                                "name": "Custom_Label_1",
                                "color": [255, 0, 128],
                                "visible": True,
                                "opacity": 0.8,
                            },
                            "2": {
                                "name": "Old_Deleted_Label_2",
                                "color": [0, 255, 0],
                                "visible": True,
                            },
                            "3": {
                                "name": "Old_Deleted_Label_3",
                                "color": [0, 0, 255],
                                "visible": True,
                            },
                        },
                    }
                ],
                "rois": [],
                "profiles": [],
            }
        },
    }

    ws_file = tmp_path / "test.vvw"
    with open(ws_file, "w") as f:
        json.dump(ws_data, f)

    gui = MagicMock()
    gui.plugins = []
    controller = Controller()

    gen = load_workspace_sequence(gui, controller, str(ws_file))
    list(gen)

    # 4. Verification:
    # Only labels 1 and 4 should be loaded, exactly what's on disk!
    vs = list(controller.view_states.values())[0]
    loaded_vals = {int(r.source_val) for r in vs.rois.values()}
    assert loaded_vals == {1, 4}, f"Expected labels {{1, 4}}, got {loaded_vals}"

    # Label 1 should have preserved the workspace customizations
    r1 = next(r for r in vs.rois.values() if int(r.source_val) == 1)
    assert r1.name == "Custom_Label_1"
    assert r1.color == [255, 0, 128]
    assert r1.opacity == 0.8

    # Label 4 should be loaded automatically as a new label
    r4 = next(r for r in vs.rois.values() if int(r.source_val) == 4)
    assert int(r4.source_val) == 4
    assert r4.visible is True


def test_workspace_label_map_is_read_only_once(tmp_path):
    """Verify that label map files are read only once during workspace loading (in worker, not in _gather_workspace_rois)."""
    import json
    import numpy as np
    import SimpleITK as sitk
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.ui.ui_sequences import load_workspace_sequence, _gather_workspace_rois

    base_file = tmp_path / "base.nii.gz"
    sitk.WriteImage(
        sitk.GetImageFromArray(np.zeros((5, 5, 5), dtype=np.float32)), str(base_file)
    )

    lm_file = tmp_path / "labels.nii.gz"
    arr = np.zeros((5, 5, 5), dtype=np.uint8)
    arr[1:3, 1:3, 1:3] = 1
    sitk.WriteImage(sitk.GetImageFromArray(arr), str(lm_file))

    ws_data = {
        "version": 1.0,
        "images": {
            "1": {
                "path": str(base_file),
                "label_maps": [
                    {
                        "path": str(lm_file),
                        "labels": {"1": {"name": "L1", "color": [255, 0, 0]}},
                    }
                ],
                "rois": [],
            }
        },
    }
    controller = Controller()

    read_counts = []
    orig_read = sitk.ReadImage

    def spy_read(*args, **kwargs):
        read_counts.append(args[0])
        return orig_read(*args, **kwargs)

    sitk.ReadImage = spy_read
    try:
        # 1. _gather_workspace_rois must NOT read the image from disk
        _gather_workspace_rois(controller, ws_data, {"1": "1"}, [], lambda p: p)
        assert not any(
            str(lm_file) in str(c) for c in read_counts
        ), "_gather_workspace_rois should not read label map from disk"

        # 2. Entire workspace sequence must read lm_file exactly once
        ws_file = tmp_path / "test.vvw"
        with open(ws_file, "w") as f:
            json.dump(ws_data, f)

        gui = MagicMock()
        gui.plugins = []
        gen = load_workspace_sequence(gui, controller, str(ws_file))
        list(gen)

        lm_reads = [c for c in read_counts if str(lm_file) in str(c)]
        assert (
            len(lm_reads) == 1
        ), f"Expected exactly 1 read of label map file, got {len(lm_reads)}"
    finally:
        sitk.ReadImage = orig_read


def test_viewer_restore_view_method(headless_gui_app):
    """Test SliceViewer.restore_view properly restores image_id, orientation,
    zoom, pan_offset and needs_recenter flags without triggering autonomous centering.
    """
    controller, gui, viewer, base_id = headless_gui_app
    from vvv.utils import ViewMode

    # Initial state verification
    assert viewer.image_id == base_id

    # Restore view with custom orientation, zoom, pan, and needs_recenter=False
    viewer.restore_view(
        base_id,
        orientation="SAGITTAL",
        zoom=3.0,
        pan_offset=[45.0, -20.0],
        needs_recenter=False,
    )

    assert viewer.orientation == ViewMode.SAGITTAL
    assert viewer.view_state.camera.last_orientation == ViewMode.SAGITTAL
    assert abs(viewer.zoom - 3.0) < 1e-4
    assert viewer.pan_offset == [45.0, -20.0]
    assert viewer.needs_recenter is False
    assert viewer.is_geometry_dirty is True
    assert viewer.is_viewer_data_dirty is True

    # Test restoring with ViewMode enum and needs_recenter=True
    viewer.restore_view(
        base_id,
        orientation=ViewMode.CORONAL,
        zoom=1.5,
        pan_offset=[0.0, 0.0],
        needs_recenter=True,
    )
    assert viewer.orientation == ViewMode.CORONAL
    assert viewer.zoom == 1.5
    assert viewer.pan_offset == [0.0, 0.0]
    assert viewer.needs_recenter is True


def test_load_workspace_calls_restore_view(tmp_path):
    """Test that load_workspace_sequence calls viewer.restore_view with the saved parameters."""
    import json
    from unittest.mock import MagicMock
    from vvv.core.controller import Controller
    from vvv.ui.ui_sequences import load_workspace_sequence

    base_file = tmp_path / "base_rv.nii.gz"
    base_img = sitk.GetImageFromArray(np.zeros((8, 8, 8), dtype=np.uint8))
    sitk.WriteImage(base_img, str(base_file))

    ws_data = {
        "version": 1.0,
        "workspace_path": str(tmp_path / "test_rv.vvw"),
        "viewers": {
            "V1": {
                "image_id": "1",
                "orientation": "CORONAL",
                "zoom": 2.2,
                "pan_offset": [10.0, -5.0],
                "needs_recenter": False,
            }
        },
        "images": {
            "1": {
                "path": str(base_file),
                "display": {},
                "camera": {},
                "extraction": {},
                "dvf": {},
                "label_maps": [],
                "rois": [],
            }
        },
    }
    ws_file = tmp_path / "test_rv.vvw"
    with open(ws_file, "w") as f:
        json.dump(ws_data, f)

    controller = Controller()
    mock_v1 = MagicMock()
    mock_v2 = MagicMock()
    controller.viewers = {"V1": mock_v1, "V2": mock_v2}

    gui = MagicMock()
    gui.plugins = []

    gen = load_workspace_sequence(gui, controller, str(ws_file))
    list(gen)

    # V1 was in workspace: restore_view called with mapped id and params
    mock_v1.restore_view.assert_called_once_with(
        "1",
        orientation="CORONAL",
        zoom=2.2,
        pan_offset=[10.0, -5.0],
        needs_recenter=False,
    )
    # V2 was not in workspace: drop_image called
    mock_v2.drop_image.assert_called_once()



"""Side-car list format kept when a unit is saved, rigid check of matrix and
Elastix transform files, default file names from the image name."""

import json
import unittest.mock

import numpy as np
import pytest

from vvv.core.sidecar import SidecarError, read_sidecar, update_sidecar
from vvv.maths.transform_io import TransformIO
from vvv.ui.ui_sequences import _parse_label_map_json
from vvv.utils import image_file_stem


# --- Label side-car written as a list -------------------------------------


def test_unit_saved_in_a_list_side_car_keeps_the_labels(tmp_path):
    img = tmp_path / "labels.nii.gz"
    labels = [
        {"label": 1, "name": "liver", "color": [255, 0, 0]},
        {"id": 2, "name": "lung", "rgb": "#0080ff"},
    ]
    (tmp_path / "labels.json").write_text(json.dumps(labels))
    before = _parse_label_map_json(labels)

    update_sidecar(img, {"unit": "Gy"})

    content = read_sidecar(img)[0]
    assert content["unit"] == "Gy"
    assert content["1"] == {"name": "liver", "color": [255, 0, 0]}
    assert content["2"] == {"name": "lung", "rgb": "#0080ff"}
    # The same label names and colors are read back
    assert _parse_label_map_json(content) == before


def test_list_side_car_that_cannot_be_converted_is_not_changed(tmp_path):
    img = tmp_path / "labels.nii.gz"
    side = tmp_path / "labels.json"
    for content in ([{"name": "no label value"}], ["liver"], "text", 3):
        side.write_text(json.dumps(content))
        with pytest.raises(SidecarError, match="not changed"):
            update_sidecar(img, {"unit": "Gy"})
        assert json.loads(side.read_text()) == content


def test_label_map_saved_over_a_list_side_car(tmp_path):
    """Saving a label map replaces the label entries, the unit is kept."""
    img = tmp_path / "labels.nii.gz"
    (tmp_path / "labels.json").write_text(json.dumps([{"label": 1, "name": "old"}]))
    update_sidecar(img, {"unit": "HU"})
    update_sidecar(
        img, {"3": {"name": "new"}}, drop=lambda k: k.isdigit() or k in ("labels", "colors")
    )
    assert read_sidecar(img)[0] == {"unit": "HU", "3": {"name": "new"}}


# --- Matrix and Elastix transform files ------------------------------------


def _rotation_z(deg):
    a = np.radians(deg)
    return np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]])


@pytest.mark.parametrize("size", [16, 12, 9])
def test_rigid_matrix_file_is_read(tmp_path, size):
    R = _rotation_z(30)
    t = np.array([1.0, -2.0, 3.0])
    if size == 16:
        M = np.eye(4)
        M[:3, :3], M[:3, 3] = R, t
        values = M
    elif size == 12:
        values = np.concatenate([R.flatten(), t])
    else:
        values = R
    path = tmp_path / "ct.mat"
    np.savetxt(path, np.atleast_2d(values))
    euler = TransformIO.read_transform(str(path))
    # read_transform returns the inverse (display convention)
    assert np.allclose(np.array(euler.GetMatrix()).reshape(3, 3), R.T, atol=1e-6)


@pytest.mark.parametrize(
    "matrix",
    [
        np.diag([2.0, 1.0, 1.0]),  # scaling
        np.array([[1.0, 0.2, 0], [0, 1, 0], [0, 0, 1]]),  # shear
        np.diag([-1.0, 1.0, 1.0]),  # reflection
    ],
    ids=["scale", "shear", "reflection"],
)
@pytest.mark.parametrize("ext", [".mat", ".txt"])
def test_non_rigid_matrix_file_is_refused(tmp_path, matrix, ext):
    M = np.eye(4)
    M[:3, :3] = matrix
    path = tmp_path / f"ct{ext}"
    np.savetxt(path, M)
    with pytest.raises(ValueError, match="scaling, shear or reflection") as err:
        TransformIO.read_transform(str(path))
    assert f"ct{ext}" in str(err.value)


def _elastix(kind, params):
    return (
        f'(Transform "{kind}")\n'
        f"(NumberOfParameters {len(params)})\n"
        f"(TransformParameters {' '.join(str(p) for p in params)})\n"
        "(CenterOfRotationPoint 1.0 2.0 3.0)\n"
    )


def test_elastix_euler_is_read(tmp_path):
    path = tmp_path / "TransformParameters.0.txt"
    path.write_text(_elastix("EulerTransform", [0, 0, 0.1, 1, 2, 3]))
    euler = TransformIO.read_transform(str(path))
    assert euler is not None


@pytest.mark.parametrize("kind", ["AffineTransform", "SimilarityTransform", "BSplineTransform"])
def test_elastix_other_transform_is_refused(tmp_path, kind):
    path = tmp_path / "TransformParameters.0.txt"
    path.write_text(_elastix(kind, [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]))
    with pytest.raises(ValueError, match=f"Elastix {kind}"):
        TransformIO.read_transform(str(path))


# --- Default file names ------------------------------------------------------


@pytest.mark.parametrize(
    "name, stem",
    [
        ("ct.nii.gz", "ct"),
        ("ct.mha", "ct"),
        ("phase.mha (10)", "phase"),
        ("my scan.nrrd", "my_scan"),
        ("DICOM_SERIES", "DICOM_SERIES"),
        ("", "image"),
        (None, "image"),
    ],
)
def test_image_file_stem(name, stem):
    assert image_file_stem(name) == stem


def test_landmarks_default_name_uses_the_image_name():
    from vvv.plugins.landmark.control_landmark import LandmarkPluginController

    ctrl = LandmarkPluginController("landmark_plugin")
    api = unittest.mock.MagicMock()
    api.get_image_name.return_value = "ct.nii.gz"
    ctrl._api = api
    with unittest.mock.patch.object(ctrl, "_get_active_vs_id", return_value="1"), unittest.mock.patch(
        "vvv.plugins.landmark.control_landmark.save_file_dialog", return_value=None
    ) as dialog:
        ctrl.on_btn_save_as_clicked(None, None, None)
    assert dialog.call_args.kwargs["default_name"] == "landmarks_ct.json"


def test_mip_movie_default_name_uses_the_image_name():
    from vvv.plugins.mip.control_mip import MIPPluginController

    ctrl = MIPPluginController.__new__(MIPPluginController)
    api = unittest.mock.MagicMock()
    api.get_active_viewer.return_value = unittest.mock.MagicMock(image_id="1")
    api.get_image_name.return_value = "spect.nii.gz"
    ctrl._api = api
    with unittest.mock.patch(
        "vvv.ui.file_dialog.save_file_dialog", return_value=None
    ) as dialog:
        ctrl.on_save_movie_clicked(None, None, None)
    assert dialog.call_args.kwargs["default_name"] == "mip_rotation_spect.gif"

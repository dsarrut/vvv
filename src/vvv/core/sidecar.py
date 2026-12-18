"""Side-car files: small files next to an image that vvv reads and writes with it.

<name>.json next to <name>.<ext> holds the voxel unit ({"unit": "Gy"}) and,
for a label map, the label names and colors ({"1": {"name": ..., "color": ...}});
<name>.tfm (or <name>.mat) holds its registration transform.
"""

import json
import os

from vvv.utils import write_json_atomic

TRANSFORM_EXTENSIONS = (".tfm", ".mat")  # in this order of preference


class SidecarError(Exception):
    """An existing side-car that cannot be read (it is never overwritten)."""


def _stem(image_path):
    """The image path without its extension (.nii.gz, .mha.gz, .mhd...)."""
    p = os.fspath(image_path)
    if p.lower().endswith(".gz"):
        p = p[:-3]
    return os.path.splitext(p)[0]


def sidecar_path(image_path, ext=".json"):
    return _stem(image_path) + ext


def read_sidecar(image_path):
    """(content, path, error): content is None when there is no side-car or it
    cannot be read; error is then the reason (None when there is no file)."""
    path = sidecar_path(image_path)
    if not os.path.isfile(path):
        return None, path, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), path, None
    except (OSError, ValueError) as e:
        return None, path, f"{os.path.basename(path)}: {e}"


_LABEL_ID_KEYS = ("label", "id", "value", "val")


def _labels_list_as_dict(content, path):
    """A label side-car written as a list ([{"label": 1, "name": ...}, ...])
    in the dict form ({"1": {"name": ...}}), which can also hold the unit and
    other keys. Raises SidecarError for any other content: it is not
    overwritten (its labels would be lost)."""
    name = os.path.basename(path)
    if not isinstance(content, list):
        raise SidecarError(f"{name}: not a JSON object, not changed")
    data = {}
    for item in content:
        key = next(
            (k for k in _LABEL_ID_KEYS if isinstance(item, dict) and item.get(k) is not None),
            None,
        )
        if key is None:
            raise SidecarError(
                f"{name}: a list entry without a label value, not changed: {item!r}"
            )
        data[str(item[key])] = {k: v for k, v in item.items() if k != key}
    return data


def update_sidecar(image_path, changes, drop=None):
    """Merge `changes` into the image's json side-car (a None value removes
    the key; `drop(key)` removes more keys first) and write it atomically.
    The other keys are kept. Nothing is created for an empty result.
    Returns the side-car path, or None if no file was written. Raises
    SidecarError if an existing side-car cannot be read (not overwritten)."""
    content, path, error = read_sidecar(image_path)
    if error:
        raise SidecarError(error)
    if content is None:
        data = {}
    elif isinstance(content, dict):
        data = content
    else:
        data = _labels_list_as_dict(content, path)
    if drop:
        data = {k: v for k, v in data.items() if not drop(k)}
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    if not data and not os.path.isfile(path):
        return None
    write_json_atomic(path, data)
    return path


def transform_sidecar_path(image_path, series=False):
    """The transform side-car of an image, or None: <name>.tfm, else
    <name>.mat (also <file name>.tfm, e.g. ct.nii.gz.tfm, and upper-case
    extensions). For a series (e.g. DICOM: one file per slice), also the
    folder's: <folder>.tfm next to it, or <folder>/<folder name>.tfm."""
    p = os.fspath(image_path)
    stems = [_stem(p), p]
    if series:
        folder = os.path.dirname(os.path.abspath(p))
        stems += [folder, os.path.join(folder, os.path.basename(folder))]
    for stem in stems:
        for ext in TRANSFORM_EXTENSIONS:
            for e in (ext, ext.upper()):
                if os.path.isfile(stem + e):
                    return stem + e
    return None

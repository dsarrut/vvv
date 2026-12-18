# Side-Car Files

A side-car file sits next to an image and has the same name, with another extension. VVV reads it when it loads the image and writes it when you save. It keeps what the image file format cannot hold: the voxel unit, the names and colors of the labels of a label map, and the registration transform.

![Transform side-car](images/doc_17_sidecar.png)

---

## Which Files

| File (for `ct.nii.gz`) | Holds | Read | Written |
| :--- | :--- | :--- | :--- |
| `ct.json` | the voxel unit (`"unit"`) | when the image is loaded | when the image is saved, or with the save icon next to an edited unit |
| `labels.json` (for a label map `labels.nii.gz`) | the label names and colors | when the label map is loaded as ROIs | when ROIs are saved as one multi-label image |
| `ct.tfm`, else `ct.mat` | the registration transform | when the image is loaded: the transform is applied | **Save** / **Save As** in the Transform panel (Save As proposes `ct.tfm`) |

**Naming rule**: the image name without its extension. `ct.nii.gz`, `ct.nii`, `ct.mha`, `ct.mhd` and `ct.mha.gz` all use `ct.json` and `ct.tfm`. Two images with the same name in one folder (`ct.mha` and `ct.nii.gz`) share their side-car files.

For the transform, VVV also accepts the full file name (`ct.nii.gz.tfm`) and upper-case extensions (`ct.TFM`); for a DICOM series (one file per slice), the folder's transform: `<folder>.tfm` next to the folder, or `<folder>/<folder name>.tfm`.

---

## The `.json` File

One file can hold the unit and the labels:

```json
{
  "unit": "Gy",
  "1": {"name": "liver", "color": [255, 0, 0]},
  "2": {"name": "lung", "color": [0, 128, 255]}
}
```

* **Unit**: any text; common spellings are normalized (`hu` → `HU`, `bqml` → `Bq/mL`, `gy` → `Gy`, ...). Without a unit, `"modality": "CT"` gives `HU` and `"modality": "PT"` gives `SUV`.
* **Labels**: one entry per label value. Also accepted: `{"1": "liver"}`, `{"labels": {"1": "liver"}, "colors": {"1": [255, 0, 0]}}`, a list `[{"label": 1, "name": "liver", "color": ...}]` (a list cannot hold a unit: when VVV saves a unit in it, the file is rewritten in the form above, with the same labels); colors as `[0–255]`, `[0.0–1.0]` or `"#RRGGBB"`.
* **Other keys are kept**: VVV only changes its own keys (saving the unit keeps the labels, saving a label map keeps the unit), so you can add your own notes. The file is written safely (never left half-written).
* **Edit by hand**: it is plain JSON; reload the image to read it again.

---

## The Transform Side-Car

* **Applied at each load**: when `ct.tfm` (or `ct.mat`) is next to `ct.nii.gz`, the image is shown with this transform every time it is loaded, also from a workspace (a workspace does not copy an unchanged side-car transform: it notes it, and reads the file again when opened).
* **Shown in the Transform panel**: the file name, followed by `(side-car)`; hover it to see its full path.
* **Unload**: the <kbd>×</kbd> icon of the Transform panel removes the transform; the image is shown as read from disk. The file is kept, so the transform is applied again at the next load: rename or delete the file to stop that.
* **Another transform**: a transform file loaded with the Load icon replaces the side-car for this session.
* **Off / on**: the side-car badge of the image list (see below) turns the transform off (the image as read from disk, the transform kept) and on again; on also applies the side-car again after an unload or another transform. The state is kept in a workspace.
* **Rigid transforms only**: any 3D rigid ITK transform is read (`TranslationTransform`, `Euler3DTransform`, `VersorRigid3DTransform`, an `AffineTransform` or `Similarity3DTransform` without scaling, a `CompositeTransform` of these), and the matrix files of [Registration](doc_12_registration.md#saving--loading-transformations). A transform with a scaling, a shear or a reflection, or a non-linear one (BSpline, displacement field), is not applied: the status bar says why.
* **Only VVV applies it**: other tools (radot, ITK/SimpleITK scripts, ...) read the image file and ignore its `.tfm`. Images can look registered in VVV and not be for them. To put the transform in the voxels, use **Resample Image** in the [Registration](doc_12_registration.md) panel and save the image.

---

## Where VVV Tells You

* **Image list**: a paperclip on the action line of an image that uses side-car files: grey for a unit or labels, blue while a side-car transform is applied. Hover it to see the files and what each gives (`spect.json: unit bq`, `spect.tfm: transform, applied`). Click it for a small menu: the transform on/off box, view or edit the `.json`, edit the transform in the Transform panel, read a file again (after an edit outside VVV).
* **JSON window**: the `.json` as text, with **Save** (written only if it is valid JSON, else the error is shown and the file is kept; the unit, or the ROI names and colors, are then read again), **Reload**, and a button to open the file in the system editor.
* **Viewers**: with the file name shown (Active Viewer → Filename), an image with its side-car transform applied is named `spect.nii.gz ·tfm`.
* **ROI panel**: a paperclip next to the save buttons when the listed ROIs come from a label map with a `.json` (names and colors), with `modified` after a rename or a color change in VVV; click it to view or edit the `.json`, or to read the names and colors again (the masks are kept).

![Unit from the side-car file](images/doc_17_unit.png)

* **Active Viewer**: `Unit: HU (ct.json)`; hover `(ct.json)` for its full path. After you change the unit it shows `(modified, unsaved)` and a save icon: the icon writes only the unit to the `.json` file (the image is not rewritten).
* **Save messages**: `Saved: ct.nii.gz (+ ct.json)`, and the same for a label map.
* **ROIs**: hover the name of a label-map ROI: `Name and color from labels.json (side-car file)`.
* **Transform panel**: `ct.tfm (side-car)`, and a message when it is applied.
* **Unreadable file**: a warning in the status bar (or in the workspace warnings); the file is then never overwritten.

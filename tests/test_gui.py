import os
import pytest
import platform
import numpy as np
import SimpleITK as sitk
from vvv.app import build_app
from vvv.utils import ViewMode
import dearpygui.dearpygui as dpg
from vvv.ui.ui_sequences import create_boot_sequence
from vvv.ui.ui_sync import handle_sync_group_change, handle_wl_group_change
from vvv.config import WL_PRESETS



@pytest.fixture
def headless_gui_app(synthetic_volume_factory):
    """Sets up the Controller and GUI, returning the app and a pre-loaded Base Image."""
    controller, gui = build_app(use_history=False)  # no history for pure UI testing

    base_path = synthetic_volume_factory("base.nii.gz", val=100.0)
    vs_id = controller.file.load_image(base_path)

    viewer = controller.viewers["V1"]
    viewer.set_image(vs_id)

    # CRITICAL: Tell the GUI which viewer we are interacting with!
    gui.set_context_viewer(viewer)

    return controller, gui, viewer, vs_id


# ==========================================
# 2. THE UI TESTS
# ==========================================


def test_gui_window_level_and_colormap(headless_gui_app):
    """Simulates a user typing into the W/L text boxes and using the colormap menu."""
    print("Running test_gui_window_level_and_colormap")
    controller, gui, viewer, vs_id = headless_gui_app
    vs = viewer.view_state
    intensity_plugin = next(p for p in gui.plugins if p.plugin_id == "intensity_plugin")

    # 1. Simulate User Typing W/L
    dpg.set_value(intensity_plugin._controller._t("drag_ww"), 450.5)
    dpg.set_value(intensity_plugin._controller._t("drag_wl"), 50.0)

    # 2. Simulate User Pressing Enter
    print("Simulating WL change")
    intensity_plugin._controller.on_ww_changed(None, 450.5, None)
    intensity_plugin._controller.on_wl_changed(None, 50.0, None)

    # 3. Assert Domain Math Updated
    assert vs.display.ww == 450.5
    assert vs.display.wl == 50.0

    # 4. Simulate Colormap Menu Click
    intensity_plugin._controller.on_colormap_changed(None, "Hot", None)

    # 5. Assert Colormap Updated
    assert vs.display.colormap == "Hot"
    print("after assess")


def test_gui_sync_between_images(headless_gui_app, synthetic_volume_factory):
    """Simulates putting images into a Sync Group and toggling W/L Sync."""
    controller, gui, viewer1, vs1_id = headless_gui_app

    # Load two more images
    path2 = synthetic_volume_factory("img2.nii.gz", val=200.0)
    path3 = synthetic_volume_factory("img3.nii.gz", val=300.0)
    vs2_id = controller.file.load_image(path2)
    vs3_id = controller.file.load_image(path3)

    # 1. Simulate UI: Put Img1 and Img2 into "G 1", leave Img3 in "None"
    sp_items = ["None", "G 1", "G 2"]
    handle_sync_group_change(controller.gui, None, "G 1", (vs1_id, sp_items))
    handle_sync_group_change(controller.gui, None, "G 1", (vs2_id, sp_items))

    assert controller.view_states[vs1_id].sync_group == 1
    assert controller.view_states[vs2_id].sync_group == 1
    assert controller.view_states[vs3_id].sync_group == 0

    # 2. Simulate UI: Put Img1 and Img2 into W/L "G A"
    wl_items = ["None", "G A", "G B"]
    handle_wl_group_change(gui, None, "G A", (vs1_id, wl_items))
    handle_wl_group_change(gui, None, "G A", (vs2_id, wl_items))

    # 3. Simulate UI: Change W/L on Img1
    intensity_plugin = next(p for p in gui.plugins if p.plugin_id == "intensity_plugin")
    dpg.set_value(intensity_plugin._controller._t("drag_ww"), 999.0)
    dpg.set_value(intensity_plugin._controller._t("drag_wl"), 50.0)
    intensity_plugin._controller.on_ww_changed(None, 999.0, None)
    intensity_plugin._controller.on_wl_changed(None, 50.0, None)

    # 4. Assert: Img2 synced, Img3 ignored it
    assert controller.view_states[vs1_id].display.ww == 999.0
    assert controller.view_states[vs2_id].display.ww == 999.0
    assert controller.view_states[vs3_id].display.ww != 999.0


def test_gui_roi_interactions(headless_gui_app, synthetic_volume_factory):
    """Simulates changing ROI colors, opacity, and visibility from the list."""
    controller, gui, viewer, base_id = headless_gui_app
    vs = viewer.view_state

    # Load an ROI
    roi_path = synthetic_volume_factory("roi.nii.gz", val=1.0)
    roi_id = controller.roi.load_binary_mask(base_id, roi_path, name="TestROI")

    # Get ROI plugin
    roi_plugin = next((p for p in gui.plugins if p.plugin_id == "roi_plugin"), None)
    assert roi_plugin is not None
    roi_ui = roi_plugin._ui
    roi_ctrl = roi_plugin._controller

    # Tell GUI/Plugin which ROI is "active" in the list
    roi_ctrl.active_roi_id = roi_id

    # 1. Simulate Color Change (DPG uses normalized 0.0 - 1.0 floats for colors)
    roi_ui.on_roi_color_changed(
        sender=None, app_data=[1.0, 0.0, 0.0, 1.0], user_data=roi_id
    )
    assert vs.rois[roi_id].color == [255, 0, 0]

    # 2. Simulate Opacity Change Slider
    roi_ui.on_roi_opacity_changed(sender=None, app_data=0.35, user_data=roi_id)
    assert vs.rois[roi_id].opacity == 0.35

    # 3. Simulate Visibility "Eye" Icon Click (Tri-State Toggle)
    assert vs.rois[roi_id].visible is True
    assert vs.rois[roi_id].is_contour is False

    # Click 1: Raster -> Contour
    roi_ui.on_roi_toggle_visible(sender=None, app_data=None, user_data=roi_id)
    assert vs.rois[roi_id].visible is True
    assert vs.rois[roi_id].is_contour is True

    # Click 2: Contour -> Hidden
    roi_ui.on_roi_toggle_visible(sender=None, app_data=None, user_data=roi_id)
    assert vs.rois[roi_id].visible is False
    assert vs.rois[roi_id].is_contour is False

    # Click 3: Hidden -> Raster
    roi_ui.on_roi_toggle_visible(sender=None, app_data=None, user_data=roi_id)
    assert vs.rois[roi_id].visible is True
    assert vs.rois[roi_id].is_contour is False


def test_gui_fusion_controls(headless_gui_app, synthetic_volume_factory, monkeypatch):
    """Simulates selecting an overlay and adjusting fusion sliders."""
    controller, gui, viewer, base_id = headless_gui_app
    vs = viewer.view_state

    # 2. Load Overlay Image
    ov_path = synthetic_volume_factory("overlay.nii.gz", val=500.0)
    ov_id = controller.file.load_image(ov_path)
    opt_name, _ = controller.get_image_display_name(ov_id)

    # 3. Simulate UI: Select Overlay from Combo Box
    gui.fusion_ui.on_fusion_target_selected(
        sender=None, app_data=opt_name, user_data=None
    )
    assert vs.display.overlay.image_id == ov_id
    # The resample runs on the image's background JobRunner, then is committed
    # on the main thread: wait for both
    assert controller.wait_for_jobs(timeout=10)
    assert vs.display.overlay_data is not None

    # 4. Simulate UI: Change Opacity
    gui.fusion_ui.on_fusion_opacity_changed(sender=None, app_data=0.75, user_data=None)
    assert vs.display.overlay.opacity == 0.75

    # 5. Simulate UI: Change Mode to Checkerboard
    gui.fusion_ui.on_fusion_mode_changed(
        sender=None, app_data="Checkerboard", user_data=None
    )
    assert vs.display.overlay.mode == "Checkerboard"

    # 6. Simulate UI: Apply PET Preset to Fusion Overlay
    gui.fusion_ui.on_fusion_preset_changed(
        sender=None, app_data="PET: [0 - 10]", user_data=None
    )
    ov_vs = controller.view_states[ov_id]
    assert ov_vs.display.ww == 10.0
    assert ov_vs.display.wl == 5.0
    assert ov_vs.display.min_threshold == 0.0

    gui.fusion_ui.sync_fusion_ui()
    assert dpg.get_value("combo_fusion_wl_presets") == "PET: [0 - 10]"

    # 7. Modify WW manually -> should set preset dropdown to "Custom"
    gui.fusion_ui.on_fusion_ww_changed(sender=None, app_data=100.0, user_data=None)
    assert dpg.get_value("combo_fusion_wl_presets") == "Custom"

    # 8. Apply CT Preset -> should clear min_threshold
    gui.fusion_ui.on_fusion_preset_changed(
        sender=None, app_data="CT: Bone", user_data=None
    )
    assert ov_vs.display.ww == 2000.0
    assert ov_vs.display.wl == 400.0
    assert ov_vs.display.min_threshold is None
    gui.fusion_ui.sync_fusion_ui()
    assert dpg.get_value("combo_fusion_wl_presets") == "CT: Bone"

    # 9. Call refresh_fusion_ui() to ensure full panel refresh works with active overlay
    gui.fusion_ui.refresh_fusion_ui()
    assert dpg.get_value("slider_fusion_opacity") == 0.75
    gui._refresh_all_ui_panels()

    # 10. Test W/L Sync propagation of overlay opacity
    base2_path = synthetic_volume_factory("base2.nii.gz", val=10.0)
    base2_id = controller.file.load_image(base2_path)
    vs2 = controller.view_states[base2_id]
    vs2.set_overlay(ov_id, controller.volumes[ov_id])
    assert vs2.display.overlay.opacity == 0.5

    # Group base1 and base2 into sync_wl_group = 1
    controller.set_sync_wl_group(base_id, 1)
    controller.set_sync_wl_group(base2_id, 1)

    # 11. Test sync when base images are unlinked (sync_wl_group = 0) but overlays share sync_wl_group
    controller.set_sync_wl_group(base_id, 0)
    controller.set_sync_wl_group(base2_id, 0)
    assert vs.sync_wl_group == 0
    assert vs2.sync_wl_group == 0

    # Put the overlay in sync_wl_group = 1
    controller.set_sync_wl_group(ov_id, 1)

    # Change opacity on base1 -> should propagate to base2 because both fuse overlay from W/L group 1
    gui.fusion_ui.on_fusion_opacity_changed(sender=None, app_data=0.62, user_data=None)
    assert vs.display.overlay.opacity == 0.62
    assert vs2.display.overlay.opacity == 0.62





def test_cli_boot_sequence_logic(headless_gui_app, synthetic_volume_factory):
    """Tests the CLI startup generator logic (loading files & syncing)."""
    controller, gui, viewer, _ = headless_gui_app

    path1 = synthetic_volume_factory("boot1.nii.gz")
    path2 = synthetic_volume_factory("boot2.nii.gz")

    # Define tasks exactly as the CLI parser would
    image_tasks = [
        {
            "base": path1,
            "base_cmap": None,
            "fusion": None,
        },
        {
            "base": path2,
            "base_cmap": "Hot",
            "fusion": None,
        },
    ]

    # Create a boot sequence with '--sync' enabled
    boot_gen = create_boot_sequence(
        gui, controller, image_tasks, sync=True, link_all=False
    )

    # Consume the generator (simulate the render loop ticking)
    list(boot_gen)

    # Assertions
    loaded_vols = list(controller.volumes.values())
    # Use 'in' instead of '==' because the name is "boot1.nii" ---
    assert any("boot1" in v.name for v in loaded_vols)
    assert any("boot2" in v.name for v in loaded_vols)

    # Find the view state for boot2 to check the colormap
    boot2_vs = next(
        vs for vs in controller.view_states.values() if "boot2" in vs.volume.name
    )
    assert boot2_vs.display.colormap == "Hot"

    # Check that '--sync' put them in the same group!
    groups = [
        vs.sync_group
        for vs in controller.view_states.values()
        if "boot" in vs.volume.name
    ]
    assert groups[0] == groups[1]
    assert groups[0] > 0


def test_cli_fusion_boot_sequence_logic(headless_gui_app, synthetic_volume_factory):
    """Tests loading fusion images via CLI boot sequence and panel refresh."""
    controller, gui, viewer, _ = headless_gui_app

    path1 = synthetic_volume_factory("cli_ct.nii.gz")
    path2 = synthetic_volume_factory("cli_pet.nii.gz")

    image_tasks = [
        {
            "base": path1,
            "base_cmap": None,
            "fusion": {
                "path": path2,
                "opacity": 0.5,
                "cmap": "Hot",
                "mode": "Alpha",
                "threshold": None,
            },
            "labels": [],
        },
    ]

    boot_gen = create_boot_sequence(
        gui, controller, image_tasks, sync=False, link_all=False
    )
    list(boot_gen)

    # Simulate what gui.run() does at startup
    base_id, base_vs = next(
        (img_id, vs)
        for img_id, vs in controller.view_states.items()
        if "cli_ct" in vs.volume.name
    )
    assert base_vs.display.overlay.image_id is not None

    viewer.set_image(base_id)
    gui.set_context_viewer(viewer)
    gui._refresh_all_ui_panels()
    assert dpg.get_value("combo_fusion_select") != "None"
    assert dpg.get_value("combo_fusion_wl_presets") in list(WL_PRESETS.keys()) + ["Custom"]


def test_cli_multiple_identical_base_fusion_boot_sequence(
    headless_gui_app, synthetic_volume_factory
):
    """
    Tests loading duplicate/multiple base + fusion pairs:
    vvv ct.nii.gz, spect.nii.gz, jet ct.nii.gz, spect.nii.gz, jet
    Verifies that both base images get their overlays attached and
    viewers are assigned to the base images (not to the overlays).
    """
    controller, gui, viewer, _ = headless_gui_app

    ct_path = synthetic_volume_factory("ct_task.nii.gz")
    spect_path = synthetic_volume_factory("spect_task.nii.gz")

    from vvv.cli import parse_cli_arguments

    args = [f"{ct_path},", f"{spect_path},", "jet", f"{ct_path},", f"{spect_path},", "jet"]
    image_tasks = parse_cli_arguments(args)

    assert len(image_tasks) == 2

    boot_gen = create_boot_sequence(
        gui, controller, image_tasks, sync=False, link_all=False
    )
    list(boot_gen)

    # Find the two base CT view states
    ct_vs_list = [
        vs for vs in controller.view_states.values() if vs.volume.name == "ct_task.nii.gz"
    ]
    assert len(ct_vs_list) == 2

    # BOTH base images MUST have an overlay configured!
    for vs in ct_vs_list:
        assert vs.display.overlay.image_id is not None
        overlay_id = vs.display.overlay.image_id
        overlay_vs = controller.view_states[overlay_id]
        assert overlay_vs.volume.name == "spect_task.nii.gz"
        assert overlay_vs.display.colormap == "Jet"

    # Layout should contain the two base CTs (assigned to V1/V2 and V3/V4), not the overlays
    assert controller.layout["V1"] == controller.layout["V2"]
    assert controller.layout["V3"] == controller.layout["V4"]
    assert controller.layout["V1"] != controller.layout["V3"]
    assert controller.layout["V1"] in [vs_id for vs_id, vs in controller.view_states.items() if vs.volume.name == "ct_task.nii.gz"]
    assert controller.layout["V3"] in [vs_id for vs_id, vs in controller.view_states.items() if vs.volume.name == "ct_task.nii.gz"]




@pytest.mark.skipif(platform.system() == "Windows", reason="Unix-specific test")
def test_gui_interaction_modifiers(headless_gui_app, monkeypatch):
    """Verifies that holding the Ctrl key changes the mouse scroll from Slicing to Zooming."""
    import sys
    monkeypatch.setattr(sys, "platform", "linux")
    controller, gui, viewer, vs_id = headless_gui_app
    vs = viewer.view_state

    initial_zoom = vs.camera.zoom[viewer.orientation]
    initial_slice = vs.camera.slices[viewer.orientation]

    gui.interaction.update_trackers()  # the startup frame (clears the keys down at start)

    # 1. Ctrl pressed: down for ImGui, and a key press event
    monkeypatch.setattr(
        dpg, "is_key_down", lambda key: key in [dpg.mvKey_LControl, dpg.mvKey_RControl]
    )
    gui.interaction.on_key_press(None, dpg.mvKey_LControl, None)

    # Mock mouse position so the zoom focal point math doesn't crash
    monkeypatch.setattr(dpg, "get_drawing_mouse_pos", lambda: [250, 250])

    # Mock the hovered viewer because the headless UI has no real mouse
    monkeypatch.setattr(gui.interaction, "get_hovered_viewer", lambda: viewer)

    # Ensure modifiers are updated based on the mock
    gui.interaction.update_trackers()

    # 2. Simulate User scrolling the mouse wheel (delta = 1)
    gui.interaction.on_mouse_scroll(sender=None, app_data=1.0, user_data=None)

    # 3. Assert Zoom increased, but the Slice Index stayed exactly the same!
    assert vs.camera.zoom[viewer.orientation] > initial_zoom
    assert vs.camera.slices[viewer.orientation] == initial_slice


def test_zoom_to_cursor_no_drift(headless_gui_app, monkeypatch):
    """
    Regression test: rapid zoom-in then zoom-out (key-repeat, no render between)
    must not drift the pan anchor away from the mouse position.

    Root cause: get_center_physical_coord() called inside on_zoom() has a side effect —
    it calls mapper.update(win_w, win_h) but the render uses canvas_w = win_w - pad.
    Without the fix, the second zoom event uses a corrupted mapper.pmin, shifting the
    pan by ~0.3-0.5 px per in+out pair.
    """
    controller, gui, viewer, vs_id = headless_gui_app

    # Wire image through the layout path so view_state/volume are initialised
    controller.layout["V1"] = vs_id
    controller.tick()
    viewer = controller.viewers["V1"]
    gui.set_context_viewer(viewer)

    assert viewer.volume is not None, "fixture did not load a volume"

    # Manually prime the mapper to a valid canvas state.
    # _get_window_dims() returns (0,0) in headless tests so tick() never calls
    # mapper.update(); we replicate what the render path would do.
    viewer.quad_w, viewer.quad_h = 500, 500
    canvas_w, canvas_h = viewer._get_canvas_size()
    sw, sh = viewer.volume.get_physical_aspect_ratio(viewer.orientation)
    shape = viewer.get_slice_shape()
    viewer.mapper.update(canvas_w, canvas_h, shape[1], shape[0], sw, sh, viewer.zoom, viewer.pan_offset)

    # Put the mouse at a clearly off-center position to maximise drift from any pmin error
    monkeypatch.setattr(dpg, "get_drawing_mouse_pos", lambda: [120.0, 180.0])

    initial_pan = list(viewer.pan_offset)
    initial_zoom = viewer.zoom

    # Simulate key-repeat: zoom-in then zoom-out with no render between them
    viewer.on_zoom("in")
    viewer.on_zoom("out")

    # Pan must return to its starting value (within floating-point tolerance)
    assert abs(viewer.pan_offset[0] - initial_pan[0]) < 0.01, (
        f"pan_offset[0] drifted: {initial_pan[0]:.4f} → {viewer.pan_offset[0]:.4f}"
    )
    assert abs(viewer.pan_offset[1] - initial_pan[1]) < 0.01, (
        f"pan_offset[1] drifted: {initial_pan[1]:.4f} → {viewer.pan_offset[1]:.4f}"
    )

    # Zoom must also return to its starting value
    assert abs(viewer.zoom - initial_zoom) < 1e-9, (
        f"zoom drifted: {initial_zoom} → {viewer.zoom}"
    )

    # Mapper must be in canvas state (not win state) after on_zoom
    canvas_w, canvas_h = viewer._get_canvas_size()
    assert canvas_w > 0
    sw, sh = viewer.volume.get_physical_aspect_ratio(viewer.orientation)
    shape = viewer.get_slice_shape()
    from vvv.ui.viewer import ViewportMapper
    expected = ViewportMapper()
    expected.update(canvas_w, canvas_h, shape[1], shape[0], sw, sh, viewer.zoom, viewer.pan_offset)
    assert abs(viewer.mapper.pmin[0] - expected.pmin[0]) < 0.01, (
        f"mapper not in canvas state after on_zoom: "
        f"got pmin[0]={viewer.mapper.pmin[0]:.4f}, expected {expected.pmin[0]:.4f}"
    )


def test_gui_sidebar_text_outputs(headless_gui_app):
    """Verifies that the GUI successfully formats and renders text back to the user."""
    controller, gui, viewer, vs_id = headless_gui_app

    # 1. Create the UI text nodes if they don't exist in the headless context
    if not dpg.does_item_exist("dummy_window"):
        with dpg.window(tag="dummy_window"):
            if not dpg.does_item_exist("info_phys_coord"):
                dpg.add_text("", tag="info_phys_coord")
            if not dpg.does_item_exist("info_value"):
                dpg.add_text("", tag="info_value")

    # 2. Simulate clicking in the middle of the image (Voxel 2,2,2)
    viewer.set_orientation(ViewMode.AXIAL)
    viewer.update_crosshair_data(pix_x=2.5, pix_y=2.5)

    # 3. Force the GUI to update its text nodes based on the crosshair
    gui.update_sidebar_crosshair(viewer)
    gui.update_sidebar_info(viewer)

    # 4. Read the actual UI strings displayed to the user!
    coord_text = dpg.get_value("info_phys")
    val_text = dpg.get_value("info_val")

    # The synthetic volume has 1.0 spacing and 0,0,0 origin.
    # Voxel 2,2,2 is exactly physical coordinate 2.0, 2.0, 2.0
    assert "2 2 2" in coord_text
    # The synthetic volume is filled with 100.0 values
    assert "100" in val_text


def test_gui_roi_filtering_and_bulk_actions(headless_gui_app, synthetic_volume_factory):
    """Verifies that bulk ROI actions (Hide All) safely ignore filtered-out ROIs."""
    controller, gui, viewer, base_id = headless_gui_app
    vs = viewer.view_state

    # 1. Load 3 ROIs with distinct names
    roi1 = controller.roi.load_binary_mask(base_id, synthetic_volume_factory("apple.nii.gz", val=1.0), name="Apple")
    roi2 = controller.roi.load_binary_mask(base_id, synthetic_volume_factory("banana.nii.gz", val=1.0), name="Banana")
    roi3 = controller.roi.load_binary_mask(base_id, synthetic_volume_factory("apricot.nii.gz", val=1.0), name="Apricot")

    # All should be visible by default
    assert all(vs.rois[r].visible for r in [roi1, roi2, roi3])

    # Get ROI plugin
    roi_plugin = next((p for p in gui.plugins if p.plugin_id == "roi_plugin"), None)
    assert roi_plugin is not None
    roi_ui = roi_plugin._ui

    # 2. Simulate User typing "ap" into the filter box (matches Apple and Apricot)
    roi_ui.on_roi_filter_changed(None, "ap", None)

    # 3. Simulate User clicking "Hide All"
    roi_ui.on_roi_hide_all(None, None, None)

    # 4. Assert that ONLY the filtered items were acted upon!
    assert vs.rois[roi1].visible is False  # Apple hidden
    assert vs.rois[roi3].visible is False  # Apricot hidden
    assert vs.rois[roi2].visible is True   # Banana was hidden by filter, so it was protected!


def test_gui_dicom_not_in_sidebar(headless_gui_app):
    """Verifies that the DICOM Browser plugin is not listed in vertical navigation by default."""
    controller, gui, _, _ = headless_gui_app

    # Ensure context exists
    if not dpg.is_dearpygui_running():
        dpg.create_context()

    # Rebuild nav panel and assert dicom_plugin is NOT in nav items
    gui.build_vertical_nav()
    nav_tags = [tag for _, tag in gui.nav_items]
    assert "dicom_plugin" not in nav_tags


def test_synced_viewers_same_image_zoom_stable(headless_gui_app, monkeypatch):
    """
    Regression test: verify that having two synced viewers displaying the same image
    does not trigger a zoom feedback loop during dragging/panning.
    """
    controller, gui, viewer1, vs_id = headless_gui_app

    # 1. Setup layout: both V1 and V4 show the same image
    controller.layout["V1"] = vs_id
    controller.layout["V4"] = vs_id

    controller.tick()

    viewer1 = controller.viewers["V1"]
    viewer2 = controller.viewers["V4"]

    # 2. Both viewers display AXIAL orientation
    viewer1.orientation = ViewMode.AXIAL
    viewer2.orientation = ViewMode.AXIAL

    # 3. Put both viewers in the same sync group (their viewstate shares this)
    vs = viewer1.view_state
    assert vs == viewer2.view_state
    vs.sync_group = 1

    # 4. Give them different canvas sizes (forces different base_scale)
    viewer1.quad_w, viewer1.quad_h = 400, 400
    viewer2.quad_w, viewer2.quad_h = 500, 500

    # Manually update their mappers to establish valid pmin/pmax bounds and base_scale
    for v in [viewer1, viewer2]:
        canvas_w, canvas_h = v._get_canvas_size()
        sw, sh = v.volume.get_physical_aspect_ratio(v.orientation)
        shape = v.get_slice_shape()
        v.mapper.update(canvas_w, canvas_h, shape[1], shape[0], sw, sh, v.zoom, v.pan_offset)
        v.last_consumed_ppm = v.get_pixels_per_mm()
        cent = v.get_center_physical_coord()
        if cent is not None:
            v.last_consumed_center = list(cent)

    # Mock mouse pos and click state for drag simulation
    mouse_pos = [100.0, 100.0]
    monkeypatch.setattr(dpg, "get_mouse_pos", lambda local=False: mouse_pos)
    monkeypatch.setattr(
        dpg, "is_mouse_button_down", lambda button: button == dpg.mvMouseButton_Left
    )
    gui.interaction.modifiers["ctrl"] = True

    # Start panning drag on viewer1
    viewer1.on_mouse_down()

    # Change mouse pos to simulate a drag of 50, 50 px
    mouse_pos[0] += 50.0
    mouse_pos[1] += 50.0

    initial_zoom = viewer1.zoom

    # Trigger drag
    viewer1.on_drag(None)

    # Run the camera sync application on both viewers directly.
    # viewer1 is the source, and viewer2 is the target.
    # With decoupled zoom/pan keys, viewer2 should be able to update its local zoom/pan
    # to stay physically synced with viewer1 without modifying viewer1's zoom/pan.
    viewer1._apply_camera_sync(vs)
    viewer2._apply_camera_sync(vs)

    # 1. Assert that the drag source's zoom did not change (no feedback loop)
    assert abs(viewer1.zoom - initial_zoom) < 1e-9, (
        f"zoom feedback loop occurred: zoom shifted from {initial_zoom} to {viewer1.zoom}"
    )

    # 2. Assert that the synced target's zoom successfully updated to stay physically synced
    # Calculate base scale dynamically to avoid padding/margin constant differences
    def calc_base_scale(v):
        canvas_w, canvas_h = v._get_canvas_size()
        sw, sh = v.volume.get_physical_aspect_ratio(v.orientation)
        shape = v.get_slice_shape()
        real_w, real_h = shape[1], shape[0]
        mm_w, mm_h = real_w * sw, real_h * sh
        target_w = canvas_w - v.mapper.margin_left * 2.0
        target_h = canvas_h - v.mapper.margin_top * 2.0
        return min(target_w / mm_w, target_h / mm_h)

    base_scale_1 = calc_base_scale(viewer1)
    base_scale_2 = calc_base_scale(viewer2)
    expected_viewer2_zoom = initial_zoom * (base_scale_1 / base_scale_2)

    assert abs(viewer2.zoom - expected_viewer2_zoom) < 1e-5, (
        f"viewer2 failed to sync physical scale: got {viewer2.zoom:.4f}, expected {expected_viewer2_zoom:.4f}"
    )


def test_gui_roi_plugin_hides_active_viewer(headless_gui_app):
    """Verifies that selecting the ROI plugin tab hides the Active Viewer panel."""
    controller, gui, _, _ = headless_gui_app

    # Ensure context exists
    if not dpg.is_dearpygui_running():
        dpg.create_context()

    # Create UI panels so av_panel exists
    if not dpg.does_item_exist("av_panel"):
        with dpg.window(tag="PrimaryWindow"):
            dpg.add_child_window(tag="av_panel")

    # Initial state (on Images tab) -> Active Viewer is shown
    gui.on_nav_clicked(None, None, "tab_images")
    assert gui._hide_av_panel is False
    assert dpg.is_item_shown("av_panel")

    # Select ROI Plugin -> Active Viewer is hidden
    gui.on_nav_clicked(None, None, "roi_plugin")
    assert gui._hide_av_panel is True
    assert dpg.is_item_shown("av_panel") is False

    # Select Dose Plugin -> Active Viewer is hidden
    gui.on_nav_clicked(None, None, "dose_plugin")
    assert gui._hide_av_panel is True
    assert dpg.is_item_shown("av_panel") is False

    # Select Intensity Plugin -> Active Viewer is hidden
    gui.on_nav_clicked(None, None, "intensity_plugin")
    assert gui._hide_av_panel is True
    assert dpg.is_item_shown("av_panel") is False

    # Switch back to Images -> Active Viewer is shown again
    gui.on_nav_clicked(None, None, "tab_images")
    assert gui._hide_av_panel is False
    assert dpg.is_item_shown("av_panel")

    dpg.delete_item("PrimaryWindow")


def test_gui_roi_plugin_resizes_list_window(headless_gui_app):
    """Verifies that the ROI plugin list window is correctly resized on window resize."""
    from unittest.mock import patch
    controller, gui, _, _ = headless_gui_app

    if not dpg.is_dearpygui_running():
        dpg.create_context()

    window_tag = "PrimaryWindow_test_resize"
    created_window = False
    created_items = []

    if not dpg.does_item_exist(window_tag):
        dpg.add_window(tag=window_tag)
        created_window = True

    for tag in ["top_panel", "roi_plugin_roi_list_window", "roi_plugin_roi_detail_window"]:
        if not dpg.does_item_exist(tag):
            dpg.add_child_window(tag=tag, parent=window_tag)
            created_items.append(tag)

    if not dpg.does_item_exist("roi_plugin_roi_detail_header_group"):
        dpg.add_group(tag="roi_plugin_roi_detail_header_group", parent=window_tag)
        created_items.append("roi_plugin_roi_detail_header_group")

    # Mock viewport dimensions
    with patch('dearpygui.dearpygui.get_viewport_client_width', return_value=1000), \
         patch('dearpygui.dearpygui.get_viewport_client_height', return_value=800):
        # Configure layout variables
        gui.ui_cfg["layout"]["nav_panel_w"] = 100
        gui.ui_cfg["layout"]["left_inner_m"] = 5
        gui.ui_cfg["layout"]["right_inner_m"] = 5
        gui.ui_cfg["layout"]["sidebar_gap"] = 5
        gui.ui_cfg["layout"]["panel_ch_h"] = 100
        gui.ui_cfg["layout"]["panel_av_h"] = 100
        gui.ui_cfg["layout"]["roi_detail_h"] = 300

        # Set ROI plugin active
        gui._hide_av_panel = True

        # Resize with detail panel hidden
        dpg.configure_item("roi_plugin_roi_detail_header_group", show=False)
        gui.on_window_resize()

        h_hidden = dpg.get_item_height("roi_plugin_roi_list_window")

        # Resize with detail panel shown
        dpg.configure_item("roi_plugin_roi_detail_header_group", show=True)
        gui.on_window_resize()

        h_shown = dpg.get_item_height("roi_plugin_roi_list_window")

        assert h_hidden is not None
        assert h_shown is not None
        # The list window height when detail is hidden should be larger than when detail is shown
        assert h_hidden > h_shown

    # Clean up created items
    for tag in reversed(created_items):
        if dpg.does_item_exist(tag):
            dpg.delete_item(tag)
    if created_window and dpg.does_item_exist(window_tag):
        dpg.delete_item(window_tag)


def test_gui_profiles_checkbox_sync(headless_gui_app):
    """Verifies that the main Profiles checkbox and the Profile plugin checkbox toggle each other."""
    controller, gui, viewer, vs_id = headless_gui_app
    vs = viewer.view_state

    # 1. Retrieve the profile plugin
    profile_plugin = next(p for p in gui.plugins if p.plugin_id == "profile_plugin")
    plugin_chk_tag = profile_plugin._ui._t("check_show_profiles")

    # Ensure items exist
    assert dpg.does_item_exist("check_profiles")
    assert dpg.does_item_exist(plugin_chk_tag)

    # Initially they should both be True (the default)
    assert vs.camera.show_profiles is True
    assert dpg.get_value("check_profiles") is True
    assert dpg.get_value(plugin_chk_tag) is True

    # 2. Simulate User untoggling the main check_profiles checkbox
    gui.on_visibility_toggle(sender="check_profiles", value=False, user_data="profiles")

    # Assert model updated
    assert vs.camera.show_profiles is False

    # Simulate the GUI update loop (plugin updates run if ui_needs_refresh is True)
    assert controller.ui_needs_refresh is True
    if gui.plugin_api.is_dirty:
        for plugin in gui.plugins:
            if plugin.plugin_id == "profile_plugin":
                plugin.update(gui.plugin_api)

    # Now verify the plugin checkbox has updated to False
    assert dpg.get_value(plugin_chk_tag) is False

    # Clear ui_needs_refresh
    controller.ui_needs_refresh = False

    # 3. Simulate User toggling the plugin checkbox back to True
    profile_plugin._ui.on_show_profiles_changed(sender=plugin_chk_tag, app_data=True, user_data=None)

    # Assert model updated
    assert vs.camera.show_profiles is True

    # Check that main check_profiles checkbox has updated to True
    assert dpg.get_value("check_profiles") is True
    assert controller.ui_needs_refresh is True


def test_gui_pan_drag_lock_and_modifier_release(headless_gui_app, monkeypatch):
    """Verifies that starting a drag with Cmd/Ctrl locks pan mode even if modifiers are released."""
    controller, gui, viewer, vs_id = headless_gui_app

    # Mock hovered viewer and mouse button state
    monkeypatch.setattr(gui.interaction, "get_hovered_viewer", lambda: viewer)
    monkeypatch.setattr(
        dpg, "is_mouse_button_down", lambda button: button == dpg.mvMouseButton_Left
    )

    # 1. Start drag (mouse down) on viewer while Ctrl is active
    gui.interaction.modifiers["ctrl"] = True
    gui.interaction.on_mouse_click(None, dpg.mvMouseButton_Left, None)
    assert viewer.is_pan_drag is True

    # 2. Release the Ctrl key mid-drag
    gui.interaction.modifiers["ctrl"] = False

    # 3. Simulate dragging the mouse
    mouse_pos = [100.0, 100.0]
    monkeypatch.setattr(dpg, "get_mouse_pos", lambda local=False: mouse_pos)

    # Trigger drag: it should still perform panning (is_pan_drag remains True)
    viewer.on_drag(None)
    assert viewer.is_pan_drag is True

    # 4. Trigger release: clears is_pan_drag
    gui.interaction.on_mouse_release(None, 0, None)
    assert viewer.is_pan_drag is False


def test_gui_viewport_layouts(headless_gui_app):
    """Verifies that changing viewport layouts updates visibility and dimensions."""
    controller, gui, viewer, vs_id = headless_gui_app

    # Ensure windows exist in the headless DPG context
    created_windows = []
    for tag in ["V1", "V2", "V3", "V4"]:
        win_tag = f"win_{tag}"
        if not dpg.does_item_exist(win_tag):
            dpg.add_child_window(tag=win_tag)
            created_windows.append(win_tag)

    try:
        # Ensure image_list_container exists
        if not dpg.does_item_exist("image_list_container"):
            dpg.add_group(tag="image_list_container")

        from vvv.ui.ui_image_list import refresh_image_list_ui

        # 1. Default layout should be "4"
        assert gui.active_layout == "4"
        refresh_image_list_ui(gui)
        assert dpg.does_item_exist(f"cb_{vs_id}_V1") is True
        assert dpg.does_item_exist(f"cb_{vs_id}_V2") is True
        assert dpg.does_item_exist(f"cb_{vs_id}_V3") is True
        assert dpg.does_item_exist(f"cb_{vs_id}_V4") is True

        # 2. Switch to 2-viewer layout
        gui.set_viewport_layout("2")
        assert gui.active_layout == "2"
        assert dpg.is_item_shown("win_V1") is True
        assert dpg.is_item_shown("win_V2") is True
        assert dpg.is_item_shown("win_V3") is False
        assert dpg.is_item_shown("win_V4") is False
        
        refresh_image_list_ui(gui)
        assert dpg.does_item_exist(f"cb_{vs_id}_V1") is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V1")["enabled"] is True
        assert dpg.does_item_exist(f"cb_{vs_id}_V2") is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V2")["enabled"] is True
        assert dpg.does_item_exist(f"cb_{vs_id}_V3") is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V3")["enabled"] is False
        assert dpg.does_item_exist(f"cb_{vs_id}_V4") is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V4")["enabled"] is False

        # 3. Switch to 1-viewer layout
        gui.set_viewport_layout("1")
        assert gui.active_layout == "1"
        assert dpg.is_item_shown("win_V1") is True
        assert dpg.is_item_shown("win_V2") is False
        assert dpg.is_item_shown("win_V3") is False
        assert dpg.is_item_shown("win_V4") is False

        refresh_image_list_ui(gui)
        assert dpg.does_item_exist(f"cb_{vs_id}_V1") is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V1")["enabled"] is True
        assert dpg.does_item_exist(f"cb_{vs_id}_V2") is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V2")["enabled"] is False
        assert dpg.does_item_exist(f"cb_{vs_id}_V3") is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V3")["enabled"] is False
        assert dpg.does_item_exist(f"cb_{vs_id}_V4") is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V4")["enabled"] is False

        # 4. Switch back to 4-viewer layout
        gui.set_viewport_layout("4")
        assert gui.active_layout == "4"
        assert dpg.is_item_shown("win_V1") is True
        assert dpg.is_item_shown("win_V2") is True
        assert dpg.is_item_shown("win_V3") is True
        assert dpg.is_item_shown("win_V4") is True

    finally:
        # Clean up created child windows and container
        for win_tag in created_windows:
            if dpg.does_item_exist(win_tag):
                dpg.delete_item(win_tag)
        if dpg.does_item_exist("image_list_container"):
            dpg.delete_item("image_list_container")


def test_gui_center_view_synchronization(headless_gui_app, monkeypatch):
    """Verifies that action_center_view centers immediately and propagates the camera to synced viewers."""
    controller, gui, viewer, vs_id = headless_gui_app

    # Set up two viewers in the same spatial sync group (group 1)
    v1 = controller.viewers["V1"]
    v2 = controller.viewers["V2"]
    
    # Initialize some dummy view state
    v1.set_image(vs_id)
    v2.set_image(vs_id)
    
    # Set the same orientation to ensure identical pixel space pan_offsets
    v2.orientation = v1.orientation
    
    # Configure layout map so target_id matches image_id in tick()
    controller.layout["V1"] = vs_id
    # Ensure layout has V2 mapped as well so drop_image is not called
    controller.layout["V2"] = vs_id

    # Mock window dimensions and visibility to bypass DPG headless limits and make sure tick doesn't early-return False
    monkeypatch.setattr(v1, "_get_window_dims", lambda: (400, 400))
    monkeypatch.setattr(v2, "_get_window_dims", lambda: (400, 400))
    # Explicitly mock _get_canvas_size to bypass any padding calculations
    monkeypatch.setattr(v1, "_get_canvas_size", lambda: (400, 400))
    monkeypatch.setattr(v2, "_get_canvas_size", lambda: (400, 400))
    
    # Mock dpg.is_item_shown / does_item_exist / configure_item / set_value / draw_image to return safely so tick does not fail on mock items
    import dearpygui.dearpygui as dpg
    monkeypatch.setattr(dpg, "does_item_exist", lambda item: True)
    monkeypatch.setattr(dpg, "is_item_shown", lambda item: True)
    monkeypatch.setattr(dpg, "configure_item", lambda item, **kwargs: None)
    monkeypatch.setattr(dpg, "set_value", lambda item, value, **kwargs: None)
    monkeypatch.setattr(dpg, "draw_image", lambda texture_tag, pmin, pmax, **kwargs: "mock_image_node")

    vs = controller.view_states[vs_id]
    vs.sync_group = 1
    
    # Manually offset the pan to simulate user panning
    v1.quad_w, v1.quad_h = 400, 400
    v2.quad_w, v2.quad_h = 400, 400
    v1.pan_offset = [100.0, 50.0]
    v2.pan_offset = [200.0, 150.0]
    v1.zoom = 2.0
    v2.zoom = 2.0

    # Ensure crosshair coordinate is set
    import numpy as np
    vs.camera.crosshair_voxel = [10, 10, 10]
    vs.camera.crosshair_phys_coord = vs.volume.voxel_coord_to_physic_coord(np.array([10.0, 10.0, 10.0]))

    # Trigger action_center_view on V1
    v1.action_center_view()

    # V1 should have centered immediately
    assert v1.needs_recenter is False
    assert v1.pan_offset != [100.0, 50.0]
    
    # Tick V2 so it consumes the propagated camera target
    v2.tick()
    
    # The new centered pan_offset should have propagated to V2 (with small numerical/floating tolerance due to different projection paths)
    np.testing.assert_allclose(v2.pan_offset, v1.pan_offset, rtol=1e-2, atol=5.0)
    assert v2.zoom == v1.zoom


def test_landmark_goto_pans_synced_other_image(
    headless_gui_app, synthetic_volume_factory, monkeypatch
):
    """Regression: clicking 'goto' on a landmark must pan OTHER synced viewers
    (showing a different image in the same sync group), not just move their
    crosshair — mirroring what pressing 'c' (center view) already does."""
    from vvv.plugins.landmark.landmark_state import Landmark

    controller, gui, viewer1, vs1_id = headless_gui_app

    # Load a second image into V2.
    path2 = synthetic_volume_factory("img2.nii.gz", val=200.0)
    vs2_id = controller.file.load_image(path2)
    viewer2 = controller.viewers["V2"]
    viewer2.set_image(vs2_id)
    viewer2.orientation = viewer1.orientation

    # Put both images in the same spatial sync group.
    vs1 = controller.view_states[vs1_id]
    vs2 = controller.view_states[vs2_id]
    vs1.sync_group = 1
    vs2.sync_group = 1

    # Prime headless geometry (tick() can't compute canvas size without a real
    # DPG window/viewport), same approach as test_gui_center_view_synchronization.
    for v in (viewer1, viewer2):
        monkeypatch.setattr(v, "_get_window_dims", lambda: (400, 400))
        monkeypatch.setattr(v, "_get_canvas_size", lambda: (400, 400))
        v.quad_w, v.quad_h = 400, 400
        canvas_w, canvas_h = v._get_canvas_size()
        sw, sh = v.volume.get_physical_aspect_ratio(v.orientation)
        shape = v.get_slice_shape()
        v.mapper.update(canvas_w, canvas_h, shape[1], shape[0], sw, sh, v.zoom, v.pan_offset)
        v.last_consumed_ppm = v.get_pixels_per_mm()
        cent = v.get_center_physical_coord()
        if cent is not None:
            v.last_consumed_center = list(cent)

    monkeypatch.setattr(dpg, "does_item_exist", lambda item: True)
    monkeypatch.setattr(dpg, "is_item_shown", lambda item: True)
    monkeypatch.setattr(dpg, "configure_item", lambda item, **kwargs: None)
    monkeypatch.setattr(dpg, "set_value", lambda item, value, **kwargs: None)
    monkeypatch.setattr(
        dpg, "draw_image", lambda texture_tag, pmin, pmax, **kwargs: "mock_image_node"
    )

    # Give both viewers an off-center pan so a real re-centering has to move them.
    viewer1.pan_offset = [100.0, 50.0]
    viewer2.pan_offset = [100.0, 50.0]

    # Add a landmark to image1, away from the current crosshair.
    lm = Landmark(id="lm_far", name="Target", pt_phys=[8.0, 12.0, 5.0])
    vs1.landmarks[lm.id] = lm

    landmark_plugin = next(p for p in gui.plugins if p.plugin_id == "landmark_plugin")
    landmark_plugin._controller.center_on_landmark(lm.id, image_id=vs1_id)

    # viewer1 (the one the landmark belongs to) is re-panned directly.
    assert viewer1.pan_offset != [100.0, 50.0]

    # image2's ViewState must have received a camera target from the sync broadcast...
    assert vs2.camera.target_center is not None

    # ...and consuming it on the next tick must actually re-pan viewer2 — not
    # just leave its crosshair moved with a stale pan_offset (the reported bug).
    prev_v2_pan = list(viewer2.pan_offset)
    viewer2.tick()
    assert viewer2.pan_offset != prev_v2_pan


def test_is_mouse_on_slice_slider_scoped_to_own_viewer(headless_gui_app, monkeypatch):
    """Regression: a stale hover/active state on one viewer's slice slider must
    not swallow clicks/drags on a DIFFERENT viewer — the check was ignoring
    its `viewer` argument and scanning all 4 sliders regardless of which
    viewer the click actually landed on."""
    controller, gui, viewer1, vs_id = headless_gui_app
    viewer2 = controller.viewers["V2"]

    # Simulate V2's slider being stuck hovered/active (e.g. after a drag that
    # didn't cleanly release focus), while the user is now clicking on V1.
    monkeypatch.setattr(
        dpg, "does_item_exist", lambda tag: tag in ("win_slider_V1", "win_slider_V2")
    )
    monkeypatch.setattr(dpg, "is_item_shown", lambda tag: True)
    monkeypatch.setattr(
        dpg, "is_item_hovered", lambda tag: tag in ("win_slider_V2", "slider_slice_V2")
    )
    monkeypatch.setattr(dpg, "is_item_active", lambda tag: tag == "slider_slice_V2")

    # V1's click must NOT be swallowed by V2's stuck slider state.
    assert gui.interaction._is_mouse_on_slice_slider(viewer1) is False
    # V2's own click is still correctly recognized as being on its slider.
    assert gui.interaction._is_mouse_on_slice_slider(viewer2) is True


def test_update_trackers_self_heals_stray_active_border(headless_gui_app, monkeypatch):
    """Regression: exactly one viewer window must show the active (green)
    border. If some transient glitch left a second, non-active viewer's
    window bound to the active theme, the next tracker tick must correct it."""
    controller, gui, viewer1, vs_id = headless_gui_app

    created_windows = []
    for tag in ["V1", "V2"]:
        win_tag = f"win_{tag}"
        if not dpg.does_item_exist(win_tag):
            dpg.add_child_window(tag=win_tag)
            created_windows.append(win_tag)

    try:
        gui.set_context_viewer(viewer1)

        # Simulate the bug: V2 (not the active viewer) is stuck with the
        # active border theme bound to its window.
        dpg.bind_item_theme("win_V2", "active_black_viewer_theme")

        monkeypatch.setattr(dpg, "is_key_down", lambda key: False)
        monkeypatch.setattr(gui.interaction, "get_hovered_viewer", lambda: None)

        gui.interaction.update_trackers()

        # V1 (the active viewer) must show the active theme...
        assert dpg.get_item_theme("win_V1") == "active_black_viewer_theme"
        # ...and V2 must have been corrected back to the inactive theme.
        assert dpg.get_item_theme("win_V2") == "black_viewer_theme"
    finally:
        for win_tag in created_windows:
            if dpg.does_item_exist(win_tag):
                dpg.delete_item(win_tag)


def test_gui_viewport_layouts_dynamic_active(headless_gui_app):
    """Verifies that changing viewport layouts dynamically targets the active viewer (e.g. V3)."""
    controller, gui, viewer, vs_id = headless_gui_app

    # Ensure windows exist in the headless DPG context
    created_windows = []
    for tag in ["V1", "V2", "V3", "V4"]:
        win_tag = f"win_{tag}"
        if not dpg.does_item_exist(win_tag):
            dpg.add_child_window(tag=win_tag)
            created_windows.append(win_tag)

    try:
        # Ensure image_list_container exists
        if not dpg.does_item_exist("image_list_container"):
            dpg.add_group(tag="image_list_container")

        from vvv.ui.ui_image_list import refresh_image_list_ui

        # Make V3 the active context viewer
        gui.context_viewer = controller.viewers["V3"]

        # 1. Switch to 2-viewer layout: should show V3 (active) and V4 (next)
        gui.set_viewport_layout("2")
        assert gui.active_layout == "2"
        assert dpg.is_item_shown("win_V1") is False
        assert dpg.is_item_shown("win_V2") is False
        assert dpg.is_item_shown("win_V3") is True
        assert dpg.is_item_shown("win_V4") is True

        refresh_image_list_ui(gui)
        assert dpg.get_item_configuration(f"cb_{vs_id}_V1")["enabled"] is False
        assert dpg.get_item_configuration(f"cb_{vs_id}_V2")["enabled"] is False
        assert dpg.get_item_configuration(f"cb_{vs_id}_V3")["enabled"] is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V4")["enabled"] is True

        # 2. Switch to 1-viewer layout: should show only V3
        gui.set_viewport_layout("1")
        assert gui.active_layout == "1"
        assert dpg.is_item_shown("win_V1") is False
        assert dpg.is_item_shown("win_V2") is False
        assert dpg.is_item_shown("win_V3") is True
        assert dpg.is_item_shown("win_V4") is False

        refresh_image_list_ui(gui)
        assert dpg.get_item_configuration(f"cb_{vs_id}_V1")["enabled"] is False
        assert dpg.get_item_configuration(f"cb_{vs_id}_V2")["enabled"] is False
        assert dpg.get_item_configuration(f"cb_{vs_id}_V3")["enabled"] is True
        assert dpg.get_item_configuration(f"cb_{vs_id}_V4")["enabled"] is False

    finally:
        # Clean up created child windows and container
        for win_tag in created_windows:
            if dpg.does_item_exist(win_tag):
                dpg.delete_item(win_tag)
        if dpg.does_item_exist("image_list_container"):
            dpg.delete_item("image_list_container")


def test_gui_per_image_last_tool_memory(headless_gui_app, synthetic_volume_factory):
    """Verifies that switching the active viewer restores the tool tab last used
    on that image, while a never-before-seen image inherits the current tab
    instead of resetting."""
    controller, gui, viewer1, vs1_id = headless_gui_app

    # Image1 (V1) is already the context viewer, seeded at "tab_images".
    assert gui.last_tab_for_image[vs1_id] == "tab_images"

    # User switches to Landmarks while Image1 is active.
    gui.on_nav_clicked(None, None, "landmark_plugin")
    assert gui.last_tab_for_image[vs1_id] == "landmark_plugin"

    # Load a second image into V2 and make it active for the first time:
    # it has no recorded tool yet, so it should just inherit the current tab.
    path2 = synthetic_volume_factory("img2.nii.gz", val=200.0)
    vs2_id = controller.file.load_image(path2)
    viewer2 = controller.viewers["V2"]
    viewer2.set_image(vs2_id)
    gui.set_context_viewer(viewer2)
    assert gui.active_tab == "landmark_plugin"
    assert gui.last_tab_for_image[vs2_id] == "landmark_plugin"

    # User switches to ROI while Image2 is active.
    gui.on_nav_clicked(None, None, "roi_plugin")
    assert gui.last_tab_for_image[vs2_id] == "roi_plugin"

    # Switching back to Image1 restores Landmarks.
    gui.set_context_viewer(viewer1)
    assert gui.active_tab == "landmark_plugin"

    # Switching back to Image2 restores ROI.
    gui.set_context_viewer(viewer2)
    assert gui.active_tab == "roi_plugin"

    # Removing an image cleans up its recorded tool.
    gui.notify_plugins_image_removed(vs1_id)
    assert vs1_id not in gui.last_tab_for_image


@pytest.mark.skipif(platform.system() == "Windows", reason="Unix-specific test")
def test_gui_active_image_path_shown_in_menu_bar(headless_gui_app, synthetic_volume_factory):
    """Verifies the centered label in the top menu bar reflects the active
    viewer's full file path, updates on viewer switch, and clears when the
    active viewer has no image."""
    controller, gui, viewer1, vs1_id = headless_gui_app
    vol1 = controller.volumes[vs1_id]

    assert gui._active_image_path_full == vol1.path
    assert dpg.get_value("active_image_path_tooltip_text") == f"{vol1.path}\n(click to copy)"
    assert dpg.get_value("active_image_path_text") == vol1.path

    # Switching the active viewer updates the label to the new image's path.
    path2 = synthetic_volume_factory("img2.nii.gz", val=200.0)
    vs2_id = controller.file.load_image(path2)
    viewer2 = controller.viewers["V2"]
    viewer2.set_image(vs2_id)
    gui.set_context_viewer(viewer2)
    vol2 = controller.volumes[vs2_id]
    assert vol2.path != vol1.path
    assert gui._active_image_path_full == vol2.path
    assert dpg.get_value("active_image_path_text") == vol2.path

    # A viewer with no image clears the label.
    empty_viewer = controller.viewers["V3"]
    gui.set_context_viewer(empty_viewer)
    assert gui._active_image_path_full == ""
    assert dpg.get_value("active_image_path_text") == ""


def test_gui_active_image_path_home_shortening_and_copy(headless_gui_app, monkeypatch):
    """Verifies the absolute path is shortened with '~' for paths under the
    user's home directory (cross-platform via os.path.expanduser), and that
    clicking the label copies the full displayed path to the clipboard."""
    controller, gui, viewer1, vs1_id = headless_gui_app

    home = os.path.expanduser("~")
    inside_home = os.path.join(home, "scans", "patient1.nii.gz")
    assert gui._format_home_relative_abs_path(inside_home) == os.path.join(
        "~", "scans", "patient1.nii.gz"
    )

    outside_home = os.path.abspath("/some/other/place/img.nii.gz")
    assert gui._format_home_relative_abs_path(outside_home) == outside_home

    assert gui._format_home_relative_abs_path("") == ""
    assert gui._format_home_relative_abs_path(None) == ""

    copied = {}
    monkeypatch.setattr(
        dpg, "set_clipboard_text", lambda text: copied.setdefault("text", text)
    )
    gui._active_image_path_full = "~/scans/patient1.nii.gz"
    gui.on_active_image_path_clicked(None, None, None)
    assert copied["text"] == "~/scans/patient1.nii.gz"


def test_image_display_name_consecutive(headless_gui_app, synthetic_volume_factory):
    """Test that image display names have consecutive indices regardless of next_image_id jumps, and rename strips prefixes."""
    controller, gui, viewer, vs_id1 = headless_gui_app

    # Load a second image
    img_path2 = synthetic_volume_factory("img2.nii.gz", val=50.0)
    vs_id2 = controller.file.load_image(img_path2)

    # Simulate ROI loads which increment next_image_id (e.g., by 130)
    controller.next_image_id += 130

    # Load a third image after the gap
    img_path3 = synthetic_volume_factory("img3.nii.gz", val=75.0)
    vs_id3 = controller.file.load_image(img_path3)

    # Verify indices in display names are (1), (2), (3) consecutive
    display_name1, _ = controller.get_image_display_name(vs_id1)
    display_name2, _ = controller.get_image_display_name(vs_id2)
    display_name3, _ = controller.get_image_display_name(vs_id3)

    assert display_name1.startswith("(1) ")
    assert display_name2.startswith("(2) ")
    assert display_name3.startswith("(3) ")

    # Rename an image with a prefix in the text field (as the user might do)
    # Simulator for on_rename
    import re
    input_val = "(2) modified_name.nii.gz"
    clean_name = re.sub(r"^\(\d+\)\s*", "", input_val)
    vol = controller.volumes.get(vs_id2)
    vol.name = clean_name

    # Check that vol.name is clean (no prefix)
    assert vol.name == "modified_name.nii.gz"

    # But the display name still has the correct sequential prefix
    display_name2_new, _ = controller.get_image_display_name(vs_id2)
    assert display_name2_new == "(2) modified_name.nii.gz"


def test_tracker_background_panel_shows_and_sizes_with_text(headless_gui_app, monkeypatch):
    """Regression: the mouse-tracker readout needs a translucent background
    drawn behind it so it stays legible over bright image content, and must
    be hidden again once there's nothing to show. Drawn as drawlist items
    (like the legend/landmark badges) rather than a text widget wrapped in a
    child_window, since resizing a child_window every frame as the mouse
    moves caused visible flicker."""
    controller, gui, viewer, vs_id = headless_gui_app
    vs = viewer.view_state

    # build_main_layout() already created viewer.tracker_tag as a draw_node
    # inside win_V1's drawlist; this is just a defensive fallback in case a
    # prior test left the shared DPG context in a different state.
    if not dpg.does_item_exist(f"win_{viewer.tag}"):
        dpg.add_child_window(tag=f"win_{viewer.tag}")
    if not dpg.does_item_exist(viewer.tracker_tag):
        with dpg.drawlist(width=100, height=100, parent=f"win_{viewer.tag}"):
            dpg.add_draw_node(tag=viewer.tracker_tag)

    viewer.quad_h = 300

    # Force the "not locally hovered" path so update_tracker falls back to the
    # externally-propagated tracker target instead of live mouse hover.
    monkeypatch.setattr(viewer, "get_mouse_slice_coords", lambda *a, **k: (None, None))
    monkeypatch.setattr(dpg, "is_item_hovered", lambda tag: False)

    center = controller.get_volume_physical_center(viewer.volume)
    vs.camera.target_tracker_phys = center
    viewer._was_hovered = False
    viewer._last_tracker_state = None

    viewer.update_tracker()

    assert dpg.is_item_shown(viewer.tracker_tag) is True
    drawn_items = dpg.get_item_children(viewer.tracker_tag, slot=2)
    # A background rectangle plus at least one line of text.
    assert len(drawn_items) >= 2

    # Clearing the external target must hide the tracker readout again.
    viewer._last_tracker_state = None  # bust the throttle cache
    vs.camera.target_tracker_phys = None
    viewer.update_tracker()
    assert dpg.is_item_shown(viewer.tracker_tag) is False


def test_gui_window_title(headless_gui_app, synthetic_volume_factory):
    """Verifies that get_window_title dynamically reflects loaded images and active overlay."""
    controller, gui, viewer, vs1_id = headless_gui_app

    # 1. Single image loaded and active
    title = gui.get_window_title()
    assert "VVV --- 1 loaded image --- Active: " in title
    assert "base.nii.gz" in title

    # 2. Load a second image (pet)
    path2 = synthetic_volume_factory("pet.nii.gz", val=200.0)
    vs2_id = controller.file.load_image(path2)

    title2 = gui.get_window_title()
    assert "VVV --- 2 loaded images --- Active: " in title2
    assert "base.nii.gz" in title2

    # 3. Add pet as overlay to active viewer
    vol2 = controller.volumes[vs2_id]
    viewer.view_state.set_overlay(vs2_id, vol2)

    title3 = gui.get_window_title()
    assert "VVV --- 2 loaded images --- Active: " in title3
    assert "base.nii.gz + pet.nii.gz" in title3

    # 4. Remove all images
    controller.file.close_image(vs1_id)
    controller.file.close_image(vs2_id)
    gui.set_context_viewer(None)

    title4 = gui.get_window_title()
    assert title4 == "VVV --- 0 loaded images"


def test_active_viewer_toggle_fusion_info(headless_gui_app, synthetic_volume_factory):
    """Verifies that the Active Viewer panel toggle button switches between Base and Fusion info."""
    controller, gui, viewer, base_id = headless_gui_app

    # 1. Initially only base image loaded: toggle button is disabled, label is '\uf0ec'
    gui.update_sidebar_info(viewer)
    assert dpg.get_item_label("btn_toggle_info_fusion") == "\uf0ec"
    assert dpg.is_item_enabled("btn_toggle_info_fusion") is False
    assert "base.nii.gz" in dpg.get_value("input_info_name")

    # Verify tooltip is beginner-only
    gui.is_beginner_mode = False
    assert any(tag in gui.beginner_tags for tag in dpg.get_aliases() if "tooltip" in str(tag).lower()) or len(gui.beginner_tags) > 0

    # 2. Load a fusion image and assign as overlay
    fuse_path = synthetic_volume_factory("dose.nii.gz", val=50.0)
    fuse_id = controller.file.load_image(fuse_path)
    fuse_vol = controller.volumes[fuse_id]
    fuse_vol.unit = "Gy"
    viewer.view_state.set_overlay(fuse_id, fuse_vol)

    gui.update_sidebar_info(viewer)
    # Now button should be enabled, still showing Base
    assert dpg.is_item_enabled("btn_toggle_info_fusion") is True
    assert dpg.get_item_label("btn_toggle_info_fusion") == "\uf0ec"
    assert "base.nii.gz" in dpg.get_value("input_info_name")

    # 3. Click toggle button -> switches to Fusion
    gui.on_toggle_active_viewer_fusion()
    assert gui.active_viewer_show_fusion is True
    assert dpg.get_item_label("btn_toggle_info_fusion") == "\uf0ec"
    assert "dose.nii.gz" in dpg.get_value("input_info_name")
    assert dpg.get_value("input_info_unit") == "Gy"

    # 4. Click toggle button again -> switches back to Base
    gui.on_toggle_active_viewer_fusion()
    assert gui.active_viewer_show_fusion is False
    assert dpg.get_item_label("btn_toggle_info_fusion") == "\uf0ec"
    assert "base.nii.gz" in dpg.get_value("input_info_name")

    # 5. Switch to Fusion, then remove overlay -> automatically falls back to Base
    gui.on_toggle_active_viewer_fusion()
    assert gui.active_viewer_show_fusion is True
    viewer.view_state.display.overlay.image_id = None
    gui.update_sidebar_info(viewer)
    assert gui.active_viewer_show_fusion is False
    assert dpg.get_item_label("btn_toggle_info_fusion") == "\uf0ec"
    assert dpg.is_item_enabled("btn_toggle_info_fusion") is False
    assert "base.nii.gz" in dpg.get_value("input_info_name")









def test_nav_buttons_muted_for_tools_not_applicable(headless_gui_app):
    """Dose / DVF do not apply to a plain scalar image: muted nav buttons."""
    controller, gui, viewer, _ = headless_gui_app
    gui.build_vertical_nav()
    themes = {t: dpg.get_item_theme(f"nav_btn_{t}") for _, t in gui.nav_items}
    assert themes.get("dose_plugin") == "theme_rounded_nav_muted"
    assert themes.get("dvf") == "theme_rounded_nav_muted"
    assert themes.get("intensity_plugin") == "theme_rounded_nav"

    viewer.volume.unit = "Gy"  # now a dose image
    gui.build_vertical_nav()
    assert dpg.get_item_theme("nav_btn_dose_plugin") == "theme_rounded_nav"


def test_threshold_step_buttons_turn_threshold_on(
    headless_gui_app, synthetic_volume_factory
):
    """U14: while Min Thr is off, its + / - stay enabled and a click turns it on
    (fusion and intensity panels)."""
    controller, gui, viewer, base_id = headless_gui_app
    vs = viewer.view_state

    # Intensity panel: base image, no threshold
    vs.display.min_threshold = None
    gui._refresh_all_ui_panels()
    intensity = gui._plugin_map["intensity_plugin"]
    gui._call_plugin(intensity, "update", gui.plugin_api)
    c = intensity._controller
    drag = c._t("drag_min_threshold")
    assert dpg.get_item_configuration(drag)["enabled"] is False
    assert dpg.get_item_configuration(f"btn_{drag}_plus")["enabled"] is True
    dpg.set_value(drag, 10.0)
    c.on_step_button_clicked(None, None, {"tag": drag, "dir": 1})
    assert vs.display.min_threshold is not None and vs.display.min_threshold > 10.0
    assert dpg.get_value(c._t("check_min_threshold")) is True

    # Fusion panel: overlay without threshold
    ov_id = controller.file.load_image(
        synthetic_volume_factory("overlay.nii.gz", val=500.0)
    )
    gui.fusion_ui.on_fusion_target_selected(
        None, controller.get_image_display_name(ov_id)[0], None
    )
    assert controller.wait_for_jobs(timeout=10)
    ov_vs = controller.view_states[ov_id]
    ov_vs.display.min_threshold = None
    gui.fusion_ui.refresh_fusion_ui()
    assert dpg.get_item_configuration("drag_fusion_threshold")["enabled"] is False
    assert dpg.get_item_configuration("btn_drag_fusion_threshold_minus")["enabled"]
    gui.fusion_ui.on_step_button_clicked(
        None, None, {"tag": "drag_fusion_threshold", "dir": -1}
    )
    assert ov_vs.display.min_threshold is not None
    assert dpg.get_value("check_fusion_threshold") is True


def test_reload_workspace_replaces_only_its_images(
    headless_gui_app, synthetic_volume_factory, tmp_path
):
    """U9: Reload closes the images of the current workspace and loads it again
    (as saved); images from elsewhere (opened by hand, another workspace) stay."""
    controller, gui, viewer, base_id = headless_gui_app
    hand_ids = set(controller.view_states)  # the fixture images, opened by hand
    n = len(hand_ids)

    ws_path = str(tmp_path / "ws.vvw")
    controller.file.save_workspace(ws_path, gui.workspace_view())
    for task in [gui.load_workspace_sequence(ws_path)]:
        list(task)
    ws_ids = set(gui.workspace_image_ids)
    assert len(ws_ids) == n and not ws_ids & hand_ids

    other_id = controller.file.load_image(
        synthetic_volume_factory("other.nii.gz", val=7.0)
    )
    changed = next(iter(ws_ids))
    saved_ww = controller.view_states[changed].display.ww
    controller.view_states[changed].display.ww = saved_ww + 123.0

    gui.tasks.clear()
    gui.on_reload_workspace_clicked()  # no confirmation
    for task in gui.tasks:
        list(task)

    ids = set(controller.view_states)
    assert hand_ids | {other_id} <= ids  # kept
    assert not ws_ids & ids  # replaced
    new_ws = set(gui.workspace_image_ids)
    assert len(new_ws) == n and new_ws <= ids and len(ids) == 2 * n + 1
    assert all(controller.view_states[i].display.ww == saved_ww for i in new_ws)


def test_cli_boot_images_then_workspaces(headless_gui_app, synthetic_volume_factory, tmp_path):
    """vvv img a.vvw b.vvw: the image, then both workspaces; the last one is
    current (layout, Reload target), the other images stay."""
    from vvv.cli import boot_sequence, parse_cli_arguments

    controller, gui, viewer, base_id = headless_gui_app
    ws = []
    for name, layout in (("a", "4"), ("b", "1")):
        path = str(tmp_path / f"{name}.vvw")
        controller.file.save_workspace(path, {"layout": layout})
        ws.append(path)
    n0 = len(controller.view_states)

    img = synthetic_volume_factory("img.nii.gz", val=3.0)
    list(boot_sequence(gui, parse_cli_arguments([img]), ws))

    assert len(controller.view_states) == n0 + 1 + 2 * n0  # image + both workspaces
    assert gui.current_workspace_path == ws[1]
    assert len(gui.workspace_image_ids) == n0
    assert str(gui.active_layout) == "1"


def test_registration_translation_moves_the_target_on_screen(
    headless_gui_app, synthetic_volume_factory
):
    """U4: the screen is fixed in space. Translating the base moves the base
    (its pixels) on screen, the overlay and the crosshair (world) stay; translating
    the overlay moves the overlay only."""
    from vvv.ui.drawing import world_to_screen_pos

    controller, gui, viewer, base_id = headless_gui_app
    vs = viewer.view_state
    ov_id = controller.file.load_image(synthetic_volume_factory("ov.nii.gz", val=9.0))
    gui.fusion_ui.on_fusion_target_selected(
        None, controller.get_image_display_name(ov_id)[0], None
    )
    assert controller.wait_for_jobs(timeout=10)
    ovs = controller.view_states[ov_id]
    world = np.array(vs.volume.origin, dtype=float) + 5.0

    def screen():
        """x on screen of: the base origin, the overlay origin, a world point.
        A resample folds the translation into the overlay data (its baked
        part): its pixel 0 is then baked mm away from the overlay origin."""
        shape = viewer.get_slice_shape()
        sw, sh = viewer.volume.get_physical_aspect_ratio(viewer.orientation)
        pmin, pmax = viewer.mapper.update(
            400, 400, shape[1], shape[0], sw, sh, viewer.zoom, viewer.pan_offset
        )
        vox_w = (pmax[0] - pmin[0]) / shape[1]
        dx, _, _ = vs.compute_overlay_pixel_shift(ovs, vs.volume.spacing, viewer.orientation)
        baked = vs.display.baked_overlay_translation[0] / vs.volume.spacing[0]
        return (
            pmin[0],
            pmin[0] + (dx + baked) * vox_w,
            world_to_screen_pos(viewer, world)[0],
        )

    b0, o0, w0 = screen()
    vox_w = (viewer.mapper.pmax[0] - viewer.mapper.pmin[0]) / viewer.get_slice_shape()[1]
    mm = vox_w / vs.volume.spacing[0]  # screen px per mm

    # Target Base: +10 mm in x, live (before the resample) and after it
    vs.space.is_active = True
    controller.update_transform_manual(base_id, 10.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    for _ in range(2):
        b, o, w = screen()
        assert b == pytest.approx(b0 + 10 * mm)
        assert o == pytest.approx(o0) and w == pytest.approx(w0)
        controller.resample_image(base_id)
        assert controller.wait_for_jobs(timeout=10)
    controller.update_transform_manual(base_id, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    # Target Fusion: +10 mm in x
    ovs.space.is_active = True
    controller.update_transform_manual(ov_id, 10.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    b, o, w = screen()
    assert b == pytest.approx(b0) and w == pytest.approx(w0)
    assert o == pytest.approx(o0 + 10 * mm)


@pytest.mark.parametrize(
    "orientation, t, sign",
    [
        (ViewMode.AXIAL, (0.0, 4.0, 0.0), None),  # +y: down on screen
        (ViewMode.CORONAL, (4.0, 0.0, 0.0), 1),  # +x: right
        (ViewMode.SAGITTAL, (0.0, 4.0, 0.0), -1),  # +y: left (fliplr)
    ],
)
def test_translation_shift_all_orientations(headless_gui_app, orientation, t, sign):
    """U4: in each orientation an in-plane translation moves the image on
    screen by its length, and a world point stays where it is."""
    from vvv.ui.drawing import world_to_screen_pos

    controller, gui, viewer, base_id = headless_gui_app
    vs = viewer.view_state
    viewer.orientation = orientation
    world = np.array(vs.volume.origin, dtype=float) + 2.0

    def screen():
        shape = viewer.get_slice_shape()
        sw, sh = viewer.volume.get_physical_aspect_ratio(viewer.orientation)
        pmin, pmax = viewer.mapper.update(
            400, 400, shape[1], shape[0], sw, sh, viewer.zoom, viewer.pan_offset
        )
        return np.array(pmin), np.array(world_to_screen_pos(viewer, world))

    p0, w0 = screen()
    vs.space.is_active = True
    controller.update_transform_manual(base_id, *t, 0.0, 0.0, 0.0)
    p1, w1 = screen()
    assert w1 == pytest.approx(w0)
    moved = p1 - p0
    assert np.count_nonzero(np.abs(moved) > 1e-6) == 1  # along one screen axis
    if sign is not None:
        assert np.sign(moved[0]) == sign
    else:
        assert moved[1] > 0


def test_unit_saved_alone_in_the_sidecar(headless_gui_app):
    """J3: an edited unit is "(modified, unsaved)" with a save icon; saving it
    writes only the json side-car (other keys kept), not the image; the image
    itself is not marked as changed."""
    import json

    controller, gui, viewer, base_id = headless_gui_app
    vol = controller.volumes[base_id]
    img_path = vol.file_paths[0]
    js = img_path[: -len(".nii.gz")] + ".json"
    with open(js, "w") as f:
        json.dump({"note": "mine"}, f)
    mtime = os.path.getmtime(img_path)

    vol.unit, vol.unit_source = "Gy", "modified, unsaved"
    gui._refresh_unit_sidecar_ui(vol)
    assert dpg.get_item_configuration("btn_info_unit_save")["show"] is True
    assert not getattr(vol, "_is_outdated", False)

    gui.save_unit_sidecar(base_id)
    with open(js) as f:
        assert json.load(f) == {"note": "mine", "unit": "Gy"}
    assert os.path.getmtime(img_path) == mtime  # image not rewritten
    assert vol.unit_source == os.path.basename(js)
    gui._refresh_unit_sidecar_ui(vol)
    assert dpg.get_item_configuration("btn_info_unit_save")["show"] is False
    assert js in dpg.get_value("info_unit_source_tooltip")


def test_transform_sidecar_applied_at_load_and_unloaded(headless_gui_app, tmp_path):
    """J5: <image>.tfm next to an image is applied when it is loaded; Unload
    removes it (the file is kept) and the next load applies it again."""
    from vvv.maths.transform_io import TransformIO

    controller, gui, viewer, base_id = headless_gui_app
    img = str(tmp_path / "moved.nii.gz")
    sitk.WriteImage(sitk.GetImageFromArray(np.zeros((4, 5, 6), np.float32)), img)
    tr = sitk.Euler3DTransform()
    tr.SetTranslation((3.0, -2.0, 1.0))
    TransformIO.write_transform(tr, str(tmp_path / "moved.tfm"))

    vs_id = controller.file.load_image(img)
    space = controller.view_states[vs_id].space
    assert space.is_active and space.from_sidecar
    assert space.transform_file == "moved.tfm"
    assert space.transform.GetTranslation() == pytest.approx((3.0, -2.0, 1.0))
    assert controller.wait_for_jobs(timeout=10)

    controller.unload_transform(vs_id)
    assert space.transform is None and not space.is_active and not space.from_sidecar
    assert (tmp_path / "moved.tfm").exists()
    assert controller.wait_for_jobs(timeout=10)

    again = controller.file.load_image(img)
    assert controller.view_states[again].space.from_sidecar
    assert controller.wait_for_jobs(timeout=10)

    # an image without a side-car gets no transform
    assert controller.view_states[base_id].space.transform is None


def test_clear_modifier_overrides_probes_only_real_keys(monkeypatch):
    """is_key_down on a number that is not an ImGui key code reads outside
    ImGui's key table (access violations on Windows CI runs): only real keys
    are probed, also for the pan modifiers (mvKey_LWin is an old GLFW code)."""
    import vvv.ui.ui_interaction as ui_interaction

    def is_imgui_key(k):
        return ui_interaction.IMGUI_KEY_MIN <= k <= ui_interaction.IMGUI_KEY_MAX

    assert not is_imgui_key(dpg.mvKey_LWin) and is_imgui_key(dpg.mvKey_LControl)
    for clear in (ui_interaction.clear_modifier_overrides, ui_interaction.clear_pan_modifier_overrides):
        probed = []
        monkeypatch.setattr(dpg, "is_key_down", lambda k: probed.append(k) or False)
        clear()
        assert probed and all(is_imgui_key(k) for k in probed), clear.__name__


def test_super_key_uses_imgui_codes(monkeypatch):
    """Cmd / Win are ImGuiKey_LeftSuper / RightSuper (530 / 534), between the
    Ctrl / Shift / Alt keys and Menu: not DPG's mvKey_LWin / mvKey_RWin."""
    import vvv.ui.ui_interaction as ui_interaction

    assert (ui_interaction.KEY_LSUPER, ui_interaction.KEY_RSUPER) == (530, 534)
    assert dpg.mvKey_LAlt == 529 and dpg.mvKey_RAlt == 533 and dpg.mvKey_Menu == 535
    down = {ui_interaction.KEY_RSUPER}
    monkeypatch.setattr(dpg, "is_key_down", lambda k: k in down)
    assert ui_interaction.is_super_down()
    down.clear()
    assert not ui_interaction.is_super_down()


def test_shortcut_keys_in_tooltips_follow_the_settings(headless_gui_app):
    """F2: tooltips / menu items show the key of their action, from the key
    map, and follow a change in Settings."""
    import sys
    from vvv.ui.ui_components import shortcut_key, refresh_shortcut_hints

    controller, gui, viewer, base_id = headless_gui_app
    keys = controller.settings.data["shortcuts"]
    assert shortcut_key(gui, "toggle_axis") == keys["toggle_axis"]
    assert shortcut_key(gui, "sync_all_wl") == f"Shift+{keys['sync_all']}"
    assert shortcut_key(gui, "open_file").endswith(f"+{keys['open_file']}")
    assert shortcut_key(gui, "open_file").startswith("Cmd" if sys.platform == "darwin" else "Ctrl")
    assert shortcut_key(gui, "fast_scroll_up") == "Page Up"
    assert shortcut_key(gui, "no_such_action") == ""

    hints = {item: (text, action) for item, text, action, kind in gui.shortcut_hints if kind == "text"}
    axis = next(i for i, (t, a) in hints.items() if a == "toggle_axis")
    assert dpg.get_value(axis) == f"Slice axis on / off ({keys['toggle_axis']})"
    assert dpg.get_item_configuration("menu_item_pixelated")["shortcut"] == keys["toggle_interp"]

    old = keys["toggle_axis"]
    try:
        keys["toggle_axis"] = "Q"
        refresh_shortcut_hints(gui)
        assert dpg.get_value(axis) == "Slice axis on / off (Q)"
        keys["toggle_axis"] = ""  # no key: no hint
        refresh_shortcut_hints(gui)
        assert dpg.get_value(axis) == "Slice axis on / off"
    finally:
        keys["toggle_axis"] = old
        refresh_shortcut_hints(gui)


def test_plugin_buttons_show_their_shortcut(headless_gui_app):
    """F2: the + of profiles / landmarks and the MIP checkbox (built with the
    plugin API, not the GUI) also register their key."""
    controller, gui, viewer, base_id = headless_gui_app
    keys = controller.settings.data["shortcuts"]
    shown = {action: dpg.get_value(item) for item, _, action, kind in gui.shortcut_hints if kind == "text"}
    assert shown["add_profile"] == f"Add a profile on the active slice ({keys['add_profile']})"
    assert shown["add_landmark"] == f"Add a landmark at the crosshair ({keys['add_landmark']})"
    assert shown["toggle_mip"].endswith(f"({keys['toggle_mip']})")


def test_workspace_load_and_save_errors(headless_gui_app, tmp_path, monkeypatch):
    """S2: a broken workspace (not JSON, wrong content) ends in one clear
    dialog, not a raw error, and the current workspace (the Save / Reload
    target) is kept: Save must not write over the broken file. An image
    without a path is reported; a save that fails is a dialog too."""
    import json
    import os

    controller, gui, viewer, base_id = headless_gui_app
    messages = []
    monkeypatch.setattr(gui, "show_message", lambda title, msg: messages.append((title, msg)))

    def run(path):
        for _ in gui.load_workspace_sequence(str(path)):
            pass

    good = tmp_path / "good.vvw"
    controller.file.save_workspace(str(good), gui.workspace_view())
    run(good)
    assert gui.current_workspace_path == str(good) and not messages

    not_json = tmp_path / "not_json.vvw"
    not_json.write_text('{"images": {')
    wrong = tmp_path / "wrong.vvw"
    wrong.write_text('{"images": [1, 2], "viewers": 5}')
    for bad, why in ((not_json, "not a valid JSON file"), (wrong, '"images" is not a mapping')):
        messages.clear()
        run(bad)
        assert len(messages) == 1 and messages[0][0] == "Error"
        assert bad.name in messages[0][1] and why in messages[0][1]
        assert gui.current_workspace_path == str(good)  # kept

    ws = json.loads(good.read_text())
    next(iter(ws["images"].values())).pop("path")
    no_path = tmp_path / "no_path.vvw"
    no_path.write_text(json.dumps(ws))
    messages.clear()
    run(no_path)
    assert any("no file path in the workspace" in m for _, m in messages)

    import sys

    if sys.platform == "win32" or os.geteuid() == 0:
        return  # chmod does not block writes there (Windows ACLs, root)
    locked = tmp_path / "locked"
    locked.mkdir()
    os.chmod(locked, 0o500)  # no write access
    try:
        messages.clear()
        before = gui.current_workspace_path
        assert gui._save_workspace_to(str(locked / "ws.vvw")) is False
        assert messages and messages[0][0] == "Error" and "not saved" in messages[0][1]
        assert gui.current_workspace_path == before
    finally:
        os.chmod(locked, 0o700)


def test_help_texts_show_the_current_keys(headless_gui_app):
    """S5: the MIP help and the 4D time slider tooltip show their keys from
    the key map (the MIP help said "(M)" and "Left/Right arrows", but the
    rotation is the scroll: wheel, Up / Down); a key change updates them, and
    the hints of deleted items (rebuilt panels) are dropped."""
    from vvv.ui.ui_components import refresh_shortcut_hints, register_shortcut_hint, shortcut_key
    from vvv.ui.ui_image_list import _time_tip_text

    controller, gui, viewer, base_id = headless_gui_app
    keys = controller.settings.data["shortcuts"]
    mip_help = next(
        item for item, text, action, kind in gui.shortcut_hints
        if kind == "fn" and dpg.get_value(item).startswith("MIP (Maximum")
    )
    text = dpg.get_value(mip_help)
    assert f"MIP Mode ({keys['toggle_mip']})" in text
    up, down = shortcut_key(gui, "scroll_up"), shortcut_key(gui, "scroll_down")  # arrows
    assert f"mouse wheel, {up} / {down}" in text
    assert "Left/Right" not in text
    back, fwd = shortcut_key(gui, "time_backward"), shortcut_key(gui, "time_forward")
    assert _time_tip_text(gui) == f"Time frame of this image (keys {back} / {fwd})"
    assert _time_tip_text(gui, True) == f"Vector component of this image (keys {back} / {fwd})"

    old = dict(keys)
    try:
        keys.update(toggle_mip="J", time_forward="", scroll_up="W")
        refresh_shortcut_hints(gui)
        assert "MIP Mode (J)" in dpg.get_value(mip_help) and f"W / {down}" in dpg.get_value(mip_help)
        assert _time_tip_text(gui) == "Time frame of this image"  # no key: no hint
    finally:
        keys.clear()
        keys.update(old)
        refresh_shortcut_hints(gui)

    gone = dpg.add_text("temporary", parent="PrimaryWindow")
    register_shortcut_hint(gui, gone, lambda: "x", None, kind="fn")
    dpg.delete_item(gone)
    register_shortcut_hint(gui, mip_help, lambda: dpg.get_value(mip_help), None, kind="fn")
    assert all(dpg.does_item_exist(h[0]) for h in gui.shortcut_hints)


def test_wheel_and_keys_keep_the_full_frame_rate(headless_gui_app, monkeypatch):
    """Slicing with the wheel or the keys, the mouse still, is activity: not
    the 10 fps idle rate (it was, 2 s after the last mouse move)."""
    import time
    import vvv.ui.gui as G

    controller, gui, _, _ = headless_gui_app
    monkeypatch.setattr(dpg, "get_mouse_pos", lambda local=False: (10, 10))
    monkeypatch.setattr(dpg, "get_viewport_width", lambda: 100)
    monkeypatch.setattr(dpg, "get_viewport_height", lambda: 100)
    monkeypatch.setattr(dpg, "is_mouse_button_down", lambda b: False)
    sleeps = []
    monkeypatch.setattr(G.time, "sleep", sleeps.append)
    gui.tasks.clear()
    gui._main_thread_callbacks.clear()
    controller._main_commits.clear()
    controller.ui_needs_refresh = False
    gui._last_mouse_pos = (10, 10)  # the mouse does not move

    gui._last_interaction_time = time.perf_counter() - 5.0
    gui._throttle_frame(time.perf_counter())
    assert sleeps and sleeps[-1] > 0.05  # idle: 10 fps

    sleeps.clear()
    gui._mark_activity()  # a wheel step or a key down
    gui._throttle_frame(time.perf_counter())
    assert not sleeps or sleeps[-1] < 1.0 / 60 + 1e-3  # 60 fps


def test_memory_warning_icon_follows_the_system_pressure(headless_gui_app, monkeypatch):
    """A warning icon while the system is low on memory (swapping), with the
    swap and vvv's share in its tooltip; checked every 5 s; a click opens the
    memory window."""
    import vvv.core.system_memory as M

    _, gui, _, _ = headless_gui_app
    state = {"p": (M.OK, 0)}
    monkeypatch.setattr(M, "pressure", lambda: state["p"])
    monkeypatch.setattr(M, "process_memory", lambda: 3 * 2**30)

    gui._update_memory_warning(now=100.0)
    assert not dpg.is_item_shown("memory_warning_icon")

    state["p"] = (M.WARNING, 25 * 2**30)
    gui._update_memory_warning(now=102.0)  # not yet 5 s: not checked
    assert not dpg.is_item_shown("memory_warning_icon")
    gui._update_memory_warning(now=105.0)
    assert dpg.is_item_shown("memory_warning_icon")
    tip = dpg.get_value("memory_warning_tooltip_text")
    assert "25.0 GB swapped" in tip and "vvv uses 3.0 GB" in tip

    gui.on_memory_warning_clicked()
    mem = gui.get_plugin("memory_plugin")
    assert dpg.does_item_exist(mem.window_tag) and dpg.is_item_shown(mem.window_tag)
    gui.on_memory_warning_clicked()  # a second click leaves it open
    assert dpg.does_item_exist(mem.window_tag)

    state["p"] = (M.OK, 25 * 2**30)
    gui._update_memory_warning(now=110.0)
    assert not dpg.is_item_shown("memory_warning_icon")


def test_workspace_keeps_the_transform_sidecar(headless_gui_app, tmp_path):
    """Issue 46: the side-car file is the reference, a workspace does not
    override it (a side-car rewritten later, a workspace adapted from another
    patient); a transform edited since its load is still saved."""
    from vvv.maths.transform_io import TransformIO

    controller, gui, _, _ = headless_gui_app
    reg = gui.get_plugin("registration_plugin")._controller

    def write_tfm(path, t):
        tr = sitk.Euler3DTransform()
        tr.SetTranslation(t)
        TransformIO.write_transform(tr, str(path))

    def image(folder, t):
        folder.mkdir()
        img = str(folder / "spect.nii.gz")
        sitk.WriteImage(sitk.GetImageFromArray(np.zeros((4, 5, 6), np.float32)), img)
        if t is not None:
            write_tfm(folder / "spect.tfm", t)
        vs_id = controller.file.load_image(img)
        assert controller.wait_for_jobs(timeout=10)
        return vs_id, controller.view_states[vs_id].space

    def restore(vs_id, block):
        reg.restore_image_state(vs_id, block, context="workspace")
        assert controller.wait_for_jobs(timeout=10)

    # Saved: only a reference to the side-car
    p022, space = image(tmp_path / "p022", (3.0, -2.0, 1.0))
    block = reg.serialize_image_state(p022, context="workspace")
    assert block == {"from_sidecar": True, "is_active": True}

    # The side-car rewritten after the save: the new one is shown
    write_tfm(tmp_path / "p022" / "spect.tfm", (5.0, 0.0, 0.0))
    again = controller.file.load_image(str(tmp_path / "p022" / "spect.nii.gz"))
    assert controller.wait_for_jobs(timeout=10)
    restore(again, block)
    space = controller.view_states[again].space
    assert space.from_sidecar and space.is_active
    assert space.transform.GetTranslation() == pytest.approx((5.0, 0.0, 0.0))

    # Old workspace of another patient (parameters and path of p022's side-car)
    # on an image with its own side-car: its own is kept, not p022's
    old = {
        "is_active": True,
        "transform_file": "spect.tfm",
        "full_transform_path": str(tmp_path / "p022" / "spect.tfm"),
        "transform_params": [0.0, 0.0, 0.0, 3.0, -2.0, 1.0],
        "transform_center": [0.0, 0.0, 0.0],
    }
    p211, space = image(tmp_path / "p211", (-1.0, 4.0, 0.0))
    restore(p211, old)
    assert space.from_sidecar and space.transform.GetTranslation() == pytest.approx((-1.0, 4.0, 0.0))

    # A block without parameters does not remove the side-car either
    restore(p211, {"is_active": False, "transform_file": "None"})
    assert space.is_active and space.transform.GetTranslation() == pytest.approx((-1.0, 4.0, 0.0))

    # Edited since its load: saved with its values, restored as saved
    controller.update_transform_manual(p211, 7.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    edited = reg.serialize_image_state(p211, context="workspace")
    assert edited["from_sidecar"] is False and edited["transform_params"][3] == pytest.approx(7.0)
    p211b = controller.file.load_image(str(tmp_path / "p211" / "spect.nii.gz"))
    assert controller.wait_for_jobs(timeout=10)
    restore(p211b, edited)
    space = controller.view_states[p211b].space
    assert not space.from_sidecar and space.transform.GetTranslation() == pytest.approx((7.0, 0.0, 0.0))

    # An image without a side-car gets the workspace's transform, with a
    # warning when the file is in another folder than the image
    p300, space = image(tmp_path / "p300", None)
    said = []
    reg._api.set_async_status = said.append
    restore(p300, old)
    assert space.transform.GetTranslation() == pytest.approx((3.0, -2.0, 1.0))
    assert any("another folder" in m[0] for m in said)


def test_image_list_vector_flag(headless_gui_app, tmp_path):
    """The dimension is followed by "VF" for a vector image; clicking it toggles
    is_vector and the dimension. A 3D scalar image has a plain label."""
    import SimpleITK as sitk

    controller, gui, viewer, scalar_id = headless_gui_app
    data = np.zeros((4, 5, 6, 5), dtype=np.float32)
    path = str(tmp_path / "vector.mha")
    sitk.WriteImage(sitk.GetImageFromArray(data, isVector=True), path)
    vector_id = controller.file.load_image(path)
    if not dpg.does_item_exist("image_list_container"):
        dpg.add_group(tag="image_list_container")

    from vvv.ui.ui_image_list import refresh_image_list_ui, _on_toggle_vector

    refresh_image_list_ui(gui)
    tag = f"dimension_label_{vector_id}"
    assert dpg.get_item_type(tag).endswith("mvButton")
    assert dpg.get_item_label(tag) == "3D VF"
    scalar_tag = f"dimension_label_{scalar_id}"
    assert dpg.get_item_type(scalar_tag).endswith("mvText")
    assert dpg.get_value(scalar_tag) == "3D"

    _on_toggle_vector(gui, vector_id)
    assert controller.ui_needs_refresh is True
    refresh_image_list_ui(gui)
    assert dpg.get_item_label(tag) == "4D"
    _on_toggle_vector(gui, vector_id)
    refresh_image_list_ui(gui)
    assert dpg.get_item_label(tag) == "3D VF"


def test_image_list_dvf_toggle(headless_gui_app, tmp_path):
    """A DVF is labelled "3D VF"; clicking it makes it a 4D image (not a DVF),
    clicking again a DVF."""
    import SimpleITK as sitk

    controller, gui, viewer, _ = headless_gui_app
    data = np.random.default_rng(0).random((4, 5, 6, 3)).astype(np.float32)
    path = str(tmp_path / "dvf.mha")
    sitk.WriteImage(sitk.GetImageFromArray(data, isVector=True), path)
    dvf_id = controller.file.load_image(path)
    if not dpg.does_item_exist("image_list_container"):
        dpg.add_group(tag="image_list_container")

    from vvv.ui.ui_image_list import refresh_image_list_ui, _on_toggle_vector

    refresh_image_list_ui(gui)
    tag = f"dimension_label_{dvf_id}"
    assert dpg.get_item_label(tag) == "3D VF"

    _on_toggle_vector(gui, dvf_id)
    assert controller.volumes[dvf_id].is_dvf is False
    refresh_image_list_ui(gui)
    assert dpg.get_item_label(tag) == "4D"
    _on_toggle_vector(gui, dvf_id)
    assert controller.volumes[dvf_id].is_dvf is True
    refresh_image_list_ui(gui)
    assert dpg.get_item_label(tag) == "3D VF"


def test_info_type_and_size_of_vector_image(tmp_path):
    """Active viewer panel: a vector image (is_vector) shows its number of
    components in the Type and no 4th dimension in the Size."""
    import SimpleITK as sitk
    from vvv.maths.image import VolumeData
    from vvv.ui.gui import info_size_text, info_voxel_type_text

    path = str(tmp_path / "vector.mha")
    sitk.WriteImage(sitk.GetImageFromArray(np.zeros((4, 5, 6, 5), np.float32), isVector=True), path)
    vol = VolumeData(path)
    assert info_voxel_type_text(vol) == "5x32-bit float"
    assert info_size_text(vol) == "6 x 5 x 4"

    vol.toggle_vector()  # now a 4D image: kept as is
    assert info_voxel_type_text(vol) == "32-bit float"
    assert info_size_text(vol) == "6 x 5 x 4 x 5"


def test_frame_label_of_vector_fields(tmp_path):
    """Components of a vector field (DVF or vector image) are labelled
    x with a 0-based subscript index (x0, x1, ...); time frames of a 4D image by their number."""
    import SimpleITK as sitk
    from vvv.maths.image import VolumeData
    from vvv.utils import frame_label

    path = str(tmp_path / "vector.mha")
    sitk.WriteImage(sitk.GetImageFromArray(np.zeros((4, 5, 6, 5), np.float32), isVector=True), path)
    vol = VolumeData(path)
    assert [frame_label(vol, i) for i in range(5)] == ["x\u2080", "x\u2081", "x\u2082", "x\u2083", "x\u2084"]
    vol.toggle_vector()  # now a 4D image
    assert [frame_label(vol, i) for i in range(5)] == ["0", "1", "2", "3", "4"]

    dvf_path = str(tmp_path / "dvf.mha")
    sitk.WriteImage(sitk.GetImageFromArray(np.zeros((4, 5, 6, 3), np.float32), isVector=True), dvf_path)
    assert [frame_label(VolumeData(dvf_path), i) for i in range(3)] == ["x\u2080", "x\u2081", "x\u2082"]
    assert frame_label(vol, 11) == "11"  # 4D image: time frame
    vol.toggle_vector()
    assert frame_label(vol, 11) == "x\u2081\u2081"

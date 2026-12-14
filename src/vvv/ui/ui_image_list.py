import dearpygui.dearpygui as dpg
from vvv.ui.ui_components import (
    ICON_SAVE,
    ICON_SAVE_AS,
    FIELD_RIGHT_MARGIN,
    build_section_title,
    build_horizontal_separator,
    build_help_button,
    build_beginner_tooltip,
    build_tooltip,
    shortcut_key,
    register_shortcut_hint,
    build_renamable_input,
)
from vvv.ui.ui_sidecar import build_image_badge, sync_image_badge

"""
ARCHITECTURE MANDATES (UI Components):
1. REACTIVE REFRESH ONLY: This module must never refresh itself. It must only 
   rebuild when MainGUI calls 'refresh_image_list_ui', triggered by the 
   'controller.ui_needs_refresh' flag.

2. STATE-DRIVEN BUILDING: Every checkbox and text field must pull its 
   current state directly from the 'Controller' data during the refresh cycle.

3. ONE-WAY DATA FLOW: UI callbacks must only update the 'Controller' or 
   'ViewState'. They must NOT manually update other UI elements.

4. THREAD SAFETY: No code in this module should ever be called from a 
   background thread.
"""


def build_tab_images(gui):
    """Builds the static layout for the Images tab."""
    cfg_c = gui.ui_cfg["colors"]
    with dpg.group(tag="tab_images", show=False):
        build_section_title("Loaded Images", cfg_c["text_header"])
        with dpg.child_window(border=False, height=-1):
            dpg.add_group(tag="image_list_container")


def highlight_active_image_in_list(gui, active_img_id):
    """Highlights the currently active image in both the Images and Sync tabs.

    An outdated (changed-on-disk) image is flagged orange even when it's the
    active image — that warning must not be hidden by the green "active" theme.
    """
    for img_id, label_tag in gui.image_label_tags.items():
        if dpg.does_item_exist(label_tag):
            vol = gui.controller.volumes.get(img_id)
            is_outdated = getattr(vol, "_is_outdated", False) if vol else False
            if is_outdated:
                dpg.bind_item_theme(label_tag, "outdated_image_input_theme")
            elif img_id == active_img_id:
                dpg.bind_item_theme(label_tag, "active_image_list_theme")
            else:
                dpg.bind_item_theme(label_tag, "")

    for img_id, label_tag in gui.sync_label_tags.items():
        if dpg.does_item_exist(label_tag):
            vol = gui.controller.volumes.get(img_id)
            is_outdated = getattr(vol, "_is_outdated", False) if vol else False
            if is_outdated:
                dpg.bind_item_theme(label_tag, "outdated_image_input_theme")
            elif img_id == active_img_id:
                dpg.bind_item_theme(label_tag, "active_image_list_theme")
            else:
                dpg.bind_item_theme(label_tag, "")


def sync_image_list_ui(gui):
    """Synchronizes the image list sliders every frame without a full rebuild."""
    for vs_id, vs in gui.controller.view_states.items():
        sync_image_badge(gui, vs_id)
        slider_tag = f"slider_time_{vs_id}"
        if dpg.does_item_exist(slider_tag):
            if not dpg.is_item_active(slider_tag):
                if dpg.get_value(slider_tag) != vs.camera.time_idx:
                    dpg.set_value(slider_tag, vs.camera.time_idx)

            is_dvf = getattr(vs.volume, "is_dvf", False)
            is_enabled = not is_dvf or vs.dvf.display_mode == "4D"
            if dpg.get_item_configuration(slider_tag)["enabled"] != is_enabled:
                dpg.configure_item(slider_tag, enabled=is_enabled)

        # Synchronize text field values if they changed in the backend and aren't being edited
        input_tag = f"input_name_{vs_id}"
        if dpg.does_item_exist(input_tag):
            if not dpg.is_item_focused(input_tag) and not dpg.is_item_active(input_tag):
                name = gui.controller.get_image_name(vs_id)
                if dpg.get_value(input_tag) != name:
                    dpg.set_value(input_tag, name)


def _dimension_text(vol):
    """Dimension of the image as read ("2D", "3D", "4D"); a vector image shown
    as 4D is labelled with the dimension of its file."""
    dimension = getattr(vol, "dimension", None)
    if dimension is None:  # Image made in memory
        dimension = 4 if vol.num_timepoints > 1 else 3
    return f"{dimension}D"


def _build_dimension_label(gui, vs_id, vol):
    """Dimension, then "VF" for a vector image (VolumeData.is_vector). When it
    can be toggled, a click toggles is_vector, the dimension following."""
    is_vector = bool(getattr(vol, "is_vector", False))
    label = _dimension_text(vol) + (" VF" if is_vector else "")
    tag = f"dimension_label_{vs_id}"
    if not vol.can_toggle_vector():
        dpg.add_text(label, tag=tag)
        return
    btn = dpg.add_button(
        label=label,
        tag=tag,
        callback=lambda s, a, u: _on_toggle_vector(gui, u),
        user_data=vs_id,
    )
    if dpg.does_item_exist("icon_button_theme"):
        dpg.bind_item_theme(btn, "icon_button_theme")
    if is_vector:
        tip = "Vector image: its components are the frames, it is saved as a vector image.\nClick to save the frames as a dimension instead."
    else:
        tip = "Click to save the frames as the components of a vector image (VF)."
    build_tooltip(btn, tip, gui, always_on=True)


def _on_toggle_vector(gui, vs_id):
    vol = gui.controller.volumes.get(vs_id)
    if vol is not None and vol.toggle_vector():
        gui.controller.ui_needs_refresh = True


def _time_tip_text(gui, is_vector=False):
    """The frame slider tooltip, with the keys of the current key map: the
    frames are the components of a vector image (is_vector) or time frames."""
    back, fwd = shortcut_key(gui, "time_backward"), shortcut_key(gui, "time_forward")
    keys = f" (keys {back} / {fwd})" if back and fwd else ""
    what = "Vector component" if is_vector else "Time frame"
    return f"{what} of this image{keys}"


def _on_time_slider_changed(gui, vs_id, time_idx):
    """Updates the time slice of a 4D image when the slider is dragged."""
    vs = gui.controller.view_states.get(vs_id)
    if not vs:
        return

    is_dvf = getattr(vs.volume, "is_dvf", False)
    if is_dvf and vs.dvf.display_mode != "4D":
        if dpg.does_item_exist(f"slider_time_{vs_id}"):
            dpg.set_value(f"slider_time_{vs_id}", vs.camera.time_idx)
        return

    vs.camera.time_idx = time_idx
    if vs.camera.crosshair_phys_coord is not None:
        vs.update_crosshair_from_phys(vs.camera.crosshair_phys_coord)
    gui.controller.sync.propagate_time_idx(vs_id)
    gui.controller.sync.propagate_sync(vs_id)
    vs.is_data_dirty = True


def refresh_image_list_ui(gui):
    """Dynamically rebuilds the pure Image list UI."""
    container = "image_list_container"
    if not dpg.does_item_exist(container):
        return

    dpg.delete_item(container, children_only=True)
    gui.image_label_tags.clear()

    muted_col = gui.ui_cfg["colors"]["text_muted"]
    if not dpg.does_item_exist("muted_checkbox_theme"):
        with dpg.theme(tag="muted_checkbox_theme"):
            with dpg.theme_component(dpg.mvCheckbox):
                dpg.add_theme_color(dpg.mvThemeCol_Text, muted_col)

    viewer_tooltips = {
        "V1": "Top Left viewer",
        "V2": "Top Right viewer",
        "V3": "Bottom Left viewer",
        "V4": "Bottom Right viewer",
    }

    if not dpg.does_item_exist("faded_checkbox_theme"):
        with dpg.theme(tag="faded_checkbox_theme"):
            with dpg.theme_component(dpg.mvCheckbox):
                dpg.add_theme_color(dpg.mvThemeCol_Text, [70, 70, 70, 255])
                dpg.add_theme_color(dpg.mvThemeCol_FrameBg, [30, 30, 30, 255])
                dpg.add_theme_color(dpg.mvThemeCol_CheckMark, [50, 50, 50, 255])
            with dpg.theme_component(dpg.mvCheckbox, enabled_state=False):
                dpg.add_theme_color(dpg.mvThemeCol_Text, [70, 70, 70, 255])
                dpg.add_theme_color(dpg.mvThemeCol_FrameBg, [30, 30, 30, 255])
                dpg.add_theme_color(dpg.mvThemeCol_CheckMark, [50, 50, 50, 255])

    items = list(gui.controller.view_states.items())
    for idx, (vs_id, vs) in enumerate(items, start=1):
        with dpg.group(parent=container, horizontal=True):
            layout = getattr(gui, "active_layout", "4")
            with dpg.group():
                # Row 1: V1 and V2
                with dpg.group(horizontal=True, horizontal_spacing=3):
                    for v_tag in ["V1", "V2"]:
                        is_layout_enabled = True
                        win_tag = f"win_{v_tag}"
                        if dpg.does_item_exist(win_tag):
                            is_layout_enabled = bool(dpg.is_item_shown(win_tag))

                        is_active = gui.controller.layout[v_tag] == vs_id
                        cb = dpg.add_checkbox(
                            label=f"##{vs_id}_{v_tag}",
                            tag=f"cb_{vs_id}_{v_tag}",
                            default_value=is_active,
                            enabled=is_layout_enabled,
                            user_data={"img_id": vs_id, "v_tag": v_tag},
                            callback=gui.on_image_viewer_toggle,
                        )
                        build_beginner_tooltip(cb, viewer_tooltips[v_tag], gui)
                        if is_layout_enabled:
                            dpg.bind_item_theme(cb, "muted_checkbox_theme")
                        else:
                            dpg.bind_item_theme(cb, "faded_checkbox_theme")

                # Row 2: V3 and V4
                with dpg.group(horizontal=True, horizontal_spacing=3):
                    for v_tag in ["V3", "V4"]:
                        is_layout_enabled = True
                        win_tag = f"win_{v_tag}"
                        if dpg.does_item_exist(win_tag):
                            is_layout_enabled = bool(dpg.is_item_shown(win_tag))

                        is_active = gui.controller.layout[v_tag] == vs_id
                        cb = dpg.add_checkbox(
                            label=f"##{vs_id}_{v_tag}",
                            tag=f"cb_{vs_id}_{v_tag}",
                            default_value=is_active,
                            enabled=is_layout_enabled,
                            user_data={"img_id": vs_id, "v_tag": v_tag},
                            callback=gui.on_image_viewer_toggle,
                        )
                        build_beginner_tooltip(cb, viewer_tooltips[v_tag], gui)
                        if is_layout_enabled:
                            dpg.bind_item_theme(cb, "muted_checkbox_theme")
                        else:
                            dpg.bind_item_theme(cb, "faded_checkbox_theme")

            # --- Right Column: Info & Actions ---
            with dpg.group():
                # Line 1: Image Name
                with dpg.group(horizontal=True):
                    name_str, is_outdated = gui.controller.get_image_display_name(vs_id)

                    # Store input tag with prefix 'input_name_' so shortcuts are automatically suppressed by ui_interaction.py
                    input_name_tag = f"input_name_{vs_id}"

                    def on_rename(sender, app_data, user_data):
                        img_vs_id = user_data
                        val = dpg.get_value(sender)
                        if val is None:
                            return
                        new_name = val.strip()  # the field holds the name only

                        vol = gui.controller.volumes.get(img_vs_id)
                        if vol and new_name:
                            vol.name = new_name
                            # Immediately update the filename overlay text in all viewports using this volume
                            for viewer in gui.controller.viewers.values():
                                if viewer.image_id == img_vs_id:
                                    target_input_tag = f"input_name_{img_vs_id}"
                                    if dpg.does_item_exist(target_input_tag):
                                        dpg.set_value(target_input_tag, new_name)
                                    viewer.update_filename_overlay()
                            # Immediately update the info panel text field if it represents this image
                            target_active_id = (
                                gui._get_active_viewer_info_target_id()
                                if hasattr(gui, "_get_active_viewer_info_target_id")
                                else (gui.context_viewer.image_id if gui.context_viewer else None)
                            )
                            if target_active_id == img_vs_id:
                                if dpg.does_item_exist("input_info_name"):
                                    dpg.set_value("input_info_name", new_name)
                            gui.controller.ui_needs_refresh = True

                    # Number as a fixed label: the field holds the name only
                    dpg.add_text(f"({gui.controller.image_number(vs_id) or '?'})")
                    lbl_id = build_renamable_input(
                        tag=input_name_tag,
                        default_value=gui.controller.get_image_name(vs_id),
                        callback=on_rename,
                        user_data=vs_id,
                        width=-FIELD_RIGHT_MARGIN,
                        tooltip=vs.volume.get_human_readable_file_path(),
                        gui=gui,
                    )

                    if is_outdated:
                        dpg.bind_item_theme(lbl_id, "outdated_image_input_theme")

                    gui.image_label_tags[vs_id] = lbl_id

                # Line 2: Action Buttons
                with dpg.group(horizontal=True, horizontal_spacing=3):
                    btn_all = dpg.add_button(
                        label="\uf009",
                        width=20,
                        callback=lambda s, a, u: gui.on_set_all_viewers_image(u),
                        user_data=vs_id,
                    )
                    build_tooltip(
                        btn_all,
                        "Show this image in all 4 viewers",
                        gui,
                        always_on=True,
                    )

                    btn_save = dpg.add_button(
                        label=ICON_SAVE,
                        width=20,
                        callback=lambda s, a, u: gui.on_quick_save_image_clicked(u),
                        user_data=vs_id,
                    )
                    build_tooltip(
                        btn_save,
                        "Save image to current file",
                        gui,
                        always_on=True,
                    )

                    btn_save_as = dpg.add_button(
                        label=ICON_SAVE_AS,
                        width=20,
                        callback=lambda s, a, u: gui.on_save_image_clicked(u),
                        user_data=vs_id,
                    )
                    build_tooltip(btn_save_as, "Save image as...", gui, always_on=True)

                    btn_reload = dpg.add_button(
                        label="\uf01e",
                        width=20,
                        callback=lambda s, a, u: gui.controller.reload_image(u),
                        user_data=vs_id,
                    )
                    build_tooltip(
                        btn_reload, "Reload image from disk", gui, always_on=True
                    )

                    btn_close = dpg.add_button(
                        label="\uf00d",
                        width=20,
                        callback=lambda s, a, u: gui.controller.file.close_image(u),
                        user_data=vs_id,
                    )
                    build_tooltip(btn_close, "Close image", gui, always_on=True)

                    for btn in [btn_all, btn_save, btn_save_as, btn_reload, btn_close]:
                        if dpg.does_item_exist("icon_font_tag"):
                            dpg.bind_item_font(btn, "icon_font_tag")
                        if dpg.does_item_exist("icon_button_theme"):
                            dpg.bind_item_theme(btn, "icon_button_theme")
                    if dpg.does_item_exist("delete_button_theme"):
                        dpg.bind_item_theme(btn_close, "delete_button_theme")

                    # Side-car files (unit, labels, transform): shown when used
                    build_image_badge(gui, vs_id)

                    dpg.add_spacer(width=5)
                    _build_dimension_label(gui, vs_id, vs.volume)

                    if vs.volume.num_timepoints > 1:
                        is_dvf = getattr(vs.volume, "is_dvf", False)
                        is_enabled = not is_dvf or vs.dvf.display_mode == "4D"

                        reserve_w = 20 + len(str(vs.volume.num_timepoints)) * 8
                        time_slider = dpg.add_slider_int(
                            tag=f"slider_time_{vs_id}",
                            width=-reserve_w,
                            min_value=0,
                            max_value=vs.volume.num_timepoints - 1,
                            default_value=vs.camera.time_idx,
                            enabled=is_enabled,
                            callback=lambda s, a, u: _on_time_slider_changed(gui, u, a),
                            user_data=vs_id,
                        )
                        dpg.add_text(f"/ {vs.volume.num_timepoints}")
                        time_tip = dpg.generate_uuid()
                        is_vector = bool(getattr(vs.volume, "is_vector", False))
                        build_tooltip(
                            time_slider, _time_tip_text(gui, is_vector), gui, text_tag=time_tip
                        )
                        register_shortcut_hint(
                            gui,
                            time_tip,
                            lambda v=is_vector: _time_tip_text(gui, v),
                            None,
                            kind="fn",
                        )

                    build_help_button(
                        "The 4 checkboxes assign this image to the 4 viewers (V1: Top Left, V2: Top Right, V3: Bottom Left, V4: Bottom Right).",
                        gui,
                    )

        dpg.add_spacer(height=4, parent=container)
        if idx < len(items):  # between the images, none after the last one
            build_horizontal_separator(parent=container)

    gui.refresh_recent_menu()
    if gui.context_viewer and gui.context_viewer.image_id:
        highlight_active_image_in_list(gui, gui.context_viewer.image_id)

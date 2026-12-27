# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the actual Blender locale selection and registered extension catalog."""
import importlib
import json
import runpy
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import bpy

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
view = bpy.context.preferences.view
view.use_translate_interface = True
view.use_translate_tooltips = True
registration = runpy.run_path(str(root / "lichtfeld_training" / "ui_text.py"))
native_labels = {}
for locale in registration["LOCALES"]:
    view.language = locale
    native_labels[locale] = {key: bpy.app.translations.pgettext_iface(key)
                             for key in registration["CONTEXT_ONLY"]}
view.language = 'zh_HANS'

module = "lichtfeld_training"
assert bpy.ops.preferences.addon_enable(module=module) == {'FINISHED'}
extension = importlib.import_module(module)
ui_text = extension.ui_text
operator_types = []
enum_labels = set()
enum_tips = set()
property_tips = set()
for cls in extension._CLASSES + (extension.animation_preview.SequenceFrame, extension.animation_preview.SequenceSource):
    if issubclass(cls, bpy.types.Operator):
        namespace, name = cls.bl_idname.split(".", 1)
        operator_types.append(getattr(getattr(bpy.ops, namespace), name).get_rna_type())
    for name in getattr(cls, "__annotations__", {}):
        prop = cls.bl_rna.properties.get(name)
        if prop is None or prop.is_hidden:
            continue
        if any(char.isalpha() for char in prop.description):
            property_tips.add((prop.description, prop.translation_context))
        if prop.type != 'ENUM':
            continue
        enum_labels.update((item.name, prop.translation_context) for item in prop.enum_items
                           if any(char.isalpha() for char in item.name))
        enum_tips.update((item.description, prop.translation_context) for item in prop.enum_items
                         if any(char.isalpha() for char in item.description))

# Native device and engine names, optimizer identifiers, and native localized cognates.
enum_invariant = {"CPU", "Cycles", "EEVEE", "IGS+", "MCMC", "MRNF"}
enum_shared = {"fr_FR": {"Collection", "Portrait"}, "nl_NL": {"GPU Compute"}}
catalog = json.loads((root / module / "ui_translations.json").read_text(encoding="utf-8"))
mask_mode = bpy.context.scene.lichtfeld_training.bl_rna.properties["mask_mode"]
assert mask_mode.translation_context == ui_text.CONTEXT
(save_issue,) = extension.preflight.save_issues()
assert save_issue == "Save the .blend before capture."
job_messages = (
    "Check installation again",
    "Saved images",
    "Reading LichtFeld account…",
    "Canceling connection…",
    "Back to previous job",
    "Evaluate model",
    "Use reserved views to evaluate the model",
    "Automatically limited",
    "Saved model",
    "Full preview",
    "Limited preview",
    "Shared preview",
    "No preview was produced",
    "No saved model is available",
    "Limit preview points only. Saved models keep all points",
    "Switch models without changing training or saved files",
    "Final model",
    "Best evaluated",
    "Checking the saved job…",
    "Retry job connection",
    "Try to reconnect to the saved job without starting another trainer",
    "Return to the job viewed before preparing this setup or connecting an external trainer",
    "The job file was not found. Open it from its new location or start a new capture.",
    "Cannot access the job file. Check the drive, network connection or permissions, then retry.",
    "The job file is invalid. Open another job or start a new capture.",
)
for index, locale in enumerate(ui_text.LOCALES):
    view.language = locale
    assert ui_text.translate(save_issue) == catalog[save_issue][index] != save_issue, locale
    paragraph_labels = []
    column = SimpleNamespace(label=lambda **label: paragraph_labels.append(label))
    layout = SimpleNamespace(column=lambda **kwargs: column)
    ui_text.draw_paragraph(layout, "Advanced", 300, localize=False)
    assert paragraph_labels == [{"text": "Advanced", "translate": False}], locale
    paragraph_labels.clear()
    ui_text.draw_paragraph(layout, "Advanced", 300)
    assert paragraph_labels == [{"text": catalog["Advanced"][index], "translate": False}], locale
    for key, native in native_labels[locale].items():
        assert bpy.app.translations.pgettext_iface(key) == native, (locale, key)
        assert ui_text.translate(key, context=ui_text.CONTEXT) == catalog[key][index], (locale, key)
    for property_name in ("capture_region_object", "rig_auto_fit", "rig_radius", "rig_distance_layers",
                          "rig_nearest_percent", "rig_custom_layer_spacing", "animation_step", "rig_path_sampling",
                          "rig_radial_orientation", "rig_lens", "engine", "seed_points", "sh_degree",
                          "strategy", "rotation_lr", "opacity_lr", "grow_fraction", "refine_every"):
        prop = bpy.context.scene.lichtfeld_training.bl_rna.properties[property_name]
        assert bpy.app.translations.pgettext_tip(prop.description, prop.translation_context) == catalog[prop.description][index], (locale, property_name)
    for rna in operator_types:
        for message, gettext in ((rna.name, bpy.app.translations.pgettext_iface),
                                 (rna.description, bpy.app.translations.pgettext_tip)):
            display = gettext(message, rna.translation_context)
            assert display != message, (locale, rna.identifier, message)
            if message in catalog:
                assert display == catalog[message][index], (locale, rna.identifier, message)
    for label, context in enum_labels:
        display = bpy.app.translations.pgettext_iface(label, context)
        if label not in enum_invariant | enum_shared.get(locale, set()):
            assert display != label, (locale, context, label)
    for tip, context in enum_tips | property_tips:
        assert bpy.app.translations.pgettext_tip(tip, context) != tip, (locale, context, tip)
    for message in job_messages:
        assert ui_text.translate(message) == catalog[message][index], (locale, message)
    assert ui_text.translate("Capture / Train", context=ui_text.CONTEXT) == catalog["Capture / Train"][index], locale
    assert bpy.app.translations.pgettext_iface(
        "Check framing", bpy.app.translations.contexts.operator_default
    ) == catalog["Check framing"][index], locale
    assert ui_text.translate("Reached step {step}", step="6000") == catalog["Reached step {step}"][index].format(step="6000")
    for label, fields in (
        ("Page / {pages}", {"pages": 7}),
        ("Capture cameras: {count}", {"count": 42}),
        ("Appearance: {options}", {"options": "PPISP"}),
        ("Rig reference: {name}", {"name": "Custom Object"}),
        ("Foreground mask: {mode}", {"mode": "Custom Mask"}),
        ("Checked distance: {distance}", {"distance": "1.25 m"}),
        ("Framing (last check): {note}", {"note": "Camera A"}),
        ("Coverage (last check): {note}", {"note": "Camera B"}),
        ("Device code: {code}", {"code": "ABCD-1234"}),
        ("Import into: {scene}", {"scene": "Portal"}),
        ("Imported into {scene}", {"scene": "Portal"}),
        ("Camera issues: {count:,}", {"count": 8}),
        ("{included:,} included · {excluded:,} excluded", {"included": 42, "excluded": 5}),
        ("Training budget: {steps:,} steps", {"steps": 1200}),
    ):
        assert ui_text.translate(label, **fields) == catalog[label][index].format(**fields), (locale, label)
    shown = "Shown: step {step} · {count} points"
    assert ui_text.translate(shown, step=42, count=1200) == catalog[shown][index].format(step=42, count=1200)
    for label in ("Box", "Capture", "Frames", "Layout", "Segment", "Select", "Portal", "Start"):
        assert bpy.app.translations.pgettext_iface(label, ui_text.CONTEXT) == catalog[label][index], (locale, label)
    assert ui_text.translate("Capture and train (frames: {count})", count=12) == catalog["Capture and train (frames: {count})"][index].format(count=12)
    assert ui_text.translate("LichtFeld untranslated test string") == "LichtFeld untranslated test string"

view.language = 'tr_TR'
turkish = ui_text.LOCALES.index('tr_TR')
for label in ("Capture", "Count", "Current", "Range", "Sampling", "Scene range"):
    assert ui_text.translate(label, context=ui_text.CONTEXT) == catalog[label][turkish], label
view.language = 'de_DE'
for label in ("Scene range", "Custom range", "Sampling"):
    assert ui_text.translate(label, context=ui_text.CONTEXT) == catalog[label][ui_text.LOCALES.index('de_DE')], label
settings = bpy.context.scene.lichtfeld_training.bl_rna.properties
for prop in ("animation_range", "rig_path_sampling"):
    assert settings[prop].translation_context == ui_text.CONTEXT, prop

view.language = 'zh_HANS'
assert ui_text.translate('Portal', context=ui_text.CONTEXT) == 'Portal'

view.language = 'tr_TR'
rig = bpy.context.scene.lichtfeld_training
rig.scope = 'SCENE'
rig.rig_mode = 'SPHERE'
rig.views = 4
rig.rig_distance_layers = 2
before = tuple(bpy.context.scene.objects)
try:
    bpy.ops.lichtfeld.create_rig()
except RuntimeError as error:
    assert catalog["Use at least four cameras per layer"][turkish] in str(error), error
else:
    raise AssertionError("Undersized rig layers were accepted")
assert tuple(bpy.context.scene.objects) == before
rig.views = 12
rig.rig_distance_layers = 3
rig.rig_custom_layer_spacing = True
rig.rig_layer_spacing = "50 75"
template = "Enter {count} inner percentages in descending order, from 1 to below 100"
try:
    bpy.ops.lichtfeld.create_rig()
except RuntimeError as error:
    assert catalog[template][turkish].format(count=2) in str(error), error
else:
    raise AssertionError("Out-of-order custom radii were accepted")
assert tuple(bpy.context.scene.objects) == before


contextual_tooltips = (
    (extension.LF_OT_capture_collection.description, SimpleNamespace(index=-1, use_edited=True),
     "Include the rig you are editing alongside the current capture sets"),
    (extension.portal_ui.LF_OT_portal_action.description, SimpleNamespace(action="refresh"),
     "Check your Portal gallery for available assets"),
    (extension.LF_OT_command.description, SimpleNamespace(action="pause"),
     "Pause the owned trainer at a safe step; the model and optimizer remain in memory"),
)
for describe, properties, message in contextual_tooltips:
    assert describe(bpy.context, properties) == catalog[message][turkish]
view.use_translate_tooltips = False
for describe, properties, message in contextual_tooltips:
    assert describe(bpy.context, properties) == message
view.use_translate_tooltips = True

with patch.object(extension.jobs, "captured_dataset", return_value=(
    {"source_file": "Portrait.blend"}, None, None, {"views": 48, "foreground_fraction": 0.05}
)), patch.object(extension.ui_runtime, "submit", side_effect=lambda work, done, _fail: done(work())):
    assert bpy.ops.lichtfeld.inspect_dataset() == {'FINISHED'}
dataset = bpy.context.scene.lichtfeld_training
assert dataset.dataset_summary == catalog["Saved views: {count:,} · {name}"][turkish].format(
    count=48, name="Portrait.blend"
)
assert dataset.dataset_coverage == catalog[
    "Subject: {coverage:.0%} of image pixels. Consider moving the rig closer."
][turkish].format(coverage=0.05)

rig.rig_custom_layer_spacing = False
rig.rig_distance_layers = 1
assert bpy.ops.lichtfeld.create_rig() == {'FINISHED'}
collection = rig.camera_collection
original_recipe = collection["lichtfeld_rig_recipe"]
corrupt_recipe = json.loads(original_recipe)
corrupt_recipe["rig_path_spacing"] = -1
collection["lichtfeld_rig_recipe"] = json.dumps(corrupt_recipe)
try:
    bpy.ops.lichtfeld.read_rig()
except RuntimeError as error:
    detail = catalog["Rig parameter outside its range: {parameter}"][turkish].format(parameter="rig_path_spacing")
    assert catalog["Invalid rig metadata: {detail}"][turkish].format(detail=detail) in str(error), error
else:
    raise AssertionError("Invalid metadata was accepted")
assert collection["lichtfeld_rig_recipe"] == json.dumps(corrupt_recipe)
collection["lichtfeld_rig_recipe"] = original_recipe
camera = next(obj for obj in collection.objects if obj.type == "CAMERA")
camera.name = "Portrait"
camera.data.type = 'ORTHO'
checks = extension.preflight.camera_checks(bpy.context)
try:
    while True:
        next(checks)
except StopIteration as exhausted:
    diagnostics = exhausted.value["camera_issues"]
assert list(diagnostics.values()) == ["Portrait"]
raw = next(iter(diagnostics))
assert raw == "Camera Portrait: capture requires a Perspective camera"
label = catalog["Camera {name}"][turkish].format(name="Portrait")
issue = catalog["capture requires a Perspective camera"][turkish]
assert ui_text.translate(raw) == f"{label}: {issue}"
camera.data.type = 'PERSP'

animation = extension.animation_preview
with (patch.object(animation.jobs, "read_job", return_value={"animation": {"frames": [{"frame": 42, "ordinal": 0}]}}),
      patch.object(animation, "read_dataset_json", return_value={"frame_000001": {}})):
    try:
        animation.read_sequence(root)
    except ValueError as error:
        message = "Missing saved splat for frame {frame}"
        assert str(error) == message.format(frame=42)
        assert ui_text.translate_error(error) == catalog[message][turkish].format(frame=42)
    else:
        raise AssertionError("Mismatched animation frame was accepted")

from lichtfeld_training.capture_region import check_instance_asset

asset = bpy.data.collections.new("Portrait")
asset.hide_render = True
instance = bpy.data.objects.new("Camera {name}", None)
instance.instance_type = 'COLLECTION'
instance.instance_collection = asset
try:
    check_instance_asset(asset, instance)
except ValueError as error:
    report = json.loads(json.dumps({
        "error": str(error), "error_translation": ui_text.diagnostic_translation(error),
    }))
    raw, details = report["error"], report["error_translation"]
    diagnostic = ui_text.render_diagnostic(raw, details)
    assert diagnostic == raw and diagnostic is not raw
    for index, locale in enumerate(ui_text.LOCALES):
        view.language = locale
        expected = catalog[details["template"]][index].format(name=instance.name, collection=asset.name)
        assert ui_text.translate(diagnostic) == expected
        assert ui_text.translate(ui_text.render_diagnostic(raw, None)) == raw
        assert ui_text.render_diagnostic("Different failure", details) == "Different failure"
        assert ui_text.render_diagnostic(raw, {"template": "{a.__class__}", "values": {"a": 1}}) == raw
else:
    raise AssertionError("Mismatched collection visibility was accepted")

# The normal capture preflight distinguishes a reversed range and an unsupported temporal setup.
rig.capture_timing = "RANGE"
rig.animation_range = "CUSTOM"
rig.animation_training = "TEMPORAL"
rig.animation_start = 10
rig.animation_end = 9
rig.enable_eval = True

for end, expected in (
    (9, "Choose a valid animation frame range and step"),
    (10, "Temporal training requires at least two captured frames."),
    (12, "Turn off Evaluate model for temporal training."),
):
    rig.animation_end = end
    scan = extension.preflight.collect(bpy.context)
    try:
        while True:
            next(scan)
    except StopIteration as exhausted:
        messages = exhausted.value["errors"]
    assert expected in messages, messages
    for index, locale in enumerate(ui_text.LOCALES):
        view.language = locale
        assert ui_text.translate(expected) == catalog[expected][index]
        if end == 12:
            assert ui_text.translate("Evaluate model") in ui_text.translate(expected)

# Portal and the trainer both use the same bounded PLY parser.
from io import BytesIO

try:
    extension.session_reader.read_ply(BytesIO(b"not a PLY"))
except ValueError as error:
    expected = "Expected a binary Gaussian PLY"
    assert str(error) == expected
    for index, locale in enumerate(ui_text.LOCALES):
        view.language = locale
        assert ui_text.translate_error(error) == catalog[expected][index]
else:
    raise AssertionError("Corrupt PLY was accepted")

# An evaluated guide with no usable path must report the same diagnostic in every locale.
guide_data = bpy.data.curves.new("Guide", 'CURVE')
guide_data.dimensions = '3D'
guide_data.splines.new('POLY')
guide = bpy.data.objects.new("Guide", guide_data)
bpy.context.scene.collection.objects.link(guide)
try:
    list(extension.rig_path.positions(bpy.context, guide, 4))
except ValueError as error:
    expected = "The evaluated curve has no usable path"
    assert str(error) == expected
    for index, locale in enumerate(ui_text.LOCALES):
        view.language = locale
        assert ui_text.translate_error(error) == catalog[expected][index]
else:
    raise AssertionError("A one-point path guide was accepted")
assert bpy.data.objects.get("Guide") == guide
assert len(guide_data.splines[0].points) == 1

# Retain both actual camera names when a generated index is duplicated.
cameras = [obj for obj in collection.objects if obj.type == 'CAMERA' and obj.get('lichtfeld_generated')]
first, second = cameras[:2]
index = second["lichtfeld_camera_index"]
second["lichtfeld_camera_index"] = first["lichtfeld_camera_index"]
try:
    list(extension.rig_edit.managed_members(collection))
except ValueError as error:
    message = ui_text.error_message(error)
    assert message.values == {"first": first.name, "second": second.name}
    for locale_index, locale in enumerate(ui_text.LOCALES):
        view.language = locale
        expected = catalog[message.template][locale_index].format(**message.values)
        assert ui_text.translate_error(error) == expected
else:
    raise AssertionError("A duplicate camera index was accepted")
finally:
    second["lichtfeld_camera_index"] = index

# Trying the actual live-edit operator with unapplied changes must leave the rig untouched.
view.language = 'it_IT'
rig.views += 1
objects_before = tuple(collection.objects)
poses_before = {obj.name: obj.matrix_world.copy() for obj in cameras}
try:
    bpy.ops.lichtfeld.live_rig()
except RuntimeError as error:
    expected = "Apply or revert pending rig parameters before editing live"
    assert catalog[expected][ui_text.LOCALES.index("it_IT")] in str(error), error
else:
    raise AssertionError("Live editing accepted unapplied rig parameters")
finally:
    rig.views -= 1
assert not extension.rig_edit.live_root(rig)
assert tuple(collection.objects) == objects_before
assert all(obj.matrix_world == poses_before[obj.name] for obj in cameras)

# Refuse to launch unsaved capture and report the instruction in the selected locale.
view.language = 'it_IT'
with patch.object(extension.ui_runtime, 'report_notice') as notice:
    assert extension.LF_OT_start.launch(bpy.context, {"errors": []}) == {'CANCELLED'}
    level, diagnostic = notice.call_args.args
    assert level == 'ERROR'
    expected = "Save the .blend first. Background capture uses that exact saved revision."
    assert diagnostic == expected
    assert ui_text.translate(diagnostic) == catalog[expected][ui_text.LOCALES.index("it_IT")]
assert not rig.running and not rig.job_directory

# Dialog overrides do not go through the native RNA property label lookup.
view.language = 'it_IT'
dialog = SimpleNamespace(invoke_props_dialog=lambda operator, **kwargs: kwargs)
context = SimpleNamespace(scene=bpy.context.scene, window_manager=dialog)
from lichtfeld_training.rig_mesh_ui import LF_OT_planar_grid_spacing
from lichtfeld_training.rig_path import LF_OT_floor_stations

assert LF_OT_planar_grid_spacing.invoke(None, context, None)["confirm_text"] == "Suggerisci"
assert LF_OT_floor_stations.invoke(SimpleNamespace(refresh=True), context, None)["title"] == "Aggiorna le stazioni del pavimento"

# Mask validation must name the same options that appear in Blender's enum.
from lichtfeld_training.bridge_core import capture_mask_mode
try:
    capture_mask_mode("alpha_consistent", has_alpha=False)
except ValueError as error:
    expected = "This capture has no foreground mask. Enable a transparent background or choose Automatic or None."
    assert str(error) == expected
    for index, locale in enumerate(ui_text.LOCALES):
        view.language = locale
        message = ui_text.translate_error(error)
        assert message == catalog[expected][index]
        for label in ("Automatic", "None"):
            assert ui_text.translate(label, context=ui_text.CONTEXT) in message
else:
    raise AssertionError("Foreground mask mode accepted a capture without alpha")

view.language = 'en_US'
assert bpy.app.translations.pgettext_iface("Capture / Train", ui_text.CONTEXT) == "Capture / Train"
assert bpy.ops.preferences.addon_disable(module=module) == {'FINISHED'}
print("UI_TRANSLATIONS_ALL_LOCALES_PASS")

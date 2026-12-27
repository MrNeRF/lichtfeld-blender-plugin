# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Capture two animated frames with a fixed ROI and prepare a native batch manifest."""

import json
import subprocess
import sys
from pathlib import Path
import bpy
import numpy as np
root = Path(__file__).resolve().parents[2]
qa = Path(sys.argv[sys.argv.index("--") + 1]).resolve()
qa.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(root / "lichtfeld_training"))
from animation_capture import batch_manifest, frame_plan
from capture_region import region_spec
from bridge_core import atomic_json
from render_worker import read_capture_rgba

assert frame_plan(qa, -2, 3, 2, 24, 1)["fps"] == 12
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
cube = bpy.data.objects["Cube"]
offset_x = 3.0
cube.location.x = offset_x
for frame, angle in [(1, 0), (3, .5)]:
    cube.rotation_euler.z = angle
    cube.keyframe_insert(data_path="rotation_euler", frame=frame)
from mathutils import Matrix, Vector
names = []
for index, location in enumerate(((6, 0, 4), (0, 6, 4), (-6, 0, 4), (0, -6, 4))):
    camera = bpy.data.objects.new(f"Shot {index}", bpy.data.cameras.new(f"Shot {index}"))
    scene.collection.objects.link(camera)
    camera.location = location
    camera.rotation_euler = (-Vector(location)).to_track_quat("-Z", "Y").to_euler()
    camera.location.x += offset_x
    names.append(camera.name)
plan = frame_plan(qa, 1, 3, 2, 24, 1)
worker = root/"lichtfeld_training/render_worker.py"
world_from_region = (Matrix.Translation((offset_x + .2, -.15, 0)) @ Matrix.Rotation(.35, 4, "Z")
                     @ Matrix.Diagonal((.65, 1.5, 1.5, 1)))
world_to_unit = np.array(world_from_region.inverted())
empty = bpy.data.objects.new("Capture region", None)
scene.collection.objects.link(empty)
empty.empty_display_type = "CUBE"
empty.empty_display_size = .5
empty.matrix_world = world_from_region @ Matrix.Scale(2, 4)
bpy.context.view_layer.update()
roi = region_spec(bpy.context, empty)
assert roi["shape"] == "BOX"
assert np.allclose(roi["world_to_unit"], world_to_unit)
source = qa / "animation.blend"
bpy.ops.wm.save_as_mainfile(filepath=str(source))


def render_job(job, *, recover=False):
    out = Path(job["root"])
    out.mkdir(parents=True, exist_ok=True)
    job_path = out / "job.json"
    atomic_json(job_path, job)
    scene_path = out / "capture.blend" if recover else source
    options = ["--finalize-capture"] if recover else []
    run = subprocess.run([bpy.app.binary_path, "-b", "--factory-startup", str(scene_path), "-t", "2",
                          "--python-exit-code", "1", "--python", str(worker), "--", str(job_path),
                          *options], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return run.returncode, run.stdout.decode(errors="replace")


masks = []
for entry in plan["frames"]:
    out = Path(entry["capture"])
    out.mkdir(parents=True, exist_ok=True)
    job = dict(schema=1, id=out.name, root=str(out), source_file=str(source), scene=scene.name,
               view_layer=bpy.context.view_layer.name, frame=entry["frame"], scope="SCENE" if entry["ordinal"] == 0 else "COLLECTION", sources=["Cube"],
               cameras=names, engine="CYCLES", cycles_device="CPU", samples=4, resolution=64,
               seed_points=1000, test_every=4,
               capture_region=roi, capture_alpha=True, export_mask_sidecars=entry["ordinal"] != 0)
    code, log = render_job(job)
    assert code == 0, log[-3000:]
    dataset = out/"dataset"
    recovered = json.loads((dataset/"manifest.json").read_text())
    assert recovered["views"] == 4 and recovered["frame"] == entry["frame"]
    view = json.loads((dataset/"transforms.json").read_text())["frames"][1]
    mask = read_capture_rgba(dataset / view["file_path"], view["w"], view["h"])[:, :, 3]
    if job["export_mask_sidecars"]:
        sidecar = read_capture_rgba(dataset / view["mask_path"], view["w"], view["h"])[:, :, 0]
        assert np.array_equal(sidecar, mask)
    else:
        assert "mask_path" not in view and not (dataset / "masks").exists()
        code, log = render_job(job, recover=True)
        assert code == 0, log[-3000:]
    assert 0 < np.count_nonzero(mask) < mask.size
    masks.append(mask)
    encoded = (dataset / "pointcloud.ply").read_bytes().split(b"end_header\n", 1)[1]
    points = np.frombuffer(encoded, dtype=[("xyz", "<f4", (3,)), ("rgb", "u1", (3,))])["xyz"]
    unit_points = points @ world_to_unit[:3, :3].T + world_to_unit[:3, 3]
    assert points.size and np.max(np.abs(unit_points)) <= 1.00001
assert not np.array_equal(*masks)
mask_path = dataset / view["mask_path"]
mask_before = mask_path.read_bytes()
code, log = render_job(job, recover=True)
assert code == 0, log[-3000:]
assert mask_path.read_bytes() == mask_before
away = dict(roi, world_to_unit=np.array(Matrix.Translation((100, 0, 0)) @
                                       world_from_region.inverted()).tolist())
code, log = render_job(dict(job, capture_region=away), recover=True)
assert code != 0 and "The capture region changed" in log
assert mask_path.read_bytes() == mask_before
code, log = render_job(dict(job, root=str(qa / "empty-region"), id="empty-region",
                            capture_region=away))
assert code != 0 and "No selected surface remains inside the capture region" in log
code, log = render_job(job, recover=True)
assert code == 0, log[-3000:]

manifest = batch_manifest(plan, qa / "training.json")
assert len(manifest["jobs"]) == 2 and "--eval" not in manifest["args"]
atomic_json(qa/"batch.json",manifest)
print("ANIMATED_FRAMES_ROI_AND_BATCH_MANIFEST_PASS", flush=True)


if "--backend" in sys.argv or "--export-sequence" in sys.argv:
    import time

    sys.path.insert(0, str(root))
    bpy.ops.preferences.addon_enable(module="lichtfeld_training")
    import lichtfeld_training as extension

    prefs = extension.preferences(bpy.context)
    export_sequence = "--export-sequence" in sys.argv
    prefs.backend_path = "" if export_sequence else sys.argv[sys.argv.index("--backend") + 1]
    prefs.jobs_directory = str(qa / "jobs")
    settings = scene.lichtfeld_training
    capture_cameras = bpy.data.collections.new("Animation cameras")
    scene.collection.children.link(capture_cameras)
    for name in names:
        capture_cameras.objects.link(bpy.data.objects[name])
    settings.camera_collection = capture_cameras
    settings.capture_region_object = empty
    settings.dataset_mode = "EXPORT" if export_sequence else "CAPTURE"
    settings.capture_timing = "RANGE"
    settings.animation_step = 2
    expect_live = "--expect-live-preview" in sys.argv
    temporal = "--temporal" in sys.argv
    if temporal:
        settings.animation_live_preview = "--no-live" not in sys.argv
        settings.animation_training = "TEMPORAL"
        settings.enable_eval = False
    settings.iterations = 1800 if expect_live or "--stop-temporal" in sys.argv else 16
    if temporal:
        settings.preview_mode = "LIVE"
    settings.max_points = 1000
    settings.seed_points = 1000
    settings.sh_degree = 0
    scene.frame_start, scene.frame_end = 1, 10
    settings.animation_range = "CUSTOM"
    settings.animation_start, settings.animation_end = 1, 4
    scene.frame_set(1)
    scene.cycles.samples = 4
    scene.render.resolution_x = scene.render.resolution_y = 64
    scene.render.resolution_percentage = 100
    if temporal:
        from bridge_core import training_config
        scene.render.fps = 30
        scene.render.fps_base = 1.001
        assert settings.auto_temporal_steps
        scan = extension.preflight.collect(bpy.context)
        try:
            while True:
                next(scan)
        except StopIteration as done:
            capture = done.value
        for end, expected in ((4, 6000), (148, 7400), (202, 10100)):
            settings.animation_end = end
            job = extension.capture_job(bpy.context, capture, sequence=True)
            assert job["iterations"] == expected
            assert training_config(job)["optimization"]["iterations"] == expected
            assert job["optimizer"]["stop_refine"] == round(expected * settings.refine_end)
        assert extension.capture_job(bpy.context, capture)["iterations"] == settings.iterations
        settings.animation_training = "INDEPENDENT"
        assert extension.capture_job(bpy.context, capture, sequence=True)["iterations"] == settings.iterations
        settings.animation_training = "TEMPORAL"
        settings.animation_end = 4
        settings.auto_temporal_steps = False
    bpy.ops.wm.save_as_mainfile(filepath=str(source))
    if export_sequence:
        destination = qa / "exports"
        destination.mkdir()
        assert bpy.ops.lichtfeld.export_dataset(directory=str(destination)) == {"FINISHED"}, settings.detail
    else:
        assert bpy.ops.lichtfeld.start_training() == {"FINISHED"}, settings.detail
    job_root = Path(settings.job_directory)
    live_frames = set()
    translated_capture_messages = []
    if export_sequence:
        view = bpy.context.preferences.view
        view.use_translate_interface = True
        view.language = 'it_IT'
    def finished(*, stop_after_first=False, stop_capture=False, supervisor_pid=None):
        deadline = time.monotonic() + 240
        requested = False
        while time.monotonic() < deadline:
            extension.poll_jobs()
            state = extension.read_json(job_root / "state.json", {})
            details = state.get("message_translation")
            if export_sequence and details and details.get("template") == "Capturing frame {frame} ({index}/{count})":
                raw = state["message"]
                message = extension.ui_text.render_diagnostic(raw, details)
                assert message == raw
                translated_capture_messages.append(extension.ui_text.translate(message))
            if expect_live:
                from lichtfeld_training import animation_preview
                preview = animation_preview.current(scene)
                if (state.get("state") == "training animation" and preview and preview.live
                        and preview.object and not preview.object.hide_viewport
                        and (preview.displayed in (1, 2) if temporal else preview.displayed == state.get("animation_preview"))):
                    live_frames.add(preview.displayed)
            if state.get("state") in {"completed", "failed", "stopped"} and (supervisor_pid is None or state.get("supervisor_pid") != supervisor_pid):
                return state
            if stop_capture and not requested and state.get("message", "").startswith("Capturing frame 3"):
                assert state["capture_ordinal"] == 1, state
                if extension.allowed(bpy.context, "stop"):
                    assert bpy.ops.lichtfeld.training_command(action="stop") == {"FINISHED"}
                    requested = True
            if "--stop-temporal" in sys.argv and supervisor_pid is None and not requested:
                runtime = extension.read_json(job_root / "runtime.json", {})
                if runtime.get("iteration", 0) > 10 and state.get("state") == "training animation" and extension.allowed(bpy.context, "stop"):
                    assert bpy.ops.lichtfeld.training_command(action="stop") == {"FINISHED"}
                    requested = True
            if stop_after_first and not requested:
                second_started = any(b"Starting: frame_000001" in log.read_bytes()
                                     for log in (job_root / "batch").glob("*/training.log"))
                if (second_started and state.get("message") == "Training frame 3 (2/2 this run)"
                        and extension.allowed(bpy.context, "stop")):
                    assert bpy.ops.lichtfeld.training_command(action="stop") == {"FINISHED"}
                    requested = True
            time.sleep(.1)
        raise AssertionError((job_root, state))

    if export_sequence:
        state = finished()
        assert "Cattura del fotogramma 1 (1/2)" in translated_capture_messages, translated_capture_messages
        print("ANIMATION_SUPERVISOR_PROGRESS_TRANSLATED_PASS", flush=True)
        assert state.get("state") == "completed", state
        output = Path(state["export_directory"])
        sequence = extension.read_json(output / "sequence.json")
        assert [item["frame"] for item in sequence["frames"]] == [1, 3]
        assert all(extension.jobs.captured_dataset(output / item["dataset"])[3]["views"] == 4
                   for item in sequence["frames"])
        assert not (job_root / "backend.json").exists()
        assert not (job_root / "training.json").exists()
        print("ANIMATION_DATASET_EXPORT_WITHOUT_STUDIO_PASS", flush=True)
        sys.exit(0)
    if "--stop-temporal" in sys.argv or "--conversion-retry" in sys.argv:
        output = job_root / "splats"
        if "--conversion-retry" in sys.argv:
            deadline = time.monotonic() + 30
            while not (job_root / "job.json").exists() and time.monotonic() < deadline:
                extension.poll_jobs()
                time.sleep(.1)
            output.mkdir()
            (output / "sentinel").write_bytes(b"untouched")
        stopped = finished()
        if "--conversion-retry" in sys.argv:
            assert stopped["state"] == "failed" and stopped["conversion_pending"], stopped
            model = job_root / "output" / "temporal.ply"
            original_model = model.stat().st_mtime_ns
            assert (output / "sentinel").read_bytes() == b"untouched"
            output.rename(job_root / "occupied-folder")
        else:
            assert stopped["state"] == "stopped" and not stopped["conversion_pending"], stopped
            assert Path(stopped["partial_model"]) == job_root / "output" / "temporal-partial.ply"
            assert Path(stopped["partial_model"]).stat().st_size > 0
            assert not (job_root / "temporal-result.json").exists() and not output.exists()
        deadline = time.monotonic() + 10
        while not bpy.ops.lichtfeld.retry_animation.poll() and time.monotonic() < deadline:
            extension.poll_jobs()
            time.sleep(.1)
        assert bpy.ops.lichtfeld.retry_animation() == {"FINISHED"}
        state = finished(supervisor_pid=stopped["supervisor_pid"])
        assert state["state"] == "completed", state
        deadline = time.monotonic() + 15
        while not settings.result_object and time.monotonic() < deadline:
            extension.poll_jobs()
            time.sleep(.025)
        assert settings.result_object and settings.result_object.is_property_set("lichtfeld_sequence")
        if "--conversion-retry" in sys.argv:
            assert model.stat().st_mtime_ns == original_model
        if "--no-live" in sys.argv:
            runtime = extension.read_json(job_root / "runtime.json")
            assert not runtime["previews_enabled"] and not runtime.get("preview")
            assert not extension.animation_preview.current(scene)
        print("TEMPORAL_STOP_OR_CONVERSION_RECOVERY_PASS", flush=True)
        sys.exit(0)
    if "--stop-capture" in sys.argv:
        stopped = finished(stop_capture=True)
        assert stopped.get("state") == "stopped" and stopped["capture_pending"], stopped
        assert "animation_saved" not in stopped and "animation_missing" not in stopped, stopped
        first = job_root / "frames/000000/dataset/manifest.json"
        before = first.stat().st_mtime_ns
        deadline = time.monotonic() + 10
        while not bpy.ops.lichtfeld.retry_animation.poll() and time.monotonic() < deadline:
            extension.poll_jobs()
            time.sleep(.1)
        assert bpy.ops.lichtfeld.retry_animation() == {"FINISHED"}
        state = finished(supervisor_pid=stopped["supervisor_pid"])
        assert first.stat().st_mtime_ns == before
        assert scene.frame_end == 10
        print("ANIMATION_CAPTURE_RESUME_PRESERVES_FIRST_DATASET_PASS", flush=True)
    elif "--stop-and-retry" in sys.argv:
        state = finished(stop_after_first=True)
        assert state.get("state") == "stopped", (job_root, state)
        partial = extension.read_json(job_root / "animation-results.json")
        assert set(partial) == {"frame_000000"}, (job_root, partial, state)
        captured = {path: path.stat().st_mtime_ns for path in job_root.glob("frames/*/dataset/manifest.json")}
        assert len(captured) == 2
        deadline = time.monotonic() + 10
        while not bpy.ops.lichtfeld.retry_animation.poll() and time.monotonic() < deadline:
            extension.poll_jobs()
            time.sleep(.1)
        assert bpy.ops.lichtfeld.retry_animation() == {"FINISHED"}
        state = finished(supervisor_pid=state["supervisor_pid"])
        assert {path: path.stat().st_mtime_ns for path in captured} == captured
        retried = extension.read_json(job_root / "animation-results.json")
        assert retried["frame_000000"]["sha256"] == partial["frame_000000"]["sha256"]
        assert retried["frame_000000"]["capture"] == partial["frame_000000"]["capture"]
        print("ANIMATION_STOP_AND_RETRY_PRESERVES_FIRST_SPLAT_PASS", flush=True)
    else:
        state = finished()
    assert state.get("state") == "completed", (job_root, state)
    if expect_live:
        binding = extension.ui_runtime.binding(scene)
        assert live_frames, (binding.reader.error, binding.reader.status_error, settings.detail, binding.reader.status.get("preview_error"))
        print("ANIMATION_LIVE_SNAPSHOT_PASS", flush=True)
    if temporal:
        assert (job_root / "output" / "temporal.ply").stat().st_size > 0
        if expect_live:
            assert live_frames == {1, 2}, live_frames
        manifest = extension.read_json(job_root / "sequence.json")
        assert [f["frame"] for f in manifest["frames"]] == [1, 3]
        np.testing.assert_allclose([f["seconds"] for f in manifest["frames"]],
                                   [0, 2 * scene.render.fps_base / scene.render.fps])
    results = extension.read_json(job_root / "animation-results.json")
    assert set(results) == {"frame_000000", "frame_000001"}
    sequence_folder = Path(state["export_directory"])
    sequence = extension.read_json(sequence_folder / "sequence.json")
    if temporal:
        assert sequence["frames"] == ["frame_000000.ply", "frame_000001.ply"]
    else:
        assert [item["frame"] for item in sequence["frames"]] == [1, 3]
        assert sequence["end"] == 4
    assert all(Path(record["path"]).parent == sequence_folder for record in results.values())
    assert all((sequence_folder / (item if temporal else item["ply"])).is_file() for item in sequence["frames"])
    for entry in results.values():
        assert Path(entry["path"]).stat().st_size == entry["bytes"] > 0
    assert scene.frame_current == 1
    print("ANIMATION_OPERATOR_EXPORTS_SEQUENCE_PASS", flush=True)


    from lichtfeld_training import animation_preview

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        binding = extension.ui_runtime.peek(scene)
        if binding and binding.status.get("state") == "completed" and bpy.ops.lichtfeld.preview_animation.poll():
            break
        extension.poll_jobs()
        time.sleep(.05)
    source_hidden = cube.hide_get()
    assert bpy.ops.lichtfeld.preview_animation() == {"FINISHED"}
    playback = animation_preview.current(scene)

    def display(index):
        deadline = time.monotonic() + 10
        while (playback.displayed != index or playback.visibility_stage is not None
               or playback.object.hide_viewport) and not playback.error and time.monotonic() < deadline:
            extension.poll_jobs()
            time.sleep(.05)
        assert not playback.error, playback.error
        assert playback.displayed == index and not playback.object.hide_viewport
        return playback.object

    obj = display(0)
    original_cloud = obj.data.session_uid
    assert obj.type == "POINTCLOUD" and obj.hide_render
    assert obj.is_runtime_data and obj.data.is_runtime_data
    assert cube.hide_get()
    assert bpy.ops.lichtfeld.preview_animation(compare_source=True) == {"FINISHED"}
    deadline = time.monotonic() + 10
    while playback.visibility_stage is not None and time.monotonic() < deadline:
        extension.poll_jobs()
    assert playback.visibility_stage is None
    assert obj.hide_viewport and cube.hide_get() == source_hidden
    assert bpy.ops.lichtfeld.preview_animation(compare_source=True) == {"FINISHED"}
    assert display(0) == obj and cube.hide_get()
    scene.frame_set(3)
    extension.poll_jobs()
    assert playback.frame == 1
    scene.frame_set(1)
    deadline = time.monotonic() + 10
    while (playback.frame != 0 or playback.displayed != 0) and time.monotonic() < deadline:
        extension.poll_jobs()
        time.sleep(.05)
    assert playback.displayed == 0 and not playback.error
    scene.frame_set(2)
    extension.poll_jobs()
    assert playback.displayed == 0
    scene.frame_set(3)
    assert display(1) == obj
    assert obj.data.get("lichtfeld_sample") == results["frame_000001"]["sha256"]
    assert all(cloud.session_uid != original_cloud for cloud in bpy.data.pointclouds)
    scene.frame_set(4)
    extension.poll_jobs()
    assert playback.displayed == 1 and not obj.hide_viewport
    scene.frame_set(5)
    extension.poll_jobs()
    assert obj.hide_viewport
    assert cube.hide_get()
    last_cloud = obj.data.name
    assert bpy.ops.lichtfeld.preview_animation() == {"FINISHED"}
    assert not animation_preview.current(scene)
    assert cube.hide_get() == source_hidden
    assert bpy.data.pointclouds.get(last_cloud) is None
    scene.frame_set(1)
    assert bpy.ops.lichtfeld.preview_animation() == {"FINISHED"}
    playback = animation_preview.current(scene)
    assert display(0) and cube.hide_get()
    assert bpy.ops.wm.save_as_mainfile(filepath=str(qa / "preview-save.blend"), copy=True) == {"FINISHED"}
    assert not animation_preview.current(scene) and cube.hide_get() == source_hidden
    print("ANIMATION_TIMELINE_PREVIEW_PASS", flush=True)

    linked = [obj for obj in scene.objects if obj.is_property_set("lichtfeld_sequence")]
    assert len(linked) == 1 and linked[0] == scene.lichtfeld_training.result_object
    assert bpy.ops.lichtfeld.import_animation() == {"FINISHED"}
    assert len([obj for obj in scene.objects if obj.is_property_set("lichtfeld_sequence")]) == 1
    asset = bpy.context.view_layer.objects.active
    assert asset.type == "POINTCLOUD" and not asset.is_runtime_data and not asset.hide_render
    assert len(asset.lichtfeld_sequence.frames) == 2
    if temporal:
        from lichtfeld_training.session_geometry import source_model_transform
        np.testing.assert_allclose(np.asarray(asset.matrix_world), source_model_transform(), atol=1e-6)
        from lichtfeld_training.session_reader import read_ply
        with Path(results["frame_000000"]["path"]).open("rb") as stream:
            means = read_ply(stream)[0]["means"]
        xyz = np.empty(means.size, dtype=np.float32)
        asset.data.attributes["position"].data.foreach_get("vector", xyz)
        np.testing.assert_allclose(xyz.reshape(-1, 3), means)
    for frame, index in [(1, 0), (2, 0), (3, 1), (4, 1)]:
        scene.frame_set(frame)
        assert asset.data.get("lichtfeld_sample") == results[f"frame_{index:06d}"]["sha256"]
        assert len(asset.data.points) > 0
        xyz = np.empty(len(asset.data.points) * 3, dtype=np.float32)
        asset.data.attributes["position"].data.foreach_get("vector", xyz)
        world = xyz.reshape(-1, 3) @ np.asarray(asset.matrix_world)[:3, :3].T + np.asarray(asset.matrix_world)[:3, 3]
        assert abs(np.median(world[:, 0]) - offset_x) < 1.1
    asset.location.x += 3
    name, location = asset.name, asset.location.x
    saved_scene = qa / "saved-project" / "linked-sequence.blend"
    saved_scene.parent.mkdir()
    bpy.ops.wm.save_as_mainfile(filepath=str(saved_scene))
    bpy.ops.wm.open_mainfile(filepath=str(saved_scene))
    scene = bpy.context.scene
    asset = scene.objects[name]
    assert not animation_preview.current(scene)
    for frame, index in [(1, 0), (2, 0), (3, 1), (5, None), (1, 0)]:
        scene.frame_set(frame)
        if index is None:
            assert not len(asset.data.points)
        else:
            assert asset.data.get("lichtfeld_sample") == results[f"frame_{index:06d}"]["sha256"]
            assert len(asset.data.points) > 0
        assert asset.location.x == location
    print("PERSISTENT_SEQUENCE_REOPEN_AND_TIMELINE_PASS", flush=True)
    sample = asset.lichtfeld_sequence.frames[1]
    saved_path = sample.path
    sample.path = "missing-sample.ply"
    scene.frame_set(3)
    assert not len(asset.data.points) and asset.get("lichtfeld_sequence_error")
    sample.path = saved_path
    scene.frame_set(3)
    assert asset.data.get("lichtfeld_sample") == sample.sha256 and "lichtfeld_sequence_error" not in asset

    scene = bpy.data.scenes.new("Inspect existing animation")
    bpy.context.window.scene = scene
    assert bpy.ops.lichtfeld.load_job(filepath=str(job_root / "job.json")) == {"FINISHED"}
    deadline = time.monotonic() + 15
    while not bpy.ops.lichtfeld.import_animation.poll() and time.monotonic() < deadline:
        extension.poll_jobs()
        time.sleep(.025)
    assert not list(scene.objects)
    assert bpy.ops.lichtfeld.import_animation() == {"FINISHED"}
    assert len(scene.objects) == 1
    print("HISTORICAL_JOB_EXPLICIT_IMPORT_PASS", flush=True)

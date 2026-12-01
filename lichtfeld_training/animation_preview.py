# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""A bounded, viewport-only preview of a completed animation job."""

from bisect import bisect_right
from pathlib import Path
from threading import Event
import time

import bpy
from mathutils import Matrix

from . import jobs, ui_runtime
from .bridge_core import read_dataset_json
from .session_geometry import source_model_transform
from .session_reader import blender_fields, load_record
from .visibility import source_steps


_active = {}
_ISOLATED = "lichtfeld_animation_isolated"


def visibility_job(job):
    return {"id": job["id"], "view_layer": job.get("view_layer", "")}


def restore_isolation(scene):
    saved = scene.get(_ISOLATED)
    if saved is not None:
        if hasattr(saved, "get"):
            for _ in source_steps(scene, saved, False, restore_only=True, baseline=saved.get("visibility", {})):
                pass
        scene.pop(_ISOLATED, None)


def read_sequence(directory):
    root = Path(directory).resolve()
    job = jobs.read_job(root / "job.json")
    records = read_dataset_json(root / "animation-results.json", {})
    entries = job["animation"]["frames"]
    frames = tuple(entry["frame"] for entry in entries)
    if not frames or len(frames) != len(records) or any(a >= b for a, b in zip(frames, frames[1:])):
        raise ValueError("The animation requires a complete sequence of saved splats")
    exports = []
    for ordinal, entry in enumerate(entries):
        if entry["ordinal"] != ordinal:
            raise ValueError("Invalid animation frame order")
        record = records.get(f"frame_{ordinal:06d}")
        if not isinstance(record, dict):
            raise ValueError(f"Missing saved splat for frame {entry['frame']}")
        path = Path(record["path"]).relative_to(root)
        if (path.parts != ("splats", f"frame_{ordinal:06d}.ply")
                and (len(path.parts) != 5 or path.parts[:3] != ("frames", f"{ordinal:06d}", "output")
                     or path.name != "frame.ply")):
            raise ValueError("Animation splat is outside its frame's output folder")
        exports.append({**record, "path": path.as_posix()})
    end = job["animation"].get("end", frames[-1])
    if type(end) is not int or end < frames[-1]:
        raise ValueError("Invalid animation end frame")
    return (root, frames, end, exports), visibility_job(job)


def read_frame(root, record, cancel):
    arrays, _ = load_record(root, record, should_cancel=cancel.is_set)
    if cancel.is_set():
        raise InterruptedError("Preview frame changed")
    return len(arrays["means"]), blender_fields(arrays)


def sample_index(current, frames, end, key=None):
    index = bisect_right(frames, current, key=key) - 1
    return index if index >= 0 and current <= end else None


class SequenceFrame(bpy.types.PropertyGroup):
    frame: bpy.props.IntProperty()
    path: bpy.props.StringProperty()
    sha256: bpy.props.StringProperty()
    # Blender integer properties are signed 32-bit; a PLY can exceed 2 GiB.
    byte_count: bpy.props.StringProperty()


class SequenceSource(bpy.types.PropertyGroup):
    directory: bpy.props.StringProperty(subtype="DIR_PATH")
    frames: bpy.props.CollectionProperty(type=SequenceFrame)
    end: bpy.props.IntProperty()


def set_scene_sample(obj, current):
    source = obj.lichtfeld_sequence
    frames = source.frames
    if not frames:
        return
    index = sample_index(current, frames, source.end, key=lambda item: item.frame)
    entry = frames[index] if index is not None else None
    key = entry.sha256 if entry else "outside"
    if obj.data.get("lichtfeld_sample") == key:
        if "lichtfeld_sequence_error" in obj:
            del obj["lichtfeld_sequence_error"]
        return
    if entry:
        root = Path(bpy.path.abspath(source.directory, library=obj.library))
        count, fields = read_frame(root, {"path": entry.path, "bytes": int(entry.byte_count),
                                           "sha256": entry.sha256}, Event())
    else:
        count, fields = 0, ()
    work = ui_runtime.pointcloud_steps(fields, count, "LichtFeld Animation")
    try:
        while True:
            next(work)
    except StopIteration as finished:
        cloud = finished.value
    cloud["lichtfeld_sample"] = key
    old = obj.data
    for material in old.materials:
        cloud.materials.append(material)
    obj.data = cloud
    if old.users == 0:
        bpy.data.pointclouds.remove(old)
    if "lichtfeld_sequence_error" in obj:
        del obj["lichtfeld_sequence_error"]


@bpy.app.handlers.persistent
def update_scene_sequences(scene, _depsgraph=None):
    for obj in scene.objects:
        if obj.type != "POINTCLOUD" or not obj.is_editable or not obj.is_property_set("lichtfeld_sequence"):
            continue
        try:
            set_scene_sample(obj, scene.frame_current)
        except (OSError, ValueError, RuntimeError) as error:
            message = str(error)
            if obj.get("lichtfeld_sequence_error") != message:
                obj["lichtfeld_sequence_error"] = message
                print(f"LichtFeld: {obj.name}: {message}")


def add_to_scene(scene, directory, job):
    job_id = job["id"]
    existing = next((obj for obj in scene.objects if obj.get("lichtfeld_job_id") == job_id
                     and obj.is_property_set("lichtfeld_sequence")), None)
    if existing is not None:
        return existing
    (root, frames, end, records), _ = read_sequence(directory)
    cloud = bpy.data.pointclouds.new("LichtFeld Animation")
    obj = bpy.data.objects.new("LichtFeld Animation", cloud)
    try:
        source = obj.lichtfeld_sequence
        source.directory = str(root)
        source.end = end
        for number, record in zip(frames, records, strict=True):
            item = source.frames.add()
            item.frame, item.path = number, record["path"]
            item.sha256, item.byte_count = record["sha256"], str(record["bytes"])
        set_scene_sample(obj, scene.frame_current)
        obj.matrix_world = Matrix(source_model_transform(None).tolist())
        obj["lichtfeld_result"] = True
        obj["lichtfeld_job_id"] = job_id
        scene.collection.objects.link(obj)
    except Exception:
        remove_object(obj)
        raise
    scene.lichtfeld_training.result_object = obj
    scene["lichtfeld_linked_sequence_job"] = job_id
    return obj


class Playback:
    def __init__(self, scene, directory, *, live=False):
        self.scene = scene
        self.directory = directory
        self.object = None
        self.displayed = None
        self.stage = None
        self.frame = None
        self.cancel = Event()
        self.error = ""
        self.show_source = False
        self.visibility_job = None
        self.visibility_stage = None
        self.live = live
        self.live_frame = None
        self.future = None if live else ui_runtime.submit(lambda: read_sequence(directory), failure=lambda _: None)
        self.sequence = None

    def message(self):
        if self.error:
            return self.error
        if self.sequence:
            _, frames, end, _ = self.sequence
            index = self.sample_index(frames, end)
            if index is None:
                return f"Preview range: {frames[0]} to {end}"
            if self.displayed == index and self.object and not self.object.hide_viewport:
                return f"Showing frame {frames[index]}"
            return f"Loading frame {frames[index]}..."
        return "Loading preview..."

    def sample_index(self, frames, end):
        return sample_index(self.scene.frame_current, frames, end)

    def discard_pending(self):
        self.cancel.set()
        if self.stage is not None:
            self.stage.close()
            self.stage = None

    def close(self):
        self.discard_pending()
        self.restore_source()
        obj, self.object = self.object, None
        if obj is not None:
            try:
                if bpy.data.objects.get(obj.name) == obj:
                    remove_object(obj)
            except ReferenceError:
                pass

    def restore_source(self):
        if self.visibility_stage is not None:
            self.visibility_stage.close()
            self.visibility_stage = None
        if self.visibility_job is not None:
            try:
                restore_isolation(self.scene)
            except ReferenceError:
                pass

    def toggle_source(self):
        self.show_source = not self.show_source
        if self.object is not None:
            self.object.hide_viewport = True
            self.stage_visibility()

    def stage_visibility(self):
        if self.visibility_stage is not None:
            self.visibility_stage.close()
        if _ISOLATED not in self.scene:
            self.scene[_ISOLATED] = {**self.visibility_job, "visibility": {}}
        baseline = self.scene[_ISOLATED]["visibility"]
        self.visibility_stage = source_steps(self.scene, self.visibility_job, not self.show_source,
                                             restore_only=self.show_source, isolate_object=self.object,
                                             baseline=baseline)

    def attach_cloud(self, cloud, geometry=None):
        cloud.is_runtime_data = True
        if self.object is None:
            self.object = bpy.data.objects.new("LichtFeld Animation Preview", cloud)
            self.object.is_runtime_data = True
            self.object.hide_render = True
            self.object["lichtfeld_result"] = True
            self.object["lichtfeld_animation_preview"] = True
            self.scene.collection.objects.link(self.object)
            self.stage_visibility()
        else:
            old = self.object.data
            self.object.data = cloud
            if old.users == 0:
                bpy.data.pointclouds.remove(old)
        self.object.matrix_world = Matrix(source_model_transform(geometry).tolist())

    def tick(self, deadline):
        if self.error or self.scene.lichtfeld_training.operation_busy or bpy.app.is_job_running('RENDER'):
            return False
        try:
            while self.visibility_stage is not None:
                if time.perf_counter() >= deadline:
                    return True
                try:
                    next(self.visibility_stage)
                except StopIteration:
                    self.visibility_stage = None
                    if self.show_source:
                        self.scene.pop(_ISOLATED, None)
            if self.live:
                return self.update_visibility(self.frame)
            if self.sequence is None:
                if not self.future.done():
                    return False
                self.sequence, self.visibility_job = self.future.result()
                self.future = None
            root, frames, end, exports = self.sequence
            index = self.sample_index(frames, end)
            if self.frame != index or (self.future is not None and self.cancel.is_set()):
                self.discard_pending()
                if self.future is not None:
                    if not self.future.done():
                        return self.update_visibility(index)
                    self.future = None
                self.frame = index
            if index is None:
                return self.update_visibility(index)
            if self.stage is None and self.future is not None and self.future.done():
                try:
                    count, fields = self.future.result()
                except (OSError, ValueError) as error:
                    raise ValueError(f"Cannot preview frame {frames[index]}: {error}") from error
                self.future = None
                self.stage = ui_runtime.pointcloud_steps(fields, count, "LichtFeld Animation")
            while self.stage is not None and time.perf_counter() < deadline:
                try:
                    next(self.stage)
                except StopIteration as done:
                    self.stage = None
                    self.attach_cloud(done.value)
                    self.displayed = self.frame
                    self.update_visibility(index)
                    return True
            if self.stage is None and self.future is None and index != self.displayed:
                record = exports[index]
                self.cancel = cancel = Event()
                self.future = ui_runtime.submit(lambda: read_frame(root, record, cancel), failure=lambda _: None)
            return self.update_visibility(index)
        except Exception as error:
            self.error = str(error)
            self.close()
            return True
    def update_visibility(self, index):
        hidden = self.show_source or self.visibility_stage is not None or index is None or index != self.displayed
        if self.object is not None and self.object.hide_viewport != hidden:
            self.object.hide_viewport = hidden
            return True
        return False


def current(scene):
    return _active.get(scene.as_pointer())


def live_steps(scene, frame, status):
    temporal = frame["job"].get("temporal_training")
    if frame["data"] is None or (not temporal and status().get("animation_preview") != frame["animation_preview"]):
        return
    playback = current(scene)
    if playback is None:
        playback = Playback(scene, scene.lichtfeld_training.job_directory, live=True)
        playback.visibility_job = visibility_job(frame["job"])
        _active[scene.as_pointer()] = playback
    if not playback.live or playback.error:
        return
    cloud = yield from ui_runtime.pointcloud_steps(frame["data"], frame["count"], "LichtFeld Animation")
    try:
        if current(scene) is not playback or status().get("state") != "training animation" or (not temporal and status().get("animation_preview") != frame["animation_preview"]):
            return
        playback.attach_cloud(cloud, frame.get("geometry"))
        playback.displayed = frame["animation_preview"]
        playback.frame = playback.displayed
        playback.update_visibility(playback.frame)
    finally:
        if not cloud.users:
            bpy.data.pointclouds.remove(cloud)


def sync_live(scene, status):
    playback = current(scene)
    if playback and playback.live:
        if status.get("state") != "training animation":
            _active.pop(scene.as_pointer()).close()
        else:
            playback.frame = playback.displayed if status.get("job", {}).get("temporal_training") else status.get("animation_preview")


def toggle(scene, root):
    previous = _active.pop(scene.as_pointer(), None)
    if previous:
        previous.close()
    if previous is None or previous.error:
        _active[scene.as_pointer()] = Playback(scene, root)


def tick(scene, deadline):
    preview = current(scene)
    if not preview:
        return False
    settings = scene.lichtfeld_training
    if preview.directory != settings.job_directory or settings.attached_session:
        _active.pop(scene.as_pointer()).close()
        return True
    return preview.tick(deadline)


def prune(scenes):
    if not _active:
        return
    live = {scene.as_pointer() for scene in scenes if scene.lichtfeld_training.job_directory}
    for key in tuple(_active.keys() - live):
        _active.pop(key).close()


def remove_object(obj):
    cloud = obj.data
    bpy.data.objects.remove(obj, do_unlink=True)
    if isinstance(cloud, bpy.types.PointCloud) and cloud.users == 0:
        bpy.data.pointclouds.remove(cloud)


def remove_saved_previews():
    for obj in list(bpy.data.objects):
        if obj.get("lichtfeld_animation_preview"):
            remove_object(obj)


def clear():
    for preview in _active.values():
        preview.close()
    _active.clear()


def loaded():
    for scene in bpy.data.scenes:
        restore_isolation(scene)
    remove_saved_previews()


def before_history():
    for preview in _active.values():
        preview.discard_pending()
        preview.restore_source()


def after_history():
    clear()
    loaded()

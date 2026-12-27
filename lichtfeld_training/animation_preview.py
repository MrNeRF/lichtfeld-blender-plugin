# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""A bounded, viewport-only preview of a completed animation job."""

from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, current_thread, main_thread
import time

import bpy
from mathutils import Matrix

from . import jobs, ui_runtime
from .bridge_core import read_dataset_json
from .session_geometry import source_model_transform
from .session_reader import blender_fields, load_record
from .ui_text import LocalizedValueError, translate, translate_error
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
    recorded_root = Path(job.get("root", root))
    if recorded_root != root and recorded_root.resolve() != root:
        recorded_root = root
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
            raise LocalizedValueError("Missing saved splat for frame {frame}", frame=entry["frame"])
        path = Path(record["path"])
        path = path.relative_to(recorded_root if path.is_relative_to(recorded_root) else root)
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


@dataclass
class PendingSample:
    key: str
    requested_frame: int
    cancel: Event = field(default_factory=Event)


_pending_samples = {}
_rendering_scenes = set()


@bpy.app.handlers.persistent
def render_started(scene):
    _rendering_scenes.add(scene.session_uid)
    refresh_scene_sequences(scene, synchronous=True)


@bpy.app.handlers.persistent
def render_finished(scene):
    _rendering_scenes.discard(scene.session_uid)


def set_scene_sample(obj, current, *, synchronous=False, playing=False):
    source = obj.lichtfeld_sequence
    frames = source.frames
    if not frames:
        return
    index = sample_index(current, frames, source.end, key=lambda item: item.frame)
    entry = frames[index] if index is not None else None
    key = entry.sha256 if entry else "outside"
    identity = obj.session_uid
    immediate = synchronous or bpy.app.background or bpy.app.is_job_running("RENDER")
    pending = _pending_samples.get(identity)
    if pending:
        if not immediate and (pending.key == key or (playing and entry)):
            pending.requested_frame = current
            return
        pending.cancel.set()
        del _pending_samples[identity]
    if obj.data.get("lichtfeld_sample") == key:
        if "lichtfeld_sequence_error" in obj:
            del obj["lichtfeld_sequence_error"]
        return
    root = Path(bpy.path.abspath(source.directory, library=obj.library))
    record = {"path": entry.path, "bytes": int(entry.byte_count), "sha256": key} if entry else None
    sampled_frame = entry.frame if entry else None
    request = PendingSample(key, current)
    cancel = request.cancel

    def install(count, fields):
        work = ui_runtime.pointcloud_steps(fields, count, "LichtFeld Animation")
        try:
            while not cancel.is_set():
                try:
                    next(work)
                except StopIteration as finished:
                    cloud = finished.value
                    try:
                        if sampled_frame is not None:
                            cloud["lichtfeld_sample_frame"] = sampled_frame
                        replace_scene_cloud(obj, cloud, key)
                    finally:
                        if not cloud.users:
                            bpy.data.pointclouds.remove(cloud)
                    return
                yield
        finally:
            work.close()
            if _pending_samples.get(identity) is request:
                del _pending_samples[identity]
                if request.requested_frame != current and obj.data.get("lichtfeld_sample") == key:
                    set_scene_sample(obj, request.requested_frame)

    if immediate or record is None:
        count, fields = read_frame(root, record, cancel) if record else (0, ())
        for _ in install(count, fields):
            pass
        return
    _pending_samples[identity] = request

    def ready(sample):
        if not cancel.is_set():
            ui_runtime.schedule(install(*sample), failed)
    def failed(error):
        if not cancel.is_set():
            _pending_samples.pop(identity, None)
            missing_sample(obj, str(error))
    ui_runtime.submit(lambda: read_frame(root, record, cancel), ready, failed)


def replace_scene_cloud(obj, cloud, key):
    cloud.is_runtime_data = obj.is_runtime_data
    cloud["lichtfeld_sample"] = key
    old = obj.data
    for material in old.materials:
        cloud.materials.append(material)
    obj.data = cloud
    if old.users == 0:
        bpy.data.pointclouds.remove(old)
    if "lichtfeld_sequence_error" in obj:
        del obj["lichtfeld_sequence_error"]


def missing_sample(obj, message):
    if obj.data.get("lichtfeld_sample") != "unavailable":
        replace_scene_cloud(obj, bpy.data.pointclouds.new(translate("Unavailable animation frame")), "unavailable")
    if obj.get("lichtfeld_sequence_error") != message:
        obj["lichtfeld_sequence_error"] = message
        if current_thread() is main_thread():
            ui_runtime.report_notice("WARNING", translate("Animation preview for {name}: {detail}",
                                                          name=obj.name, detail=translate(message)))
        else:
            print(f"LichtFeld: {obj.name}: {message}")


@bpy.app.handlers.persistent
def update_scene_sequences(scene, _depsgraph=None):
    refresh_scene_sequences(scene, synchronous=scene.session_uid in _rendering_scenes
                            or scene.lichtfeld_training.wait_for_splat_frames)


def draw_view_options(menu, context):
    if any(obj.type == "POINTCLOUD" and not obj.is_runtime_data and obj.is_property_set("lichtfeld_sequence")
           for obj in context.scene.objects):
        menu.layout.prop(context.scene.lichtfeld_training, "wait_for_splat_frames")


def timeline_playing(scene):
    return any(window.scene == scene and window.screen and window.screen.is_animation_playing
               for window in bpy.context.window_manager.windows)


def refresh_scene_sequences(scene, *, synchronous=False):
    playing = not synchronous and not bpy.app.background and timeline_playing(scene)
    for obj in scene.objects:
        if obj.type != "POINTCLOUD" or obj.is_runtime_data or not obj.is_editable or not obj.is_property_set("lichtfeld_sequence"):
            continue
        try:
            set_scene_sample(obj, scene.frame_current, synchronous=synchronous, playing=playing)
        except (OSError, ValueError, RuntimeError) as error:
            missing_sample(obj, str(error))


def link_samples(obj, sequence):
    root, frames, end, records = sequence
    source = obj.lichtfeld_sequence
    source.directory = str(root)
    source.end = end
    for number, record in zip(frames, records, strict=True):
        item = source.frames.add()
        item.frame, item.path = number, record["path"]
        item.sha256, item.byte_count = record["sha256"], str(record["bytes"])


def add_to_scene(scene, directory, job):
    job_id = job["id"]
    existing = next((obj for obj in scene.objects if obj.get("lichtfeld_job_id") == job_id
                     and obj.is_property_set("lichtfeld_sequence")), None)
    if existing is not None:
        return existing
    sequence, _ = read_sequence(directory)
    cloud = bpy.data.pointclouds.new("LichtFeld Animation")
    obj = bpy.data.objects.new("LichtFeld Animation", cloud)
    try:
        link_samples(obj, sequence)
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
        self.frame = None
        self.error = ""
        self.show_source = False
        self.visibility_job = None
        self.visibility_stage = None
        self.live = live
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

    def close(self):
        if self.future:
            self.future.cancel()
        self.restore_source()
        obj, self.object = self.object, None
        if obj is not None:
            try:
                if bpy.data.objects.get(obj.name) == obj:
                    request = _pending_samples.pop(obj.session_uid, None)
                    if request:
                        request.cancel.set()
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
                self.attach_cloud(bpy.data.pointclouds.new("LichtFeld Animation Preview"))
                link_samples(self.object, self.sequence)
            _, frames, end, _ = self.sequence
            index = self.sample_index(frames, end)
            self.frame = index
            playing = timeline_playing(self.scene)
            set_scene_sample(self.object, self.scene.frame_current, playing=playing)
            if error := self.object.get("lichtfeld_sequence_error"):
                raise ValueError(error)
            loaded_frame = self.object.data.get("lichtfeld_sample_frame")
            self.displayed = sample_index(loaded_frame, frames, end) if loaded_frame is not None else None
            return self.update_visibility(index, playing)
        except Exception as error:
            self.error = translate_error(error)
            self.close()
            return True
    def update_visibility(self, index, playing=False):
        hidden = (self.show_source or self.visibility_stage is not None or index is None
                  or self.displayed is None or (not playing and index != self.displayed))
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


def stop(scene):
    previous = _active.pop(scene.as_pointer(), None)
    if previous:
        previous.close()
    return previous


def toggle(scene, root):
    previous = stop(scene)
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
    cancel_samples()
    for preview in _active.values():
        preview.close()
    _active.clear()


def loaded():
    _rendering_scenes.clear()
    for scene in bpy.data.scenes:
        restore_isolation(scene)
        update_scene_sequences(scene)
    remove_saved_previews()


def before_history():
    cancel_samples()
    for preview in _active.values():

        preview.restore_source()


def after_history():
    clear()
    loaded()


def cancel_samples():
    for request in _pending_samples.values():
        request.cancel.set()
    _pending_samples.clear()

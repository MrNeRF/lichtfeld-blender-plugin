# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Detached supervisor for one Blender training job; never imports bpy."""

import os
import hashlib
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid

from jobs import release_source, captured_dataset, check_environment
from animation_capture import validate_temporal_capture, write_sequence
from job_control import stop_requested, claim_training_start
from bridge_core import atomic_json, read_json, read_job_json, read_dataset_json, training_config, training_command, verify_artifact, digest, verified_training_outcome
from render_devices import arguments as render_arguments
from capture_settings import TEST_IMAGE
from ui_text import LocalizedMessage, LocalizedValueError, diagnostic_translation, error_message, render_diagnostic


_GEOMETRY_TEMP = re.compile(r"^lf_[0-9a-f]{32}_(?:Depth|Normal)_\d{6}_.+\.exr$")
_SPARSE_TEMP = re.compile(r"^(?:cameras|images|points3D)\.bin\.lf-[0-9a-f]{32}\.tmp$")


def cleanup_capture_temporary_files(job_root):
    """Remove only UUID-tagged intermediates owned by an interrupted capture.

    This runs after the renderer has exited because forced process termination
    skips its Python cleanup handlers. The capture root and directories are
    checked without following symlinks; captured images, recovery points,
    journal, maps, manifests and finalized sparse files are deliberately kept.
    """
    root = Path(job_root)
    if root.is_symlink() or not root.is_dir():
        return 0
    dataset = root / "dataset"
    if dataset.is_symlink() or not dataset.is_dir():
        return 0
    removed = 0
    geometry = dataset / "_geometry_passes"
    if not geometry.is_symlink() and geometry.is_dir():
        try:
            for path in geometry.iterdir():
                if _GEOMETRY_TEMP.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                    path.unlink()
                    removed += 1
        except OSError:
            pass
        try:
            geometry.rmdir()
        except OSError:
            pass

    sparse = dataset / "sparse" / "0"
    sparse_parent = dataset / "sparse"
    if (not sparse_parent.is_symlink() and sparse_parent.is_dir() and
            not sparse.is_symlink() and sparse.is_dir()):
        try:
            for path in sparse.iterdir():
                if _SPARSE_TEMP.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                    path.unlink()
                    removed += 1
        except OSError:
            pass
    return removed


def process_options():
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def stop_child(child):
    """Always reap a live child, even when graceful termination times out."""
    if child is None:
        return
    try:
        if child.poll() is None:
            child.terminate()
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=30)
    except subprocess.TimeoutExpired:
        try:
            child.kill()
        except ProcessLookupError:
            pass
        child.wait(timeout=30)


def backend_environment(root, backend):
    environment = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "OCIO", "LFS_BLENDER_JOB"):
        environment.pop(key, None)
    environment["PYTHONUTF8"] = "1"
    installation = hashlib.sha256(backend.encode("utf-8")).hexdigest()[:16]
    environment["LFS_HOME"] = str(root.parent / "backend-runtime" / installation)
    return environment


def batch_process_options():
    if os.name != "nt":
        return process_options()
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": startup}


_batch_console_handler = None


def interrupt_batch(process):
    """Let Studio run its native cancellation handler and write the summary."""
    if os.name != "nt":
        process.send_signal(signal.SIGINT)
        return True

    import ctypes
    from ctypes import wintypes

    # The supervisor is detached. Attach briefly to the batch's private console
    # and ignore the broadcast in this process while Studio handles it.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FreeConsole()
    if not kernel.AttachConsole(process.pid):
        print(f"Could not attach to the batch console: {ctypes.get_last_error()}", file=sys.stderr, flush=True)
        return False
    global _batch_console_handler
    # Windows invokes the callback asynchronously on a system thread.
    handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    received = threading.Event()

    @handler_type
    def ignore_break(event):
        received.set()
        return True

    _batch_console_handler = ignore_break
    detach = True
    try:
        if not kernel.SetConsoleCtrlHandler(_batch_console_handler, True):
            print(f"Could not protect the supervisor from the console signal: {ctypes.get_last_error()}",
                  file=sys.stderr, flush=True)
            return False
        sent = kernel.GenerateConsoleCtrlEvent(signal.CTRL_BREAK_EVENT, 0)
        if not sent:
            print(f"Could not interrupt the batch console: {ctypes.get_last_error()}", file=sys.stderr, flush=True)
        else:
            # Keep the handler installed if Windows has not delivered the
            # event yet. This supervisor exits after handling the batch.
            detach = received.wait(timeout=2)
            if not detach:
                print("Still waiting for the console stop event; leaving the handler installed.",
                      file=sys.stderr, flush=True)
        return bool(sent)
    finally:
        if detach:
            kernel.FreeConsole()


def run_animation_batch(root, backend, plan, config, *, evaluation=False, heartbeat=lambda: None,
                        cancelled=lambda: False, progress=lambda frame, index, total, step, steps, preview: None,
                        preview_job=None):
    """Run the native batch for unfinished frames and keep accepted exports across retries."""
    from animation_capture import batch_manifest

    root = Path(root).resolve()
    result_path = root / "animation-results.json"
    manifest = batch_manifest(plan, config, evaluation=evaluation)
    jobs = manifest["jobs"]
    frame_by_name = {job["name"]: entry["frame"] for job, entry in zip(jobs, plan["frames"], strict=True)}
    recipe_path = root / "animation-batch.json"
    recipe = {"plan": plan, "manifest": manifest, "config_sha256": digest(config)}
    previous = read_dataset_json(recipe_path)
    if previous is None:
        atomic_json(recipe_path, recipe)
    elif previous != recipe:
        raise ValueError("Animation batch settings changed. Start a new animation job.")
    saved = read_dataset_json(result_path, {})
    accepted = {}
    attempt = uuid.uuid4().hex
    queue = []
    captures = {}
    for job in jobs:
        name = job["name"]
        output = Path(job["output"]).resolve()
        metadata = Path(job["dataset"]) / "manifest.json"
        captures[name] = {"sha256": digest(metadata), "generation": metadata.stat().st_mtime_ns}
        record = saved.get(name)
        if record:
            exported = Path(record["path"])
            published = root / "splats" / f"{name}.ply"
            if not exported.is_file() and exported.name == "frame.ply" and exported.parent.parent == output:
                exported = published
            if ((exported == published or exported.name == "frame.ply" and exported.parent.parent == output)
                    and exported.is_file() and not exported.is_symlink()
                    and exported.stat().st_size == record["bytes"] > 0
                    and record.get("capture") == captures[name]
                    and record.get("sha256") == digest(exported)):
                accepted[name] = {**record, "path": str(exported)}
                continue
        queue.append({**job, "output": str(output / attempt)})
    if not queue:
        atomic_json(result_path, accepted)
        return accepted

    attempt_root = root / "batch" / attempt
    attempt_root.mkdir(parents=True)
    previews = {}
    if preview_job is not None:
        hook = Path(__file__).with_name("backend_hook.py")
        preview_fields = ("source_file", "iterations", "preview_mode", "preview_seconds",
                          "preview_points", "preview_sh_degree", "full_preview")
        options = {key: preview_job[key] for key in preview_fields if key in preview_job}
        for queued in queue:
            preview = attempt_root / queued["name"]
            preview.mkdir()
            descriptor = preview / "job.json"
            bootstrap = preview / "preview.py"
            atomic_json(descriptor, {**options, "id": queued["name"], "root": str(preview),
                                     "name": f"Blender animation · frame {frame_by_name[queued['name']]}",
                                     "dataset_root": queued["dataset"], "batch_preview": True})
            # The native batch forwards script paths but has no per-child env.
            # This entry point binds the existing hook to this frame's descriptor.
            bootstrap.write_text(
                "import os, runpy, traceback\n"
                f"os.environ['LFS_BLENDER_JOB'] = {str(descriptor)!r}\n"
                f"try:\n    hook_globals = runpy.run_path({str(hook)!r})\n"
                "except Exception:\n    traceback.print_exc()\n", encoding="utf-8")
            queued["args"] = [*queued.get("args", []), "--python-script", str(bootstrap)]
            previews[queued["name"]] = preview.relative_to(root).as_posix()
    manifest_path = attempt_root / "manifest.json"
    summary_path = attempt_root / "summary.json"
    atomic_json(manifest_path, {**manifest, "jobs": queue})
    if cancelled():
        raise InterruptedError(LocalizedMessage(
            "Animation stopped. {saved} of {total} splats saved.", saved=len(accepted), total=len(jobs)))
    log_path = attempt_root / "training.log"
    started = re.compile(rb"^\[Batch Job (\d+)/(\d+)\] Starting: (frame_[0-9]+)\s*$")
    stepping = re.compile(rb"^Training \[[^\]]*\][^\r\n]*? (\d+)/(\d+) \| Loss:")
    with log_path.open("wb") as log, log_path.open("rb") as events:
        process = subprocess.Popen([backend, "batch-train", "--manifest", str(manifest_path),
                                   "-o", str(attempt_root), "--summary", str(summary_path)],
                                  cwd=str(Path(backend).resolve().parent), env=backend_environment(root, backend),
                                  stdin=subprocess.DEVNULL,
                                  stdout=log, stderr=subprocess.STDOUT, **batch_process_options())
        stop_deadline = None
        active_frame = None
        active_preview = None
        last_step = 0
        try:
            while process.poll() is None:
                heartbeat()
                # Stdout is advisory. The native summary remains authoritative.
                lines = events.read(65536)
                complete = max(lines.rfind(b"\n"), lines.rfind(b"\r")) + 1
                if complete < len(lines):
                    events.seek(complete - len(lines), os.SEEK_CUR)
                if not complete and len(lines) == 65536:
                    events.seek(len(lines), os.SEEK_CUR)
                update = None
                for line in lines[:complete].splitlines():
                    match = started.fullmatch(line)
                    if match:
                        index, total = (int(value) for value in match.groups()[:2])
                        name = match[3].decode("ascii")
                        if 1 <= index <= total == len(queue) and queue[index-1]["name"] == name:
                            active_frame = (frame_by_name[name], index, total)
                            active_preview = previews.get(name)
                            last_step = 0
                            update = (*active_frame, 0, 0, active_preview)
                    elif active_frame and (match := stepping.match(line)):
                        step, steps = map(int, match.groups())
                        if last_step < step <= steps:
                            last_step = step
                            update = (*active_frame, step, steps, active_preview)
                if update is not None:
                    progress(*update)
                if stop_deadline is None and cancelled():
                    stop_deadline = time.monotonic() + 30
                    try:
                        signalled = interrupt_batch(process)
                    except ProcessLookupError:
                        signalled = True
                    if not signalled:
                        break
                if stop_deadline is not None and time.monotonic() >= stop_deadline:
                    break
                time.sleep(.2)
        finally:
            stop_child(process)
    report = read_dataset_json(summary_path)
    if report is None:
        if stop_deadline is not None:
            raise InterruptedError("Animation stopped before Studio could confirm this attempt's completed frames")
        raise RuntimeError(LocalizedMessage(
            "LichtFeld batch exited with code {code} without a summary. See {path}.",
            code=process.returncode, path=str(attempt_root / 'training.log')))
    reported = {item["name"]: item for item in report.get("jobs", [])}
    for job in queue:
        item = reported.get(job["name"], {})
        output = Path(job["output"])
        exported = output / "frame.ply"
        if (item.get("status") == "SUCCESS" and item.get("exit_code") == 0
                and item.get("output_path") and Path(item["output_path"]).resolve() == output
                and exported.is_file() and not exported.is_symlink() and exported.stat().st_size > 0):
            accepted[job["name"]] = {"path": str(exported), "bytes": exported.stat().st_size,
                                     "capture": captures[job["name"]], "sha256": digest(exported)}
    atomic_json(result_path, accepted)
    if stop_deadline is not None and len(accepted) < len(jobs):
        raise InterruptedError(LocalizedMessage(
            "Animation stopped. {saved} of {total} splats saved.", saved=len(accepted), total=len(jobs)))
    return accepted


def render_capture(job_path, job, source, state, heartbeat, cancelled):
    """Run the shared Blender worker and recover a completed image set if needed."""
    root = Path(job["root"])
    single_render = job.get('purpose') == 'test_render'
    with (root / "render.log").open("wb") as log:
        for recovering in (False, True):
            if cancelled():
                raise InterruptedError('Test render stopped' if single_render else 'Dataset capture stopped')
            state('finalizing capture' if recovering else 'rendering',
                  message='Recovering completed images; no views will be rendered again' if recovering else '')
            child = subprocess.Popen(
                [job["blender"], "--background", "--factory-startup", "--disable-autoexec",
                 *(render_arguments(job['render_settings']['request']) if job.get('render_settings') else []),
                 str(root / 'capture.blend' if recovering else source), "--python-exit-code", "1",
                 "--python", str(Path(__file__).with_name("render_worker.py")),
                 "--", str(job_path), *(['--finalize-capture'] if recovering else [])],
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **process_options())
            try:
                finalizing = recovering
                while child.poll() is None:
                    heartbeat()
                    capture_progress = read_json(root / "capture-progress.json", {})
                    if not finalizing and capture_progress.get("stage") == "initializing points":
                        state("finalizing capture", message="Images rendered; preparing initialization points and camera metadata")
                        finalizing = True
                    if cancelled():
                        raise InterruptedError('Test render stopped' if single_render else 'Dataset capture stopped')
                    time.sleep(0.2)
                if not child.returncode:
                    break
                progress = read_json(root / "capture-progress.json", {})
                complete = bool(job.get('cameras')) and progress.get('done') == len(job['cameras'])
                try:
                    report = read_json(root / 'capture-render.json', {})
                except ValueError:
                    report = {}
                if not isinstance(report, dict):
                    report = {}
                if (not single_render and not recovering and complete and
                        report.get('retry_finalization', True) and (root / 'capture.blend').is_file()):
                    continue  # The worker owns journal/image validation, not the supervisor.
                render_error = report.get('error')
                if render_error:
                    raise RuntimeError(render_diagnostic(render_error, report.get('error_translation')))
                if single_render:
                    raise RuntimeError('Test rendering failed. See render.log.')
                if complete:
                    raise RuntimeError("All images were rendered, but dataset finalization failed. Images are preserved; see render.log.")
                raise RuntimeError("Dataset rendering failed. Completed images are preserved; see render.log.")
            finally:
                render_child = child
                try:
                    stop_child(child)
                finally:
                    child = None
                    try:
                        if render_child.poll() is not None:
                            cleanup_capture_temporary_files(root)
                    except Exception:
                        # Never delete files while a renderer may still own them.
                        pass


def export_animation(job, state, heartbeat, cancelled):
    from jobs import check_export_destination, export_captured_dataset

    root = Path(job["root"])
    parent = check_export_destination(job)
    destination = parent / f'lichtfeld-animation-{uuid.UUID(job["id"]).hex}'
    if destination.is_symlink() or destination.is_relative_to(root.resolve()):
        raise ValueError("Choose an export folder outside the animation job")
    index = root / "animation-exports.json"
    exports = read_dataset_json(index, {})
    if not index.is_file():
        if destination.exists() and any(destination.iterdir()):
            raise FileExistsError("The animation export folder is already in use")
        atomic_json(index, {})
    destination.mkdir(exist_ok=True)
    entries = job["animation"]["frames"]
    for i, entry in enumerate(entries, 1):
        if cancelled():
            raise InterruptedError("Animation dataset export stopped")
        name = f'frame_{entry["ordinal"]:06d}'
        state("exporting dataset", message=LocalizedMessage(
            'Exporting frame {frame} ({index}/{count})', frame=entry["frame"], index=i, count=len(entries)))
        if name in exports:
            path = destination / exports[name]
            if path.resolve().parent != destination.resolve():
                raise ValueError("Invalid saved animation dataset path")
            try:
                _, _, _, metadata = captured_dataset(path)
                if metadata.get("frame") != entry["frame"]:
                    raise ValueError("Saved dataset belongs to a different frame")
            except (OSError, ValueError) as error:
                if path.exists():
                    raise LocalizedValueError(
                        "Existing exported frame {frame} was modified. Move {path} aside and retry to replace it.",
                        frame=entry["frame"], path=str(path)) from error
            else:
                continue
        exported = export_captured_dataset({"root": entry["capture"], "export_parent": str(destination)},
                                            heartbeat=heartbeat, cancelled=cancelled)
        exports[name] = exported.name
        atomic_json(index, exports)
    write_sequence(destination, job["animation"],
                   (exports[f'frame_{entry["ordinal"]:06d}'] for entry in entries), "dataset")
    state("completed", message="Animation datasets exported", export_directory=str(destination))


def supervise_animation(job, source, state, heartbeat, cancelled):
    """Capture the frozen scene at each planned frame before invoking the native batch."""
    root = Path(job["root"])
    plan = job["animation"]
    frames = plan["frames"]
    if job.get("temporal_training"):
        validate_temporal_capture(len(frames), plan["fps"], job.get("enable_eval"))
    retry = source is None
    if not retry:
        state("preparing capture", message=LocalizedMessage("Preparing {count} frames", count=len(frames)),
              animation_retry=True, capture_pending=True)
    if retry and job.get("temporal_training") and (root / "temporal-result.json").is_file():
        run_temporal_animation(job, state, heartbeat, cancelled)
        return
    if retry and job.get("capture_staging_file"):
        frozen = Path(job["capture_staging_file"])
        if frozen.is_file():
            if digest(frozen) != job.get("source_sha256"):
                raise ValueError("The immutable capture source was modified")
            source = frozen
    for index, entry in enumerate(frames, start=1):
        folder = root / "frames" / f"{index - 1:06d}"
        if entry["ordinal"] != index - 1 or Path(entry["capture"]) != folder:
            raise ValueError("Animation frame directories do not match the capture job")
        frame_job = {**job, "root": str(folder), "id": folder.name, "frame": entry["frame"],
                     "dataset_root": str(folder / "dataset")}
        frame_job.pop("animation")
        def validate_frame():
            _, _, _, metadata = captured_dataset(folder, frame_job)
            if metadata.get("job_id") != frame_job["id"] or metadata.get("frame") != entry["frame"]:
                raise LocalizedValueError(
                    'Captured dataset does not match animation frame {frame}', frame=entry["frame"])
        heartbeat()
        if cancelled():
            raise InterruptedError("Animation stopped during capture")
        if retry:
            state("finalizing capture", message=LocalizedMessage(
                'Checking saved frame {frame} ({index}/{count})', frame=entry["frame"], index=index, count=len(frames)))
            try:
                validate_frame()
                continue
            except (OSError, ValueError) as error:
                if source is None:
                    raise LocalizedValueError(
                        'Frame {frame} needs a new capture: {detail}', frame=entry["frame"], detail=str(error)) from error
                if folder.exists():
                    interrupted = root / "interrupted"
                    interrupted.mkdir(exist_ok=True)
                    folder.rename(interrupted / f"{folder.name}-{uuid.uuid4().hex}")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "job.json"
        atomic_json(path, frame_job)
        def frame_state(phase, **values):
            message = LocalizedMessage(
                'Capturing frame {frame} ({index}/{count})', frame=entry["frame"], index=index, count=len(frames))
            values.update(message=message, animation_retry=True, capture_pending=True,
                          capture_ordinal=entry["ordinal"])
            state(phase, **values)
        render_capture(path, frame_job, source, frame_state, heartbeat, cancelled)
        validate_frame()
    release_source(job)
    if job.get("capture_only"):
        state("exporting dataset", message="Preparing animation datasets", animation_retry=True, capture_pending=False)
        export_animation(job, state, heartbeat, cancelled)
        return
    config = root / "training.json"
    if not config.is_file():
        atomic_json(config, training_config(job))
    state("training animation", message=LocalizedMessage("Training {count} frames", count=len(frames)),
          animation_retry=True, capture_pending=False)
    if cancelled():
        raise InterruptedError("Animation stopped before training")
    if job.get("temporal_training"):
        run_temporal_animation(job, state, heartbeat, cancelled)
        return
    results = run_animation_batch(root, job["backend"], plan, config,
                                  evaluation=job.get("enable_eval", False),
                                  heartbeat=heartbeat, cancelled=cancelled,
                                  preview_job=job if job.get("animation_live_preview", True) else None,
                                  progress=lambda frame, current, total, step, steps, preview: state(
                                      "training animation", message=LocalizedMessage(
                                          "Training frame {frame} ({index}/{count} this run)",
                                          frame=frame, index=current, count=total),
                                      animation_run_index=current, animation_run_count=total,
                                      animation_step=step, animation_steps=steps,
                                      animation_preview=preview))
    if len(results) != len(frames):
        raise RuntimeError(LocalizedMessage(
            "Saved {saved} of {total} frames. See the batch training log.", saved=len(results), total=len(frames)))
    state("finalizing", message="Collecting saved splats")
    output = root.resolve() / "splats"
    if output.is_symlink():
        raise ValueError("The animation output folder cannot be a symbolic link")
    output.mkdir(exist_ok=True)
    index_path = root / "animation-results.json"
    sequence = []
    for entry in frames:
        heartbeat()
        name = f'frame_{entry["ordinal"]:06d}'
        record = results[name]
        source = Path(record["path"])
        target = output / f"{name}.ply"
        if source != target:
            source.replace(target)
            record["path"] = str(target)
        sequence.append(target.name)
    atomic_json(index_path, results)
    write_sequence(output, plan, sequence, "ply")
    state("completed", message=LocalizedMessage("Saved {count} splats", count=len(frames)), sequence_frames=len(frames),
          export_directory=str(output))


def run_temporal_animation(job, state, heartbeat, cancelled):
    root, plan = Path(job["root"]), job["animation"]
    frames = plan["frames"]
    write_sequence(root, plan, (str(Path(e["capture"]).relative_to(root) / "dataset") for e in frames), "dataset")
    env = backend_environment(root, job["backend"])
    env["LFS_BLENDER_JOB"] = str(root / "job.json")
    env["LFS_BLENDER_TEMPORAL"] = "1"
    receipt = root / "temporal-result.json"
    def run(args, phase):
        training = phase == "training animation"
        options = batch_process_options() if training else process_options()
        with (root / "training.log").open("ab") as log:
            if cancelled():
                raise InterruptedError("Temporal animation stopped")
            child = subprocess.Popen(args, cwd=Path(job["backend"]).parent, env=env, stdout=log,
                                     stderr=subprocess.STDOUT, **options)
            try:
                state(phase, backend_pid=child.pid, capture_pending=False)
                deadline = None
                while child.poll() is None:
                    heartbeat()
                    if cancelled() and deadline is None:
                        if not training:
                            raise InterruptedError("Conversion stopped. The trained model is available for retry.")
                        if not interrupt_batch(child):
                            raise InterruptedError("Could not signal Studio. Restart temporal training to try again.")
                        deadline = time.monotonic() + 60
                    if deadline is not None and time.monotonic() >= deadline:
                        raise InterruptedError("Studio timed out while stopping temporal training.")
                    time.sleep(.15)
                runtime = read_json(root / "runtime.json", {}) if training else {}
                if child.returncode:
                    if deadline is None:
                        raise RuntimeError(LocalizedMessage(
                            "LichtFeld exited with code {code}. See training.log.", code=child.returncode))
                    if runtime.get("error"):
                        raise RuntimeError(runtime["error"])
                    if runtime.get("terminal_state") != "stopped":
                        raise InterruptedError("Temporal training stopped. Restart to train the whole sequence again.")
                if training:
                    if runtime.get("job_id") != job["id"]:
                        raise RuntimeError("The trainer did not report an outcome for this job.")
                    if runtime.get("error"):
                        raise RuntimeError(runtime["error"])
                    return verified_training_outcome(runtime)
            finally:
                stop_child(child)
    if receipt.exists():
        model = verify_artifact(root, read_json(receipt))
    else:
        destination = root / "output"
        if destination.exists() and any(destination.iterdir()):
            destination = root / ("output-" + uuid.uuid4().hex)
        command = training_command({**job, "dataset_root": root / "sequence.json"},
                                   Path(__file__).with_name("backend_hook.py"), output=destination)
        (root / "runtime.json").unlink(missing_ok=True)
        if run(command, "training animation") == "stopped":
            partial = destination / "temporal-partial.ply"
            saved = partial.is_file() and partial.stat().st_size > 0
            message = LocalizedMessage("Training stopped. Saved {name}", name=partial.name) if saved else "Training stopped."
            state("stopped", message=message, partial_model=str(partial) if saved else "")
            return
        model = destination / "temporal.ply"
        atomic_json(receipt, {"path": model.relative_to(root).as_posix(), "bytes": model.stat().st_size,
                              "sha256": digest(model)})
    output = root / "splats"
    expected = [f"frame_{i:06d}.ply" for i in range(len(frames))]
    if output.exists() or output.is_symlink():
        records = read_dataset_json(root / "animation-results.json", {})
        if (not output.is_symlink() and output.is_dir() and set(records) == {Path(name).stem for name in expected}
                and read_dataset_json(output / "sequence.json", {}).get("frames") == expected):
            for name in expected:
                record = records[Path(name).stem]
                if Path(record["path"]) != output.resolve() / name:
                    raise ValueError("Saved playback record does not match the output folder")
                verify_artifact(root, {**record, "path": f"splats/{name}"})
            state("completed", sequence_frames=len(frames), export_directory=str(output))
            return
        raise FileExistsError(LocalizedMessage(
            "Playback destination already exists: {path}. Move it aside and retry conversion.", path=str(output)))
    with tempfile.TemporaryDirectory(prefix="conversion-", dir=root) as staging:
        converted = Path(staging) / "splats"
        run([job["backend"], "convert", str(model), "-o", str(converted), "-f", "ply",
             "--sequence-fps", str(plan["fps"])], "converting animation")
        if read_dataset_json(converted / "sequence.json")["frames"] != expected:
            raise ValueError("Converted sequence does not match the captured frame times")
        records = {}
        output_root = output.resolve()
        for name in expected:
            if cancelled():
                raise InterruptedError("Conversion stopped. The trained model is available for retry.")
            heartbeat()
            path = converted / name
            records[path.stem] = {"path": str(output_root / name), "bytes": path.stat().st_size, "sha256": digest(path)}
        atomic_json(root / "animation-results.json", records)
        converted.rename(output)
    state("completed", sequence_frames=len(frames), export_directory=str(output))


def supervise(job_path, *, retry_animation=False):
    job_path = Path(job_path)
    try:
        job = read_job_json(job_path)
        if not isinstance(job, dict) or not isinstance(job.get('root'), str) or not isinstance(job.get('id'), str):
            raise ValueError('Invalid training job configuration')
    except Exception as error:
        # Even errors before controller creation must finish the visible job.
        try:
            message = LocalizedMessage('Cannot read training job: {detail}', detail=str(error))
            atomic_json(job_path.parent / 'state.json', {
                'job_id': job_path.parent.name, 'state': 'failed',
                'error': message, 'error_translation': diagnostic_translation(message), 'updated': time.time()})
        except OSError:
            pass
        return
    root = Path(job["root"])
    root.mkdir(parents=True, exist_ok=True)
    owner = root / "supervisor.lock"
    # O_EXCL prevents two supervisors from writing into the same job.
    lock_deadline = time.monotonic() + (3 if retry_animation else 0)
    while True:
        try:
            descriptor = os.open(owner, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except (FileExistsError, PermissionError) as error:
            # Windows may deny creation briefly while the previous lock is being deleted.
            if (isinstance(error, PermissionError) and os.name != "nt") or time.monotonic() >= lock_deadline:
                raise
            time.sleep(.05)
    os.write(descriptor, str(os.getpid()).encode("ascii"))
    os.close(descriptor)
    child = None
    single_render = job.get('purpose') == 'test_render'
    animation_retry = False
    capture_pending = False

    def state(phase, **values):
        nonlocal animation_retry, capture_pending
        animation_retry = values.pop("animation_retry", animation_retry)
        capture_pending = values.pop("capture_pending", capture_pending)
        if job.get("temporal_training") and phase in {"failed", "stopped"}:
            values["conversion_pending"] = (root / "temporal-result.json").is_file()
        if job.get("animation") and not capture_pending and phase in {"completed", "stopped", "failed"}:
            try:
                filename = "animation-exports.json" if job.get("capture_only") else "animation-results.json"
                results = read_dataset_json(root / filename, {})
            except (OSError, ValueError):
                results = {}
            if not isinstance(results, dict):
                results = {}
            entries = job["animation"]["frames"]
            missing = [entry["frame"] for entry in entries if f'frame_{entry["ordinal"]:06d}' not in results]
            values.update(animation_saved=len(entries)-len(missing), animation_missing=missing[:12],
                          animation_total=len(entries))
        message = values.get("message")
        if isinstance(message, LocalizedMessage):
            values["message_translation"] = diagnostic_translation(message)
        atomic_json(root / "state.json", {"job_id": job["id"], "control_protocol": 1, "state": phase,
                                         "supervisor_pid": os.getpid(), "updated": time.time(),
                                         **({"animation_retry": animation_retry, "capture_pending": capture_pending} if job.get("animation") else {}),
                                         **values})

    def stop():
        return stop_requested(root, job["id"])

    next_heartbeat = 0.0

    def heartbeat():
        nonlocal next_heartbeat
        now = time.monotonic()
        if now >= next_heartbeat:
            atomic_json(root / "heartbeat.json", {"updated": time.time(), "supervisor_pid": os.getpid()})
            next_heartbeat = now + 1.0

    try:
        if retry_animation:
            previous = read_json(root / "state.json", {})
            if (not job.get("animation") or previous.get("job_id") != job["id"]
                    or previous.get("state") not in {"stopped", "failed"} or not previous.get("animation_retry")):
                print("Choose a stopped or failed animation with complete captures", file=sys.stderr)
                return
            animation_retry = True
            capture_pending = bool(previous.get("capture_pending"))
            (root / "command.json").unlink(missing_ok=True)
        if not job.get("capture_only"):
            state("validating backend")
            checked = check_environment(job["backend"], str(root.parent),
                                        **({"temporal": True} if job.get("temporal_training") else {}), backend_version=job.get("backend_version"),
                                        backend_identity=job.get("backend_identity"))
            if not checked.get("ok"):
                raise ValueError(checked.get("message", "Could not verify LichtFeld Studio"))
            job["backend_version"] = checked.get("backend_version")
            job["backend_identity"] = checked.get("backend_identity")
            atomic_json(root / "backend.json", {"executable": job["backend"], "version": checked.get("backend_version"),
                                               "profile_baseline": "23fb4b466"})
        if retry_animation:
            if job.get("temporal_training"):
                (root / "startup.claim").unlink(missing_ok=True)
            supervise_animation(job, None, state, heartbeat, stop)
            return
        if job.get("reuse_dataset"):
            captured_dataset(root, job)
        if not job.get("resume") and not job.get("reuse_dataset"):
            source = Path(job.get("capture_staging_file", job["source_file"]))
            if not source.is_file():
                raise RuntimeError("The saved source .blend is no longer available")
            source_digest = digest(source)
            if job.get("source_sha256") and source_digest != job["source_sha256"]:
                raise ValueError("The immutable capture source was modified")
            job["source_sha256"] = source_digest
            atomic_json(job_path, job)
            if job.get("animation"):
                supervise_animation(job, source, state, heartbeat, stop)
                return
            render_capture(job_path, job, source, state, heartbeat, stop)
            release_source(job)
            if single_render:
                if stop_requested(root, job['id']):
                    raise InterruptedError('Test render stopped')
                state('completed', image=TEST_IMAGE, message='Test image ready. No dataset or training created.')
                return
            captured_dataset(root, {name: job[name] for name in
                                   ('use_depth_loss', 'depth_loss_weight', 'use_normal_loss') if name in job})
        if stop_requested(root, job["id"]):
            state("stopped", message="Stopped before training started")
            return
        if job.get("capture_only"):
            from jobs import export_captured_dataset
            state("exporting dataset")
            destination = export_captured_dataset(job, heartbeat=heartbeat,
                cancelled=lambda: stop_requested(root, job["id"]))
            message = "Dataset exported. No training started."
            try:
                # Commit the new dataset location before releasing the owned capture copy.
                atomic_json(job_path, {**job, "dataset_root": str(destination)})
                source_dataset = root / 'dataset'
                if source_dataset.is_dir() and not source_dataset.is_symlink():
                    shutil.rmtree(source_dataset)
            except OSError:
                message += " The temporary capture copy could not be fully removed."
            state("completed", export_directory=str(destination), message=message)
            return
        state("starting")
        environment_check = check_environment(job["backend"], str(root.parent),
                                              **({"temporal": True} if job.get("temporal_training") else {}), backend_version=job.get("backend_version"),
                                              backend_identity=job.get("backend_identity"))
        if not environment_check.get("ok"):
            raise ValueError(environment_check.get("message", "Could not verify LichtFeld Studio"))
        atomic_json(root / "training.json", training_config(job))
        environment = backend_environment(root, job["backend"])
        environment["LFS_BLENDER_JOB"] = str(job_path)
        with (root / "training.log").open("wb") as log:
            child = subprocess.Popen(
                training_command(job, Path(__file__).with_name("backend_hook.py")),
                cwd=str(Path(job["backend"]).parent), env=environment,
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                **process_options())
            state("starting", backend_pid=child.pid)
            starting = True
            while child.poll() is None:
                heartbeat()
                if starting:
                    if stop_requested(root, job["id"]) and claim_training_start(root):
                        stop_child(child)
                        child = None
                        state("stopped", message="Stopped before training started; saved results are unchanged")
                        return
                    if read_json(root / 'runtime.json', {}).get('hook_api_checked') is True:
                        starting = False
                        state("training", backend_pid=child.pid)
                time.sleep(0.5)
        runtime = read_json(root / "runtime.json", {})
        best = read_json(root / "best.json")
        if runtime.get('state') == 'stopped' and runtime.get('job_id') == job['id']:
            state('stopped', message=runtime.get('message', 'Stopped before training started'))
            return
        if child.returncode or runtime.get("error"):
            raise RuntimeError(runtime.get("error") or
                               f"LichtFeld exited with code {child.returncode}. See training.log.")
        if runtime.get("state") != "finalizing" or not best:
            raise RuntimeError("Training ended without a verified bridge result. Check training.log.")
        outcome = verified_training_outcome(runtime)
        result = (runtime.get("final") or best) if outcome == "completed" else best
        verify_artifact(root, result)
        state(outcome, result=result,
              message="Final model" if outcome == "completed" else
                      "Best evaluated model" if best.get("score") else "Last valid model")
    except InterruptedError as error:
        state("stopped", message=error_message(error))
    except Exception as error:
        # Reporting is best effort: a full/unavailable disk must never skip cleanup.
        try:
            state("failed", error=str(error), error_translation=diagnostic_translation(error),
                  result=read_json(root / "best.json"))
        except Exception:
            pass
        try:
            with (root / "supervisor.log").open("a", encoding="utf-8") as log:
                log.write(traceback.format_exc())
        except OSError:
            pass
    finally:
        try:
            stop_child(child)
        finally:
            if not capture_pending:
                release_source(job)
            owner.unlink(missing_ok=True)


if __name__ == "__main__":
    supervise(Path(sys.argv[1]).resolve(), retry_animation="--retry-animation" in sys.argv[2:])

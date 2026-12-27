# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stable job controls: snapshot staging is deliberately absent from UI policy."""
from pathlib import Path
from . import workflow, scene_render
from .ui_text import CONTEXT, CONTEXT_ONLY, draw_disclosure, render_diagnostic, translate


def draw(layout, context, settings, status, reader_error, wrapped, color_view=False, status_error=False, reader_stopped=False):
    external = bool(settings.attached_session)
    job_settings = status.get("job", {})
    capture_only = job_settings.get("capture_only", False)
    animation = bool(job_settings.get("animation"))
    evaluation = job_settings.get("enable_eval", True) and job_settings.get("keep_best_evaluated", True)
    phase = workflow.phase(status.get("state", settings.status))
    capture = phase in workflow.CAPTURE_PHASES
    busy = settings.operation_busy
    result = settings.result_object
    best = status.get("best") or status.get("result")
    final = status.get("result") if phase == "completed" else None
    compare_saved = bool(final and best and best.get("score") and final.get("id") != best.get("id"))
    flags = workflow.actions(phase, external=external, result=bool(result), best=bool(best),
                             checkpoint=bool(status.get("checkpoint_available")), busy=busy,
                             control=status.get("control_available", False))
    job = layout.column()
    command = "lichtfeld.color_view_command" if color_view else "lichtfeld.training_command"
    heading = ("Training continues · viewing only" if phase == 'controller lost' and status.get('backend_alive') else
               workflow.status_label(phase))
    title = "Connected trainer · Read only" if external else "Dataset export" if capture_only and not animation else heading
    job.label(text=title, text_ctxt=CONTEXT if title in CONTEXT_ONLY else "",
              icon="LINKED" if external else "RENDER_STILL")
    completed_sequence = animation and phase == "completed" and status.get("sequence_frames")
    if animation and status.get("message") and not completed_sequence:
        wrapped(job, render_diagnostic(status["message"], status.get("message_translation")))
    if external or (capture_only and not animation):
        phase_label = workflow.status_label(phase)
        job.label(text=phase_label, text_ctxt=CONTEXT if phase_label in CONTEXT_ONLY else "")
    job_error = status.get('error') or (settings.detail if not status and phase == 'failed' else '')
    if job_error:
        job.label(text='Job needs attention', icon='ERROR')
        wrapped(job, render_diagnostic(job_error, status.get('error_translation')))
    if reader_stopped:
        job.operator("lichtfeld.reconnect_job", text="Reconnect viewer", icon="FILE_REFRESH")
    if not capture_only and phase in workflow.TERMINAL and 'iteration' in status:
        job.label(text=translate("Reached step {step}", step=int(status["iteration"])))
    if settings.running:
        step = int(status.get("iteration", 0))
        total = int(status.get("iterations", status.get("job", {}).get("iterations", 0)))
        count = status.get("capture", {})
        if capture:
            done = count.get("done", 0)
            view_total = count.get("total", len(job_settings.get("cameras", [])))
            template = "Views rendered {done} / {total}" if animation else "View {done} / {total}"
            text = translate(template, done=done, total=view_total)
        elif phase in workflow.STARTUP_PHASES or not total:
            text = translate('Preparing…')
        else:
            text = translate("Step {step} / {total}", step=step, total=total)
        if not animation or (phase in {"rendering", "finalizing capture"} and "capture_ordinal" in status):
            fraction = settings.progress
            if animation and "capture_ordinal" in status:
                frames = job_settings["animation"]["frames"]
                ordinal = status["capture_ordinal"]
                fraction = (ordinal + min(1., done / max(1, view_total))) / len(frames)
                text = translate("Frame {frame} ({index}/{count}) · {progress}",
                                 frame=frames[ordinal]["frame"], index=ordinal + 1,
                                 count=len(frames), progress=text)
            job.progress(factor=fraction, type="BAR", text=text)
        elif phase == "training animation":
            sample = status.get("temporal")
            frames = job_settings["animation"]["frames"]
            if (isinstance(sample, dict) and type(sample.get("frame_index")) is int
                    and sample.get("frame_count") == len(frames) and 1 <= sample["frame_index"] <= len(frames)):
                source_frame = frames[sample["frame_index"] - 1]["frame"]
                job.progress(factor=min(1., step / max(1, total)), type="BAR",
                             text=translate("Step {step:,} / {total:,} · Training frame {frame} ({index}/{count})",
                                            step=step, total=total, frame=source_frame,
                                            index=sample["frame_index"], count=sample["frame_count"]))
            else:
                step = status.get("animation_step", 0)
                steps = status.get("animation_steps") or total
                if steps:
                    current = status.get("animation_run_index", 1)
                    count = max(1, status.get("animation_run_count", 1))
                    job.progress(factor=min(1., (current - 1 + step / steps) / count), type="BAR",
                                 text=translate("Frame {current}/{count} this run · Step {step:,}/{steps:,}",
                                                current=current, count=count, step=step, steps=steps))
            from . import animation_preview
            playback = animation_preview.current(context.scene)
            if playback and playback.object and not playback.error:
                if sample and playback.displayed and 1 <= playback.displayed <= len(frames) and not playback.show_source:
                    job.label(text=translate("Showing frame {frame}", frame=frames[playback.displayed - 1]["frame"]))
                job.operator("lichtfeld.preview_animation",
                             text="Show splat" if playback.show_source else "Show source").compare_source = True
            elif status.get("animation_preview") or (sample and job_settings.get("animation_live_preview", True)):
                wrapped(job, status.get("preview_error") or "Waiting for the first live preview…")
        if phase == "converting animation":
            wrapped(job, "Preparing PLY frames for Blender playback…")
        if capture and not external:
            render = status.get('capture_render', {})
            requested = render.get('requested') or status.get('job', {}).get('render_settings')
            legacy = status.get('job', {})
            lines = scene_render.summary_lines(requested, render.get('effective'))
            if not requested and legacy.get('engine'):
                lines = (translate("{engine} · legacy capture", engine=legacy["engine"]),
                         translate("Device details were not recorded by this job"),
                         translate("Samples: {count}", count=legacy.get("samples", 0)))
            for line in lines:
                job.label(text=line, translate=False)
        if phase in workflow.TRAINING_PHASES and not external:
            row = job.split(factor=.38, align=True)
            row.enabled = flags["pause"]
            row.operator(command, text="Resume" if settings.paused else "Pause", icon="PAUSE").action = "resume" if settings.paused else "pause"
            row.operator(command, text="Stop and save", icon="CANCEL").action = "stop"
        elif not external and (capture or phase in workflow.STARTUP_PHASES or phase in {'training animation', 'converting animation'}):
            row = job.row()
            row.enabled = flags["stop"]
            text = "Cancel startup"
            if phase == "training animation":
                text = "Stop training"
            elif phase == "converting animation":
                text = "Stop conversion"
            elif animation and phase == "exporting dataset":
                text = "Stop export"
            elif capture:
                text = "Stop capture" if animation else "Cancel capture"
            row.operator(command, text=text, icon="CANCEL").action = "stop"
    if not animation and not capture_only and (not capture or result or external):
        header, preview = layout.panel("lichtfeld_job_preview", default_closed=False)
        header.label(text="Preview")
        if preview is not None:
            if result:
                preview.label(text=translate("Shown: step {step} · {count} points",
                                             step=f"{int(result.get('lichtfeld_iteration', 0)):,}",
                                             count=f"{int(result.get('lichtfeld_count', 0)):,}"), translate=False)
            else:
                preview.label(text="No preview was produced" if phase in workflow.TERMINAL else "Waiting for the first preview…")
            quality = "No saved model is available" if phase in workflow.TERMINAL else "Preview updates automatically"
            if result:
                kind = result.get('lichtfeld_kind', 'preview')
                if status.get("preview_fallback") and kind == "preview":
                    quality = translate("Automatically limited")
                else:
                    if (final and result.get("lichtfeld_artifact") == final.get("id")
                            and final.get("iteration") == status.get("iteration")):
                        quality = translate("Final model")
                    elif kind == "best":
                        quality = translate("Best evaluated")
                    elif kind != "preview":
                        quality = translate("Saved model")
                    elif external:
                        quality = translate("Shared preview")
                    else:
                        quality = translate("Full preview" if job_settings.get("full_preview", settings.full_preview) else "Limited preview")
                quality += f" · SH {int(result.get('lichtfeld_sh_degree', 0))}"
            elif status.get("preview_fallback"):
                quality = "Preview size limited automatically"
            wrapped(preview, quality)
            if not external and (compare_saved or (evaluation and phase in workflow.TRAINING_PHASES)):
                row = preview.row(align=True)
                row.enabled = not busy
                viewing_best = status.get("viewer_mode") == "best"
                row.operator("lichtfeld.model_view", text="Final model" if compare_saved else "Current",
                             text_ctxt=CONTEXT if not compare_saved else '', depress=not viewing_best).mode = "CURRENT"
                best_row = row.row(align=True)
                best_row.enabled = bool(best)
                best_row.operator("lichtfeld.model_view", text="Best evaluated", depress=viewing_best).mode = "BEST"
            if phase in workflow.TRAINING_PHASES and not external:
                row = preview.row()
                row.enabled = flags["previews"]
                row.operator(command, text="Freeze preview" if settings.previews_enabled else "Resume preview", icon="PAUSE" if settings.previews_enabled else "PLAY").action = "preview_off" if settings.previews_enabled else "preview_on"
            if not color_view:
                row = preview.row(align=True)
                row.enabled = bool(result) and not busy
                row.operator("lichtfeld.compare_result", text="Show source" if settings.show_result else "Show splat", icon="HIDE_OFF")
                row.operator("lichtfeld.trainer_color_view", text="Trainer colors", icon="SHADING_RENDERED")
            if external and settings.session_camera_count:
                preview.prop(settings, "show_session_cameras", text=translate("Capture cameras: {count}", count=settings.session_camera_count), translate=False)
            preview_error = status.get('preview_error') or (reader_error if not status_error else '')
            if preview_error:
                preview.label(text='Preview update needs attention', icon='ERROR')
                wrapped(preview, preview_error)
                if settings.running:
                    wrapped(preview, 'Preview updates retry automatically.')
    if external:
        wrapped(layout, "Read-only preview. Disconnecting or closing Blender leaves this trainer running.")
        if settings.previous_job:
            wrapped(layout, "After disconnecting, choose Back to previous job to resume your earlier job view.")
        if not color_view:
            layout.operator("lichtfeld.detach_session", text="Disconnect preview", icon="UNLINKED")
    elif not settings.running and not color_view:
        row = layout.column(align=True)
        row.enabled = not busy
        row.scale_y = 1.2
        if capture_only and not animation and status.get("export_directory"):
            row.label(text="Dataset ready · training was not started", icon="CHECKMARK")
            row.operator("lichtfeld.open_job", text="Open dataset folder", icon="FILE_FOLDER").dataset = True
        if animation:
            from . import animation_preview

            plan = job_settings["animation"]
            if "animation_saved" in status and (not job_settings.get("temporal_training") or phase == "completed"):
                saved, total = status["animation_saved"], status["animation_total"]
                label = ("Datasets: {saved:,}/{total:,} · {fps:.3g} FPS" if capture_only
                         else "Splats: {saved:,}/{total:,} · {fps:.3g} FPS")
                row.label(text=translate(label, saved=saved, total=total, fps=plan["fps"]), translate=False)
                if missing := status.get("animation_missing"):
                    frames = ", ".join(map(str, missing)) + ("…" if total - saved > len(missing) else "")
                    wrapped(row, translate("Missing frames: {frames}", frames=frames))
            playback = animation_preview.current(context.scene)
            if status.get("sequence_frames") and phase == "completed":
                row.operator("lichtfeld.import_animation", icon="ADD")
                row.operator("lichtfeld.preview_animation",
                             text=("Retry preview" if playback.error else "Stop preview") if playback else "Preview animation")
                if playback:
                    if playback.object and not playback.error:
                        row.operator("lichtfeld.preview_animation",
                                     text="Show splat" if playback.show_source else "Show source").compare_source = True
                    if not playback.show_source:
                        wrapped(row, playback.message())
            if status.get("animation_retry") and phase in {"failed", "stopped"}:
                row.operator("lichtfeld.retry_animation", icon="FILE_REFRESH",
                             text=("Resume capture" if status.get("capture_pending") else "Retry conversion" if status.get("conversion_pending")
                                   else "Restart temporal training" if job_settings.get("temporal_training") else "Retry unfinished frames"))
            if status.get("partial_model"):
                row.operator("lichtfeld.open_job", text="Open partial PLY folder", icon="FILE_FOLDER").partial = True
            elif status.get("export_directory"):
                row.operator("lichtfeld.open_job", text="Open dataset sequence" if capture_only else "Open splat sequence",
                             icon="FILE_FOLDER").dataset = True
            else:
                row.operator("lichtfeld.open_job", text="Open animation job folder", icon="FILE_FOLDER")
            row.operator("lichtfeld.new_capture", text="Prepare a new capture", icon="RENDER_STILL")
        else:
            reuse = row.row()
            reuse.enabled = status.get('dataset_ready', phase == 'completed' or bool(best))
            reuse.operator("lichtfeld.use_dataset", text="Train these images" if capture_only else "Train again · same images", icon="FILE_REFRESH")
            if flags["continue"]:
                row.operator("lichtfeld.resume_job", text="Continue from checkpoint…", icon="RECOVER_LAST")
            row.operator("lichtfeld.new_capture", text="Capture new images", icon="RENDER_STILL")
            if status.get('dataset_ready') is False:
                wrapped(layout, 'This job has no complete dataset. Capture again with the current setup.')
    details = draw_disclosure(layout, "job_details", "Details" if color_view else "Details and files")
    if details is not None:
        recorded = status.get('job', {})
        size = recorded.get('capture_format', {})
        if recorded.get('cameras') or (size.get('width') and size.get('height')) or (not capture_only and recorded.get('iterations')):
            details.label(text='Settings used for this job', icon='PRESET')
            if recorded.get('cameras'):
                details.label(text=translate("Capture cameras: {count}", count=len(recorded["cameras"])))
            if size.get('width') and size.get('height'):
                details.label(text=f"{size['width']} × {size['height']} px")
            if not capture_only and recorded.get('iterations'):
                details.label(text=translate("Training budget: {steps:,} steps", steps=recorded["iterations"]), translate=False)
        render = status.get('capture_render', {})
        if render:
            details.label(text='Capture render devices', icon='RENDER_STILL')
            for line in scene_render.summary_lines(render.get('requested'), render.get('effective')):
                wrapped(details, line)
            if render.get('error'):
                raw = str(render['error'])[:2048]
                wrapped(details, render_diagnostic(raw, render.get('error_translation')))
        if settings.detail:
            wrapped(details, settings.detail)
        if status.get("preview_note"):
            wrapped(details, status["preview_note"])
        if status.get("geometry_error"):
            wrapped(details, translate(
                "Capture cameras: {detail}. Model updates continue; camera metadata retries automatically.",
                detail=status["geometry_error"]))
        session = Path(settings.attached_session or settings.job_directory).name[:8]
        details.label(text=translate("Session: {id}", id=session), translate=False)
        if result:
            details.prop(settings, "preview_hold_seconds", text="Preview settling (s)")
            wrapped(details, "Trainer colors provides a separate navigable view for color comparison.")
            if not color_view:
                details.operator("lichtfeld.capture_lighting", text="Use capture lighting", icon="LIGHT")
        if flags["import"] and not color_view and not compare_saved:
            details.operator("lichtfeld.import_result", text="Import saved model" if final else
                             "Load best saved model" if evaluation else "Load saved model", icon="IMPORT")
        if not external and not color_view:
            details.operator("lichtfeld.open_job", text="Open job folder", icon="FILE_FOLDER")
            if not settings.running:
                details.operator("lichtfeld.load_job", text="Open another job…", icon="FILEBROWSER")
    if not external and settings.running and status.get('control_available') is False:
        warning = layout.column()
        warning.label(text='Training controls unavailable', icon='LOCKED')
        wrapped(warning, status.get('control_reason') or 'Monitoring remains connected; controls will recover automatically when the job supervisor responds.')
    if reader_error and status_error:
        warning = layout.column()
        warning.label(text="Monitoring needs attention", icon="ERROR")
        wrapped(warning, reader_error)

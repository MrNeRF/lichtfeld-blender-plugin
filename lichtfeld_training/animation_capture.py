# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Frame identity and the native LichtFeld batch manifest."""

import json
from fractions import Fraction
from pathlib import Path


if __package__:
    from .bridge_core import MAX_JOB_CHARS, atomic_json
else:
    from bridge_core import MAX_JOB_CHARS, atomic_json

# Blender's Scene.frame_current RNA bounds.
FRAME_MIN, FRAME_MAX = -1_048_574, 1_048_574


def capture_range(scene, settings):
    if settings.animation_range == "CUSTOM":
        return settings.animation_start, settings.animation_end, settings.animation_step
    return scene.frame_start, scene.frame_end, settings.animation_step


def frame_numbers(start, end, step):
    if any(type(value) is not int for value in (start, end, step)) or step < 1 or end < start:
        raise ValueError("Choose a valid animation frame range and step")
    if not FRAME_MIN <= start <= end <= FRAME_MAX:
        raise ValueError("Choose an animation range within Blender's frame limits")
    frames = range(start, end + 1, step)
    # Reserve room for the capture settings and bound allocation before building the plan.
    if len(frames) * 128 > MAX_JOB_CHARS // 2:
        raise ValueError("The animation range is too large. Increase Frame step or shorten the range.")
    return frames


def validate_temporal_capture(count, fps, evaluation):
    if count < 2:
        raise ValueError("Temporal training requires at least two captured frames.")
    if not 1 <= fps <= 240:
        raise ValueError("Temporal playback requires 1-240 sampled FPS. Adjust the frame step or scene frame rate.")
    if evaluation:
        raise ValueError("Turn off Evaluate model for temporal training.")


def temporal_step_budget(frame_count):
    return max(6000, 100 * frame_count)


def frame_plan(root, start, end, step, fps, fps_base):
    frames = frame_numbers(start, end, step)
    try:
        rate = Fraction(str(fps)) / Fraction(str(fps_base))
        if rate <= 0:
            raise ValueError
    except (ValueError, ZeroDivisionError):
        raise ValueError("Choose a positive animation frame rate") from None
    root = Path(root)
    longest = {"frame": FRAME_MIN, "ordinal": len(frames), "seconds": -1.234567890123456e+300,
               "capture": str(root / "frames" / f"{len(frames):06d}")}
    if len(frames) * (len(json.dumps(longest)) + 2) > MAX_JOB_CHARS // 2:
        raise ValueError("The animation plan is too large. Increase Frame step or shorten the range.")
    return {
        "end": end,
        "fps": float(rate / step),
        "source_fps": float(rate),
        "frames": [
            {
                "frame": frame,
                "ordinal": ordinal,
                "seconds": float((frame - start) / rate),
                "capture": str(root / "frames" / f"{ordinal:06d}"),
            }
            for ordinal, frame in enumerate(frames)
        ],
    }


def write_sequence(folder, plan, outputs, field):
    entries = plan["frames"]
    atomic_json(Path(folder) / "sequence.json", {
        "fps": plan["fps"], "end": plan.get("end", entries[-1]["frame"]),
        "frames": [{"frame": entry["frame"], "seconds": entry["seconds"], field: output}
                   for entry, output in zip(entries, outputs, strict=True)],
    })


def batch_manifest(plan, training_config, *, evaluation=False):
    args = ["--export", "ply", "--output-name", "frame", "--no-download"]
    if evaluation:
        args.append("--eval")
    jobs = []
    for frame in plan["frames"]:
        capture = Path(frame["capture"])
        jobs.append({
            "name": f'frame_{frame["ordinal"]:06d}',
            "dataset": str(capture / "dataset"),
            "output": str(capture / "output"),
            "config": str(training_config),
        })
    return {"args": args, "jobs": jobs}

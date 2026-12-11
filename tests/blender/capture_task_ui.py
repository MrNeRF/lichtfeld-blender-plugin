# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Real Blender: each task exposes one action and validates only its inputs."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys, importlib
import time
import bpy

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
module='bl_ext.user_default.lichtfeld_training' if '--installed' in sys.argv else 'lichtfeld_training'
bpy.ops.preferences.addon_enable(module=module)
ext=importlib.import_module(module)

scene = bpy.context.scene
s = scene.lichtfeld_training
s.max_points = 10_000_001
assert s.max_points == 10_000_001
s.max_points = 250_000
prefs = ext.preferences()
area = Path(sys.argv[sys.argv.index('--')+1]).resolve()
area.mkdir(parents=True, exist_ok=True)
prefs.jobs_directory = str(area/'jobs')
prefs.backend_path = ''
s.scope = 'SCENE'
s.views = 4
bpy.ops.lichtfeld.create_rig()
s.refine_start = .9
s.refine_end = .1  # Training errors must not block a standalone dataset.
bpy.ops.wm.save_as_mainfile(filepath=str(area/'source.blend'))

# Existing saved files stored CAPTURE=0 and REUSE=1. Adding EXPORT preserves both.
items = s.bl_rna.properties['dataset_mode'].enum_items
assert {item.identifier: item.value for item in items} == {'CAPTURE':0, 'REUSE':1, 'EXPORT':2}

class Layout:
    def __init__(self, records=None, parent=None):
        self.records = [] if records is None else records
        self.parent = parent
        self.enabled = True
    def child(self): return Layout(self.records, self)
    def box(self): return self.child()
    def row(self, **kwargs): return self.child()
    def split(self, **kwargs): return self.child()
    def column(self, **kwargs): return self.child()
    def separator(self, **kwargs): pass
    def panel(self, *args, **kwargs): return self.child(),self.child()
    def panel_prop(self, owner, name): return self.child(), self.child() if getattr(owner, name) else None
    def prop(self, owner, name, **kwargs): self.records.append(('prop', name))
    def label(self, **kwargs): self.records.append(('label',))
    def operator(self, name, **kwargs):
        self.records.append(('operator', name))
        return SimpleNamespace()

context = SimpleNamespace(scene=scene, view_layer=bpy.context.view_layer, region=SimpleNamespace(width=300), preferences=bpy.context.preferences)
ready = {'checking':False, 'errors':[], 'cameras':[1,2,3,4], 'environment':{'ok':True}}
# A saved, clean file needs no extra Save button.
layout = Layout()
ext.draw_capture_actions(layout, s, ready, [], True, lambda box, text: box.label(text=text))
assert ('operator', 'wm.save_mainfile') not in layout.records
bpy.context.window_manager.lichtfeld_panels.preview_advanced = True
bpy.context.window_manager.lichtfeld_panels.setup_output = True
for task, action in [('CAPTURE','lichtfeld.start_training'), ('EXPORT','lichtfeld.export_dataset'),
                     ('REUSE','lichtfeld.restart_training')]:
    s.dataset_mode = task
    layout = Layout()
    with patch.object(ext.preflight, 'cached', return_value=ready) as cached, \
         patch.object(ext.preflight, 'environment', return_value={'backend':True}):
        ext.draw_training(SimpleNamespace(layout=layout), context)
    actions = [name for kind, *rest in layout.records if kind=='operator' for name in rest
               if name in {'lichtfeld.start_training','lichtfeld.export_dataset','lichtfeld.restart_training'}]
    assert actions == [action], (task, actions)
    fields = [item[1] for item in layout.records if item[0]=='prop']
    assert ('iterations' in fields) == (task != 'EXPORT'), (task, fields)
    assert ('preview_mode' in fields) == (task != 'EXPORT')
    assert ('camera_collection' in fields) == (task != 'REUSE')
    if task=='EXPORT':
        assert 'use_depth_loss' in fields and 'use_normal_loss' in fields
        assert 'depth_loss_weight' not in fields and 'normal_loss_weight' not in fields
        assert all(call.kwargs.get('capture_only') is True for call in cached.call_args_list)

s.capture_timing = 'RANGE'
for train, expected in ((True, 'lichtfeld.start_training'), (False, 'lichtfeld.export_dataset')):
    s.dataset_mode = "CAPTURE" if train else "EXPORT"
    layout = Layout()
    with patch.object(ext.preflight, 'cached', return_value=ready), \
         patch.object(ext.preflight, 'environment', return_value={'backend':True}):
        ext.draw_training(SimpleNamespace(layout=layout), context)
    actions = [entry[1] for entry in layout.records if entry[0] == 'operator'
               and entry[1] in {'lichtfeld.start_training', 'lichtfeld.export_dataset'}]
    assert actions == [expected], actions
    assert ('prop', 'capture_timing') in layout.records
    assert ('prop', 'animation_range') in layout.records
    assert (('prop', 'iterations') in layout.records) == train
    assert (('prop', 'animation_live_preview') in layout.records) == train
    assert (('prop', 'preview_mode') in layout.records) == train

s.capture_timing = 'SINGLE'

# Backend configuration does not hide Task or the dataset-only path.
s.dataset_mode = 'CAPTURE'
layout = Layout()
with patch.object(ext.preflight, 'environment', return_value={'backend':False, 'message':'Choose LichtFeld Studio'}):
    ext.draw_training(SimpleNamespace(layout=layout), context)
assert ('operator', 'lichtfeld.setup') in layout.records
assert ('operator', 'lichtfeld.start_training') not in layout.records
assert ('prop', 'dataset_mode') in layout.records
assert ('prop', 'camera_collection') in layout.records
assert ('prop', 'iterations') not in layout.records
assert bpy.ops.lichtfeld.setup_view(mode='EXPORT') == {'FINISHED'}
assert s.mode == 'NEW' and s.dataset_mode == 'EXPORT'

# Validation updates never move the export button or editable fields.
s.dataset_mode = 'EXPORT'
orders = []
for checking, errors in [(True,['Checking source and cameras…']), (False,[]),
                         (False,['Capture error '*30])]:
    layout = Layout()
    value = {**ready, 'checking':checking, 'errors':errors}
    with patch.object(ext.preflight, 'cached', return_value=value), patch.object(ext.preflight, 'issues', return_value=errors):
        ext.draw_training(SimpleNamespace(layout=layout), context)
    orders.append([entry for entry in layout.records if entry[0] != 'label' and entry != ('prop', 'validation_details')])
assert all(order == orders[0] for order in orders), [set(order).symmetric_difference(orders[0]) for order in orders]

def collect(capture_only):
    work = ext.preflight.collect(bpy.context, capture_only=capture_only)
    while True:
        try: next(work)
        except StopIteration as stop: return stop.value

assert not collect(True)['errors']
assert any('Refinement' in error for error in collect(False)['errors'])
assert ext.jobs.check_environment('', prefs.jobs_directory, require_backend=False)['ok']
assert not ext.jobs.check_environment('', prefs.jobs_directory, require_backend=True)['ok']

# Saving refreshes source identity and permissions, not the executable probe.
backend = area/'fake-backend'
backend.write_bytes(b'backend')
prefs.backend_path = str(backend)
ext.preflight.clear()
def wait_environment(**options):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = ext.preflight.environment(prefs, **options)
        ext.poll_jobs()
        if not value.get('checking'):
            return value
        time.sleep(.01)
    raise AssertionError('Environment check timed out')
with patch.object(ext.jobs, 'verify_backend', return_value='Verified backend') as verify:
    before = wait_environment()
    assert before['ok'], before
    bpy.ops.wm.save_as_mainfile(filepath=str(area/'source.blend'))
    checking = ext.preflight.environment(prefs)
    assert checking.get('checking') and checking.get('backend') and not checking['ok'], checking
    after = wait_environment()
    assert after['ok'], after
    assert after['generation'] != before['generation']
    verify.assert_called_once()
    # A different saved scene is checked again without hiding the training UI.
    bpy.ops.wm.save_as_mainfile(filepath=str(area/'other-source.blend'))
    checking = ext.preflight.environment(prefs)
    assert checking.get('checking') and checking.get('backend') and not checking['ok'], checking
    assert wait_environment()['ok']
    verify.assert_called_once()
    checking = ext.preflight.environment(prefs, force=True)
    assert checking.get('checking') and checking.get('backend') and not checking['ok'], checking
    assert wait_environment()['ok']
    assert verify.call_count == 2
# The preferences warn for a frame range without disabling the backend.
s.capture_timing = "RANGE"
s.animation_training = "TEMPORAL"
with patch.object(ext.jobs, 'verify_backend', return_value='Verified backend'), \
     patch.object(ext.jobs.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=b'')) as probe, \
     patch.object(ext.portal_ui, 'account_controls'):
    assert bpy.ops.lichtfeld.verify_installation() == {'FINISHED'}
    advisory = wait_environment(advisory=True)
    assert advisory['ok'] and advisory['backend'] and advisory['temporal_warning']
    blocked = wait_environment()
    assert not blocked['ok'] and blocked['backend'] and 'Independent frames' in blocked['message']
    assert probe.call_count == 1
    old_directory = prefs.jobs_directory
    prefs.jobs_directory = str(area / 'alternate-jobs')
    assert wait_environment(advisory=True)['temporal_warning']
    assert probe.call_count == 1
    prefs.jobs_directory = old_directory
    s.animation_training = "INDEPENDENT"
    assert wait_environment()['ok'] and probe.call_count == 1
    s.animation_training = "TEMPORAL"
    invalid_folder = area / 'not-a-folder'
    invalid_folder.touch()
    prefs.jobs_directory = str(invalid_folder)
    assert wait_environment()['message'] == "Choose a writable training jobs folder."
    assert probe.call_count == 1
    prefs.jobs_directory = old_directory
    labels = []
    with patch.object(Layout, 'label', lambda self, **kwargs: labels.append(kwargs)):
        ext.LichtFeldPreferences.draw(SimpleNamespace(layout=Layout(), backend_path=str(backend),
                                                     jobs_directory=prefs.jobs_directory), bpy.context)
    assert any(label.get('icon') == 'ERROR' and 'Update LichtFeld Studio' in label['text'] for label in labels)
    probe.return_value = SimpleNamespace(returncode=0, stdout=b'temporal-training-v1\ntemporal-ply-sequence-v1\n')
    assert bpy.ops.lichtfeld.verify_installation() == {'FINISHED'}
    assert wait_environment()['ok']
    assert not wait_environment(advisory=True)['temporal_warning']
    assert probe.call_count == 2
    probe.side_effect = OSError("Temporary failure")
    assert bpy.ops.lichtfeld.verify_installation() == {'FINISHED'}
    assert 'Could not check' in wait_environment()['message']
    probe.side_effect = None
    prefs.jobs_directory = str(area / 'recovery-jobs')
    assert wait_environment()['ok'] and probe.call_count == 4
    prefs.jobs_directory = old_directory
    s.capture_timing = "SINGLE"
    labels.clear()
    with patch.object(Layout, 'label', lambda self, **kwargs: labels.append(kwargs)):
        ext.LichtFeldPreferences.draw(SimpleNamespace(layout=Layout(), backend_path=str(backend),
                                                     jobs_directory=prefs.jobs_directory), bpy.context)
    assert not any('Update LichtFeld Studio' in label['text'] for label in labels)
    assert wait_environment(advisory=True)['ok']
    assert probe.call_count == 4
# An explicit verification supersedes an in-flight cached check, including its callback.
ext.preflight.clear()
queued = []
with patch.object(ext.ui_runtime, 'submit', side_effect=lambda *args: queued.append(args)):
    ext.preflight.environment(prefs)
    info = backend.stat()
    identity = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
    queued.pop(0)[1]({'ok': True, 'backend': True, 'folder': True, 'message': 'Verified backend',
                      'backend_version': 'Verified backend', 'backend_identity': identity})
    ext.preflight._save_generation += 1
    ext.preflight.environment(prefs)
    old_check = queued.pop(0)
    assert ext.preflight.environment(prefs, force=True)['backend']
    new_check = queued.pop(0)
    assert ext.preflight.environment(prefs)['backend']
    old_check[1]({'ok': True, 'backend': True, 'folder': True, 'message': 'Stale result'})
    new_check[2]('Incompatible backend')
    final = ext.preflight.environment(prefs)
    assert not final['backend'] and final['message'] == 'Incompatible backend', final
    ext.preflight.environment(prefs, capture_only=True)
    stale_capture = queued.pop(0)
    ext.preflight.environment(prefs, force=True)
    forced_check = queued.pop(0)
    stale_capture[1]({'ok': False, 'backend': True, 'folder': False, 'message': 'Stale folder error'})
    assert ext.preflight.environment(prefs, capture_only=True)['checking']
    assert queued  # Dataset-only validation was scheduled again.
    forced_check[2]('Incompatible backend')
ext.preflight.clear()
prefs.backend_path = ''
with patch.object(ext.preflight, 'environment') as environment, patch.object(ext.scene_render, 'tick'):
    ext.preflight.tick(bpy.context, prefs)
    assert environment.call_args.kwargs['capture_only'] is True
ext.preflight.clear()
with patch.object(ext.jobs, 'freeze_source') as freeze:
    try:
        ext.launch_supervisor({'id':'invalid-destination','root':str(area/'invalid-job'),
                               'capture_only':True,'export_parent':str(area/'missing-folder')})
        raise AssertionError('Invalid export destination was accepted')
    except ValueError:
        pass
    freeze.assert_not_called()

# A second export keeps the task; training later uses the published copy.
s.running = False
s.job_directory = str(area/'internal-job')
s.dataset_mode = 'CAPTURE'
published = str(area/'published-dataset')
binding = SimpleNamespace(status={'job':{'capture_only':True}, 'export_directory':published})
with patch.object(ext.ui_runtime, 'peek', return_value=binding), \
     patch.object(ext.ui_runtime, 'reset_for_new_training'), patch.object(ext.ui_runtime, 'submit'):
    assert bpy.ops.lichtfeld.new_capture() == {'FINISHED'}
    assert s.dataset_mode == 'EXPORT'
    assert bpy.ops.lichtfeld.use_dataset() == {'FINISHED'}
    assert s.dataset_mode == 'REUSE' and s.dataset_job_directory == published
    folders = []
    def open_later(function, **kwargs): folders.append(function)
    with patch.object(ext.ui_runtime, 'submit', side_effect=open_later), \
         patch.object(ext.jobs, 'open_folder') as opener:
        assert bpy.ops.lichtfeld.open_job(dataset=True) == {'FINISHED'}
        assert not opener.called
        folders[0]()
        opener.assert_called_once_with(published)
print('CAPTURE_TASK_ACTIONS_VALIDATION_EXPORT_REUSE_PASS', flush=True)
s.job_directory = ''
ext.ui_runtime.clear()

# Load saved values in the exact representation used by the previous Task enum.
legacy_file = area / 'legacy-animation.blend'
for name, train in (('Legacy Capture', None), ('Legacy Export', False)):
    legacy = bpy.data.scenes.new(name).lichtfeld_training
    legacy['dataset_mode'] = 3
    if train is not None:
        legacy['animation_train'] = train
    legacy.animation_range = 'CUSTOM'
    legacy.animation_start, legacy.animation_end, legacy.animation_step = -2, 12, 3
bpy.ops.wm.save_as_mainfile(filepath=str(legacy_file))
bpy.ops.wm.open_mainfile(filepath=str(legacy_file))
for name, task in (('Legacy Capture', 'CAPTURE'), ('Legacy Export', 'EXPORT')):
    legacy = bpy.data.scenes[name].lichtfeld_training
    assert legacy.dataset_mode == task and legacy.capture_timing == 'RANGE'
    assert (legacy.animation_range, legacy.animation_start, legacy.animation_end, legacy.animation_step) == (
        'CUSTOM', -2, 12, 3)
assert bpy.context.scene.lichtfeld_training.capture_timing == 'SINGLE'
print('LEGACY_ANIMATION_FILE_MIGRATION_PASS', flush=True)

# Appending a scene must migrate its settings even without a file-load event.
bpy.ops.wm.open_mainfile(filepath=str(area / 'source.blend'))
with bpy.data.libraries.load(str(legacy_file), link=False) as (source, target):
    assert 'Legacy Export' in source.scenes
    target.scenes = ['Legacy Export']
appended = target.scenes[0].lichtfeld_training
assert appended.dataset_mode == 'EXPORT' and appended.capture_timing == 'RANGE'
assert appended.animation_step == 3
print('LEGACY_ANIMATION_APPEND_MIGRATION_PASS', flush=True)

# Reopen, go back, and open explicitly through the same asynchronous validation.
def wait_for_job_check(settings):
    deadline = time.monotonic() + 5
    while settings.operation_busy and time.monotonic() < deadline:
        ext.ui_runtime.tick()
        time.sleep(.01)
    assert not settings.operation_busy, settings.detail


scene = bpy.context.scene
s = scene.lichtfeld_training
job = area / 'active-animation-job'
job.mkdir()
job_file = job / 'job.json'
ext.atomic_json(job_file, {'schema': ext.SCHEMA, 'id': 'old-animation'})
s.capture_timing = 'RANGE'
s.animation_range = 'CUSTOM'
s.animation_start, s.animation_end, s.animation_step = 2, 20, 2
s.job_directory = str(job)
s.dataset_job_directory = s.job_directory
scene['lichtfeld_auto_add_sequence'] = 'old-animation'
scene['lichtfeld_expected_job'] = 'old-animation'
saved_animation = area / 'missing-job-animation.blend'
bpy.ops.wm.save_as_mainfile(filepath=str(saved_animation))
bpy.ops.wm.open_mainfile(filepath=str(saved_animation))
s = bpy.context.scene.lichtfeld_training
wait_for_job_check(s)
assert s.job_directory == str(job) and not s.retry_job_file
observer = ext.ui_runtime.peek(bpy.context.scene)
with patch.object(ext.jobs, 'load_job', side_effect=PermissionError('offline')):
    assert bpy.ops.lichtfeld.reconnect_job() == {'FINISHED'}
    wait_for_job_check(s)
assert s.job_directory == str(job)
assert ext.ui_runtime.peek(bpy.context.scene) is observer

moved = job.rename(area / 'moved-animation-job')
assert bpy.ops.lichtfeld.reconnect_job() == {'FINISHED'}
wait_for_job_check(s)
assert not s.job_directory and not s.running and s.retry_job_file == str(job_file)
assert ext.ui_runtime.peek(bpy.context.scene) is None
bpy.ops.wm.open_mainfile(filepath=str(saved_animation))
scene = bpy.context.scene
s = scene.lichtfeld_training
wait_for_job_check(s)
assert not s.job_directory and not s.running
assert s.mode == 'NEW' and s.detail.startswith("The job file was not found.")
assert s.retry_job_file == str(job_file)
assert s.capture_timing == 'RANGE'
assert (s.animation_range, s.animation_start, s.animation_end, s.animation_step) == ('CUSTOM', 2, 20, 2)
assert ext.ui_runtime.peek(scene) is None

# An existing directory without job.json does not create an observer either.
job.mkdir()
s.previous_job = str(job)
assert bpy.ops.lichtfeld.previous_job() == {'FINISHED'}
wait_for_job_check(s)
assert s.previous_job == str(job) and not s.job_directory
assert ext.ui_runtime.peek(scene) is None

# A temporarily unavailable file stays available for retry.
with patch.object(ext.jobs, 'load_job', side_effect=PermissionError('offline')):
    assert bpy.ops.lichtfeld.previous_job(retry=True) == {'FINISHED'}
    wait_for_job_check(s)
assert s.detail.startswith('Cannot access the job file.')
assert s.retry_job_file == str(job_file) and not s.job_directory

(moved / 'job.json').rename(job_file)
# Save a failed connection and reopen it once storage is available.
failed_save = area / 'saved-with-pending-job.blend'
s.operation_busy = True  # Simulate saving while a check was still pending.
bpy.ops.wm.save_as_mainfile(filepath=str(failed_save))
bpy.ops.wm.open_mainfile(filepath=str(failed_save))
s = bpy.context.scene.lichtfeld_training
wait_for_job_check(s)
assert s.job_directory == str(job) and not s.retry_job_file and not s.previous_job
ext.ui_runtime.clear()
s.job_directory = ''
s.running = False
s.retry_job_file = str(job_file)
assert bpy.ops.lichtfeld.previous_job(retry=True) == {'FINISHED'}
wait_for_job_check(s)
assert s.job_directory == str(job) and not s.retry_job_file and not s.previous_job

bpy.ops.wm.open_mainfile(filepath=str(saved_animation))
s = bpy.context.scene.lichtfeld_training
wait_for_job_check(s)
assert s.job_directory == str(job)
ext.ui_runtime.clear()
s.job_directory = ''
s.running = False
assert bpy.ops.lichtfeld.load_job(filepath=str(moved / 'job.json')) == {'FINISHED'}
wait_for_job_check(s)
assert not s.job_directory and s.retry_job_file == str(moved / 'job.json')
assert s.detail.startswith('The job file was not found.')
invalid = moved / 'job.json'
invalid.write_text('{"schema": true, "id": "invalid"}', encoding='utf-8')
assert bpy.ops.lichtfeld.previous_job(retry=True) == {'FINISHED'}
wait_for_job_check(s)
assert not s.job_directory and s.retry_job_file == str(invalid)
assert s.detail.startswith('The job file is invalid.')
if sys.platform == 'win32':
    path_not_found = OSError(0, 'path not found', None, 3)
    with patch.object(ext.jobs, 'load_job', side_effect=path_not_found):
        with patch.object(Path, 'stat', side_effect=FileNotFoundError):
            assert ext.jobs.reconnect_job(job_file) == ('', ext.jobs.JOB_ACCESS_ERROR)
        with patch.object(Path, 'stat', return_value=object()):
            assert ext.jobs.reconnect_job(job_file)[1].startswith('The job file was not found.')
print('MISSING_ANIMATION_JOB_AND_RECONNECT_PASS', flush=True)

# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the actual Blender locale selection and registered extension catalog."""
import importlib
import json
from pathlib import Path
from string import Formatter
import sys

import bpy

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
module = "lichtfeld_training"
assert bpy.ops.preferences.addon_enable(module=module) == {'FINISHED'}
ui_text = importlib.import_module(f"{module}.ui_text")
catalog = json.loads((root / module / "ui_translations.json").read_text(encoding="utf-8"))
formatter = Formatter()
for source, row in catalog.items():
    assert len(row) == len(ui_text.LOCALES)
    fields = {name for _, name, _, _ in formatter.parse(source) if name}
    for translated in row:
        assert translated.strip()
        assert {name for _, name, _, _ in formatter.parse(translated) if name} == fields, source

view = bpy.context.preferences.view
view.use_translate_interface = True
for index, locale in enumerate(ui_text.LOCALES):
    view.language = locale
    assert ui_text.translate("Capture / Train") == catalog["Capture / Train"][index], locale
    assert bpy.app.translations.pgettext_iface(
        "Check framing", bpy.app.translations.contexts.operator_default
    ) == catalog["Check framing"][index], locale
    assert ui_text.translate("Reached step {step}", step="6000") == catalog["Reached step {step}"][index].format(step="6000")
    assert ui_text.translate("LichtFeld untranslated test string") == "LichtFeld untranslated test string"

view.language = 'en_US'
assert ui_text.translate("Capture / Train") == "Capture / Train"
assert bpy.ops.preferences.addon_disable(module=module) == {'FINISHED'}
print("UI_TRANSLATIONS_ALL_LOCALES_PASS")

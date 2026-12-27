# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pixel-measured paragraphs; wrapping adapts to sidebar width and UI scale."""

import json
from functools import lru_cache
from pathlib import Path

# English is the source language. The column order matches ui_translations.json.
CONTEXT = 'LichtFeld'
CONTEXT_ONLY = {'Box', 'Layout', 'Penalize opacity outside the captured foreground', 'Segment', 'Select', 'Capture / Train', 'Portal'}
CONTEXT_ONLY |= {'Aspect', 'Curve', 'Engine', 'Guide', 'Method', 'Normals', 'Points',
                 'Revert', 'Seed', 'Shape', 'Stations', 'Steps', 'Updates', 'Gaussians', 'Sweep',
                 'Completed', 'Paused', 'Preparing', 'Rendering', 'Starting', 'Stopped'}
CONTEXT_ONLY |= {'Capture', 'Content', 'Count'}
CONTEXT_SHARED = {'Automatic', 'Current', 'Custom range', 'None', 'Range', 'Sampling', 'Scene range', 'Sphere', 'Maximum spacing', 'Frames', 'Start'}
# Workspace enum tooltips use the same context as its tab labels.
CONTEXT_ONLY |= {
    'Foreground mask', 'Three-band mask', 'Match alpha', 'Foreground only', 'Target object',
    'Choose how native training uses foreground alpha masks; whole-scene captures use Automatic or None',
    "Object whose world origin is used as the generated cameras’ aiming target",
    'Sample the curve by count or maximum world-space distance',
    'Station points',
    'Choose evenly spaced camera positions; Panorama stations adds several views at each position',
    'Choose the largest interval along the evaluated curve in world units; endpoints are included on open paths',
    'Use each Poly control point as a station',
    'Set a capture range independently of the scene',
    'Choose the scene range or set a custom capture range',
    "Use the scene's playback range",
    'Train without the captured foreground mask',
    'Enforce the captured foreground alpha',
    'Ignore pixels outside the captured foreground',
    'Match the captured alpha when present; otherwise train without a foreground mask',
    'Use the native three-band interpretation of captured alpha',
    'LichtFeld workspace',
    'Choose Portal assets or the scene capture and training workflow',
    'Prepare cameras and datasets, train or view a trainer',
    'Browse and import your Portal assets',
}
LOCALES = ('de_DE', 'es', 'fr_FR', 'it_IT', 'ja_JP', 'ko_KR', 'nl_NL', 'pl_PL', 'zh_HANS', 'tr_TR')


@lru_cache(maxsize=1)
def _catalog():
    return json.loads(Path(__file__).with_name('ui_translations.json').read_text(encoding='utf-8'))


def register_translations(module_name):
    from bpy.app import translations

    catalog = _catalog()
    defaults = (translations.contexts.default, translations.contexts.operator_default)
    messages = {}
    for index, locale in enumerate(LOCALES):
        messages[locale] = {}
        for text, row in catalog.items():
            contexts = (CONTEXT,) if text in CONTEXT_ONLY else defaults
            if text in CONTEXT_SHARED:
                contexts += (CONTEXT,)
            for context in contexts:
                messages[locale][context, text] = row[index]
    translations.register(module_name, messages)


def unregister_translations(module_name):
    from bpy.app import translations

    translations.unregister(module_name)


class LocalizedMessage(str):
    """Keep the English diagnostic usable as text until Blender displays it."""

    def __new__(cls, template, **values):
        value = super().__new__(cls, template.format(**values))
        value.template = template
        value.values = values
        return value


class LocalizedValueError(ValueError):
    def __init__(self, message, **values):
        super().__init__(LocalizedMessage(message, **values))


def error_message(error):
    return error.args[0] if len(error.args) == 1 and isinstance(error.args[0], LocalizedMessage) else str(error)


def diagnostic_translation(error):
    message = error if isinstance(error, str) else error_message(error)
    if isinstance(message, LocalizedMessage):
        return {'template': message.template, 'values': message.values}
    return None


def render_diagnostic(raw, details):
    if not isinstance(details, dict):
        return raw
    template, values = details.get('template'), details.get('values')
    if not isinstance(template, str) or template not in _catalog() or not isinstance(values, dict):
        return raw
    if any(type(value) not in (str, int, float, bool) for value in values.values()):
        return raw
    try:
        message = LocalizedMessage(template, **values)
    except (ValueError, KeyError, TypeError, IndexError):
        return raw
    return message if message == raw else raw


def translate(text, *, context=None, **values):
    from bpy.app.translations import pgettext_iface

    if isinstance(text, LocalizedMessage):
        return translate(text.template, context=context, **text.values)
    message = pgettext_iface(text, context)
    if values:
        values = {key: translate(value) if isinstance(value, LocalizedMessage) else value
                  for key, value in values.items()}
        return message.format(**values)
    return message


def translate_error(error):
    return translate(error_message(error))


def translate_tip(text):
    from bpy.app import translations

    return translations.pgettext_tip(text, translations.contexts.operator_default)


def draw_disclosure(layout, name, title, *, nested=True):
    """Expand within the existing surface without an overlapping panel background."""
    import bpy
    owner = bpy.context.window_manager.lichtfeld_panels
    if nested:
        row = layout.split(factor=.04, align=True)
        spacer = row.column()
        spacer.label(text='')
        layout = row.column()
    opened = getattr(owner, name)
    header = layout.row(align=True)
    header.alignment = 'LEFT'
    header.use_property_split = False
    header.use_property_decorate = False
    header.prop(owner, name, text=title, emboss=False,
                text_ctxt=CONTEXT if title in CONTEXT_SHARED | CONTEXT_ONLY else '',
                icon='TRIA_DOWN' if opened else 'TRIA_RIGHT')
    return layout.column() if opened else None


def wrap_pixels(text, width, measure):
    width = max(1, width)
    lines = []
    for paragraph in str(text).splitlines():
        line = ""
        for word in paragraph.split():
            candidate = (line + " " + word).strip()
            if line and measure(candidate) > width:
                lines.append(line); line = ""
            while measure(word) > width and len(word) > 1:
                cut = 1
                while cut < len(word) and measure(word[:cut + 1]) <= width:
                    cut += 1
                lines.append(word[:cut]); word = word[cut:]
            line = (line + " " + word).strip()
        if line:
            lines.append(line)
    return lines


def draw_paragraph(container, text, region_width, ui_scale=1.0, *, localize=True):
    import blf
    # Leave headroom for Blender's label font metrics and nested box padding.
    blf.size(0, 13 * ui_scale)
    measure = lambda value: blf.dimensions(0, value)[0]
    column = container.column(align=True)
    column.scale_y = .85
    text = text if isinstance(text, str) else str(text)
    if localize:
        text = translate(text)
    for line in wrap_pixels(text, max(80, region_width - 56 * ui_scale), measure):
        column.label(text=line, translate=False)

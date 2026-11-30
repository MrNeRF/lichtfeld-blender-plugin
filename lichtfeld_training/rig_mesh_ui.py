# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender operators for planar mesh rigs."""
import bpy


class LF_OT_planar_grid_guide(bpy.types.Operator):
    bl_idname = 'lichtfeld.create_planar_grid_guide'
    bl_label = 'Create plane guide'
    bl_description = 'Create a rectangular guide at the 3D cursor. Move, scale or rotate it to cover the desired area'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        from .rig_edit import guide_creation_poll
        return guide_creation_poll(cls, context)

    def execute(self, context):
        from . import preflight

        settings = context.scene.lichtfeld_training
        sources = []
        if settings.scope == 'SELECTION' and not settings.source_objects:
            helpers = preflight.capture_helpers(settings)
            sources = [obj for obj in preflight.selection_objects(context) if preflight.is_surface(obj, helpers)]
        mesh = bpy.data.meshes.new('LichtFeld Grid Guide')
        mesh.from_pydata([(-1,-1,0), (1,-1,0), (1,1,0), (-1,1,0)], [], [(0,1,2,3)])
        guide = bpy.data.objects.new(mesh.name, mesh)
        guide.location = context.scene.cursor.location
        guide['lichtfeld_grid_guide'] = True
        guide.display_type = 'WIRE'
        guide.hide_render = True
        context.scene.collection.objects.link(guide)
        settings.rig_mesh = guide
        if sources:
            for _ in preflight.remember_sources(settings, sources):
                pass
        for obj in context.selected_objects:
            obj.select_set(False)
        guide.select_set(True)
        context.view_layer.objects.active = guide
        self.report({'INFO'}, 'Plane guide created. Adjust it in the viewport, then apply the rig')
        return {'FINISHED'}


CLASSES = (LF_OT_planar_grid_guide,)

# SPDX-FileCopyrightText: 2026 LichtFeld Studio Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Placement from evaluated meshes and editable rectangular grid guides."""
import math

import bpy
import numpy as np

MIN_GRID_VIEWS = 4
MAX_GRID_VIEWS = 1000


def calculate(vertices, triangles, polygon_ids, centers, normals, matrix, count, distribution, orientation, offset):
    if (type(count) is not int or not 4 <= count <= 1000 or distribution not in {'SURFACE', 'FACES'} or
            orientation not in {'INWARD', 'OUTWARD', 'TARGET'} or not np.isfinite(offset)):
        raise ValueError("Invalid mesh camera placement parameters")
    transform = np.asarray(matrix, dtype=np.float64)
    if not np.isfinite(transform).all() or abs(np.linalg.det(transform[:3, :3])) < 1e-12:
        raise ValueError("The placement mesh has a singular or invalid transform")
    world = vertices @ transform[:3, :3].T + transform[:3, 3]
    directions = normals @ np.linalg.inv(transform[:3, :3])
    lengths = np.linalg.norm(directions, axis=1)
    if not np.isfinite(world).all() or not np.isfinite(directions).all():
        raise ValueError("The placement mesh has non-finite geometry")
    directions /= np.maximum(lengths[:, None], 1e-30)
    if distribution == 'FACES':
        if not 4 <= len(centers) <= 1000 or np.any(lengths < 1e-12):
            raise ValueError("One-camera-per-face placement needs 4–1,000 non-degenerate faces")
        points = centers @ transform[:3, :3].T + transform[:3, 3]
        normal = directions
    else:
        xyz = world[triangles]
        area = np.linalg.norm(np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0]), axis=1)
        area[lengths[polygon_ids] < 1e-12] = 0
        if not np.isfinite(area).all() or area.sum() <= 1e-12:
            raise ValueError("The placement mesh has no usable surface")
        cdf = np.cumsum(area) / area.sum()
        selected = np.minimum(np.searchsorted(cdf, (np.arange(count) + .5) / count), len(xyz) - 1)
        sequence = np.arange(count) + 1
        u = np.sqrt(np.mod(sequence * .7548776662466927, 1))
        v = np.mod(sequence * .5698402909980532, 1)
        points = ((1-u[:, None]) * xyz[selected, 0] + (u*(1-v))[:, None] * xyz[selected, 1] +
                  (u*v)[:, None] * xyz[selected, 2])
        normal = directions[polygon_ids[selected]]
    points = points + normal * offset
    forward = -normal if orientation == 'INWARD' else normal
    return list(zip(points.tolist(), forward.tolist()))


def rectangle_axes(corners):
    first, second, opposite, last = corners
    along = second - first
    across = last - first
    width, height = np.linalg.norm(along), np.linalg.norm(across)
    if (not np.isfinite(corners).all() or min(width, height) < 1e-6 or
            abs(np.dot(along, across)) > 1e-5 * width * height or
            np.linalg.norm(opposite - (first + along + across)) > 1e-5 * max(width, height)):
        raise ValueError("The planar grid guide must be a rectangle")
    return along, across, width, height


def planar_grid(corners, normal, columns, rows, distance):
    """Sample a rectangular guide in parallel, alternating passes."""
    if not MIN_GRID_VIEWS <= columns * rows <= MAX_GRID_VIEWS:
        raise ValueError("A planar grid needs 4–1,000 cameras")
    along, across, _, height = rectangle_axes(corners)
    origin = corners[0] + normal * distance
    up = across / height
    for row in range(rows):
        indices = range(columns) if row % 2 == 0 else range(columns - 1, -1, -1)
        for column in indices:
            point = origin + along * ((column + .5) / columns) + across * ((row + .5) / rows)
            yield point, normal, up


def evaluated_guide(context, helper):
    if not helper or helper.type != 'MESH' or helper.name not in context.scene.objects:
        raise ValueError("Choose a placement mesh in this scene")
    return helper.evaluated_get(context.evaluated_depsgraph_get())


def grid_geometry(evaluated):
    try:
        mesh = evaluated.to_mesh()
        if not mesh or len(mesh.polygons) != 1 or len(mesh.polygons[0].vertices) != 4 or len(mesh.vertices) != 4:
            raise ValueError("Choose a rectangular plane with one face for the planar grid")
        matrix = evaluated.matrix_world
        try:
            normal_matrix = matrix.to_3x3().inverted().transposed()
        except ValueError:
            raise ValueError("The planar grid guide has a singular transform") from None
        face = mesh.polygons[0]
        corners = np.array([tuple(matrix @ mesh.vertices[index].co) for index in face.vertices])
        normal = np.array(tuple((normal_matrix @ face.normal).normalized()))
        return corners, normal
    finally:
        evaluated.to_mesh_clear()


def positions(context, helper, count, distribution, orientation, offset, *, grid=None):
    evaluated = evaluated_guide(context, helper)
    if distribution == 'GRID':
        corners, normal = grid_geometry(evaluated)
        for position, normal, up in planar_grid(corners, normal, *grid):
            yield position, -normal if orientation == 'INWARD' else normal, up
        return
    from . import ui_runtime
    try:
        mesh = evaluated.to_mesh()
        if not mesh or not mesh.polygons:
            raise ValueError("The placement mesh has no faces")
        if len(mesh.vertices) > 200000 or len(mesh.polygons) > 200000:
            raise ValueError("Use a simplified placement mesh (at most 200,000 vertices/faces)")
        mesh.calc_loop_triangles()
        vertices = np.empty(len(mesh.vertices) * 3, np.float64)
        mesh.vertices.foreach_get('co', vertices)
        yield None
        triangles = np.empty(len(mesh.loop_triangles) * 3, np.int32)
        mesh.loop_triangles.foreach_get('vertices', triangles)
        polygon_ids = np.empty(len(mesh.loop_triangles), np.int32)
        mesh.loop_triangles.foreach_get('polygon_index', polygon_ids)
        yield None
        centers, normals = np.empty(len(mesh.polygons) * 3, np.float64), np.empty(len(mesh.polygons) * 3, np.float64)
        mesh.polygons.foreach_get('center', centers)
        mesh.polygons.foreach_get('normal', normals)
        matrix = np.array(evaluated.matrix_world, dtype=np.float64)
    finally:
        evaluated.to_mesh_clear()
    future = ui_runtime.submit(lambda: calculate(vertices.reshape(-1, 3), triangles.reshape(-1, 3), polygon_ids,
                                                centers.reshape(-1, 3), normals.reshape(-1, 3), matrix,
                                                count, distribution, orientation, offset))
    try:
        while not future.done():
            yield None
        for item in future.result():  # Completed numeric work; never waits on UI.
            yield item
    finally:
        future.cancel()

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


class LF_OT_planar_grid_spacing(bpy.types.Operator):
    bl_idname = 'lichtfeld.suggest_planar_grid_spacing'
    bl_label = 'Suggest spacing…'
    bl_description = 'Set passes and views per pass from estimated image overlap on the guide plane'
    bl_options = {'REGISTER', 'UNDO'}

    overlap: bpy.props.IntProperty(name='Overlap on guide plane', subtype='PERCENTAGE', default=70, min=0, max=95,
        description='Minimum overlap between adjacent views on the plane; lens shift can increase it to cover the edges')

    @classmethod
    def poll(cls, context):
        from . import rig_edit

        settings = context.scene.lichtfeld_training
        if settings.rig_mode != 'MESH' or settings.rig_mesh_distribution != 'GRID':
            return False
        if not rig_edit.guide_creation_poll(cls, context, action='suggest spacing'):
            return False
        if settings.rig_mesh is None:
            cls.poll_message_set('Choose a rectangular guide')
            return False
        if settings.rig_mesh_orientation != 'INWARD':
            cls.poll_message_set('Set Look to Inward to suggest spacing')
            return False
        return True

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=320, confirm_text='Suggest')

    def draw(self, context):
        self.layout.prop(self, 'overlap')
        self.layout.label(text='Review the new counts before applying the rig.')

    def execute(self, context):
        from . import capture_settings

        settings = context.scene.lichtfeld_training
        try:
            corners, _ = grid_geometry(evaluated_guide(context, settings.rig_mesh))
            _, _, width, height = rectangle_axes(corners)
            projection = capture_settings.rig_projection(context.scene, settings, context.evaluated_depsgraph_get())
            # Keep a centered footprint inside the shifted image to cover both guide edges.
            usable = tuple(2 * settings.rig_grid_distance * (1 - abs(projection[i][2])) / projection[i][i]
                           for i in range(2))
            if not all(math.isfinite(length) and length > 0 for length in usable):
                raise ValueError('Reduce lens shift so the optical axis is inside the capture frame')
            step_x, step_y = (length * (1 - self.overlap / 100) for length in usable)
            columns = max(1, math.ceil(math.nextafter(width / step_x, 0)))
            rows = max(1, math.ceil(math.nextafter(height / step_y, 0)))
            columns = max(columns, math.ceil(MIN_GRID_VIEWS / rows))
            if rows * columns > MAX_GRID_VIEWS:
                raise ValueError(f'{rows * columns:,} cameras needed (limit {MAX_GRID_VIEWS:,}). Reduce overlap, increase distance or use a wider lens')
        except (ValueError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        settings.rig_grid_rows = rows
        settings.rig_grid_columns = columns
        self.report({'INFO'}, f'{rows:,} passes × {columns:,} views. Apply the rig to update cameras')
        return {'FINISHED'}


CLASSES = (LF_OT_planar_grid_guide, LF_OT_planar_grid_spacing)

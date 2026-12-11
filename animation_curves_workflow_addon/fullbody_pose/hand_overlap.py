# SPDX-License-Identifier: GPL-3.0-or-later
"""Inspect triangle crossings between the two evaluated hands in a prop shot."""
from collections import Counter
from dataclasses import dataclass
from math import floor
from time import perf_counter

import bpy
from bpy.props import BoolProperty
from mathutils.bvhtree import BVHTree
import numpy as np

from .finger_pose import DIGIT_LABELS, DIGITS, resolve_hand


_REGIONS = ('掌面', *(DIGIT_LABELS[digit] for digit in DIGITS))
_SIDES = ('L', 'R')
_FIXED_TOPOLOGY = {
    'ARMATURE', 'CAST', 'CORRECTIVE_SMOOTH', 'DISPLACE', 'LAPLACIANDEFORM',
    'LAPLACIANSMOOTH', 'LATTICE', 'MESH_DEFORM', 'SHRINKWRAP', 'SMOOTH',
    'SUBSURF', 'SURFACE_DEFORM',
}
_last_result = None
_active_scan = None


@dataclass(frozen=True)
class _HandFaces:
    vertices: np.ndarray
    triangles: np.ndarray
    regions: np.ndarray


def _regions_by_bone(rig):
    region_by_bone = {}
    for side_index, side in enumerate(_SIDES):
        hand = resolve_hand(rig, side)
        base = side_index * len(_REGIONS)
        for name in (hand.palm, *(f'形变-掌骨{i}.{side}' for i in range(1, 6))):
            region_by_bone[name] = base
        for digit_index, digit in enumerate(DIGITS, start=1):
            for name in hand.digits[digit].deform:
                region_by_bone[name] = base + digit_index
    return region_by_bone


def _split_faces(obj, mesh, region_by_bone):
    """Build compact per-hand topology from weights on the evaluated mesh."""
    mapped_groups = {group.index: region_by_bone[group.name] for group in obj.vertex_groups
                     if group.name in region_by_bone}
    if not mapped_groups:
        return {}
    weights = np.zeros((len(mesh.vertices), 2 * len(_REGIONS)), dtype=np.float32)
    for vertex in mesh.vertices:
        for membership in vertex.groups:
            region = mapped_groups.get(membership.group)
            if region is not None:
                weights[vertex.index, region] += membership.weight
    mesh.calc_loop_triangles()
    count = len(mesh.loop_triangles)
    if not count:
        return {}
    triangles = np.empty((count, 3), dtype=np.int32)
    mesh.loop_triangles.foreach_get('vertices', triangles.ravel())
    region_weights = weights[triangles].mean(axis=1)
    region_weights = region_weights.reshape(count, len(_SIDES), len(_REGIONS))
    side_weights = region_weights.sum(axis=2)
    primary_side = side_weights.argmax(axis=1)
    result = {}
    for index, side in enumerate(_SIDES):
        chosen = (primary_side == index) & (side_weights[:, index] >= 0.35)
        if chosen.any():
            selected = triangles[chosen]
            vertices, compact = np.unique(selected, return_inverse=True)
            regions = region_weights[chosen, index, :].argmax(axis=1)
            result[side] = _HandFaces(vertices, compact.reshape(selected.shape), regions)
    return result


def _evaluated_faces(context, meshes, region_by_bone, topology):
    graph = context.evaluated_depsgraph_get()
    result = {side: [] for side in _SIDES}
    for obj in meshes:
        if not obj.visible_get(view_layer=context.view_layer):
            continue
        evaluated = obj.evaluated_get(graph)
        mesh = evaluated.data
        shape = len(mesh.vertices), len(mesh.polygons), len(mesh.loops)
        if obj not in topology or topology[obj][0] != shape:
            # Preserve subdivided hand group weights, including layers the
            # current viewport display mode may omit from evaluated.data.
            weighted = evaluated.to_mesh(preserve_all_data_layers=True, depsgraph=graph)
            try:
                if weighted is None:
                    continue
                parts = _split_faces(obj, weighted, region_by_bone)
            finally:
                evaluated.to_mesh_clear()
            if all(mod.type in _FIXED_TOPOLOGY for mod in obj.modifiers):
                topology[obj] = (shape, parts)
        else:
            _, parts = topology[obj]
        if not parts:
            continue
        xyz = np.empty((len(mesh.vertices), 3), dtype=np.float32)
        mesh.vertices.foreach_get('co', xyz.ravel())
        world = evaluated.matrix_world
        transform = np.asarray(world.to_3x3()).T
        translation = np.asarray(world.translation)
        for side, region in parts.items():
            coords = xyz[region.vertices] @ transform + translation
            result[side].append((obj.name, coords, region))
    return result


def _overlapping_boxes(left, right):
    return all(np.all(low <= high) for low, high in (
        (left.min(axis=0), right.max(axis=0)),
        (right.min(axis=0), left.max(axis=0)),
    ))


def _intersection_pairs(left, right):
    """Return true triangle crossings from Blender's polygon BVH."""
    counts = Counter()
    broad_skips = 0
    trees = {}
    for left_name, left_xyz, left_faces in left:
        for right_name, right_xyz, right_faces in right:
            if not _overlapping_boxes(left_xyz, right_xyz):
                broad_skips += 1
                continue
            for side, name, coords, faces in (
                    ('L', left_name, left_xyz, left_faces), ('R', right_name, right_xyz, right_faces)):
                key = side, name
                if key not in trees:
                    trees[key] = BVHTree.FromPolygons(
                        coords.tolist(), faces.triangles.tolist(), all_triangles=True)
            for a, b in trees['L', left_name].overlap(trees['R', right_name]):
                counts[left_name, _REGIONS[left_faces.regions[a]], right_name, _REGIONS[right_faces.regions[b]]] += 1
    return [{
        'left_mesh': left_mesh,
        'left_region': left_region,
        'right_mesh': right_mesh,
        'right_region': right_region,
        'triangles': count,
    } for (left_mesh, left_region, right_mesh, right_region), count in counts.most_common()], broad_skips


def _scan(context, prop, *, half_frames):
    """Check the full preview span, including the approach and release motions."""
    if prop is None or prop.type != 'MESH' or prop.name not in context.view_layer.objects:
        raise ValueError('请选择当前视图层中的道具网格')
    setup = getattr(prop, 'acw_prop_contact', None)
    rig = setup.rig if setup else None
    if rig is None or rig.type != 'ARMATURE' or rig.name not in context.view_layer.objects:
        raise ValueError('请先在道具的交接设置中指定当前视图层中的角色骨架')
    start, end = setup.start, setup.end
    if start > end:
        raise ValueError('交接检查的开始帧须早于或等于结束帧')
    began = perf_counter()
    bone_regions = _regions_by_bone(rig)
    meshes = [obj for obj in context.view_layer.objects if obj.type == 'MESH'
              and any(mod.type == 'ARMATURE' and mod.object == rig and mod.show_viewport
                      for mod in obj.modifiers)
              and any(group.name in bone_regions for group in obj.vertex_groups)]
    if not meshes:
        raise ValueError('找不到带有可测手部变形权重的网格')

    scene, view_layer = context.scene, context.view_layer
    current_time = scene.frame_current, scene.frame_subframe
    topology = {}
    conflicts = []
    mesh_names = set()
    skipped = 0
    samples = 2 if half_frames else 1
    sample_count = (end - start) * samples + 1
    try:
        for count, tick in enumerate(range(start * samples, end * samples + 1), start=1):
            frame = tick / samples
            scene.frame_set(floor(frame), subframe=frame % 1)
            view_layer.update()
            hands = _evaluated_faces(context, meshes, bone_regions, topology)
            for side, matches in hands.items():
                label = '左手' if side == 'L' else '右手'
                if not matches or not all(np.isfinite(xyz).all() for _, xyz, _ in matches):
                    raise ValueError(f'第 {frame:g} 帧：{label}没有可测的最终求值蒙皮')
                present = {int(index) for _, _, faces in matches for index in np.unique(faces.regions)}
                missing = [region for index, region in enumerate(_REGIONS) if index not in present]
                if missing:
                    raise ValueError(f'第 {frame:g} 帧：{label}缺少可测蒙皮区域 ' + '、'.join(missing))
                mesh_names.update(name for name, _, _ in matches)
            pairs, early = _intersection_pairs(hands['L'], hands['R'])
            skipped += early
            if pairs:
                conflicts.append({'frame': frame, 'pairs': pairs,
                                  'triangle_pair_count': sum(row['triangles'] for row in pairs)})
            yield count, sample_count
    finally:
        scene.frame_set(current_time[0], subframe=current_time[1])
        view_layer.update()
    return {
        'status': 'intersecting' if conflicts else 'clear',
        'prop': prop.name,
        'rig': rig.name,
        'range': [start, end],
        'step': 1 / samples,
        'checked_sample_count': sample_count,
        'mesh_names': sorted(mesh_names),
        'box_rejections': skipped,
        'first_overlap': conflicts[0] if conflicts else None,
        'intersection_frames': conflicts,
        'elapsed_ms': (perf_counter() - began) * 1000,
    }


def inspect(context, prop, *, half_frames=True):
    """Run the same checks synchronously for scripting and the public CLI."""
    if _active_scan is not None:
        raise RuntimeError('双手蒙皮检查正在运行')
    scan = _scan(context, prop, half_frames=half_frames)
    try:
        while True:
            next(scan)
    except StopIteration as finished:
        return finished.value


def stop_scan():
    """Release the active timer and restore the scene before disabling the add-on."""
    global _last_result
    _last_result = None
    if _active_scan is not None:
        _active_scan.cancel(bpy.context)


def last_result(context, prop):
    if _last_result and prop and _last_result[0] == (context.scene.as_pointer(), prop.as_pointer()):
        return _last_result[1]
    return None


def _describe_row(row):
    sample = row['pairs'][0]
    return f"第 {row['frame']:g} 帧 左手{sample['left_region']}与右手{sample['right_region']}相交"


def draw_result(layout, context, prop):
    if _active_scan and prop and _active_scan._result_key == (context.scene.as_pointer(), prop.as_pointer()):
        checked, total = _active_scan._progress
        layout.progress(factor=checked / total if total else 0.0, type='BAR',
                        text=f'双手蒙皮 {checked}/{total}' if total else '正在读取手部蒙皮')
        layout.label(text='按 Esc 取消并返回原帧')
        return
    last = last_result(context, prop)
    if last:
        first = last['first_overlap']
        if first:
            layout.label(text=_describe_row(first), icon='ERROR')
            layout.label(text=f"上次检查共有 {len(last['intersection_frames'])} 个采样帧相交")
        else:
            layout.label(text=f"上次检查的 {last['checked_sample_count']} 个采样帧未发现双手相交",
                         icon='CHECKMARK')


class ACW_OT_check_hand_overlap(bpy.types.Operator):
    bl_idname = 'animation_curves.check_hand_overlap'
    bl_label = '检查双手蒙皮相交'
    bl_description = '逐帧检查左右手最终蒙皮的三角面，可按 Esc 取消，结束后恢复当前帧'
    half_frames: BoolProperty(name='包含半帧', default=True)

    def draw(self, context):
        self.layout.prop(self, 'half_frames')

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        global _last_result
        if _active_scan is not None:
            self.report({'WARNING'}, '双手蒙皮检查正在运行')
            return {'CANCELLED'}
        prop = getattr(context.scene, 'acw_contact_prop', None)
        if prop is None:
            self.report({'ERROR'}, '请先指定要检查的道具')
            return {'CANCELLED'}
        self._result_key = context.scene.as_pointer(), prop.as_pointer()
        _last_result = None
        if self.options.is_invoke and context.window and not bpy.app.background:
            return self._start_modal(context, prop)
        try:
            result = inspect(context, prop, half_frames=self.half_frames)
        except (ValueError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return self._finish(result)

    def _start_modal(self, context, prop):
        global _active_scan
        if context.screen.is_animation_playing:
            self.report({'WARNING'}, '请暂停播放后再检查双手蒙皮')
            return {'CANCELLED'}
        self._window = context.window
        self._scene = context.scene
        self._view_layer = context.view_layer
        self._workspace = context.workspace
        self._scan = _scan(context, prop, half_frames=self.half_frames)
        self._progress = 0, 0
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.01, window=self._window)
        wm.progress_begin(0, 1)
        _active_scan = self
        self._workspace.status_text_set('正在检查双手蒙皮 · 按 Esc 取消')
        self._redraw()
        wm.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _redraw(self):
        for area in self._window.screen.areas:
            if area.type in {'VIEW_3D', 'STATUSBAR'}:
                area.tag_redraw()

    def modal(self, context, event):
        if self._scan is None:
            return {'CANCELLED'}
        if event.type == 'ESC' and event.value == 'PRESS':
            self.cancel(context)
            self.report({'INFO'}, '已取消双手蒙皮检查并返回原帧')
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'RUNNING_MODAL'}
        if context.scene != self._scene or context.view_layer != self._view_layer:
            self.cancel(context)
            self.report({'WARNING'}, '场景或视图层已切换，双手蒙皮检查已取消')
            return {'CANCELLED'}
        try:
            checked, total = next(self._scan)
        except StopIteration as finished:
            self.cancel(context)
            return self._finish(finished.value)
        except Exception as error:
            self.cancel(context)
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self._progress = checked, total
        context.window_manager.progress_update(checked / total)
        self._workspace.status_text_set(f'正在检查双手蒙皮 {checked}/{total} · 按 Esc 取消')
        self._redraw()
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        global _active_scan
        if getattr(self, '_scan', None) is None:
            return
        scan = self._scan
        self._scan = None
        _active_scan = None
        try:
            scan.close()
        finally:
            wm = context.window_manager
            try:
                wm.event_timer_remove(self._timer)
            finally:
                self._timer = None
                wm.progress_end()
                self._workspace.status_text_set(None)
                self._redraw()

    def _finish(self, result):
        global _last_result
        _last_result = self._result_key, result
        if result['first_overlap']:
            self.report({'WARNING'}, _describe_row(result['first_overlap']))
        else:
            self.report({'INFO'}, f"已检查 {result['checked_sample_count']} 个采样帧，未发现双手相交")
        return {'FINISHED'}


CLASSES = (ACW_OT_check_hand_overlap,)

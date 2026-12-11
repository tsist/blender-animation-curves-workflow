# SPDX-License-Identifier: GPL-3.0-or-later
"""Editable hand-to-prop contact ranges, with cycle-free animation evaluation."""
import json
import math
from collections import defaultdict

import bpy
from bpy.props import (
    CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty,
    PointerProperty, StringProperty,
)
from mathutils import Matrix, Quaternion, Vector
import numpy as np

from . import fast_writeback as fw
from . import qp_solver as qp
from . import rig_adapter as ra

SIDES = (('L', '左手', ''), ('R', '右手', ''))
DRIVERS = (('PROP', '道具', ''), *SIDES)
IDENTITY = tuple(value for row in Matrix.Identity(4) for value in row)


class ContactError(ValueError):
    """A setup cannot produce the requested contact without changing unrelated animation."""


class ACW_PG_prop_contact_range(bpy.types.PropertyGroup):
    side: EnumProperty(items=SIDES)
    start: IntProperty(name='接住帧', default=1)
    end: IntProperty(name='松开帧', default=20)
    blend: IntProperty(name='接近与离开过渡', default=4, min=0, max=120)
    clearance: FloatProperty(name='抓放避让', default=.015, min=0., max=.10, subtype='DISTANCE')
    wrist_local: FloatVectorProperty(size=16, default=IDENTITY)
    fingers: StringProperty(default='{}')


class ACW_PG_prop_contact_driver(bpy.types.PropertyGroup):
    frame: IntProperty(name='切换帧', default=1)
    driver: EnumProperty(name='主导者', items=DRIVERS)


class ACW_PG_prop_contact_setup(bpy.types.PropertyGroup):
    rig: PointerProperty(type=bpy.types.Object, name='角色骨架')
    start: IntProperty(name='预览起始帧', default=1)
    end: IntProperty(name='预览结束帧', default=70)
    contacts: CollectionProperty(type=ACW_PG_prop_contact_range)
    drivers: CollectionProperty(type=ACW_PG_prop_contact_driver)
    source_rig: PointerProperty(type=bpy.types.Action)
    source_prop: PointerProperty(type=bpy.types.Action)
    source_rig_slot: StringProperty()
    source_prop_slot: StringProperty()
    source_rig_channels: StringProperty(default='{}')
    source_prop_channels: StringProperty(default='{}')
    bound_rig: PointerProperty(type=bpy.types.Object)
    preview_rig: PointerProperty(type=bpy.types.Action)
    preview_prop: PointerProperty(type=bpy.types.Action)
    preview_spec: StringProperty()
    preview_result: StringProperty()
    baked_rig: PointerProperty(type=bpy.types.Action)
    baked_prop: PointerProperty(type=bpy.types.Action)
    side: EnumProperty(name='手侧', items=SIDES)
    selected_driver: EnumProperty(name='主导者', items=DRIVERS)
    message: StringProperty()


def _matrix(items):
    return Matrix(tuple(tuple(items[i:i + 4]) for i in range(0, 16, 4)))


def _flat(matrix):
    return tuple(value for row in matrix for value in row)


def _rigid(matrix):
    return Matrix.LocRotScale(matrix.translation, matrix.to_quaternion(), None)


def hand_bone(rig, side, mapping=None):
    """Use the skin-driving palm when present, falling back to the mapped wrist."""
    role = f'hand.{side}'
    mapping = mapping or ra.detect_mapping(rig)
    for name in (f'形变-手掌.{side}', f'DEF-hand.{side}', f'手掌.{side}', mapping.role_to_bone.get(role)):
        if name and name in rig.pose.bones:
            return name
    raise ContactError(f'缺少{side}侧手腕映射')


def hand_matrix(rig_eval, name):
    return _rigid(rig_eval.matrix_world @ rig_eval.pose.bones[name].matrix)


def configure(prop, rig, start, end):
    if prop.type != 'MESH' or rig.type != 'ARMATURE' or start >= end:
        raise ContactError('需要场景网格道具、角色骨架和有效帧区间')
    setup = prop.acw_prop_contact
    if setup.rig and setup.rig != rig and (setup.contacts or setup.drivers or setup.preview_rig):
        raise ContactError('保留的交接属于已有骨架，请先还原、清空区间')
    setup.rig, setup.start, setup.end = rig, start, end
    return setup


def _capture(context, prop, side, finger_bones, wrist_world=None):
    rig = prop.acw_prop_contact.rig
    if rig is None or side not in ('L', 'R'):
        raise ContactError('请选择已校准的骨架和手侧')
    context.view_layer.update()
    graph = context.evaluated_depsgraph_get()
    wrist = wrist_world if wrist_world is not None else hand_matrix(rig.evaluated_get(graph), hand_bone(rig, side))
    prop_world = prop.evaluated_get(graph).matrix_world
    if abs(prop_world.determinant()) < 1e-9:
        raise ContactError('道具缩放为零，无法确定抓点')
    fingers = {name: list(rig.pose.bones[name].matrix_basis.to_quaternion()) for name in finger_bones}
    return _flat(prop_world.inverted() @ wrist), json.dumps(fingers, ensure_ascii=False)


def add_contact(context, prop, side, start, end, *, wrist_world=None, finger_bones=(), blend=4):
    """Capture a posed hand against the object's evaluated surface coordinate frame."""
    if start > end:
        raise ContactError('松开帧不能早于接住帧')
    local, fingers = _capture(context, prop, side, finger_bones, wrist_world)
    item = prop.acw_prop_contact.contacts.add()
    item.side, item.start, item.end, item.blend = side, start, end, blend
    item.wrist_local, item.fingers = local, fingers
    return item


def set_driver(prop, frame, driver):
    if not any(driver == name for name, _, _ in DRIVERS):
        raise ContactError('无效的主导者')
    items = prop.acw_prop_contact.drivers
    item = next((row for row in items if row.frame == frame), None)
    if item is None:
        item = items.add()
    item.frame, item.driver = frame, driver
    return item


def _current(owner):
    animation = owner.animation_data
    return (animation.action, animation.action_slot.identifier if animation.action_slot else '') if animation and animation.action else (None, '')


def _bind(owner, action, slot):
    if action is None and owner.animation_data is None:
        return
    animation = owner.animation_data_create()
    animation.action = action
    if action is not None:
        animation.action_slot = next((item for item in action.slots if item.identifier == slot), None)
        if animation.action_slot is None:
            raise ContactError(f'动作 {action.name} 的插槽已被移除')


def _check_owner(owner):
    animation = owner.animation_data
    if owner.library is not None or owner.override_library is not None:
        raise ContactError('请在角色和道具的本地工作副本中编辑交接')
    if animation and (animation.use_tweak_mode or
                      (animation.action and (animation.action_blend_type != 'REPLACE' or
                                             abs(animation.action_influence - 1) > 1e-5))):
        raise ContactError('请退出非线性动画调整模式，并使用全权重的替换动作')


def _assert_writable(owner, paths):
    animation = owner.animation_data
    if animation and any(driver.data_path in paths and not driver.mute for driver in animation.drivers):
        raise ContactError(f'{owner.name} 的目标通道由驱动控制，不能覆盖')


def _full_wrist_target(rig, rig_eval, mapping, side, name, goal):
    current = hand_matrix(rig_eval, name)
    role = f'hand.{side}'
    return goal @ current.inverted() @ ra.role_eval_world_matrix(rig_eval, mapping, role)


def move_wrists(context, rig, goals, *, mapping=None, wrist_bones=None,
                position_tolerance=.00015, rotation_tolerance=.002, max_passes=3, batch_fk=False):
    """Move mapped hands using active native arm IK, or solve the mapped FK arm chain."""
    if not goals:
        return set()
    mapping = mapping or ra.detect_mapping(rig)
    wrist_bones = wrist_bones or {side: hand_bone(rig, side, mapping) for side in goals}
    ik = {side: spec for side in goals if (spec := mapping.ik_specs.get(f'arm.{side}'))
          and ra.is_limb_ik_active(rig, spec)}
    fk = set(goals) - set(ik)
    written = set()
    for _ in range(max_passes):
        context.view_layer.update()
        graph = context.evaluated_depsgraph_get()
        evaluated = rig.evaluated_get(graph)
        pending = {side: goal for side, goal in goals.items()
                   if (hand_matrix(evaluated, wrist_bones[side]).translation-goal.translation).length > position_tolerance
                   or _angle(hand_matrix(evaluated, wrist_bones[side]), goal) > rotation_tolerance}
        if not pending:
            break
        for side in set(ik) & pending.keys():
            spec = ik[side]
            wrist = hand_matrix(evaluated, wrist_bones[side])
            control = hand_matrix(evaluated, spec.target_bone)
            desired = pending[side] @ wrist.inverted() @ control
            basis = fw._world_to_basis_matrix(rig, evaluated, spec.target_bone, desired, write_location=True)
            fw._apply_basis_to_bone(rig, evaluated, spec.target_bone, basis, write_location=True, use_fast=False)
            written.add(spec.target_bone)

        fk_pending = fk & pending.keys()
        if not fk_pending:
            continue
        context.view_layer.update()
        evaluated = rig.evaluated_get(context.evaluated_depsgraph_get())
        model, _ = ra.build_articulated_model(rig, mapping)
        root, root_rotation, pose = ra.extract_solver_state(rig, mapping, model)
        included = {f'{part}.{side}' for side in fk_pending for part in ('shoulder', 'upper_arm', 'forearm', 'hand')}
        frozen = np.ones(model.n_dofs, dtype=np.uint8)
        for role in included & model.bone_index.keys():
            index = model.bone_index[role]
            offset = model.dof_offset[index]
            frozen[offset:offset + model.dof_count[index]] = 0
        tasks = []
        for side in fk_pending:
            goal = _full_wrist_target(rig, evaluated, mapping, side, wrist_bones[side], pending[side])
            tasks.append(qp.SpatialTask(model.bone_index[f'hand.{side}'], qp.TASK_POS_L2_ANCHOR,
                                        target_pos=tuple(goal.translation), weight_pos=1e7))
        result = qp.solve_fullbody(model, root, root_rotation, pose, q_ref=pose, dof_frozen=frozen, tasks=tasks,
                                   config=qp.SolveConfig(max_iters=22, damping=.18))
        if not result.ok:
            raise ContactError('手臂未能解算到交接目标')
        fw.apply_solved_pose(rig, mapping, model, result.world_pos, result.world_quat, exact=not batch_fk,
                             use_fast=False, sync_ik=False, skip_roles=set(model.bone_names) - included)
        written.update(mapping.role_to_bone[role] for role in included if role in mapping.role_to_bone)
        context.view_layer.update()
        evaluated = rig.evaluated_get(context.evaluated_depsgraph_get())
        for side in fk_pending:
            goal = _full_wrist_target(rig, evaluated, mapping, side, wrist_bones[side], pending[side])
            name = mapping.role_to_bone[f'hand.{side}']
            basis = fw._world_to_basis_matrix(rig, evaluated, name, goal, write_location=False)
            fw._apply_basis_to_bone(rig, evaluated, name, basis, write_location=False, use_fast=False)
    context.view_layer.update()
    return written


def _angle(left, right):
    angle = left.to_quaternion().rotation_difference(right.to_quaternion()).angle
    return min(angle, 2 * math.pi - angle)


def _rotation_attr(owner):
    return {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}.get(
        owner.rotation_mode, 'rotation_euler')


def _controls(owner, bone_names=()):
    bones = [owner.pose.bones[name] for name in sorted(bone_names)] if owner.type == 'ARMATURE' else [owner]
    for b in bones:
        for attr in ('location', _rotation_attr(b)):
            yield b.path_from_id(attr), b, attr


def _channels(controls):
    return {path: tuple(getattr(owner, attr)) for path, owner, attr in controls}


def _restore_channels(controls, saved):
    for path, owner, attr in controls:
        value = saved[path]
        if tuple(getattr(owner, attr)) != value:
            setattr(owner, attr, value)


def _weight(frame, start, end, blend):
    distance = max(start-frame, frame-end, 0)
    if not distance:
        return 1.0
    t = max(0, 1-distance/(blend+1)) if blend else 0.0
    return t*t*(3-2*t)


def _transition_offset(prop, target_prop, wrist, row, frame):
    """Give fingers room to open or close while the hand crosses the grip boundary."""
    distance = max(row.start-frame, frame-row.end, 0)
    if not distance or not row.clearance or distance > row.blend:
        return wrist.translation
    local = target_prop.inverted() @ wrist.translation
    hit, point, _, _ = prop.closest_point_on_mesh(local)
    direction = target_prop.to_3x3() @ (local-point) if hit else wrist.translation-target_prop.translation
    if direction.length < 1e-5:
        return wrist.translation
    travel = row.clearance * math.sin(math.pi*distance/(row.blend+1))
    return wrist.translation + direction.normalized()*travel


def _wrist_transition_frame(row, frame):
    if row.start <= frame <= row.end or row.blend < 3 or row.fingers == '{}':
        return frame
    duration = row.blend + 1
    lead = min(1.5, row.blend * .25)
    if frame < row.start:
        return row.start - (row.start-frame)*duration/(duration-lead)
    elapsed = frame - row.end
    return row.end + max(0., (elapsed-lead)*duration/(duration-lead))


def _transition_samples(contacts, first, last):
    frames = set(range(first,last+1))
    for row in contacts:
        frames.update(frame + .5 for frame in range(row.start-row.blend-1,row.start)
                      if first < frame + .5 < last)
        frames.update(frame + .5 for frame in range(row.end,row.end+row.blend+1)
                      if first < frame + .5 < last)
    return sorted(frames)


def _contacts_by_side(setup, rig):
    result = defaultdict(list)
    for row in setup.contacts:
        if row.start < setup.start or row.end > setup.end or row.start > row.end:
            raise ContactError('接住和松开必须在预览帧区间内')
        fingers = json.loads(row.fingers)
        if any(name not in rig.pose.bones for name in fingers):
            raise ContactError('记录的手指控制骨已重命名或删除，请重新记录握姿')
        result[row.side].append(row)
    for side, rows in result.items():
        rows.sort(key=lambda row: row.start)
        if any(left.end >= right.start for left, right in zip(rows, rows[1:])):
            raise ContactError(f'{side}侧两段接触发生重叠')
    return result


def _preview_spec(setup):
    return json.dumps({
        'interval': (setup.start,setup.end),
        'contacts': [(row.side,row.start,row.end,row.blend,row.clearance,tuple(row.wrist_local),row.fingers)
                     for row in setup.contacts],
        'drivers': [(row.frame,row.driver) for row in setup.drivers],
    },ensure_ascii=False,separators=(',',':'))


def _driver_events(setup, contacts):
    changes = {}
    previous = 'PROP'
    previous_frame = setup.start
    for row in sorted(setup.drivers, key=lambda row: row.frame):
        if row.frame in changes or not setup.start <= row.frame <= setup.end:
            raise ContactError('同一帧只能切换一次，切换帧须在预览区间内')
        for side in {previous, row.driver} - {'PROP'}:
            if not any(link.start <= row.frame <= link.end for link in contacts[side]):
                raise ContactError(f'第 {row.frame} 帧切换时，{side}侧手必须仍处于接触区间')
        if previous != 'PROP' and not any(link.start <= previous_frame and row.frame <= link.end for link in contacts[previous]):
            raise ContactError('主手放开前须先把主导权交给另一只手或道具')
        changes[row.frame], previous = row.driver, row.driver
        previous_frame = row.frame
    if previous != 'PROP' and not any(link.start <= previous_frame and setup.end <= link.end for link in contacts[previous]):
        raise ContactError('最后一次松手前须把主导权交还道具')
    return changes


def _planned_bones(rig, mapping, contacts):
    names = set()
    for side, rows in contacts.items():
        names.update(mapping.role_to_bone[role] for part in ('shoulder', 'upper_arm', 'forearm', 'hand')
                     if (role := f'{part}.{side}') in mapping.role_to_bone)
        spec = mapping.ik_specs.get(f'arm.{side}')
        if spec:
            names.update(name for name in (spec.target_bone, spec.twist_bone) if name in rig.pose.bones)
        for row in rows:
            names.update(json.loads(row.fingers))
    return names


def _prepare(owner, source, values, first, last, label):
    """Copy the source Action and write the sampled channels without touching source curves."""
    action = source[0].copy() if source[0] else bpy.data.actions.new(label)
    action.use_fake_user = False
    action.name = label
    try:
        slot = (next(s for s in action.slots if s.identifier == source[1]) if source[0]
                else action.slots.new(id_type='OBJECT', name=owner.name))
        if len(action.layers) > 1 or (action.layers and len(action.layers[0].strips) > 1):
            raise ContactError('当前只支持原生单层动作作为交接来源')
        layer = action.layers[0] if action.layers else action.layers.new('Animation')
        strip = layer.strips[0] if layer.strips else layer.strips.new(type='KEYFRAME')
        bag = strip.channelbag(slot, ensure=True)
        _assert_writable(owner, values)
        for path, samples in values.items():
            for index in range(len(samples[0][1])):
                curve = bag.fcurves.find(path, index=index) or bag.fcurves.new(path, index=index)
                if curve.lock or curve.mute or curve.modifiers or curve.sampled_points:
                    raise ContactError(f'不能覆盖锁定、静音或有修改器的曲线 {path}')
                for point in reversed(curve.keyframe_points):
                    if first <= point.co.x <= last:
                        curve.keyframe_points.remove(point, fast=True)
                for frame, value in samples:
                    point = curve.keyframe_points.insert(frame, value[index], options={'FAST'})
                    point.interpolation = 'LINEAR'
                curve.update()
        return action, slot.identifier
    except Exception:
        bpy.data.actions.remove(action)
        raise


def _put(samples, frame, channels):
    for path, values in channels.items():
        track = samples[path]
        if path.endswith('rotation_quaternion') and track and sum(a*b for a, b in zip(track[-1][1], values)) < 0:
            values = tuple(-number for number in values)
        track.append((frame, values))


def _apply_grips(rig, finger_goals):
    for row, weight in finger_goals:
        for name, values in json.loads(row.fingers).items():
            pb = rig.pose.bones[name]
            location, rotation, scale = pb.matrix_basis.decompose()
            pb.matrix_basis = Matrix.LocRotScale(location, rotation.slerp(Quaternion(values), weight), scale)


def _repair_transition(context, rig, prop, row):
    """Remove part-way finger collisions while preserving the authored opening direction."""
    from . import finger_pose as fp
    recorded = set(json.loads(row.fingers))
    if not recorded:
        return
    try:
        hand = fp.resolve_hand(rig, row.side)
    except ValueError:
        return
    graph = context.evaluated_depsgraph_get()
    target = fp.Surface(prop, graph)
    if not target.closed:
        return
    for digit, chain in hand.digits.items():
        if not set(chain.controls).issubset(recorded):
            continue
        for _ in range(2):
            evaluated = rig.evaluated_get(graph)
            _, _, _, _, _, inward = fp._basis(hand, evaluated)
            skin = fp._mesh_regions(hand, context, graph)
            points = [Vector(p) for p in skin.get(digit, ())]
            scored = [(target.signed(p, -inward)[0], p) for p in points]
            if not scored or min(scored, key=lambda row: row[0])[0] > -.001:
                break
            solver = fp._DigitSolve(hand, digit, graph, skin, inward, True, chain.palm_control in recorded)
            if any(b.name not in recorded for b in solver.bones):
                break
            matrices = [fp._bone_world(evaluated, bone.name) for bone in solver.bones]
            tip = evaluated.matrix_world @ evaluated.pose.bones[chain.deform[-1]].tail
            segments = [a.translation.lerp(b, .5) for a, b in
                        zip(matrices, [matrix.translation for matrix in matrices[1:]] + [tip])]
            selected = []
            for distance, point in sorted(scored, key=lambda row: row[0]):
                if distance > -.0005 or len(selected) >= 10:
                    break
                if any((point-existing).length_squared < .003**2 for existing in selected):
                    continue
                selected.append(point)
                closest = min(range(len(matrices)), key=lambda i: (point-segments[i]).length_squared)
                solver.skin[closest].append(matrices[closest].inverted_safe() @ point)
            style = tuple(solver.initial[j, axis]*math.copysign(1., direction)
                          for j, (axis, direction) in enumerate(solver.flex))
            candidate, _ = solver.solve(None, target, inward, style, refine=True, iterations=14)
            originals = {bone.name: bone.matrix_basis.copy() for bone in solver.bones}
            solver.apply(candidate, 1.)
            context.view_layer.update()
            graph = context.evaluated_depsgraph_get()
            after = fp._mesh_regions(hand, context, graph).get(digit, ())
            before = min(row[0] for row in scored)
            remaining = min((target.signed(Vector(point), -inward)[0] for point in after), default=before)
            if remaining <= before + .0002:
                for bone in solver.bones:
                    bone.matrix_basis = originals[bone.name]
                context.view_layer.update()
                graph = context.evaluated_depsgraph_get()
                break

    _clear_transition_wrist(context, hand, target)


def _clear_transition_wrist(context, hand, surface):
    """If opening a digit alone cannot clear the mesh, shift only that hand."""
    from . import finger_pose as fp
    rig, side = hand.rig, hand.side
    graph = context.evaluated_depsgraph_get()
    evaluated = rig.evaluated_get(graph)
    name = hand_bone(rig, side, hand.body)
    wrist = hand_matrix(evaluated, name)
    inward = fp._basis(hand, evaluated)[-1]

    def distances(graph):
        skin = fp._mesh_regions(hand, context, graph)
        return [(*surface.signed(point, -inward)[:2], point)
                for region in (*fp.DIGITS, 'palm')
                for point in map(Vector, skin.get(region, ()))]

    scored = distances(graph)
    before = min((row[0] for row in scored), default=0.)
    if before > -.0018:
        return
    closest = []
    for dist, normal, point in sorted(scored, key=lambda row: row[0]):
        if dist > .035 or len(closest) >= 45:
            break
        if all((point-other).length_squared > .004**2 for _, _, other in closest):
            closest.append((dist, normal, point))
    outward = -inward.normalized()
    directions = [outward, *(Vector(row) for row in ((1,0,0),(-1,0,0),(0,1,0),(0,-1,0),(0,0,1),(0,0,-1)))]
    for dist, normal, _ in closest:
        if dist >= -.001:
            break
        if all(normal.dot(direction) < .9 for direction in directions):
            directions.append(normal)

    best_cost, best = -before, None
    for direction in directions:
        for length in (.003,.007,.013,.021,.034):
            offset = length*direction
            deepest = min(surface.signed(point+offset, -inward)[0] for _, _, point in closest)
            cost = max(-deepest,0.) + length*.25
            if cost < best_cost:
                best_cost, best = cost, offset
    if best is None:
        return
    mapping = hand.body
    roles = ('shoulder', 'upper_arm', 'forearm', 'hand')
    bones = {mapping.role_to_bone[f'{part}.{side}'] for part in roles if f'{part}.{side}' in mapping.role_to_bone}
    spec = mapping.ik_specs.get(f'arm.{side}')
    if spec:
        bones.add(spec.target_bone)
    controls = list(_controls(rig, bones))
    originals = _channels(controls)
    wrist.translation += best
    move_wrists(context, rig, {side: wrist}, mapping=mapping, wrist_bones={side: name},
                position_tolerance=.0005, max_passes=2)
    graph = context.evaluated_depsgraph_get()
    after = min((row[0] for row in distances(graph)), default=before)
    if after <= before+.00025:
        _restore_channels(controls, originals)
        context.view_layer.update()


def rebuild(context, prop):
    """Evaluate both hands and prop on source animation, then commit matched preview Actions."""
    setup = prop.acw_prop_contact
    rig = setup.rig
    if rig is None or setup.start >= setup.end or setup.end-setup.start > 2000 or not setup.contacts:
        raise ContactError('请选择骨架、有效帧区间并记录至少一段接触')
    if rig.name not in context.view_layer.objects or prop.name not in context.view_layer.objects:
        raise ContactError('角色和道具必须在当前视图层中')
    if setup.bound_rig and setup.bound_rig != rig:
        raise ContactError('该道具的交接预览使用原角色骨架，请恢复原骨架选择')
    for owner in (prop, rig):
        _check_owner(owner)
    if prop.parent == rig or any(not c.mute and c.influence > 0 for c in prop.constraints):
        raise ContactError('请使用未附着到骨架且没有活动约束的道具')
    contacts = _contacts_by_side(setup, rig)
    changes = _driver_events(setup, contacts)
    mapping = ra.detect_mapping(rig)
    names = {side: hand_bone(rig, side, mapping) for side, rows in contacts.items() if rows}
    rig_channels = list(_controls(rig, _planned_bones(rig, mapping, contacts)))
    prop_channels = list(_controls(prop))
    previous_rig, previous_prop = _current(rig), _current(prop)
    managed_rig = previous_rig[0] and previous_rig[0] in (setup.preview_rig, setup.baked_rig)
    managed_prop = previous_prop[0] and previous_prop[0] in (setup.preview_prop, setup.baked_prop)
    source_rig = (setup.source_rig, setup.source_rig_slot) if managed_rig else previous_rig
    source_prop = (setup.source_prop, setup.source_prop_slot) if managed_prop else previous_prop
    previous_channels = _channels(rig_channels), _channels(prop_channels)
    baseline_rig = {**previous_channels[0], **(json.loads(setup.source_rig_channels) if managed_rig else {})}
    baseline_prop = {**previous_channels[1], **(json.loads(setup.source_prop_channels) if managed_prop else {})}
    scene = context.scene
    position = scene.frame_current, scene.frame_subframe
    first = min([setup.start, *(r.start - r.blend for r in setup.contacts)]) - 1
    last = max([setup.end, *(r.end + r.blend for r in setup.contacts)]) + 1
    rig_samples, prop_samples = defaultdict(list), defaultdict(list)
    changed_rig_paths, changed_prop_paths = set(), set()
    created = []
    switch_results, rows = [], []
    try:
        _bind(rig, *source_rig)
        _bind(prop, *source_prop)
        _restore_channels(rig_channels, baseline_rig)
        _restore_channels(prop_channels, baseline_prop)
        scene.frame_set(first)
        context.view_layer.update()
        driver, alignment = 'PROP', Matrix.Identity(4)
        for frame in _transition_samples(setup.contacts, first, last):
            scene.frame_set(math.floor(frame),subframe=frame%1)
            context.view_layer.update()
            source_values = _channels(rig_channels), _channels(prop_channels)
            graph = context.evaluated_depsgraph_get()
            evaluated_rig = rig.evaluated_get(graph)
            transforms = {'PROP': prop.evaluated_get(graph).matrix_world.copy()}
            transforms.update({side: hand_matrix(evaluated_rig, name) for side, name in names.items()})
            target_prop = transforms[driver] @ alignment
            if frame in changes:
                incoming = changes[frame]
                next_alignment = transforms[incoming].inverted() @ target_prop
                inherited = transforms[incoming] @ next_alignment
                switch_results.append({'frame': frame, 'from': driver, 'to': incoming,
                                       'position_mm': (inherited.translation-target_prop.translation).length*1000,
                                       'rotation_deg': math.degrees(_angle(inherited, target_prop))})
                alignment, driver = next_alignment, incoming
            if frame in (first, last):
                target_prop = transforms['PROP']
            prop.matrix_world = target_prop
            context.view_layer.update()
            targets, full, finger_goals = {}, {}, []
            for side, links in contacts.items():
                candidates = [(_weight(frame, row.start, row.end, row.blend), row) for row in links]
                weight, row = max(candidates, key=lambda item: item[0], default=(0, None))
                if weight <= 0:
                    continue
                goal = _rigid(target_prop @ _matrix(row.wrist_local))
                wrist_frame = _wrist_transition_frame(row, frame)
                wrist_weight = _weight(wrist_frame, row.start, row.end, row.blend)
                blended = _rigid(transforms[side].lerp(goal, wrist_weight))
                blended.translation += _transition_offset(prop, target_prop, goal, row, wrist_frame)-goal.translation
                targets[side] = blended
                finger_goals.append((row, weight))
                if weight == 1:
                    full[side] = goal
            move_wrists(context, rig, targets, mapping=mapping, wrist_bones=names)
            _apply_grips(rig, finger_goals)
            context.view_layer.update()
            for row, weight in finger_goals:
                if 0 < weight < 1:
                    _repair_transition(context, rig, prop, row)
            context.view_layer.update()
            evaluated = rig.evaluated_get(context.evaluated_depsgraph_get())
            for side, target in full.items():
                achieved = hand_matrix(evaluated, names[side])
                rows.append({'frame': frame, 'hand': side, 'position_mm': (achieved.translation-target.translation).length*1000,
                             'rotation_deg': math.degrees(_angle(achieved, target))})
            values = _channels(rig_channels), _channels(prop_channels)
            for source, changed, samples, result in zip(source_values, (changed_rig_paths, changed_prop_paths),
                                                        (rig_samples, prop_samples), values):
                changed.update(path for path, v in result.items()
                               if any(abs(x-y) > 1e-8 for x, y in zip(v, source[path])))
                _put(samples, frame, result)
            _restore_channels(rig_channels, source_values[0])
            _restore_channels(prop_channels, source_values[1])
        new_rig = _prepare(rig, source_rig, {p: rig_samples[p] for p in sorted(changed_rig_paths)},
                           first, last, 'AutoPose 手部交接')
        created.append(new_rig[0])
        new_prop = _prepare(prop, source_prop, {p: prop_samples[p] for p in sorted(changed_prop_paths)},
                            first, last, 'AutoPose 道具交接')
        created.append(new_prop[0])
        _bind(rig, *new_rig)
        _bind(prop, *new_prop)
        setup.source_rig, setup.source_rig_slot = source_rig
        setup.source_prop, setup.source_prop_slot = source_prop
        setup.source_rig_channels = json.dumps(baseline_rig, ensure_ascii=False)
        setup.source_prop_channels = json.dumps(baseline_prop, ensure_ascii=False)
        setup.bound_rig = rig
        old_preview = setup.preview_rig, setup.preview_prop
        setup.preview_rig, setup.preview_prop = new_rig[0], new_prop[0]
        for action in old_preview:
            if action and not action.users:
                bpy.data.actions.remove(action)
    except Exception:
        _restore_channels(rig_channels, previous_channels[0])
        _restore_channels(prop_channels, previous_channels[1])
        _bind(rig, *previous_rig)
        _bind(prop, *previous_prop)
        for action in created:
            if not action.users:
                bpy.data.actions.remove(action)
        raise
    finally:
        scene.frame_set(position[0], subframe=position[1])
        context.view_layer.update()
    worst_position = max((row['position_mm'] for row in rows), default=0.0)
    worst_rotation = max((row['rotation_deg'] for row in rows), default=0.0)
    setup.message = f'预览已更新。腕位最大偏差 {worst_position:.2f} 毫米，朝向 {worst_rotation:.2f}°'
    result = {'contacts': rows, 'switches': switch_results, 'max_wrist_error_mm': worst_position,
              'max_wrist_error_deg': worst_rotation, 'frame_range': (first, last)}
    setup.preview_spec = _preview_spec(setup)
    setup.preview_result = json.dumps(result,ensure_ascii=False,separators=(',',':'))
    return result


def restore_source(context, prop):
    setup = prop.acw_prop_contact
    for owner, preview, baked, source, slot, channels in (
        (setup.bound_rig, setup.preview_rig, setup.baked_rig, setup.source_rig, setup.source_rig_slot, setup.source_rig_channels),
        (prop, setup.preview_prop, setup.baked_prop, setup.source_prop, setup.source_prop_slot, setup.source_prop_channels),
    ):
        if owner and _current(owner)[0] and _current(owner)[0] in (preview,baked):
            _bind(owner, source, slot)
            for path, value in json.loads(channels).items():
                parent, _, attr = path.rpartition('.')
                target = owner.path_resolve(parent, False) if parent else owner
                setattr(target, attr, value)
    scene = context.scene
    scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
    setup.message = '已恢复源动作。可继续编辑，再重新计算交接。'


def bake(context, prop, *, activate=True):
    """Snapshot dedicated Actions with no AutoPose dependency; keep the editable setup."""
    setup = prop.acw_prop_contact
    if (setup.rig and setup.rig == setup.bound_rig and setup.preview_rig and setup.preview_prop
            and _current(setup.rig)[0] == setup.preview_rig and _current(prop)[0] == setup.preview_prop
            and setup.preview_result and setup.preview_spec == _preview_spec(setup)):
        result = json.loads(setup.preview_result)
    else:
        result = rebuild(context, prop)
    owners = (setup.rig, prop)
    states = [_current(owner) for owner in owners]
    baked = []
    try:
        for owner, (source, _), label in zip(owners, states, ('角色交接', '道具交接')):
            action = source.copy()
            action.name = f'{owner.name} · {label}关键帧'
            baked.append(action)
        if activate:
            for owner, (_, slot), action in zip(owners, states, baked):
                _bind(owner, action, slot)
    except Exception:
        for owner, source in zip(owners, states):
            _bind(owner, *source)
        for action in baked:
            bpy.data.actions.remove(action)
        raise
    for action in baked:
        action.use_fake_user = True
    if activate:
        setup.baked_rig, setup.baked_prop = baked
        scene = context.scene
        scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
        setup.message = '已切换到普通关键帧。编辑接触后可重新计算，源动作仍保留。'
    else:
        setup.message = '已另存普通关键帧动作。当前继续预览可编辑接触。'
    return {**result, 'baked_actions': [action.name for action in baked]}


def _chosen(context):
    obj = context.scene.acw_contact_prop
    if obj is None or obj.type != 'MESH':
        raise ContactError('请选择道具网格')
    return obj


def _finger_bones(rig, side):
    from .finger_pose import resolve_hand
    hand = resolve_hand(rig, side)
    digits = hand.digits.values() if isinstance(hand.digits, dict) else hand.digits
    return tuple(dict.fromkeys(name for digit in digits for name in (*digit.controls, digit.palm_control) if name))


class ACW_OT_prop_contact_edit(bpy.types.Operator):
    bl_idname = 'animation_curves.prop_contact_edit'
    bl_label = '编辑手和道具的接触'
    bl_options = {'UNDO'}

    command: EnumProperty(items=[
        ('ADD', '记录当前握姿', ''), ('UPDATE', '更新抓点和手形', ''),
        ('REMOVE', '删除这段接触', ''), ('DRIVER', '本帧设置主导者', ''),
        ('REMOVE_DRIVER', '删除这次切换', ''),
        ('PREVIEW', '重算交接预览', ''), ('BAKE', '烘焙为普通关键帧', ''),
        ('SOURCE', '恢复源动作', ''),
    ])
    index: IntProperty(default=0)

    def execute(self, context):
        try:
            obj = _chosen(context)
            setup = obj.acw_prop_contact
            if setup.rig is None or setup.rig.type != 'ARMATURE':
                raise ContactError('请选择角色骨架')
            frame = context.scene.frame_current
            if self.command == 'ADD':
                add_contact(context, obj, setup.side, frame, min(setup.end, frame + 12),
                            finger_bones=_finger_bones(setup.rig, setup.side))
            elif self.command == 'UPDATE':
                row = setup.contacts[self.index]
                row.wrist_local, row.fingers = _capture(context, obj, row.side, _finger_bones(setup.rig, row.side))
            elif self.command == 'REMOVE':
                setup.contacts.remove(self.index)
            elif self.command == 'DRIVER':
                set_driver(obj, frame, setup.selected_driver)
            elif self.command == 'REMOVE_DRIVER':
                setup.drivers.remove(self.index)
            elif self.command == 'PREVIEW':
                rebuild(context, obj)
                self.report({'INFO'}, setup.message)
            elif self.command == 'BAKE':
                result = bake(context, obj)
                self.report({'INFO'}, '生成 ' + '、'.join(result['baked_actions']))
            else:
                restore_source(context, obj)
            return {'FINISHED'}
        except (ContactError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def draw(layout, context):
    box = layout.box()
    box.label(text='持物与换手', icon='CONSTRAINT_BONE')
    box.prop(context.scene, 'acw_contact_prop', text='道具')
    prop = context.scene.acw_contact_prop
    if prop is None:
        return
    setup = prop.acw_prop_contact
    box.prop(setup, 'rig')
    row = box.row(align=True)
    row.prop(setup, 'start', text='预览从')
    row.prop(setup, 'end', text='到')
    row = box.row(align=True)
    row.prop(setup, 'side', text='')
    row.operator(ACW_OT_prop_contact_edit.bl_idname, text='记录本帧握姿', icon='ADD').command = 'ADD'
    for index, contact in enumerate(setup.contacts):
        inner = box.box()
        row = inner.row(align=True)
        row.label(text='左手' if contact.side == 'L' else '右手')
        row.prop(contact, 'start', text='接住')
        row.prop(contact, 'end', text='松开')
        op = row.operator(ACW_OT_prop_contact_edit.bl_idname, text='', icon='X')
        op.command, op.index = 'REMOVE', index
        row = inner.row(align=True)
        row.prop(contact, 'blend', text='过渡帧')
        row.prop(contact, 'clearance')
        op = row.operator(ACW_OT_prop_contact_edit.bl_idname, text='用本帧更新握姿')
        op.command, op.index = 'UPDATE', index
    row = box.row(align=True)
    row.prop(setup, 'selected_driver', text='')
    row.operator(ACW_OT_prop_contact_edit.bl_idname, text='本帧设为主导', icon='ADD').command = 'DRIVER'
    for index, marker in enumerate(setup.drivers):
        row = box.row(align=True)
        row.prop(marker, 'frame')
        row.prop(marker, 'driver', text='')
        op = row.operator(ACW_OT_prop_contact_edit.bl_idname, text='', icon='X')
        op.command, op.index = 'REMOVE_DRIVER', index
    row = box.row(align=True)
    row.operator(ACW_OT_prop_contact_edit.bl_idname, text='重算预览').command = 'PREVIEW'
    row.operator(ACW_OT_prop_contact_edit.bl_idname, text='烘焙关键帧').command = 'BAKE'
    from . import hand_overlap
    box.operator(hand_overlap.ACW_OT_check_hand_overlap.bl_idname)
    hand_overlap.draw_result(box, context, prop)
    box.operator(ACW_OT_prop_contact_edit.bl_idname, text='恢复源动作').command = 'SOURCE'
    if setup.message:
        box.label(text=setup.message)


CLASSES = (ACW_PG_prop_contact_range, ACW_PG_prop_contact_driver, ACW_PG_prop_contact_setup, ACW_OT_prop_contact_edit)
_REGISTERED = []


def register():
    if _REGISTERED:
        return
    try:
        for cls in CLASSES:
            bpy.utils.register_class(cls)
            _REGISTERED.append((cls, None))
        prop_definitions = (
            (bpy.types.Object, 'acw_prop_contact', PointerProperty(type=ACW_PG_prop_contact_setup)),
            (bpy.types.Scene, 'acw_contact_prop',
             PointerProperty(type=bpy.types.Object, poll=lambda self, obj: obj.type == 'MESH')),
        )
        for owner, attr, definition in prop_definitions:
            if hasattr(owner, attr):
                raise RuntimeError(f'{owner.__name__}.{attr} 已被注册')
            setattr(owner, attr, definition)
            _REGISTERED.append((owner, attr))
    except Exception:
        unregister()
        raise


def unregister():
    while _REGISTERED:
        owner, attr = _REGISTERED[-1]
        if attr is None:
            bpy.utils.unregister_class(owner)
        else:
            delattr(owner, attr)
        _REGISTERED.pop()

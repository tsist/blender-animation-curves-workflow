# SPDX-License-Identifier: GPL-3.0-or-later
"""Universal three-mode analytical reverse-foot contact and keyframe foot-planting engine.

Supports:
  - Auto-detection of Heel, Ball, ToeTip local anchor offsets and floor Z from bound meshes
    (with geometric bone fallback when no mesh is attached).
  - Three contact modes:
      FLAT       : Lock heel and ball/toe flat to floor_z
      TOE_ROLL   : Lock ball/toe to floor_z while letting heel lift & pivot naturally
      HEEL_PIVOT : Lock heel to floor_z while letting forefoot pitch naturally
  - Keyframe interval anti-slip planting (plant_feet_interval) supporting existing Actions,
    Bezier/Linear curves, smooth ease-in/out transitions, FK/IK sync, and <= 1 mm verification.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Dict, List, Optional, Sequence, Tuple

import bpy
from mathutils import Matrix, Quaternion, Vector
import numpy as np

from . import fast_writeback as fw
from . import qp_solver as qp
from . import self_collision as sc
from .rig_adapter import RigMapping, build_articulated_model, detect_mapping, extract_solver_state

FOOT_MODE_NONE = "NONE"
FOOT_MODE_FLAT = "FLAT"
FOOT_MODE_TOE_ROLL = "TOE_ROLL"
FOOT_MODE_HEEL_PIVOT = "HEEL_PIVOT"
VALID_FOOT_MODES = (FOOT_MODE_NONE, FOOT_MODE_FLAT, FOOT_MODE_TOE_ROLL, FOOT_MODE_HEEL_PIVOT)


@dataclass
class FootAnchors:
    """Local-space contact offsets on foot/toe bones for one side ('L' or 'R')."""
    side: str
    foot_bone_idx: int
    toe_bone_idx: int                 # -1 if rig has no separate toe bone
    heel_local: Tuple[float, float, float]  # local to foot_bone
    ball_local: Tuple[float, float, float]  # local to foot_bone
    toe_local: Tuple[float, float, float]   # local to toe_bone (or foot_bone if toe_bone_idx < 0)
    floor_z_detected: float
    from_mesh: bool


def _bound_meshes(rig: bpy.types.Object) -> List[bpy.types.Object]:
    out = []
    for obj in bpy.context.view_layer.objects:
        if obj.type != "MESH" or obj.hide_viewport:
            continue
        if obj.parent == rig:
            out.append(obj)
            continue
        if any(m.type == "ARMATURE" and m.object == rig for m in obj.modifiers):
            out.append(obj)
    return out


def _foot_vertex_groups(rig: bpy.types.Object, mapping: RigMapping, side: str) -> set:
    names = set()
    foot_role = f"foot.{side}"
    toe_role = f"toe.{side}"
    for bname, role in mapping.deform_to_role.items():
        if role in (foot_role, toe_role):
            names.add(bname)
    for role in (foot_role, toe_role):
        b = mapping.role_to_bone.get(role)
        if b:
            names.add(b)
    return names


def detect_foot_anchors(
    rig: bpy.types.Object,
    mapping: RigMapping,
    model: qp.ArticulatedModel,
    *,
    depsgraph=None,
) -> Dict[str, FootAnchors]:
    """Detect local Heel, Ball, and ToeTip contact points for L/R feet."""
    dg = depsgraph or bpy.context.evaluated_depsgraph_get()
    rig_eval = rig.evaluated_get(dg)
    W_rig = rig_eval.matrix_world
    meshes = _bound_meshes(rig)
    front = Vector(mapping.front_axis_world).normalized()
    anchors: Dict[str, FootAnchors] = {}

    # Bulk-cache evaluated mesh vertex world positions ONCE (skip bone widget meshes with 0 vertex groups!)
    mesh_cache = []
    for mesh_obj in meshes:
        if len(mesh_obj.vertex_groups) == 0:
            continue
        m_eval = mesh_obj.evaluated_get(dg)
        me = m_eval.data
        nv = len(me.vertices)
        if nv == 0:
            continue
        co_flat = np.empty(nv * 3, dtype=np.float32)
        me.vertices.foreach_get("co", co_flat)
        co = co_flat.reshape(nv, 3).astype(np.float64)
        mw_m = m_eval.matrix_world
        R_m = np.array(mw_m.to_3x3(), dtype=np.float64)
        t_m = np.array(mw_m.translation, dtype=np.float64)
        wco = co @ R_m.T + t_m[None, :]
        mesh_cache.append((mesh_obj, me, wco))

    for side in ("L", "R"):
        f_role = f"foot.{side}"
        t_role = f"toe.{side}"
        if f_role not in model.bone_index:
            continue
        f_idx = model.bone_index[f_role]
        t_idx = model.bone_index.get(t_role, -1)
        f_bname = mapping.role_to_bone[f_role]
        t_bname = mapping.role_to_bone.get(t_role)

        pb_f = rig_eval.pose.bones[f_bname]
        mw_f = W_rig @ pb_f.matrix
        mw_f_inv = mw_f.inverted()
        mw_t_inv = (W_rig @ rig_eval.pose.bones[t_bname].matrix).inverted() if (t_bname and t_bname in rig_eval.pose.bones) else mw_f_inv
        head_f_w = np.array(mw_f.translation, dtype=np.float64)
        search_r = max(0.35, 0.25 * mapping.height_m)

        # Try mesh vertex sampling first (spatial pre-filter cuts 54K verts down to ~1K foot verts!)
        vg_names = _foot_vertex_groups(rig, mapping, side)
        sole_pts_w: List[Vector] = []
        for mesh_obj, me, wco in mesh_cache:
            vg_ids = {mesh_obj.vertex_groups[n].index for n in vg_names if n in mesh_obj.vertex_groups}
            if not vg_ids:
                continue
            diff = wco - head_f_w[None, :]
            near_idx = np.flatnonzero((diff[:, 0] ** 2 + diff[:, 1] ** 2 + diff[:, 2] ** 2) <= (search_r * search_r))
            if near_idx.size == 0:
                continue
            cand_pts: List[Vector] = []
            verts = me.vertices
            for vi in near_idx.tolist():
                v = verts[vi]
                wsum = sum(g.weight for g in v.groups if g.group in vg_ids)
                if wsum >= 0.35:
                    p = wco[vi]
                    cand_pts.append(Vector((float(p[0]), float(p[1]), float(p[2]))))
            if cand_pts:
                min_z = min(p.z for p in cand_pts)
                sole_pts_w.extend(p for p in cand_pts if p.z <= min_z + 0.025)

        used_mesh = False
        if len(sole_pts_w) >= 3:
            min_z = min(p.z for p in sole_pts_w)
            proj = [(p.dot(front), p) for p in sole_pts_w]
            proj.sort(key=lambda item: item[0])
            # Rearmost 15% = heel, frontmost 15% = toe tip, ~65% along foot = ball
            n = len(proj)
            k = max(1, n // 7)
            heel_w = sum((p for _, p in proj[:k]), Vector()) / k
            toe_w = sum((p for _, p in proj[-k:]), Vector()) / k
            ball_w = heel_w.lerp(toe_w, 0.68)
            heel_w.z = min_z
            ball_w.z = min_z
            toe_w.z = min_z

            hl = mw_f_inv @ heel_w
            bl = mw_f_inv @ ball_w
            tl = mw_t_inv @ toe_w
            max_sole_r = max(0.28, 0.20 * mapping.height_m)
            if hl.length <= max_sole_r and bl.length <= max_sole_r:
                anchors[side] = FootAnchors(
                    side=side,
                    foot_bone_idx=f_idx,
                    toe_bone_idx=t_idx,
                    heel_local=(float(hl.x), float(hl.y), float(hl.z)),
                    ball_local=(float(bl.x), float(bl.y), float(bl.z)),
                    toe_local=(float(tl.x), float(tl.y), float(tl.z)),
                    floor_z_detected=float(min_z),
                    from_mesh=True,
                )
                used_mesh = True
        if not used_mesh:
            # Geometric bone fallback
            head_f = W_rig @ pb_f.head
            tail_f = W_rig @ pb_f.tail
            if t_bname and t_bname in rig_eval.pose.bones:
                pb_t = rig_eval.pose.bones[t_bname]
                ball_w = W_rig @ pb_t.head
                toe_w = W_rig @ pb_t.tail
            else:
                ball_w = tail_f.copy()
                toe_w = tail_f + front * 0.06
            min_z = min(head_f.z, ball_w.z, toe_w.z)
            heel_w = Vector((head_f.x, head_f.y, min_z))
            ball_w = Vector((ball_w.x, ball_w.y, min_z))
            toe_w = Vector((toe_w.x, toe_w.y, min_z))
            hl = mw_f_inv @ heel_w
            bl = mw_f_inv @ ball_w
            tl = mw_t_inv @ toe_w
            anchors[side] = FootAnchors(
                side=side,
                foot_bone_idx=f_idx,
                toe_bone_idx=t_idx,
                heel_local=(float(hl.x), float(hl.y), float(hl.z)),
                ball_local=(float(bl.x), float(bl.y), float(bl.z)),
                toe_local=(float(tl.x), float(tl.y), float(tl.z)),
                floor_z_detected=float(min_z),
                from_mesh=False,
            )
    return anchors


def anchor_world_points(
    anchor: FootAnchors,
    world_pos: np.ndarray,
    world_quat: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Evaluate current world positions of (heel, ball, toe) from solved/current FK transforms."""
    Rf = qp.quat_to_mat3_np(world_quat[anchor.foot_bone_idx])
    pf = world_pos[anchor.foot_bone_idx]
    heel_w = pf + Rf @ np.asarray(anchor.heel_local, dtype=np.float64)
    ball_w = pf + Rf @ np.asarray(anchor.ball_local, dtype=np.float64)
    if anchor.toe_bone_idx >= 0:
        Rt = qp.quat_to_mat3_np(world_quat[anchor.toe_bone_idx])
        pt = world_pos[anchor.toe_bone_idx]
        toe_w = pt + Rt @ np.asarray(anchor.toe_local, dtype=np.float64)
    else:
        toe_w = pf + Rf @ np.asarray(anchor.toe_local, dtype=np.float64)
    return heel_w, ball_w, toe_w


def build_foot_contact_tasks(
    anchor: FootAnchors,
    mode: str,
    target_heel: Sequence[float],
    target_ball: Sequence[float],
    target_toe: Sequence[float],
    floor_z: float,
    *,
    weight_pos: float = 1e7,
    preserve_z: bool = False,
) -> List[qp.SpatialTask]:
    """Generate L2 QP-IK anchor tasks for FLAT, TOE_ROLL, or HEEL_PIVOT mode."""
    if mode == FOOT_MODE_NONE:
        return []
    zh = float(target_heel[2]) if preserve_z else float(floor_z)
    zb = float(target_ball[2]) if preserve_z else float(floor_z)
    zt = float(target_toe[2]) if preserve_z else float(floor_z)
    th = (float(target_heel[0]), float(target_heel[1]), zh)
    tb = (float(target_ball[0]), float(target_ball[1]), zb)
    tt = (float(target_toe[0]), float(target_toe[1]), zt)

    if mode == FOOT_MODE_FLAT:
        tasks = [
            qp.SpatialTask(anchor.foot_bone_idx, qp.TASK_POS_L2_ANCHOR, anchor.heel_local, th, weight_pos=weight_pos),
            qp.SpatialTask(anchor.foot_bone_idx, qp.TASK_POS_L2_ANCHOR, anchor.ball_local, tb, weight_pos=weight_pos),
        ]
        if anchor.toe_bone_idx >= 0:
            tasks.append(qp.SpatialTask(anchor.toe_bone_idx, qp.TASK_POS_L2_ANCHOR, anchor.toe_local, tt, weight_pos=weight_pos))
        return tasks

    if mode == FOOT_MODE_TOE_ROLL:
        # Lock ball on ground and toe flat on ground; heel is free to lift & roll around ball pivot
        tasks = [
            qp.SpatialTask(anchor.foot_bone_idx, qp.TASK_POS_L2_ANCHOR, anchor.ball_local, tb, weight_pos=weight_pos),
        ]
        if anchor.toe_bone_idx >= 0:
            tasks.append(qp.SpatialTask(anchor.toe_bone_idx, qp.TASK_POS_L2_ANCHOR, anchor.toe_local, tt, weight_pos=weight_pos))
        return tasks

    if mode == FOOT_MODE_HEEL_PIVOT:
        # Lock heel firmly on ground; forefoot/ball/toe free to pitch up
        return [
            qp.SpatialTask(anchor.foot_bone_idx, qp.TASK_POS_L2_ANCHOR, anchor.heel_local, th, weight_pos=weight_pos),
        ]

    raise ValueError(f"Unsupported foot contact mode: {mode}")


def build_supported_reach_tasks(
    model: qp.ArticulatedModel,
    positions: np.ndarray,
    rotations: np.ndarray,
    user_tasks: Sequence[qp.SpatialTask],
    stance_tasks: Sequence[qp.SpatialTask],
    *,
    front_axis_world: Sequence[float],
    height_m: float,
    strength: float,
    dof_frozen: Optional[np.ndarray] = None,
) -> List[qp.SpatialTask]:
    """Steer a low reach into the standing leg chains when both soles are flat."""
    index = model.bone_index
    hips = index.get("hips")
    if hips is None or strength <= 0.0:
        return []
    if dof_frozen is not None:
        start = model.dof_offset[hips]
        end = start + model.dof_count[hips]
        if not np.any((model.dof_axis[start:end] == 2) & (dof_frozen[start:end] == 0)):
            return []
    held_roles = {model.bone_names[t.bone_idx] for t in user_tasks}
    if "hips" in held_roles:
        return []

    standing_ankles = {}
    for side in ("L", "R"):
        ankle = index.get(f"foot.{side}")
        contact = {
            tuple(t.local_offset): np.asarray(t.target_pos) - rotations[ankle] @ np.asarray(t.local_offset)
            for t in stance_tasks if t.bone_idx == ankle and t.task_type == qp.TASK_POS_L2_ANCHOR
        }
        if len(contact) < 2:
            return []
        standing_ankles[side] = np.mean(tuple(contact.values()), axis=0)

    upper_targets = {"head", "neck", "hand.L", "hand.R", "forearm.L", "forearm.R"}
    drop = 0.0
    for task in user_tasks:
        if (task.task_type not in (qp.TASK_POS_L3, qp.TASK_FRAME6D_L3) or task.weight_pos <= 0.0
                or model.bone_names[task.bone_idx] not in upper_targets):
            continue
        role = model.bone_names[task.bone_idx]
        current = positions[task.bone_idx]
        goal = np.asarray(task.target_pos) - rotations[task.bone_idx] @ np.asarray(task.local_offset)
        lower = float(current[2] - goal[2])
        if role in ("head", "neck"):
            drop = max(drop, lower - 0.04 * height_m)
            continue
        side = role[-1]
        arm, forearm = index.get(f"upper_arm.{side}"), index.get(f"forearm.{side}")
        if arm is None or forearm is None:
            continue
        upper, elbow = positions[arm], positions[forearm]
        reach = np.linalg.norm(elbow - upper)
        if role.startswith("hand."):
            reach += np.linalg.norm(current - elbow)
        gap = goal - upper
        relaxed_radius = 0.95 * reach
        vertical_reach = math.sqrt(max(0.0, relaxed_radius ** 2 - float(gap[:2] @ gap[:2])))
        drop = max(drop, min(lower, -gap[2] - vertical_reach))

    onset = 0.015 * height_m
    if drop <= onset:
        return []
    shift = np.array((0.0, 0.0, -min(0.07 * height_m, 0.68 * (drop - onset))))
    guidance = []
    front = np.asarray(front_axis_world)
    for side, anchored_ankle in standing_ankles.items():
        leg = (f"thigh.{side}", f"shin.{side}", f"foot.{side}")
        if held_roles.intersection(leg[:2]) or not all(role in index for role in leg):
            continue
        if dof_frozen is not None:
            start = model.dof_offset[index[leg[1]]]
            end = start + model.dof_count[index[leg[1]]]
            if np.all(dof_frozen[start:end] != 0):
                continue
        thigh, knee, ankle = (positions[index[role]] for role in leg)
        a, b = np.linalg.norm(knee - thigh), np.linalg.norm(ankle - knee)
        axis_before = ankle - thigh
        axis_before /= max(np.linalg.norm(axis_before), 1e-8)
        flex = knee - thigh
        flex -= axis_before * (axis_before @ flex)
        if np.linalg.norm(flex) < 0.005 * height_m:
            flex = front
        new_thigh = thigh + shift
        axis = anchored_ankle - new_thigh
        distance = float(np.linalg.norm(axis))
        if a < 1e-8 or b < 1e-8 or not abs(a - b) < distance < a + b:
            continue
        axis /= distance
        bend = flex - axis * (axis @ flex)
        norm = np.linalg.norm(bend)
        if norm < 1e-8:
            continue
        along = (a * a - b * b + distance * distance) / (2.0 * distance)
        across = math.sqrt(max(0.0, a * a - along * along))
        point = new_thigh + along * axis + (across / norm) * bend
        guidance.append(qp.SpatialTask(
            index[leg[1]], qp.TASK_POS_L3, target_pos=tuple(point), weight_pos=22.0 * strength,
        ))
    if guidance:
        guidance.insert(0, qp.SpatialTask(
            hips, qp.TASK_POS_L3, target_pos=tuple(positions[hips] + shift), weight_pos=45.0 * strength,
        ))
    return guidance


def build_default_floor_points(
    model: qp.ArticulatedModel,
    anchors: Dict[str, FootAnchors],
    *,
    height_m: float = 1.65,
) -> List[qp.FloorContactPoint]:
    """Build L1 floor collision barrier points for feet, knees, hips, and hands."""
    s = max(0.4, height_m / 1.65)
    pts: List[qp.FloorContactPoint] = []
    for anchor in anchors.values():
        pts.append(qp.FloorContactPoint(anchor.foot_bone_idx, anchor.heel_local, 0.0))
        pts.append(qp.FloorContactPoint(anchor.foot_bone_idx, anchor.ball_local, 0.0))
        t_idx = anchor.toe_bone_idx if anchor.toe_bone_idx >= 0 else anchor.foot_bone_idx
        pts.append(qp.FloorContactPoint(t_idx, anchor.toe_local, 0.0))
    idx = model.bone_index
    for role, rad in (
        ("shin.L", 0.045 * s), ("shin.R", 0.045 * s),
        ("hips", 0.080 * s),
        ("hand.L", 0.030 * s), ("hand.R", 0.030 * s),
    ):
        if role in idx:
            pts.append(qp.FloorContactPoint(idx[role], (0.0, 0.0, 0.0), rad))
    return pts


def _smoothstep(u: float) -> float:
    u = max(0.0, min(1.0, u))
    return u * u * (3.0 - 2.0 * u)


def _deform_contact_markers(rig, mapping, anchors, sides, mode):
    """Record the source targets on the evaluated bones that carry the sole."""
    graph = bpy.context.evaluated_depsgraph_get()
    owner = rig.evaluated_get(graph)
    markers = {}
    for side in sides:
        anchor = anchors[side]
        parts = {
            FOOT_MODE_FLAT: ('heel', 'ball', 'toe'),
            FOOT_MODE_TOE_ROLL: ('ball', 'toe'),
            FOOT_MODE_HEEL_PIVOT: ('heel',),
        }[mode]
        entries = []
        for part in parts:
            if part == 'toe' and anchor.toe_bone_idx < 0:
                continue
            role = ('toe.' if part == 'toe' else 'foot.') + side
            key = mapping.role_to_bone[role]
            middle = key.replace('_fk', '').replace('FK', '')
            deform = next((name for name in ('DEF-' + middle, '形变-' + middle, middle)
                           if name in rig.data.bones and rig.data.bones[name].use_deform
                           and mapping.deform_to_role.get(name) == role), key)
            world = owner.matrix_world @ owner.pose.bones[key].matrix
            point = world @ Vector(getattr(anchor, part + '_local'))
            deform_world = owner.matrix_world @ owner.pose.bones[deform].matrix
            entries.append((deform, deform_world.inverted() @ point, tuple(point)))
        markers[side] = entries
    return markers


def _evaluated_points(rig, markers):
    owner = rig.evaluated_get(bpy.context.evaluated_depsgraph_get())
    return np.array([tuple(owner.matrix_world @ owner.pose.bones[name].matrix @ local)
                     for name, local, _ in markers], dtype=np.float64)


def _refine_native_plant(context, rig, marker_list, target_points, controllers):
    """Refine a mapped contact on the actual Blender constraint stack."""
    basis = {name: rig.pose.bones[name].matrix_basis.copy() for name, _ in controllers}
    axes = []
    for name, allow_position in controllers:
        bone = rig.pose.bones[name]
        if allow_position:
            axes.extend((name, False, i) for i, locked in enumerate(bone.lock_location) if not locked)
        axes.extend((name, True, i) for i, locked in enumerate(bone.lock_rotation) if not locked)
    if not axes:
        return

    def pose(values):
        translations = {key: Vector() for key in basis}
        rotations = {key: Vector() for key in basis}
        for (key, angular, i), value in zip(axes, values):
            (rotations if angular else translations)[key][i] = value
        for key, transform in basis.items():
            p, q, scale = transform.decompose()
            r = rotations[key]
            if r.length > 1e-10:
                q = Quaternion(r.normalized(), r.length) @ q
            rig.pose.bones[key].matrix_basis = Matrix.LocRotScale(p + translations[key], q, scale)
        context.view_layer.update()
        return _evaluated_points(rig, marker_list)

    values = np.zeros(len(axes))
    current = _evaluated_points(rig, marker_list)
    for _ in range(5):
        difference = target_points - current
        if np.max(np.linalg.norm(difference, axis=1)) <= 0.00025:
            break
        columns = []
        for index, (_, angular, _) in enumerate(axes):
            epsilon = 0.001 if angular else 0.00025
            trial = values.copy()
            trial[index] += epsilon
            columns.append(((pose(trial) - current) / epsilon).ravel())
        jacobian = np.column_stack(columns)
        delta = np.linalg.lstsq(jacobian, difference.ravel(), rcond=1e-4)[0]
        delta = np.clip(delta, [-0.20 if angular else -0.06 for _, angular, _ in axes],
                        [0.20 if angular else 0.06 for _, angular, _ in axes])
        for weight in (1.0, 0.5, 0.25):
            trial = values + weight * delta
            found = pose(trial)
            if np.linalg.norm(target_points - found) < np.linalg.norm(difference):
                values, current = trial, found
                break
        else:
            break
    pose(values)


def plant_feet_interval(
    context: bpy.types.Context,
    rig: bpy.types.Object,
    *,
    sides: Sequence[str] = ("L", "R"),
    frame_start: int,
    frame_end: int,
    mode: str = FOOT_MODE_FLAT,
    floor_z: Optional[float] = None,
    blend_in: int = 3,
    blend_out: int = 3,
    write_mode: str = "ACTION",        # ACTION | NLA_LAYER | AUTO_FK_IK
    layer_name: str = "FootPlant_Layer",
    mapping_override: Optional[Dict[str, str]] = None,
    use_self_collision: bool = False,
) -> dict:
    """Eliminate foot sliding and floor penetration across [frame_start, frame_end] with smooth transitions.

    Works on existing Actions (Bezier or Linear, Euler or Quaternion), locks pelvis & upper body
    so only the leg chains (plus gentle hip cushion if needed) adapt, and strictly preserves
    all 30 finger bones and facial controls.
    """
    if mode not in VALID_FOOT_MODES or mode == FOOT_MODE_NONE:
        raise ValueError(f"无效的脚底接触模式：{mode}")
    if frame_end < frame_start:
        raise ValueError("结束帧不能早于开始帧")
    valid_sides = list(dict.fromkeys(s for s in sides if s in ("L", "R")))
    if not valid_sides:
        raise ValueError("请至少指定左脚（L）或右脚（R）")

    scene = context.scene
    orig_frame, orig_sub = scene.frame_current, scene.frame_subframe
    mapping = detect_mapping(rig, override_roles=mapping_override)
    if write_mode not in ("ACTION", "FK", "AUTO_FK_IK", "NLA_LAYER"):
        raise ValueError(f"无效的踩实写回方式：{write_mode}")
    anim = rig.animation_data
    source_action = anim.action if anim else None
    source_slot = anim.action_slot if anim else None
    if anim and anim.use_tweak_mode:
        raise ValueError("踩实前请退出非线性动画编辑模式")

    leg_roles = {f"{part}.{side}" for side in valid_sides for part in ("thigh", "shin", "foot", "toe")}
    leg_bones = {mapping.role_to_bone[role] for role in leg_roles if role in mapping.role_to_bone}
    hips_bone = mapping.role_to_bone.get("hips")
    active_legs = {}
    if write_mode in ("AUTO_FK_IK", "ACTION", "NLA_LAYER"):
        active_legs = {side: mapping.ik_specs[f"leg.{side}"] for side in valid_sides
                       if f"leg.{side}" in mapping.ik_specs}
    controller_candidates = set()
    for side, spec in active_legs.items():
        controller_candidates.update((spec.target_bone, spec.pole_bone))
        if f"toe_ik.{side}" in rig.pose.bones:
            controller_candidates.add(f"toe_ik.{side}")
    position_bones = {spec.target_bone for spec in active_legs.values()}
    position_bones.update(spec.pole_bone for spec in active_legs.values())
    all_key_bones = leg_bones | controller_candidates
    if len(valid_sides) == 2 and hips_bone:
        position_bones.add(hips_bone)
        all_key_bones.add(hips_bone)
    all_key_bones.difference_update(mapping.protected_bones)
    initial_pose = fw.snapshot_bones(rig, sorted(all_key_bones))

    f_first = int(frame_start) - max(0, int(blend_in))
    f_last = int(frame_end) + max(0, int(blend_out))
    channels = {}
    baseline = {}
    candidate = None
    nla_info = None
    planted_metrics = []
    try:
        scene.frame_set(int(frame_start))
        context.view_layer.update()
        model, _ = build_articulated_model(rig, mapping)
        anchors = detect_foot_anchors(rig, mapping, model)
        if any(side not in anchors for side in valid_sides):
            raise ValueError("骨架缺少所选侧的足部骨骼映射")
        markers = _deform_contact_markers(rig, mapping, anchors, valid_sides, mode)
        reference_world = {side: np.array([ref for _, _, ref in entries]) for side, entries in markers.items()}
        resolved_floor_z = float(floor_z) if floor_z is not None else min(
            anchors[side].floor_z_detected for side in valid_sides)
        rpos0, rquat0, q0 = extract_solver_state(rig, mapping, model)
        wpos0, _, wquat0, _ = qp.compute_fk_np(model, rpos0, rquat0, q0)
        ref_targets = {side: anchor_world_points(anchors[side], wpos0, wquat0) for side in valid_sides}
        floor_pts = build_default_floor_points(model, {side: anchors[side] for side in valid_sides},
                                               height_m=mapping.height_m)
        capsules, col_pairs = sc.build_body_self_collision(rig, mapping, model) if use_self_collision else ([], [])
        ik_offsets = fw.capture_ik_sync_offsets(rig, mapping)
        dof_frozen = np.ones(model.n_dofs, dtype=np.uint8)
        for role in leg_roles:
            index = model.bone_index.get(role)
            if index is not None:
                offset, count = int(model.dof_offset[index]), int(model.dof_count[index])
                dof_frozen[offset:offset + count] = 0
        root_z_dof = 2 if (hips_bone in position_bones and model.dof_count[0] >= 3
                           and int(model.dof_axis[2]) == 2) else -1
        key_bones = sorted(all_key_bones)
        samples_per_frame = 4
        for tick in range(samples_per_frame * (f_first - 1), samples_per_frame * (f_last + 1) + 1):
            frame = tick / samples_per_frame
            # Each sample reads the original animation and the original unkeyed transforms.
            fw.restore_bones(rig, initial_pose)
            scene.frame_set(math.floor(frame), subframe=frame % 1)
            context.view_layer.update()
            _record_plant_sample(rig, key_bones, position_bones, frame, baseline)
            if frame < frame_start:
                weight = _smoothstep((frame - f_first) / max(1, frame_start - f_first))
            elif frame > frame_end:
                weight = _smoothstep((f_last - frame) / max(1, f_last - frame_end))
            else:
                weight = 1.0

            if weight > 0.0:
                rpos, rquat, q_cur = extract_solver_state(rig, mapping, model)
                wpos_c, _, wquat_c, _ = qp.compute_fk_np(model, rpos, rquat, q_cur)
                tasks = []
                desired = {}
                for side in valid_sides:
                    current = np.array(anchor_world_points(anchors[side], wpos_c, wquat_c))
                    legacy_goal = np.array(ref_targets[side])
                    floor = (1.0 - weight) * min(current[:, 2]) + weight * resolved_floor_z
                    approx = (1.0 - weight) * current + weight * legacy_goal
                    tasks.extend(build_foot_contact_tasks(anchors[side], mode, *approx, floor, weight_pos=1e7))
                    exact_target = reference_world[side].copy()
                    exact_target[:, 2] = resolved_floor_z
                    desired[side] = (1.0 - weight) * _evaluated_points(rig, markers[side]) + weight * exact_target

                cfg = qp.SolveConfig(max_iters=25, damping=0.08, max_pos_step=0.20, max_rot_step=0.30,
                                     tol_pos=1e-4, tol_rot=5e-4, floor_z=resolved_floor_z if weight == 1.0 else -1e4)
                args = dict(q_ref=q_cur, tasks=tasks, floor_points=floor_pts if weight == 1.0 else (),
                            capsules=capsules, col_pairs=col_pairs, config=cfg)
                solved = qp.solve_fullbody(model, rpos, rquat, q_cur, dof_frozen=dof_frozen, **args)
                root_cushion = mode == FOOT_MODE_FLAT
                if weight == 1.0 and solved.max_l2_pos_err_m > 0.0008 and root_z_dof >= 0:
                    with_hips = dof_frozen.copy()
                    with_hips[root_z_dof] = 0
                    candidate_pose = qp.solve_fullbody(model, rpos, rquat, q_cur, dof_frozen=with_hips, **args)
                    if candidate_pose.max_l2_pos_err_m < solved.max_l2_pos_err_m:
                        solved = candidate_pose
                        root_cushion = True
                writable = leg_roles
                solved_positions, solved_rotations = solved.world_pos, solved.world_quat
                if root_z_dof >= 0 and root_cushion:
                    # Floor barriers can move the model root vertically even when
                    # the first solve keeps its channels frozen by a soft penalty.
                    # Keep its XY and orientation from the sampled source.
                    hips = model.bone_index["hips"]
                    solved_positions = solved.world_pos.copy()
                    solved_rotations = solved.world_quat.copy()
                    solved_positions[hips, :2] = wpos_c[hips, :2]
                    solved_rotations[hips] = wquat_c[hips]
                    writable = leg_roles | {"hips"}
                fw.apply_solved_pose(rig, mapping, model, solved_positions, solved_rotations, exact=True,
                                     use_fast=False, sync_ik=False, skip_roles=set(model.bone_names) - writable)
                fw.sync_active_ik_controllers(rig, mapping, model, solved.world_pos, solved.world_quat, ik_offsets,
                                              limbs=[spec.limb_id for spec in active_legs.values()])
                context.view_layer.update()

                for side in valid_sides:
                    if np.max(np.linalg.norm(_evaluated_points(rig, markers[side]) - desired[side], axis=1)) <= 0.00025:
                        continue
                    spec = active_legs.get(side)
                    if spec and fw.is_limb_ik_active(rig, spec):
                        controllers = [(spec.target_bone, True), (f"toe_ik.{side}", False)]
                    else:
                        controllers = [(mapping.role_to_bone.get(f"{part}.{side}"), False)
                                       for part in ("thigh", "shin", "foot", "toe")]
                    controllers = [(name, loc) for name, loc in controllers if name in all_key_bones]
                    _refine_native_plant(context, rig, markers[side], desired[side], controllers)

            _record_plant_sample(rig, key_bones, position_bones, frame, channels)

        channels = {address: values for address, values in channels.items()
                    if any(abs(value - original) > 1e-6
                           for (_, value), (_, original) in zip(values, baseline[address]))}
        fw.restore_bones(rig, initial_pose)
        scene.frame_set(orig_frame, subframe=orig_sub)
        if channels and write_mode == "NLA_LAYER":
            from .. import production_layers
            available = production_layers._state(rig)["layers"]
            existing_layer = layer_name if layer_name in available else None
            layer_start = float(f_first) if f_first < f_last else f_first - 0.5
            layer_end = float(f_last) if f_first < f_last else f_last + 0.5
            nla_info = production_layers.apply(
                rig, start=layer_start, end=layer_end, layer_name=existing_layer, blend_type="REPLACE",
                channels=[
                    {"path": path, "index": index, "interpolation": "BEZIER",
                     "keys": [{"frame": fr, "value": val} for fr, val in samples if f_first <= fr <= f_last]}
                    for (path, index), samples in sorted(channels.items())
                ],
            )
        elif channels:
            from ..production_drivers import require_undriven
            require_undriven(rig, channels)
            anim = rig.animation_data_create()
            if source_action is not None:
                candidate = source_action.copy()
                candidate.name = f"{source_action.name}_FootPlant"
                candidate.use_fake_user = False
                anim.action = candidate
                if source_slot is not None:
                    anim.action_slot = next(slot for slot in candidate.slots if slot.identifier == source_slot.identifier)
            candidate, _, bag = fw._ensure_action_and_bag(rig, default_name="FootPlant")
            for (path, index), samples in sorted(channels.items()):
                curve = bag.fcurves.find(path, index=index)
                if curve is None:
                    curve = bag.fcurves.new(path, index=index)
                elif curve.lock or curve.mute or curve.modifiers or curve.sampled_points:
                    raise ValueError(f"踩实无法写入已锁定或带修改器的曲线：{path}")
                for frame, value in samples:
                    key = curve.keyframe_points.insert(frame, value, options={"FAST"})
                    key.interpolation = "BEZIER"
                curve.update_autoflags(rig)
                curve.update()
        # Verify after binding the new action or correction layer, with Blender evaluating every key.
        first_points = {}
        for tick in range(samples_per_frame * frame_start, samples_per_frame * frame_end + 1):
            frame = tick / samples_per_frame
            scene.frame_set(math.floor(frame), subframe=frame % 1)
            context.view_layer.update()
            horizontal = vertical = slip = 0.0
            for side in valid_sides:
                points = _evaluated_points(rig, markers[side])
                first_points.setdefault(side, points)
                horizontal = max(horizontal, float(np.max(np.linalg.norm(
                    points[:, :2] - reference_world[side][:, :2], axis=1))))
                vertical = max(vertical, float(np.max(np.abs(points[:, 2] - resolved_floor_z))))
                slip = max(slip, float(np.max(np.linalg.norm(points[:, :2] - first_points[side][:, :2], axis=1))))
            planted_metrics.append({"frame": frame, "horiz_err_mm": round(horizontal * 1000.0, 4),
                                    "vert_err_mm": round(vertical * 1000.0, 4),
                                    "slide_mm": round(slip * 1000.0, 4)})
        if candidate is not None and source_action is not None:
            source_action.use_fake_user = True
    except Exception:
        if candidate is not None:
            rig.animation_data.action = source_action
            if source_slot is not None:
                rig.animation_data.action_slot = source_slot
            bpy.data.actions.remove(candidate)
        raise
    finally:
        fw.restore_bones(rig, initial_pose)
        scene.frame_set(orig_frame, subframe=orig_sub)
        context.view_layer.update()

    whole_frames = [row for row in planted_metrics if row["frame"].is_integer()]
    for row in whole_frames:
        row["frame"] = int(row["frame"])
    return {
        "status": "applied",
        "rig": rig.name,
        "preset": mapping.preset,
        "sides": list(valid_sides),
        "mode": mode,
        "frame_range": [int(frame_start), int(frame_end)],
        "blend_range": [f_first, f_last],
        "floor_z_m": resolved_floor_z,
        "write_mode": write_mode,
        "action": rig.animation_data.action.name if (rig.animation_data and rig.animation_data.action) else None,
        "source_action": source_action.name if source_action else None,
        "nla_layer": nla_info["layer"] if nla_info else None,
        "max_horizontal_error_mm": max(p["horiz_err_mm"] for p in planted_metrics),
        "max_vertical_error_mm": max(p["vert_err_mm"] for p in planted_metrics),
        "max_horizontal_slide_mm": max(p["slide_mm"] for p in planted_metrics),
        "protected_bones_count": len(mapping.protected_bones),
        "frame_metrics_sample": whole_frames[:5] + (whole_frames[-2:] if len(whole_frames) > 7 else []),
    }


def _record_plant_sample(
    rig: bpy.types.Object,
    bone_names: Sequence[str],
    position_bones: set,
    frame: float,
    out: Dict[Tuple[str, int], List[Tuple[float, float]]],
) -> None:
    for bname in bone_names:
        pb = rig.pose.bones.get(bname)
        if pb is None:
            continue
        if bname in position_bones and not all(pb.lock_location):
            p = pb.path_from_id("location")
            for idx in range(3):
                if not pb.lock_location[idx]:
                    out.setdefault((p, idx), []).append((frame, float(pb.location[idx])))
        if pb.rotation_mode == "QUATERNION":
            p = pb.path_from_id("rotation_quaternion")
            for idx in range(4):
                out.setdefault((p, idx), []).append((frame, float(pb.rotation_quaternion[idx])))
        elif pb.rotation_mode == "AXIS_ANGLE":
            p = pb.path_from_id("rotation_axis_angle")
            for idx in range(4):
                out.setdefault((p, idx), []).append((frame, float(pb.rotation_axis_angle[idx])))
        else:
            p = pb.path_from_id("rotation_euler")
            for idx in range(3):
                if not pb.lock_rotation[idx]:
                    out.setdefault((p, idx), []).append((frame, float(pb.rotation_euler[idx])))

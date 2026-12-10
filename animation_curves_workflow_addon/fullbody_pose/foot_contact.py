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
from mathutils import Vector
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
    valid_sides = [s for s in sides if s in ("L", "R")]
    if not valid_sides:
        raise ValueError("请至少指定左脚（L）或右脚（R）")

    scene = context.scene
    orig_frame, orig_sub = scene.frame_current, scene.frame_subframe
    mapping = detect_mapping(rig, override_roles=mapping_override)

    # Evaluate reference frame_start to capture exact anchors
    scene.frame_set(int(frame_start))
    bpy.context.view_layer.update()
    model, _ = build_articulated_model(rig, mapping)
    anchors = detect_foot_anchors(rig, mapping, model)
    missing_sides = [s for s in valid_sides if s not in anchors]
    if missing_sides:
        raise ValueError(f"骨架缺少对应足部骨骼映射：{missing_sides}")

    rpos0, rquat0, q0 = extract_solver_state(rig, mapping, model)
    wpos0, _, wquat0, _ = qp.compute_fk_np(model, rpos0, rquat0, q0)

    resolved_floor_z = float(floor_z) if floor_z is not None else min(anchors[s].floor_z_detected for s in valid_sides)
    ref_targets: Dict[str, Tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for s in valid_sides:
        h0, b0, t0 = anchor_world_points(anchors[s], wpos0, wquat0)
        ref_targets[s] = (h0, b0, t0)

    floor_pts = build_default_floor_points(model, anchors, height_m=mapping.height_m)
    capsules, col_pairs = sc.build_body_self_collision(rig, mapping, model) if use_self_collision else ([], [])
    ik_offsets = fw.capture_ik_sync_offsets(rig, mapping)

    # Freeze upper body & non-planted leg so anti-slip planting never disturbs hand performance or face
    leg_roles = set()
    for s in valid_sides:
        leg_roles.update((f"thigh.{s}", f"shin.{s}", f"foot.{s}", f"toe.{s}"))

    dof_frozen = np.ones(model.n_dofs, dtype=np.uint8)
    affected_bones: List[str] = []
    for i, role in enumerate(model.bone_names):
        if role in leg_roles:
            off = int(model.dof_offset[i])
            cnt = int(model.dof_count[i])
            dof_frozen[off:off + cnt] = 0
            affected_bones.append(mapping.role_to_bone[role])
    # Allow tiny vertical hip cushion only if a leg would overstretch; keep XY/rot frozen by default
    # unless needed—let's allow root Z with high posture weight? Keeping root frozen preserves hip motion 100%,
    # and if the leg slightly overstretches, DAQP soft anchor saturates cleanly. Actually, allowing tiny
    # hip Z drop (stiffness 80.0, posture 500.0) when needed helps deep stances; let's keep hip frozen
    # first and check residual; if residual > 0.8mm on any frame, re-solve that frame unlocking root Z!
    root_z_dof = 2 if (model.dof_count[0] >= 3 and int(model.dof_axis[2]) == 2) else -1

    # Duplicate active Action before writing in ACTION/AUTO_FK_IK mode so source Action is preserved
    source_action = rig.animation_data.action if rig.animation_data else None
    source_slot = rig.animation_data.action_slot if rig.animation_data else None
    derived_action = None
    if write_mode != "NLA_LAYER" and source_action is not None:
        derived_action = source_action.copy()
        derived_action.name = f"{source_action.name}_FootPlant"
        derived_action.use_fake_user = False
        source_action.use_fake_user = True
        rig.animation_data.action = derived_action
        if source_slot is not None:
            for sl in derived_action.slots:
                if sl.identifier == source_slot.identifier:
                    rig.animation_data.action_slot = sl
                    break

    f_first = int(frame_start) - max(0, int(blend_in))
    f_last = int(frame_end) + max(0, int(blend_out))
    planted_metrics: List[dict] = []
    max_horiz_err = 0.0
    max_vert_err = 0.0
    nla_channels_data: Dict[Tuple[str, int], List[Tuple[float, float]]] = {}

    # Track all affected bones including active IK controllers
    ik_sync_enabled = write_mode in ("AUTO_FK_IK", "ACTION")
    active_ik_bones = []
    for s in valid_sides:
        spec = mapping.ik_specs.get(f"leg.{s}")
        if spec and fw.is_limb_ik_active(rig, spec):
            active_ik_bones.extend((spec.target_bone, spec.pole_bone))
    all_key_bones = list(dict.fromkeys([*affected_bones, *active_ik_bones]))
    if root_z_dof >= 0:
        hips_bone = mapping.role_to_bone["hips"]
        if hips_bone not in all_key_bones:
            all_key_bones.insert(0, hips_bone)

    try:
        for fr in range(f_first, f_last + 1):
            scene.frame_set(fr)
            bpy.context.view_layer.update()

            # Compute smoothstep blend factor
            if fr < frame_start:
                w_blend = _smoothstep((fr - f_first) / max(1, frame_start - f_first))
            elif fr > frame_end:
                w_blend = _smoothstep((f_last - fr) / max(1, f_last - frame_end))
            else:
                w_blend = 1.0

            rpos, rquat, q_cur = extract_solver_state(rig, mapping, model)
            wpos_c, _, wquat_c, _ = qp.compute_fk_np(model, rpos, rquat, q_cur)

            if w_blend <= 1e-6:
                if write_mode == "NLA_LAYER":
                    _record_nla_sample(rig, all_key_bones, float(fr), nla_channels_data)
                continue

            tasks: List[qp.SpatialTask] = []
            for s in valid_sides:
                h_c, b_c, t_c = anchor_world_points(anchors[s], wpos_c, wquat_c)
                h_r, b_r, t_r = ref_targets[s]
                h_t = (1.0 - w_blend) * h_c + w_blend * h_r
                b_t = (1.0 - w_blend) * b_c + w_blend * b_r
                t_t = (1.0 - w_blend) * t_c + w_blend * t_r
                fz_t = (1.0 - w_blend) * float(min(h_c[2], b_c[2], t_c[2])) + w_blend * resolved_floor_z
                tasks.extend(build_foot_contact_tasks(anchors[s], mode, h_t, b_t, t_t, fz_t, weight_pos=1e7))

            cfg = qp.SolveConfig(
                max_iters=25, damping=0.08, max_pos_step=0.20, max_rot_step=0.30,
                tol_pos=1e-4, tol_rot=5e-4, floor_z=resolved_floor_z if w_blend > 0.99 else -1e4,
            )
            res = qp.solve_fullbody(
                model, rpos, rquat, q_cur, q_ref=q_cur, dof_frozen=dof_frozen,
                tasks=tasks, floor_points=floor_pts if w_blend > 0.99 else (),
                capsules=capsules, col_pairs=col_pairs, config=cfg,
            )

            # If planted frame residual > 0.8mm because hip is slightly too high, allow minimal hip Z cushion
            if w_blend > 0.99 and res.max_l2_pos_err_m > 0.0008 and root_z_dof >= 0:
                dof_frozen_z = dof_frozen.copy()
                dof_frozen_z[root_z_dof] = 0
                res2 = qp.solve_fullbody(
                    model, rpos, rquat, q_cur, q_ref=q_cur, dof_frozen=dof_frozen_z,
                    tasks=tasks, floor_points=floor_pts,
                    capsules=capsules, col_pairs=col_pairs, config=cfg,
                )
                if res2.max_l2_pos_err_m < res.max_l2_pos_err_m:
                    res = res2

            written = fw.apply_solved_pose(
                rig, mapping, model, res.world_pos, res.world_quat,
                exact=True, use_fast=False, sync_ik=ik_sync_enabled, ik_offsets=ik_offsets,
            )
            key_loc_set = {mapping.role_to_bone["hips"], *active_ik_bones}

            if write_mode == "NLA_LAYER":
                _record_nla_sample(rig, all_key_bones, float(fr), nla_channels_data)
            else:
                fw.keyframe_bones_to_action(
                    rig, written, float(fr),
                    key_location_bones=key_loc_set, interpolation="BEZIER",
                )

            # Re-read actual evaluated world error inside core planted span
            if frame_start <= fr <= frame_end:
                bpy.context.view_layer.update()
                rp_v, rq_v, q_v = extract_solver_state(rig, mapping, model)
                wp_v, _, wq_v, _ = qp.compute_fk_np(model, rp_v, rq_v, q_v)
                frame_h_err = 0.0
                frame_v_err = 0.0
                for s in valid_sides:
                    hv, bv, tv = anchor_world_points(anchors[s], wp_v, wq_v)
                    hr, br, tr = ref_targets[s]
                    if mode == FOOT_MODE_FLAT:
                        check_pairs = ((hv, hr), (bv, br))
                    elif mode == FOOT_MODE_TOE_ROLL:
                        check_pairs = ((bv, br),)
                    else:
                        check_pairs = ((hv, hr),)
                    for cur_p, ref_p in check_pairs:
                        frame_h_err = max(frame_h_err, float(math.hypot(cur_p[0] - ref_p[0], cur_p[1] - ref_p[1])))
                        frame_v_err = max(frame_v_err, abs(float(cur_p[2]) - resolved_floor_z))
                max_horiz_err = max(max_horiz_err, frame_h_err)
                max_vert_err = max(max_vert_err, frame_v_err)
                planted_metrics.append({
                    "frame": fr,
                    "horiz_err_mm": round(frame_h_err * 1000.0, 4),
                    "vert_err_mm": round(frame_v_err * 1000.0, 4),
                })

        nla_info = None
        if write_mode == "NLA_LAYER" and nla_channels_data:
            from .. import production_layers
            ch_list = [
                {
                    "path": path, "index": idx, "interpolation": "BEZIER",
                    "keys": [{"frame": fr, "value": val} for fr, val in pts],
                }
                for (path, idx), pts in sorted(nla_channels_data.items())
            ]
            nla_info = production_layers.apply(
                rig, start=float(f_first), end=float(f_last),
                channels=ch_list, layer_name=layer_name, blend_type="REPLACE",
            )
    finally:
        scene.frame_set(orig_frame, subframe=orig_sub)
        bpy.context.view_layer.update()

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
        "max_horizontal_error_mm": round(max_horiz_err * 1000.0, 4),
        "max_vertical_error_mm": round(max_vert_err * 1000.0, 4),
        "protected_bones_count": len(mapping.protected_bones),
        "frame_metrics_sample": planted_metrics[:5] + (planted_metrics[-2:] if len(planted_metrics) > 7 else []),
    }


def _record_nla_sample(
    rig: bpy.types.Object,
    bone_names: Sequence[str],
    frame: float,
    out: Dict[Tuple[str, int], List[Tuple[float, float]]],
) -> None:
    for bname in bone_names:
        pb = rig.pose.bones.get(bname)
        if pb is None:
            continue
        if not all(pb.lock_location):
            p = pb.path_from_id("location")
            for idx in range(3):
                if not pb.lock_location[idx]:
                    out.setdefault((p, idx), []).append((frame, float(pb.location[idx])))
        if pb.rotation_mode == "QUATERNION":
            p = pb.path_from_id("rotation_quaternion")
            for idx in range(4):
                out.setdefault((p, idx), []).append((frame, float(pb.rotation_quaternion[idx])))
        elif pb.rotation_mode != "AXIS_ANGLE":
            p = pb.path_from_id("rotation_euler")
            for idx in range(3):
                if not pb.lock_rotation[idx]:
                    out.setdefault((p, idx), []).append((frame, float(pb.rotation_euler[idx])))

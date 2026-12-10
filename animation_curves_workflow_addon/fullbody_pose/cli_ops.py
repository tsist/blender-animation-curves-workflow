# SPDX-License-Identifier: GPL-3.0-or-later
"""Managed CLI operations for AI agents: fullbody_pose & foot_plant.

Exposed via production_operations.apply() and blenderctl.ps1 animation production,
inheriting source SHA-256 verification, isolated candidate creation, and independent
cold-reopen checks while guaranteeing all 30 finger bones & facial channels stay untouched.
"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional

import bpy
from mathutils import Vector
import numpy as np

from . import fast_writeback as fw
from . import foot_contact as fc
from . import native_bridge as nb
from . import neural_prior as npr
from . import qp_solver as qp
from . import self_collision as sc
from .rig_adapter import build_articulated_model, detect_mapping, extract_solver_state


def _require(cond: bool, code: str, message: str, detail: Optional[dict] = None) -> None:
    if not cond:
        from .. import native
        native.fail(code, message, detail)


def _snapshot_protected_channels(rig: bpy.types.Object, protected_bones: List[str]) -> Dict[str, tuple]:
    out = {}
    for bn in protected_bones:
        pb = rig.pose.bones.get(bn)
        if pb is not None:
            out[bn] = (
                tuple(round(float(v), 6) for v in pb.location),
                tuple(round(float(v), 6) for v in pb.rotation_quaternion),
                tuple(round(float(v), 6) for v in pb.rotation_euler),
            )
    return out


def apply_fullbody_pose(
    context: bpy.types.Context,
    owner: bpy.types.Object,
    *,
    frame: Optional[float] = None,
    constraints: List[dict],
    write_mode: str = "AUTO_FK_IK",      # FK | AUTO_FK_IK | NLA_LAYER
    layer_name: str = "FullBodyPose_Layer",
    use_com: bool = True,
    com_target: Optional[List[float]] = None,
    use_floor_collision: bool = True,
    floor_z: Optional[float] = None,
    use_self_collision: bool = True,
    capsule_scale: float = 1.0,
    neural_prior_strength: float = 0.0,
    max_iters: int = 25,
    mapping_override: Optional[Dict[str, str]] = None,
) -> dict:
    """Solve high-level spatial constraints on any humanoid rig and commit clean keyframes."""
    _require(owner.type == "ARMATURE", "INVALID_REQUEST", "fullbody_pose requires an Armature object")
    _require(isinstance(constraints, list) and len(constraints) > 0, "INVALID_REQUEST", "constraints must be a nonempty list")
    _require(write_mode in ("FK", "AUTO_FK_IK", "NLA_LAYER"), "INVALID_REQUEST", f"Invalid write_mode: {write_mode}")

    scene = context.scene
    orig_frame = (scene.frame_current, scene.frame_subframe)
    if frame is not None:
        _require(type(frame) in (int, float) and math.isfinite(frame), "INVALID_REQUEST", "frame must be finite")
        f_int = math.floor(frame)
        scene.frame_set(f_int, subframe=float(frame) - f_int)
    else:
        frame = float(scene.frame_current) + float(scene.frame_subframe)
    bpy.context.view_layer.update()

    try:
        mapping = detect_mapping(owner, override_roles=mapping_override)
    except ValueError as err:
        from .. import native
        native.fail("INVALID_REQUEST", str(err))

    protected_before = _snapshot_protected_channels(owner, mapping.protected_bones)
    model, _ = build_articulated_model(owner, mapping)
    rpos, rquat, q0 = extract_solver_state(owner, mapping, model)
    w0, wr0, wq0, _ = qp.compute_fk_np(model, rpos, rquat, q0)
    anchors = fc.detect_foot_anchors(owner, mapping, model)
    resolved_fz = float(floor_z) if floor_z is not None else min((a.floor_z_detected for a in anchors.values()), default=0.0)
    ik_offsets = fw.capture_ik_sync_offsets(owner, mapping)

    all_bones = list(dict.fromkeys([
        *mapping.role_to_bone.values(),
        *(spec.target_bone for spec in mapping.ik_specs.values()),
        *(spec.pole_bone for spec in mapping.ik_specs.values()),
    ]))
    before_snap = fw.snapshot_bones(owner, all_bones)

    idx = model.bone_index
    dof_frozen = np.zeros(model.n_dofs, dtype=np.uint8)
    planted_foot_sides: List[str] = []
    # Resolve all spatial constraint targets ONCE in world space so outer closed-loop
    # refinement (for stretchy/spline-spine rigs like C94) tracks the exact original goals.
    resolved_specs: List[dict] = []

    for c in constraints:
        _require(isinstance(c, dict) and isinstance(c.get("type"), str), "INVALID_REQUEST", "Each constraint requires a type")
        ctype = c["type"].lower()

        if ctype == "foot_contact":
            side = str(c.get("side", "L")).upper()
            _require(side in ("L", "R") and side in anchors, "NOT_FOUND", f"Foot side not available: {side}")
            fmode = str(c.get("mode", "FLAT")).upper()
            _require(fmode in fc.VALID_FOOT_MODES and fmode != "NONE", "INVALID_REQUEST", f"Invalid foot mode: {fmode}")
            h0, b0, t0 = fc.anchor_world_points(anchors[side], w0, wq0)
            target_h = np.asarray(c.get("target_heel", h0), dtype=np.float64)
            target_b = np.asarray(c.get("target_ball", b0), dtype=np.float64)
            target_t = np.asarray(c.get("target_toe", t0), dtype=np.float64)
            fz_c = float(c.get("floor_z", resolved_fz))
            resolved_specs.append({
                "type": "foot_contact", "side": side, "mode": fmode,
                "target_h": target_h, "target_b": target_b, "target_t": target_t, "floor_z": fz_c,
            })
            planted_foot_sides.append(side)
            continue

        role = c.get("role")
        if role is None and isinstance(c.get("bone"), str):
            role = mapping.bone_to_role.get(c["bone"])
        _require(isinstance(role, str) and role in idx, "NOT_FOUND", f"Unknown semantic role in constraint: {role}")
        bi = idx[role]

        if ctype == "freeze":
            off = int(model.dof_offset[bi])
            cnt = int(model.dof_count[bi])
            dof_frozen[off:off + cnt] = 1
        elif ctype in ("position", "anchor_position"):
            tpos = c.get("target")
            if tpos is None and isinstance(c.get("delta"), list) and len(c["delta"]) == 3:
                tpos = (w0[bi] + np.asarray(c["delta"], dtype=np.float64)).tolist()
            _require(isinstance(tpos, (list, tuple)) and len(tpos) == 3, "INVALID_REQUEST", "position constraint requires target [x,y,z] or delta [dx,dy,dz]")
            loc_off = tuple(float(v) for v in c.get("local_offset", (0.0, 0.0, 0.0)))
            tt = qp.TASK_POS_L2_ANCHOR if ctype == "anchor_position" else qp.TASK_POS_L3
            wp = float(c.get("weight", 1e7 if tt == qp.TASK_POS_L2_ANCHOR else 220.0))
            resolved_specs.append({
                "type": "pos", "role": role, "task_type": tt, "loc_off": loc_off,
                "target": tuple(float(v) for v in tpos), "weight": wp,
            })
        elif ctype in ("rotation", "anchor_rotation"):
            tq = c.get("target_quat")
            _require(isinstance(tq, (list, tuple)) and len(tq) == 4, "INVALID_REQUEST", "rotation constraint requires target_quat [w,x,y,z]")
            tt = qp.TASK_ROT_L2_ANCHOR if ctype == "anchor_rotation" else qp.TASK_ROT_L3
            wr = float(c.get("weight", 2e6 if tt == qp.TASK_ROT_L2_ANCHOR else 35.0))
            resolved_specs.append({
                "type": "rot", "role": role, "task_type": tt,
                "target_quat": tuple(float(v) for v in tq), "weight": wr,
            })
        elif ctype == "look_at":
            tpos = c.get("target")
            _require(isinstance(tpos, (list, tuple)) and len(tpos) == 3, "INVALID_REQUEST", "look_at constraint requires target [x,y,z]")
            bname = mapping.role_to_bone[role]
            R_rest = (owner.matrix_world @ owner.data.bones[bname].matrix_local).to_3x3().normalized()
            f_loc = R_rest.transposed() @ Vector(mapping.front_axis_world)
            wr = float(c.get("weight", 25.0))
            resolved_specs.append({
                "type": "look_at", "role": role,
                "f_loc": (float(f_loc.x), float(f_loc.y), float(f_loc.z)),
                "target": tuple(float(v) for v in tpos), "weight": wr,
            })
        else:
            _require(False, "INVALID_REQUEST", f"Unsupported constraint type: {ctype}")

    def _build_tasks_for_model(cur_model: qp.ArticulatedModel, cur_anchors: dict) -> List[qp.SpatialTask]:
        c_idx = cur_model.bone_index
        out: List[qp.SpatialTask] = []
        for sp in resolved_specs:
            st = sp["type"]
            if st == "foot_contact":
                out.extend(fc.build_foot_contact_tasks(
                    cur_anchors[sp["side"]], sp["mode"],
                    sp["target_h"], sp["target_b"], sp["target_t"], sp["floor_z"], weight_pos=1e7,
                ))
            elif st == "pos":
                out.append(qp.SpatialTask(c_idx[sp["role"]], sp["task_type"], sp["loc_off"], sp["target"], weight_pos=sp["weight"]))
            elif st == "rot":
                out.append(qp.SpatialTask(c_idx[sp["role"]], sp["task_type"], target_quat=sp["target_quat"], weight_rot=sp["weight"]))
            elif st == "look_at":
                out.append(qp.SpatialTask(c_idx[sp["role"]], qp.TASK_LOOKAT_L3, sp["f_loc"], sp["target"], weight_rot=sp["weight"]))
        return out

    tasks = _build_tasks_for_model(model, anchors)

    # Default CoM target = midpoint of planted feet (or current hips XY)
    if com_target is not None:
        _require(isinstance(com_target, (list, tuple)) and len(com_target) == 3, "INVALID_REQUEST", "com_target must be [x,y,z]")
        com_t = tuple(float(v) for v in com_target)
    elif planted_foot_sides:
        pts = [0.5 * sum(fc.anchor_world_points(anchors[s], w0, wq0)[:2]) for s in set(planted_foot_sides)]
        mid = sum(pts) / len(pts)
        com_t = (float(mid[0]), float(mid[1]), float(rpos[2]))
    else:
        com_t = (float(rpos[0]), float(rpos[1]), float(rpos[2]))

    floor_pts = fc.build_default_floor_points(model, anchors, height_m=mapping.height_m) if use_floor_collision else ()
    capsules, col_pairs = sc.build_body_self_collision(owner, mapping, model, radius_scale=capsule_scale) if use_self_collision else ((), ())

    prior_s = max(0.0, min(1.0, float(neural_prior_strength)))
    prior_ms = 0.0
    prior_tasks: List[qp.SpatialTask] = []
    if prior_s > 1e-4:
        tp0 = time.perf_counter()
        prior_tasks, _ = npr.build_prior_guidance_tasks(
            model, w0, wr0, tasks,
            prior_strength=prior_s,
            floor_z=resolved_fz,
            height_m=mapping.height_m,
            front_axis_world=mapping.front_axis_world,
            dof_frozen=dof_frozen,
            com_target=com_t if use_com else None,
        )
        prior_ms = (time.perf_counter() - tp0) * 1000.0

    cfg = qp.SolveConfig(
        max_iters=max(1, min(60, int(max_iters))),
        damping=0.12,
        max_pos_step=0.22,
        max_rot_step=0.30,
        use_com=bool(use_com),
        com_target=com_t,
        com_weight_xy=16.0,
        com_weight_z=0.0,
        floor_z=resolved_fz,
        prior_strength=prior_s,
    )

    t0 = time.perf_counter()
    res = qp.solve_fullbody(
        model, rpos, rquat, q0, q_ref=q0, dof_frozen=dof_frozen,
        tasks=tasks + prior_tasks, floor_points=floor_pts, capsules=capsules, col_pairs=col_pairs, config=cfg,
    )
    solve_ms = (time.perf_counter() - t0) * 1000.0
    _require(res.ok, "VALIDATION_FAILED", "Whole-body QP-IK solver failed to converge")

    # Duplicate active Action before writing when not targeting NLA layer so source Action is preserved
    source_action = owner.animation_data.action if owner.animation_data else None
    source_slot = owner.animation_data.action_slot if owner.animation_data else None
    if write_mode != "NLA_LAYER" and source_action is not None:
        derived = source_action.copy()
        derived.name = f"{source_action.name}_FullBodyPose"
        derived.use_fake_user = False
        source_action.use_fake_user = True
        owner.animation_data.action = derived
        if source_slot is not None:
            for sl in derived.slots:
                if sl.identifier == source_slot.identifier:
                    owner.animation_data.action_slot = sl
                    break

    sync_ik = (write_mode == "AUTO_FK_IK")
    written = fw.apply_solved_pose(
        owner, mapping, model, res.world_pos, res.world_quat,
        exact=True, use_fast=False, sync_ik=sync_ik, ik_offsets=ik_offsets,
    )

    # Closed-loop outer polish against Blender's real evaluated depsgraph: compensates for
    # non-rigid stretchy/spline spines (e.g., C94 胸腔控制器 + STRETCH_TO) in ~1-2 ms.
    def _eval_max_pos_residual_m(cur_model: qp.ArticulatedModel, cur_tasks: List[qp.SpatialTask]) -> float:
        dg = bpy.context.evaluated_depsgraph_get()
        re = owner.evaluated_get(dg)
        W = re.matrix_world
        worst = 0.0
        for t in cur_tasks:
            if t.task_type not in (qp.TASK_POS_L2_ANCHOR, qp.TASK_POS_L3):
                continue
            bn = mapping.role_to_bone[cur_model.bone_names[t.bone_idx]]
            pbe = re.pose.bones.get(bn)
            if pbe is None:
                continue
            mw = W @ pbe.matrix
            pw = mw @ Vector(t.local_offset)
            err = (pw - Vector(t.target_pos)).length
            if err > worst:
                worst = err
        return worst

    cur_model, cur_tasks = model, tasks
    best_eval_m = _eval_max_pos_residual_m(cur_model, cur_tasks)
    for _refine_pass in range(2):
        if best_eval_m <= 0.001:  # <= 1.0 mm already tight
            break
        prev_snap = fw.snapshot_bones(owner, all_bones)
        m_ref, _ = build_articulated_model(owner, mapping)
        rp_ref, rq_ref, q0_ref = extract_solver_state(owner, mapping, m_ref)
        t_ref = _build_tasks_for_model(m_ref, anchors)
        fp_ref = fc.build_default_floor_points(m_ref, anchors, height_m=mapping.height_m) if use_floor_collision else ()
        cap_ref, cp_ref = sc.build_body_self_collision(owner, mapping, m_ref, radius_scale=capsule_scale) if use_self_collision else ((), ())
        cfg_ref = qp.SolveConfig(
            max_iters=15,
            damping=0.14,
            max_pos_step=0.16,
            max_rot_step=0.22,
            use_com=bool(use_com),
            com_target=com_t,
            com_weight_xy=16.0,
            com_weight_z=0.0,
            floor_z=resolved_fz,
            prior_strength=float(neural_prior_strength),
        )
        t_r0 = time.perf_counter()
        res_ref = qp.solve_fullbody(
            m_ref, rp_ref, rq_ref, q0_ref, q_ref=q0_ref, dof_frozen=dof_frozen,
            tasks=t_ref + prior_tasks, floor_points=fp_ref, capsules=cap_ref, col_pairs=cp_ref, config=cfg_ref,
        )
        solve_ms += (time.perf_counter() - t_r0) * 1000.0
        if not res_ref.ok or res_ref.max_l2_pos_err_m > res.max_l2_pos_err_m + 0.002:
            break
        written_cand = fw.apply_solved_pose(
            owner, mapping, m_ref, res_ref.world_pos, res_ref.world_quat,
            exact=True, use_fast=False, sync_ik=sync_ik, ik_offsets=ik_offsets,
        )
        cand_eval_m = _eval_max_pos_residual_m(m_ref, t_ref)
        if cand_eval_m < best_eval_m - 1e-4:
            best_eval_m = cand_eval_m
            res = res_ref
            cur_model, cur_tasks = m_ref, t_ref
            written = written_cand
        else:
            fw.restore_bones(owner, prev_snap)
            bpy.context.view_layer.update()
            break
    key_loc = {
        mapping.role_to_bone[model.bone_names[i]]
        for i in range(model.n_bones)
        if fw._needs_translation_write(owner, mapping, model, i)
    }
    if sync_ik:
        for spec in mapping.ik_specs.values():
            if fw.is_limb_ik_active(owner, spec):
                key_loc.add(spec.target_bone)
                key_loc.add(spec.pole_bone)

    nla_layer = None
    channels_written = 0
    if write_mode == "NLA_LAYER":
        nla_res = fw.keyframe_bones_to_nla_layer(
            owner, written, float(frame), before_snap,
            key_location_bones=key_loc, layer_name=layer_name,
        )
        nla_layer = nla_res.get("layer")
        raw_ch = nla_res.get("channels", 0)
        channels_written = len(raw_ch) if isinstance(raw_ch, (list, tuple, set, dict)) else int(raw_ch)
    else:
        channels_written = fw.keyframe_bones_to_action(
            owner, written, float(frame), key_location_bones=key_loc, interpolation="BEZIER",
        )

    # Verify 30 finger bones & facial controls are 100% untouched
    protected_after = _snapshot_protected_channels(owner, mapping.protected_bones)
    mutated_protected = [bn for bn, val in protected_before.items() if protected_after.get(bn) != val]
    _require(not mutated_protected, "VALIDATION_FAILED", "Protected finger/facial bones were mutated", {"bones": mutated_protected[:10]})

    scene.frame_set(orig_frame[0], subframe=orig_frame[1])
    bpy.context.view_layer.update()

    # Measure user-only L3 accuracy cleanly (excluding soft neural prior guidance tasks)
    user_l3_err_mm = round(best_eval_m * 1000.0, 4)

    return {
        "status": "applied",
        "backend": res.backend,
        "rig": owner.name,
        "preset": mapping.preset,
        "frame": float(frame),
        "write_mode": write_mode,
        "action": owner.animation_data.action.name if (owner.animation_data and owner.animation_data.action) else None,
        "source_action": source_action.name if source_action else None,
        "nla_layer": nla_layer,
        "written_bones": written,
        "channels_written": channels_written,
        "protected_bones_verified": len(protected_before),
        "neural_prior": {
            "active": bool(prior_tasks),
            "strength": round(prior_s, 3),
            "inference_ms": round(prior_ms, 4),
            "guidance_tasks": len(prior_tasks),
        },
        "metrics": {
            "solve_ms": round(solve_ms, 3),
            "iters_done": res.iters_done,
            "daqp_total_iters": res.daqp_total_iters,
            "max_l2_pos_err_mm": round(res.max_l2_pos_err_m * 1000.0, 4),
            "max_l3_pos_err_mm": user_l3_err_mm if prior_tasks else round(res.max_l3_pos_err_m * 1000.0, 4),
            "max_rot_err_deg": round(math.degrees(res.max_rot_err_rad), 3),
            "min_floor_clearance_mm": round(res.min_floor_clearance_m * 1000.0, 3) if res.min_floor_clearance_m < 1e5 else None,
            "min_self_col_clearance_mm": round(res.min_self_col_clearance_m * 1000.0, 3) if res.min_self_col_clearance_m < 1e5 else None,
            "soft_fallback_count": res.soft_fallback_count,
        },
    }


def apply_foot_plant(
    context: bpy.types.Context,
    owner: bpy.types.Object,
    *,
    sides: List[str],
    frame_start: int,
    frame_end: int,
    mode: str = "FLAT",
    floor_z: Optional[float] = None,
    blend_in: int = 3,
    blend_out: int = 3,
    write_mode: str = "AUTO_FK_IK",
    layer_name: str = "FootPlant_Layer",
    use_self_collision: bool = False,
    mapping_override: Optional[Dict[str, str]] = None,
) -> dict:
    """Managed CLI wrapper for universal three-mode keyframe interval foot planting."""
    _require(owner.type == "ARMATURE", "INVALID_REQUEST", "foot_plant requires an Armature object")
    try:
        return fc.plant_feet_interval(
            context, owner,
            sides=sides,
            frame_start=int(frame_start),
            frame_end=int(frame_end),
            mode=str(mode).upper(),
            floor_z=floor_z,
            blend_in=int(blend_in),
            blend_out=int(blend_out),
            write_mode=write_mode,
            layer_name=layer_name,
            mapping_override=mapping_override,
            use_self_collision=bool(use_self_collision),
        )
    except ValueError as err:
        from .. import native
        native.fail("INVALID_REQUEST", str(err))

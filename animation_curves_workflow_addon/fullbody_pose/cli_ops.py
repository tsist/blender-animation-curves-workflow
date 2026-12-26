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
from .rig_adapter import _is_c94_body, build_articulated_model, detect_mapping, extract_solver_state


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


def apply_hand_pose(context, owner, *, prop, side, mode, point, normal, tangent=None,
                    frame=None, place_wrist=True, strength=1., fixed_digits=()):
    """Write a keyed grasp to a private Action in the managed candidate."""
    from . import finger_pose
    _require(owner.type == 'ARMATURE' and prop.type == 'MESH', 'INVALID_REQUEST', '需要角色骨架和道具网格')
    for v in (point, normal, *((tangent,) if tangent is not None else ())):
        _require(isinstance(v, (list, tuple)) and len(v) == 3 and all(math.isfinite(x) for x in v),
                 'INVALID_REQUEST', '抓点和方向需要三个有限数值')
    _require(Vector(normal).length > 1e-8 and (tangent is None or Vector(tangent).length > 1e-8),
             'INVALID_REQUEST', '表面方向不能为零')
    _require(type(place_wrist) is bool and math.isfinite(strength) and 0 <= strength <= 1
             and isinstance(fixed_digits, (list, tuple)) and set(fixed_digits) <= set(finger_pose.DIGITS),
             'INVALID_REQUEST', '无效的手腕、强度或固定手指设置')
    frame = context.scene.frame_current_final if frame is None else frame
    _require(type(frame) in (int, float) and math.isfinite(frame), 'INVALID_REQUEST', '关键帧必须是有限数值')
    context.scene.frame_set(math.floor(frame), subframe=frame % 1)
    plan = finger_pose.make_contact(owner, side, prop, point, normal, tangent, mode, context=context)
    if place_wrist:
        finger_pose.fit_wrist_pose(context, plan)
    body = finger_pose.solve_wrist(context, plan) if place_wrist else ()
    result = finger_pose.apply_fingers(context, plan, strength=strength, fixed_digits=fixed_digits)
    mapping = plan.mapping.body
    keys = finger_pose.write_pose_keys(owner, [*body, *result['written_bones']], frame,
                                       key_location_bones={mapping.role_to_bone['hips'],
                                                           *(spec.target_bone for spec in mapping.ik_specs.values())})
    return {'frame': frame, **result, **keys}


def edit_prop_contact(context, prop, *, command, **params):
    from . import prop_contact as pc
    commands = {
        'configure': ({'rig', 'start', 'end'}, set()),
        'capture': ({'side', 'start', 'end'}, {'blend', 'frame'}),
        'driver': ({'driver', 'frame'}, set()),
        'check_hands': (set(), {'half_frames'}),
        'rebuild': (set(), set()), 'bake': (set(), set()), 'restore': (set(), set()),
    }
    _require(prop.type == 'MESH' and command in commands, 'INVALID_REQUEST', '需要道具网格和有效交接操作')
    required, optional = commands[command]
    _require(required <= params.keys() <= required | optional, 'INVALID_REQUEST', '交接操作的字段不匹配')
    _require(all(type(value) is int for key, value in params.items() if key in ('start','end','blend','frame')),
             'INVALID_REQUEST', '接触区间和切换帧需要整数')
    if not hasattr(bpy.types.Object, 'acw_prop_contact'):
        pc.register()
    if command == 'check_hands':
        from . import hand_overlap
        _require(type(params.get('half_frames', True)) is bool, 'INVALID_REQUEST', '包含半帧需要布尔值')
        return hand_overlap.inspect(context, prop, **params)
    if command == 'configure':
        pc.configure(prop, **params)
    elif command == 'capture':
        _require(prop.acw_prop_contact.rig is not None and params['side'] in ('L','R'),
                 'INVALID_REQUEST', '请先配置角色并指定左手或右手')
        if 'frame' in params:
            context.scene.frame_set(params.pop('frame'))
        names = pc._finger_bones(prop.acw_prop_contact.rig, params['side'])
        pc.add_contact(context, prop, **params, finger_bones=names)
    elif command == 'driver':
        pc.set_driver(prop, **params)
    elif command == 'rebuild':
        return pc.rebuild(context, prop)
    elif command == 'bake':
        return pc.bake(context, prop)
    else:
        pc.restore_source(context, prop)
    return {'operation': command, 'prop': prop.name, 'intervals': len(prop.acw_prop_contact.contacts),
            'driver_changes': len(prop.acw_prop_contact.drivers)}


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
    # A C94 clip can keep dormant FK controls far away from its active hands.
    # Preserve that offset for a positional NLA edit. Syncing every limb to FK
    # here would also displace the free hand and the planted feet.
    hand_ik = {}
    if write_mode == "NLA_LAYER" and _is_c94_body(owner):
        for side in ("L", "R"):
            role, palm = f"hand.{side}", f"手掌.{side}"
            spec = mapping.ik_specs.get(f"arm.{side}")
            if role in idx and spec and palm in owner.pose.bones and fw.is_limb_ik_active(owner, spec):
                world = owner.matrix_world @ owner.pose.bones[palm].matrix
                hand_ik[role] = (spec.target_bone, palm, world)
    ik_offsets_world = {}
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
            loc_off = tuple(float(v) for v in c.get("local_offset", (0.0, 0.0, 0.0)))
            _require(len(loc_off) == 3 and all(map(math.isfinite, loc_off)), "INVALID_REQUEST",
                     "local_offset must contain three finite coordinates")
            tpos = c.get("target")
            start_point = w0[bi] + wr0[bi] @ loc_off
            if role in hand_ik:
                visible = np.array(hand_ik[role][2] @ Vector(loc_off))
                offset = visible - start_point
                ik_offsets_world[(role, loc_off)] = offset
                start_point = visible
            if tpos is None and isinstance(c.get("delta"), list) and len(c["delta"]) == 3:
                tpos = (start_point + np.asarray(c["delta"], dtype=np.float64)).tolist()
            _require(isinstance(tpos, (list, tuple)) and len(tpos) == 3, "INVALID_REQUEST", "position constraint requires target [x,y,z] or delta [dx,dy,dz]")
            if role in hand_ik:
                tpos = np.asarray(tpos, dtype=float) - offset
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
    # A free hand retains some of its original world-space placement on a reach.
    # Explicit targets on either arm take precedence over this soft preference.
    arm_parts = ("shoulder", "upper_arm", "forearm", "hand")
    commanded = {sp.get("role") for sp in resolved_specs}
    active_sides = {side for side in ("L", "R")
                    if any(f"{part}.{side}" in commanded for part in arm_parts)}
    idle_hand_tasks = []
    if len(active_sides) == 1:
        other = "hand.R" if "L" in active_sides else "hand.L"
        if other in idx:
            displacements = [np.asarray(sp['target']) - w0[idx[sp['role']]] - wr0[idx[sp['role']]] @ sp['loc_off']
                             for sp in resolved_specs if sp['type'] == 'pos' and sp['role'].startswith('hand.')]
            reach = max(displacements, key=np.linalg.norm, default=np.zeros(3))
            follow = reach * min(.035, .008 * mapping.height_m / max(.001, np.linalg.norm(reach)))
            idle_hand_tasks.append(qp.SpatialTask(idx[other], qp.TASK_POS_L3,
                                   target_pos=tuple(w0[idx[other]] + follow), weight_pos=3000.))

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
        head_name = mapping.role_to_bone.get("head")
        head_forward = None
        if head_name:
            head_rest = (owner.matrix_world @ owner.data.bones[head_name].matrix_local).to_quaternion()
            head_forward = tuple(head_rest.inverted() @ Vector(mapping.front_axis_world))
        prior_tasks, _ = npr.build_prior_guidance_tasks(
            model, w0, wr0, tasks,
            prior_strength=prior_s,
            floor_z=resolved_fz,
            height_m=mapping.height_m,
            front_axis_world=mapping.front_axis_world,
            dof_frozen=dof_frozen,
            com_target=com_target if use_com else None,
            interactive_baseline=True,
            head_forward_local=head_forward,
        )
        prior_ms = (time.perf_counter() - tp0) * 1000.0

    if prior_s > 1e-4 and npr.prior_status()["available"]:
        height = mapping.height_m
        supports = [spec for spec in resolved_specs if spec["type"] == "foot_contact"]
        stance_tasks = [
            task for spec in supports
            for task in fc.build_foot_contact_tasks(
                anchors[spec["side"]], spec["mode"], spec["target_h"], spec["target_b"],
                spec["target_t"], spec["floor_z"],
            )
        ]
        motion = max((
            np.linalg.norm(np.asarray(t.target_pos) - w0[t.bone_idx] - wr0[t.bone_idx] @ t.local_offset)
            for t in tasks if t.task_type == qp.TASK_POS_L3 and t.weight_pos > 0.0
        ), default=0.0)
        if use_com and com_target is None:
            masses = np.maximum(model.bone_mass, 0.0)
            centers = w0 + (wr0 @ model.bone_com_local[..., None])[..., 0]
            current_com = np.average(centers, axis=0, weights=masses)
            contact_motion = max((
                np.linalg.norm((np.asarray(t.target_pos) - w0[t.bone_idx] - wr0[t.bone_idx] @ t.local_offset)[:2])
                for t in stance_tasks
            ), default=0.0)
            support_centers = {
                "FLAT": ("target_h", "target_b"),
                "TOE_ROLL": ("target_b", "target_t"),
                "HEEL_PIVOT": ("target_h",),
            }
            support = (
                np.mean([np.mean([spec[key] for key in support_centers[spec["mode"]]], axis=0)
                         for spec in supports], axis=0)
                if supports else current_com
            )
            travel = min(1.0, max(motion, contact_motion) / (0.18 * height))
            travel = travel * travel * (3.0 - 2.0 * travel)
            blend = (1.0 - travel) * current_com + travel * support
            com_t = (float(blend[0]), float(blend[1]), float(rpos[2]))

        if prior_tasks:
            constrained_roles = {model.bone_names[t.bone_idx] for t in tasks}
            # Preserve the untouched arm's local pose as its parent follows the torso.
            # Keep this a soft preference so real contacts and collision can still win.
            arm_spring = 8.0 * prior_s * min(1.0, motion / (0.07 * height))
            for side in ("L", "R"):
                side_roles = tuple(f"{part}.{side}" for part in arm_parts)
                if constrained_roles.intersection(side_roles):
                    continue
                for role in side_roles:
                    bi = idx.get(role)
                    if bi is not None:
                        off = model.dof_offset[bi]
                        end = off + model.dof_count[bi]
                        model.posture_weight[off:end] += arm_spring

            prior_tasks.extend(fc.build_supported_reach_tasks(
                model, w0, wr0, tasks, stance_tasks, front_axis_world=mapping.front_axis_world,
                height_m=height, strength=prior_s, dof_frozen=dof_frozen,
            ))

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
        tasks=tasks + prior_tasks + idle_hand_tasks, floor_points=floor_pts, capsules=capsules, col_pairs=col_pairs, config=cfg,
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
    def _eval_pos_errors(cur_model, cur_tasks, *, keyed=False):
        dg = bpy.context.evaluated_depsgraph_get()
        re = owner.evaluated_get(dg)
        W = re.matrix_world
        anchor_error = 0.0
        target_error = 0.0
        for t in cur_tasks:
            if t.task_type not in (qp.TASK_POS_L2_ANCHOR, qp.TASK_POS_L3):
                continue
            role = cur_model.bone_names[t.bone_idx]
            delta = ik_offsets_world.get((role, tuple(t.local_offset))) if keyed else None
            bn = hand_ik[role][1] if delta is not None else mapping.role_to_bone[role]
            pbe = re.pose.bones.get(bn)
            if pbe is None:
                continue
            mw = W @ pbe.matrix
            pw = mw @ Vector(t.local_offset)
            target = Vector(t.target_pos)
            if delta is not None:
                target += Vector(delta)
            err = (pw - target).length
            if t.task_type == qp.TASK_POS_L2_ANCHOR:
                anchor_error = max(anchor_error, err)
            else:
                target_error = max(target_error, err)
        return anchor_error, target_error

    cur_model, cur_tasks = model, tasks
    eval_errors = _eval_pos_errors(cur_model, cur_tasks)
    for _refine_pass in range(2):
        if max(eval_errors) <= 0.001:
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
            # The predicted pose is already the reference posture of this
            # solve. Reapplying its soft effectors here competes with the
            # animator's hand target even when that target is reachable.
            tasks=t_ref + idle_hand_tasks, floor_points=fp_ref, capsules=cap_ref, col_pairs=cp_ref, config=cfg_ref,
        )
        solve_ms += (time.perf_counter() - t_r0) * 1000.0
        if not res_ref.ok or res_ref.max_l2_pos_err_m > res.max_l2_pos_err_m + 0.002:
            break
        written_cand = fw.apply_solved_pose(
            owner, mapping, m_ref, res_ref.world_pos, res_ref.world_quat,
            exact=True, use_fast=False, sync_ik=sync_ik, ik_offsets=ik_offsets,
        )
        candidate_errors = _eval_pos_errors(m_ref, t_ref)
        if (max(candidate_errors) < max(eval_errors) - 1e-4
                and candidate_errors[0] <= max(0.001, eval_errors[0])):
            eval_errors = candidate_errors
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

    # Move only explicitly targeted native IK handles. The evaluated palm is
    # an observation, never a write target. Retain the original IK rotation.
    for role, (handle, palm, _) in hand_ik.items():
        offsets = [loc for key, loc in ik_offsets_world if key == role]
        if not offsets:
            continue
        solved = owner.matrix_world @ owner.pose.bones[mapping.role_to_bone[role]].matrix
        goals = [(Vector(loc), solved @ Vector(loc) + Vector(ik_offsets_world[role, loc])) for loc in offsets]
        for _ in range(3):
            evaluated = owner.evaluated_get(context.evaluated_depsgraph_get())
            current = evaluated.matrix_world @ evaluated.pose.bones[palm].matrix
            difference = sum((goal - current @ loc for loc, goal in goals), Vector()) / len(goals)
            if difference.length < 0.0005:
                break
            desired = evaluated.matrix_world @ evaluated.pose.bones[handle].matrix
            desired.translation += difference
            basis = fw._world_to_basis_matrix(owner, evaluated, handle, desired, write_location=True)
            # A positional goal must not re-normalize a quaternion or clamp
            # an existing rotation. Assign only unlocked translation axes.
            control = owner.pose.bones[handle]
            for axis, locked in enumerate(control.lock_location):
                if not locked:
                    control.location[axis] = basis.translation[axis]
            context.view_layer.update()
        if handle not in written:
            written.append(handle)
        key_loc.add(handle)

    nla_layer = None
    channels_written = 0
    if write_mode == "NLA_LAYER":
        nla_res = fw.keyframe_bones_to_nla_layer(
            owner, written, float(frame), before_snap,
            key_location_bones=key_loc, layer_name=layer_name,
            relative_pose=bool(ik_offsets_world),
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

    # Measure the keyed result, including the active IK and NLA evaluation.
    scene.frame_set(math.floor(frame), subframe=float(frame) % 1)
    bpy.context.view_layer.update()
    anchor_error, target_error = _eval_pos_errors(cur_model, cur_tasks, keyed=True)
    scene.frame_set(orig_frame[0], subframe=orig_frame[1])
    bpy.context.view_layer.update()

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
            "max_l2_pos_err_mm": round(anchor_error * 1000.0, 4),
            "max_l3_pos_err_mm": round(target_error * 1000.0, 4),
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

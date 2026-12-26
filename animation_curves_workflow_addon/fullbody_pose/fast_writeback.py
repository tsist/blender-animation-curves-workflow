# SPDX-License-Identifier: GPL-3.0-or-later
"""Self-verifying fast bPoseChannel writeback, exact hierarchical FK/IK sync, and NLA keying.

Combines:
  1. Runtime self-verifying direct bPoseChannel dual-buffer writeback (same 0.05ms technique
     as bone_physics/fast_pose.py, with automatic safe RNA fallback).
  2. Topology-ordered exact world->basis writeback across arbitrary intermediate MCH bones.
  3. Automatic bidirectional FK + IK sync (updates IK target & pole bones when limb IK is active).
  4. Non-destructive keying to active Action Slot or managed NLA correction layer, strictly
     preserving all 30 finger bones and facial channels.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import math
from typing import Dict, List, Optional, Sequence, Tuple

import bpy
from mathutils import Euler, Matrix, Quaternion, Vector
import numpy as np

from . import qp_solver as qp
from .rig_adapter import LimbIKSpec, RigMapping, is_limb_ik_active, role_eval_world_matrix

_FLOAT3 = ctypes.c_float * 3
_FLOAT4 = ctypes.c_float * 4


@dataclass
class PoseChannelLayout:
    verified: bool = False
    loc_offset: int = -1
    quat_offset: int = -1
    eul_offset: int = -1


_LAYOUT: Optional[PoseChannelLayout] = None


def _probe_layout(rig: bpy.types.Object) -> PoseChannelLayout:
    layout = PoseChannelLayout(verified=False)
    if rig is None or rig.pose is None or not rig.pose.bones:
        return layout
    pb = next((b for b in rig.pose.bones if not any(b.lock_location) and not any(b.lock_rotation)), rig.pose.bones[0])
    try:
        ptr = pb.as_pointer()
        if not ptr:
            return layout
        buf = (ctypes.c_float * 256).from_address(ptr)
        old_loc = tuple(float(v) for v in pb.location)
        old_q = tuple(float(v) for v in pb.rotation_quaternion)
        old_e = tuple(float(v) for v in pb.rotation_euler)
        s_loc = (0.113579, -0.224681, 0.335793)
        s_q = (0.511234, -0.322345, 0.633456, -0.444567)
        s_e = (0.217341, -0.319822, 0.421593)
        try:
            pb.location = s_loc
            pb.rotation_quaternion = s_q
            pb.rotation_euler = s_e
            loc_i = q_i = e_i = -1
            for i in range(252):
                v0 = buf[i]
                if loc_i < 0 and abs(v0 - s_loc[0]) < 1e-4 and abs(buf[i + 1] - s_loc[1]) < 1e-4 and abs(buf[i + 2] - s_loc[2]) < 1e-4:
                    loc_i = i
                if q_i < 0 and abs(v0 - s_q[0]) < 1e-4 and abs(buf[i + 1] - s_q[1]) < 1e-4 and abs(buf[i + 2] - s_q[2]) < 1e-4 and abs(buf[i + 3] - s_q[3]) < 1e-4:
                    q_i = i
                if e_i < 0 and abs(v0 - s_e[0]) < 1e-4 and abs(buf[i + 1] - s_e[1]) < 1e-4 and abs(buf[i + 2] - s_e[2]) < 1e-4:
                    e_i = i
                if loc_i >= 0 and q_i >= 0 and e_i >= 0:
                    break
            if loc_i >= 0 and q_i >= 0 and e_i >= 0:
                la = _FLOAT3.from_address(ptr + loc_i * 4)
                qa = _FLOAT4.from_address(ptr + q_i * 4)
                ea = _FLOAT3.from_address(ptr + e_i * 4)
                la[0], la[1], la[2] = -0.051234, 0.062345, -0.073456
                qa[0], qa[1], qa[2], qa[3] = 0.707107, 0.0, 0.707107, 0.0
                ea[0], ea[1], ea[2] = -0.151234, 0.262345, -0.373456
                rl, rq, re = pb.location, pb.rotation_quaternion, pb.rotation_euler
                ok_l = all(abs(rl[k] - (-0.051234, 0.062345, -0.073456)[k]) < 1e-4 for k in range(3))
                ok_q = all(abs(rq[k] - (0.707107, 0.0, 0.707107, 0.0)[k]) < 1e-4 for k in range(4))
                ok_e = all(abs(re[k] - (-0.151234, 0.262345, -0.373456)[k]) < 1e-4 for k in range(3))
                if ok_l and ok_q and ok_e:
                    layout.loc_offset = loc_i * 4
                    layout.quat_offset = q_i * 4
                    layout.eul_offset = e_i * 4
                    layout.verified = True
        finally:
            pb.location = old_loc
            pb.rotation_quaternion = old_q
            pb.rotation_euler = old_e
    except Exception:
        layout.verified = False
    return layout


def get_layout(rig: bpy.types.Object) -> PoseChannelLayout:
    global _LAYOUT
    if _LAYOUT is None:
        _LAYOUT = _probe_layout(rig)
    return _LAYOUT


def _fast_set_pose_channel(
    pb: bpy.types.PoseBone,
    pb_eval: Optional[bpy.types.PoseBone],
    layout: PoseChannelLayout,
    loc: Optional[Tuple[float, float, float]],
    rot_quat: Optional[Tuple[float, float, float, float]],
    rot_euler: Optional[Tuple[float, float, float]],
) -> None:
    """Write PoseBone location/rotation via verified bPoseChannel direct memory or safe RNA fallback."""
    targets = (pb, pb_eval) if (pb_eval is not None and pb_eval.as_pointer() != pb.as_pointer()) else (pb,)
    if layout.verified:
        for t in targets:
            ptr = t.as_pointer()
            if not ptr:
                continue
            if loc is not None:
                arr = _FLOAT3.from_address(ptr + layout.loc_offset)
                arr[0], arr[1], arr[2] = loc[0], loc[1], loc[2]
            if rot_quat is not None:
                arr = _FLOAT4.from_address(ptr + layout.quat_offset)
                arr[0], arr[1], arr[2], arr[3] = rot_quat[0], rot_quat[1], rot_quat[2], rot_quat[3]
            if rot_euler is not None:
                arr = _FLOAT3.from_address(ptr + layout.eul_offset)
                arr[0], arr[1], arr[2] = rot_euler[0], rot_euler[1], rot_euler[2]
        return

    # Standard RNA fallback
    if loc is not None:
        pb.location = loc
    if rot_quat is not None:
        pb.rotation_quaternion = rot_quat
    if rot_euler is not None:
        pb.rotation_euler = rot_euler


def _clamped_basis_rot_quat(pb: bpy.types.PoseBone) -> Quaternion:
    """Return PoseBone basis rotation clamped by active LOCAL LIMIT_ROTATION constraints.

    Prevents pre-clamped out-of-limit angles stored in pb.rotation_euler (e.g. Z=+44.5deg on a
    Z=[0,0] locked elbow or Z=+4.7deg on a Z=[0,0] locked knee) from contaminating delta writes.
    """
    R_b = pb.matrix_basis.to_3x3().normalized()
    has_lim = False
    eul = R_b.to_euler("XYZ")
    cx, cy, cz = float(eul.x), float(eul.y), float(eul.z)
    for con in pb.constraints:
        if con.type == "LIMIT_ROTATION" and not con.mute and con.influence >= 0.5 and con.owner_space in ("LOCAL", "LOCAL_WITH_PARENT"):
            if con.use_limit_x:
                cx = max(float(con.min_x), min(float(con.max_x), cx))
                has_lim = True
            if con.use_limit_y:
                cy = max(float(con.min_y), min(float(con.max_y), cy))
                has_lim = True
            if con.use_limit_z:
                cz = max(float(con.min_z), min(float(con.max_z), cz))
                has_lim = True
    if not has_lim:
        return R_b.to_quaternion().normalized()
    return Matrix(qp.euler_xyz_to_mat3_np(cx, cy, cz).tolist()).to_quaternion().normalized()


def _world_to_basis_matrix(
    rig: bpy.types.Object,
    rig_eval: bpy.types.Object,
    bname: str,
    desired_world: Matrix,
    *,
    write_location: bool,
) -> Matrix:
    """Convert a desired world matrix into the exact matrix_basis of PoseBone bname.

    Properly handles both use_local_location=True (standard FK/root bones) and
    use_local_location=False (Rigify hand_ik / foot_ik / pole targets, CloudRig, ARP)
    where Blender applies pb.location along the parent's evaluated pose axes.
    """
    pb = rig.pose.bones[bname]
    pb_eval = rig_eval.pose.bones[bname]
    W_inv = rig_eval.matrix_world.inverted()
    desired_arm = W_inv @ desired_world
    cur_arm = pb_eval.matrix
    basis_cur = pb.matrix_basis
    b_loc, b_rot, b_scl = basis_cur.decompose()
    b_rot_eff = _clamped_basis_rot_quat(pb)

    if not write_location:
        cur_q = cur_arm.to_3x3().normalized().to_quaternion()
        des_q = desired_arm.to_3x3().normalized().to_quaternion()
        n_rot = b_rot_eff @ (cur_q.inverted() @ des_q)
        return Matrix.LocRotScale(b_loc, n_rot, b_scl)

    if pb.bone.use_local_location:
        # Since M_arm_new = M_arm_cur @ M_basis_cur^-1 @ M_basis_new, we have:
        # M_basis_new = M_basis_cur @ M_arm_cur^-1 @ M_arm_desired
        delta_local = cur_arm.inverted() @ desired_arm
        basis_new = Matrix.LocRotScale(b_loc, b_rot_eff, b_scl) @ delta_local
        n_loc, n_rot, _ = basis_new.decompose()
        return Matrix.LocRotScale(n_loc, n_rot, b_scl)

    # use_local_location == False: translation acts in parent pose space (or armature space if unparented)
    cur_q = cur_arm.to_3x3().normalized().to_quaternion()
    des_q = desired_arm.to_3x3().normalized().to_quaternion()
    n_rot = b_rot_eff @ (cur_q.inverted() @ des_q)
    delta_t_arm = desired_arm.translation - cur_arm.translation
    if pb.parent is not None and pb.parent.name in rig_eval.pose.bones:
        t_frame = rig_eval.pose.bones[pb.parent.name].matrix.to_3x3()
    else:
        t_frame = Matrix.Identity(3)
    try:
        t_frame_inv = t_frame.inverted()
    except ValueError:
        t_frame_inv = Matrix.Identity(3)
    n_loc = b_loc + (t_frame_inv @ delta_t_arm)
    return Matrix.LocRotScale(n_loc, n_rot, b_scl)


def _apply_basis_to_bone(
    rig: bpy.types.Object,
    rig_eval: Optional[bpy.types.Object],
    bname: str,
    basis_mat: Matrix,
    *,
    write_location: bool,
    use_fast: bool,
) -> None:
    pb = rig.pose.bones[bname]
    pb_eval = rig_eval.pose.bones[bname] if (rig_eval is not None and bname in rig_eval.pose.bones) else None
    loc_v, rot_q, _ = basis_mat.decompose()
    loc_out: Optional[Tuple[float, float, float]] = None
    if write_location and not all(pb.lock_location):
        cur_l = pb.location
        loc_out = (
            cur_l[0] if pb.lock_location[0] else float(loc_v.x),
            cur_l[1] if pb.lock_location[1] else float(loc_v.y),
            cur_l[2] if pb.lock_location[2] else float(loc_v.z),
        )

    layout = get_layout(rig) if use_fast else PoseChannelLayout(verified=False)
    if pb.rotation_mode == "QUATERNION":
        # Keep hemisphere continuity with existing quaternion
        cur_q = pb.rotation_quaternion
        if cur_q.w * rot_q.w + cur_q.x * rot_q.x + cur_q.y * rot_q.y + cur_q.z * rot_q.z < 0.0:
            rot_q = -rot_q
        _fast_set_pose_channel(pb, pb_eval, layout, loc_out, (rot_q.w, rot_q.x, rot_q.y, rot_q.z), None)
    elif pb.rotation_mode == "AXIS_ANGLE":
        axis, ang = rot_q.to_axis_angle()
        if loc_out is not None:
            pb.location = loc_out
        pb.rotation_axis_angle = (ang, axis.x, axis.y, axis.z)
    else:
        eul = rot_q.to_euler(pb.rotation_mode, pb.rotation_euler)
        cur_e = pb.rotation_euler
        e_out = (
            cur_e[0] if pb.lock_rotation[0] else float(eul.x),
            cur_e[1] if pb.lock_rotation[1] else float(eul.y),
            cur_e[2] if pb.lock_rotation[2] else float(eul.z),
        )
        _fast_set_pose_channel(pb, pb_eval, layout, loc_out, None, e_out)


@dataclass
class IKSyncOffsets:
    """Cached rest/initial relative transform between FK end bone and native IK target bone."""
    fk_to_ik_rot: Dict[str, Quaternion]
    fk_to_ik_pos: Dict[str, Vector]
    pole_dist: Dict[str, float]


def capture_ik_sync_offsets(rig: bpy.types.Object, mapping: RigMapping) -> IKSyncOffsets:
    """Capture relative rest orientation/position from FK end-effector to native IK target."""
    fk_to_ik_rot: Dict[str, Quaternion] = {}
    fk_to_ik_pos: Dict[str, Vector] = {}
    pole_dist: Dict[str, float] = {}
    W = rig.matrix_world
    for lid, spec in mapping.ik_specs.items():
        end_b = mapping.role_to_bone.get(spec.end_role)
        if not end_b or end_b not in rig.data.bones or spec.target_bone not in rig.data.bones:
            continue
        m_end = W @ rig.data.bones[end_b].matrix_local
        m_ik = W @ rig.data.bones[spec.target_bone].matrix_local
        rel = m_end.inverted() @ m_ik
        rloc, rrot, _ = rel.decompose()
        fk_to_ik_rot[lid] = rrot
        fk_to_ik_pos[lid] = rloc
        mid_b = mapping.role_to_bone.get(spec.mid_role)
        if mid_b and mid_b in rig.data.bones and spec.pole_bone in rig.data.bones:
            p_mid = W @ rig.data.bones[mid_b].head_local
            p_pole = W @ rig.data.bones[spec.pole_bone].head_local
            pole_dist[lid] = max(0.25, float((p_pole - p_mid).length))
        else:
            pole_dist[lid] = 0.45
    return IKSyncOffsets(fk_to_ik_rot=fk_to_ik_rot, fk_to_ik_pos=fk_to_ik_pos, pole_dist=pole_dist)


def sync_active_ik_controllers(
    rig: bpy.types.Object,
    mapping: RigMapping,
    model: qp.ArticulatedModel,
    world_pos: np.ndarray,
    world_quat: np.ndarray,
    offsets: Optional[IKSyncOffsets] = None,
    *,
    force_all: bool = False,
    use_fast: bool = False,
    limbs: Optional[Sequence[str]] = None,
) -> List[str]:
    """Update native IK target & pole bones for any limb whose IK mode is currently active."""
    if not mapping.ik_specs:
        return []
    offs = offsets or capture_ik_sync_offsets(rig, mapping)
    dg = bpy.context.evaluated_depsgraph_get()
    rig_eval = rig.evaluated_get(dg)
    idx = model.bone_index
    written: List[str] = []

    for lid, spec in mapping.ik_specs.items():
        if (limbs is not None and lid not in limbs) or (not force_all and not is_limb_ik_active(rig, spec)):
            continue
        if spec.end_role not in idx or spec.target_bone not in rig.pose.bones:
            continue
        ei = idx[spec.end_role]
        p_end = Vector(world_pos[ei])
        q_end = Quaternion(world_quat[ei])
        m_end_w = Matrix.Translation(p_end) @ q_end.to_matrix().to_4x4()

        r_off = offs.fk_to_ik_rot.get(lid, Quaternion((1.0, 0.0, 0.0, 0.0)))
        p_off = offs.fk_to_ik_pos.get(lid, Vector((0.0, 0.0, 0.0)))
        m_ik_w = m_end_w @ (Matrix.Translation(p_off) @ r_off.to_matrix().to_4x4())

        basis_ik = _world_to_basis_matrix(rig, rig_eval, spec.target_bone, m_ik_w, write_location=True)
        _apply_basis_to_bone(rig, rig_eval, spec.target_bone, basis_ik, write_location=True, use_fast=use_fast)
        written.append(spec.target_bone)

        # Compute pole position from solved upper -> mid -> end triangle plane
        if (
            spec.upper_role in idx
            and spec.mid_role in idx
            and spec.pole_bone in rig.pose.bones
        ):
            p_up = Vector(world_pos[idx[spec.upper_role]])
            p_mid = Vector(world_pos[idx[spec.mid_role]])
            chord = p_end - p_up
            if chord.length > 1e-4:
                c_dir = chord.normalized()
                v_m = p_mid - p_up
                perp = v_m - c_dir * v_m.dot(c_dir)
                if perp.length > 1e-4:
                    pole_pos = p_mid + perp.normalized() * offs.pole_dist.get(lid, 0.45)
                    # Keep existing pole orientation, update world translation only
                    cur_pole_w = rig_eval.matrix_world @ rig_eval.pose.bones[spec.pole_bone].matrix
                    _, cur_rot, _ = cur_pole_w.decompose()
                    m_pole_w = Matrix.Translation(pole_pos) @ cur_rot.to_matrix().to_4x4()
                    basis_pole = _world_to_basis_matrix(rig, rig_eval, spec.pole_bone, m_pole_w, write_location=True)
                    _apply_basis_to_bone(rig, rig_eval, spec.pole_bone, basis_pole, write_location=True, use_fast=use_fast)
                    written.append(spec.pole_bone)

    return written


def _is_blender_descendant(rig: bpy.types.Object, child_name: str, ancestor_name: Optional[str]) -> bool:
    if not ancestor_name or child_name not in rig.data.bones:
        return False
    cur = rig.data.bones[child_name].parent
    while cur is not None:
        if cur.name == ancestor_name:
            return True
        cur = cur.parent
    return False


def _needs_translation_write(
    rig: bpy.types.Object, mapping: RigMapping, model: qp.ArticulatedModel, idx: int
) -> bool:
    """True for root bone or independent floating torso/chest controls (e.g. Rigify chest /
    C94 胸腔控制器) whose Blender parent does not pass through their canonical semantic parent."""
    if idx == 0:
        return True
    role = model.bone_names[idx]
    if role not in ("spine", "chest", "upper_chest"):
        return False
    p_idx = int(model.parent_idx[idx])
    if p_idx < 0:
        return True
    bname = mapping.role_to_bone[role]
    pb = rig.pose.bones.get(bname)
    if pb is None or all(pb.lock_location):
        return False
    p_bname = mapping.role_to_bone[model.bone_names[p_idx]]
    return not _is_blender_descendant(rig, bname, p_bname)


def _tag_pose_geometry_only(rig: bpy.types.Object) -> None:
    """Trigger Blender's native pose-only recalc (ID_RECALC_GEOMETRY) without re-evaluating Actions."""
    if rig.pose and rig.pose.bones:
        pb0 = rig.pose.bones[0]
        pb0.scale = pb0.scale
    else:
        rig.update_tag(refresh={"DATA"})


def _resolve_rot_parent_blend(
    rig: bpy.types.Object, mapping: RigMapping, model: qp.ArticulatedModel, idx: int
) -> Tuple[int, int, float]:
    """Return (base_parent_idx, override_parent_idx, override_infl) describing how a bone inherits rotation.

    Handles both standard Blender parent chains AND Rigify/C94/ARP MCH follow-bones with
    COPY_ROTATION constraints (e.g., Rigify FK_limb_follow, C94 大腿FK/大臂FK/颈椎跟随).
    -1 indicates world / root-fixed space.
    """
    role = model.bone_names[idx]
    bname = mapping.role_to_bone[role]
    pb = rig.pose.bones[bname]
    if idx == 0 or not pb.bone.use_inherit_rotation:
        return -1, -1, 0.0

    def _ancestor_role_idx(bone_name: Optional[str]) -> int:
        if not bone_name or bone_name not in rig.data.bones:
            return -1
        visited = set()
        cur_name = bone_name
        while cur_name and cur_name not in visited and cur_name in rig.data.bones:
            visited.add(cur_name)
            r = mapping.bone_to_role.get(cur_name)
            if r is not None and r in model.bone_index:
                return int(model.bone_index[r])
            pb_c = rig.pose.bones.get(cur_name)
            if pb_c is not None:
                # Follow full-influence COPY_ROTATION / COPY_TRANSFORMS on intermediate MCH/stretch bones
                # (e.g. C94 拉伸-颈椎 COPY_ROTATION -> 颈椎控制器 so 机制-头部FK-父级 resolves to neck!)
                rot_cons = [
                    c for c in pb_c.constraints
                    if c.type in ("COPY_ROTATION", "COPY_TRANSFORMS")
                    and not c.mute
                    and c.influence >= 0.5
                    and getattr(c, "subtarget", "")
                ]
                if rot_cons:
                    sub_n = getattr(rot_cons[-1], "subtarget", "")
                    if sub_n in ("root", "根骨骼"):
                        return -1
                    if sub_n in rig.data.bones and sub_n not in visited:
                        cur_name = sub_n
                        continue
            par_b = rig.data.bones[cur_name].parent
            cur_name = par_b.name if par_b is not None else ""
        return -1

    # Check if direct Blender parent is an MCH follow-helper with COPY_ROTATION constraints
    par = pb.parent
    if par is not None and par.name not in mapping.bone_to_role:
        copy_rots = [c for c in par.constraints if c.type == "COPY_ROTATION" and not c.mute and c.influence > 0.01]
        if copy_rots:
            # Blender blends from par's OWN Blender parent (base_rp) to the COPY_ROTATION subtarget (ov_rp)
            base_rp_raw = _ancestor_role_idx(par.parent.name if par.parent else None)
            best_c = copy_rots[-1]
            infl = max(0.0, min(1.0, float(best_c.influence)))
            sub = getattr(best_c, "subtarget", "")
            if sub in ("root", "根骨骼", ""):
                ov_rp = -1
            else:
                ov_rp = _ancestor_role_idx(sub)
            return base_rp_raw, ov_rp, infl

    base_rp = _ancestor_role_idx(pb.parent.name if pb.parent else None)
    return base_rp, -1, 0.0


@dataclass
class FastDragCache:
    """Pre-captured evaluated snapshots so 60+ FPS drag loop executes zero depsgraph rebuilds."""
    rig_world: Matrix
    rig_world_inv: Matrix
    eval_world_rot: Dict[str, Matrix]
    eval_world_quat: Dict[str, Quaternion]
    ctrl_world_quat: Dict[str, Quaternion]
    eval_world_pos: Dict[str, Vector]
    eval_arm_inv: Dict[str, Matrix]
    eval_arm_mat: Dict[str, Matrix]
    eval_parent_3x3_inv: Dict[str, Matrix]
    init_basis: Dict[str, Matrix]
    init_basis_eff_rot: Dict[str, Quaternion]
    write_loc_flags: List[bool]
    rot_parent_blends: List[Tuple[int, int, float]]
    # Cached IK target/pole snapshot for zero-depsgraph live IK sync during dragging
    ik_init_basis: Dict[str, Matrix]
    ik_eval_arm_mat: Dict[str, Matrix]
    ik_eval_arm_inv: Dict[str, Matrix]
    ik_parent_3x3_inv: Dict[str, Matrix]


def capture_fast_drag_cache(
    rig: bpy.types.Object, mapping: RigMapping, model: qp.ArticulatedModel
) -> FastDragCache:
    dg = bpy.context.evaluated_depsgraph_get()
    rig_eval = rig.evaluated_get(dg)
    W = rig_eval.matrix_world.copy()
    W_inv = W.inverted()
    eval_wrot: Dict[str, Matrix] = {}
    eval_wquat: Dict[str, Quaternion] = {}
    ctrl_wquat: Dict[str, Quaternion] = {}
    eval_wpos: Dict[str, Vector] = {}
    eval_ainv: Dict[str, Matrix] = {}
    eval_amat: Dict[str, Matrix] = {}
    eval_p3inv: Dict[str, Matrix] = {}
    init_basis: Dict[str, Matrix] = {}
    init_basis_eff_rot: Dict[str, Quaternion] = {}
    wloc_flags: List[bool] = []
    rot_blends: List[Tuple[int, int, float]] = []

    for i, role in enumerate(model.bone_names):
        bname = mapping.role_to_bone[role]
        pb_e = rig_eval.pose.bones[bname]
        pb = rig.pose.bones[bname]
        mw = role_eval_world_matrix(rig_eval, mapping, role)
        rmat = mw.to_3x3().normalized()
        eval_wrot[bname] = rmat
        eval_wquat[bname] = rmat.to_quaternion()
        ctrl_wquat[bname] = (W @ pb_e.matrix).to_3x3().normalized().to_quaternion()
        eval_wpos[bname] = mw.translation.copy()
        eval_amat[bname] = pb_e.matrix.copy()
        eval_ainv[bname] = pb_e.matrix.inverted()
        if pb.parent is not None and pb.parent.name in rig_eval.pose.bones:
            try:
                eval_p3inv[bname] = rig_eval.pose.bones[pb.parent.name].matrix.to_3x3().inverted()
            except ValueError:
                eval_p3inv[bname] = Matrix.Identity(3)
        else:
            eval_p3inv[bname] = Matrix.Identity(3)
        init_basis[bname] = pb.matrix_basis.copy()
        init_basis_eff_rot[bname] = _clamped_basis_rot_quat(pb)
        wloc_flags.append(_needs_translation_write(rig, mapping, model, i))
        rot_blends.append(_resolve_rot_parent_blend(rig, mapping, model, i))

    ik_init: Dict[str, Matrix] = {}
    ik_amat: Dict[str, Matrix] = {}
    ik_ainv: Dict[str, Matrix] = {}
    ik_p3inv: Dict[str, Matrix] = {}
    for spec in mapping.ik_specs.values():
        for bn in (spec.target_bone, spec.pole_bone):
            if bn and bn in rig.pose.bones and bn in rig_eval.pose.bones:
                pb = rig.pose.bones[bn]
                pb_e = rig_eval.pose.bones[bn]
                ik_init[bn] = pb.matrix_basis.copy()
                ik_amat[bn] = pb_e.matrix.copy()
                ik_ainv[bn] = pb_e.matrix.inverted()
                if pb.parent is not None and pb.parent.name in rig_eval.pose.bones:
                    try:
                        ik_p3inv[bn] = rig_eval.pose.bones[pb.parent.name].matrix.to_3x3().inverted()
                    except ValueError:
                        ik_p3inv[bn] = Matrix.Identity(3)
                else:
                    ik_p3inv[bn] = Matrix.Identity(3)

    return FastDragCache(
        rig_world=W,
        rig_world_inv=W_inv,
        eval_world_rot=eval_wrot,
        eval_world_quat=eval_wquat,
        ctrl_world_quat=ctrl_wquat,
        eval_world_pos=eval_wpos,
        eval_arm_inv=eval_ainv,
        eval_arm_mat=eval_amat,
        eval_parent_3x3_inv=eval_p3inv,
        init_basis=init_basis,
        init_basis_eff_rot=init_basis_eff_rot,
        write_loc_flags=wloc_flags,
        rot_parent_blends=rot_blends,
        ik_init_basis=ik_init,
        ik_eval_arm_mat=ik_amat,
        ik_eval_arm_inv=ik_ainv,
        ik_parent_3x3_inv=ik_p3inv,
    )


def _fast_sync_ik_from_cache(
    rig: bpy.types.Object,
    mapping: RigMapping,
    model: qp.ArticulatedModel,
    world_pos: np.ndarray,
    world_quat: np.ndarray,
    cache: FastDragCache,
    offsets: Optional[IKSyncOffsets],
    *,
    use_fast: bool = True,
) -> List[str]:
    """Zero-depsgraph live IK controller & pole writeback during interactive dragging."""
    if not mapping.ik_specs:
        return []
    offs = offsets or capture_ik_sync_offsets(rig, mapping)
    idx = model.bone_index
    W_inv = cache.rig_world_inv
    written: List[str] = []

    def _write_cached_world(bn: str, m_des_w: Matrix) -> None:
        if bn not in cache.ik_init_basis or bn not in rig.pose.bones:
            return
        des_arm = W_inv @ m_des_w
        if rig.data.bones[bn].use_local_location:
            basis_new = cache.ik_init_basis[bn] @ (cache.ik_eval_arm_inv[bn] @ des_arm)
        else:
            b_loc, b_rot, b_scl = cache.ik_init_basis[bn].decompose()
            cur_arm = cache.ik_eval_arm_mat[bn]
            cur_q = cur_arm.to_3x3().normalized().to_quaternion()
            des_q = des_arm.to_3x3().normalized().to_quaternion()
            n_rot = b_rot @ (cur_q.inverted() @ des_q)
            n_loc = b_loc + (cache.ik_parent_3x3_inv[bn] @ (des_arm.translation - cur_arm.translation))
            basis_new = Matrix.LocRotScale(n_loc, n_rot, b_scl)
        _apply_basis_to_bone(rig, None, bn, basis_new, write_location=True, use_fast=use_fast)
        written.append(bn)

    for lid, spec in mapping.ik_specs.items():
        if not is_limb_ik_active(rig, spec):
            continue
        if spec.end_role not in idx or spec.target_bone not in cache.ik_init_basis:
            continue
        ei = idx[spec.end_role]
        p_end = Vector(world_pos[ei])
        q_end = Quaternion(world_quat[ei])
        m_end_w = Matrix.Translation(p_end) @ q_end.to_matrix().to_4x4()
        r_off = offs.fk_to_ik_rot.get(lid, Quaternion((1.0, 0.0, 0.0, 0.0)))
        p_off = offs.fk_to_ik_pos.get(lid, Vector((0.0, 0.0, 0.0)))
        m_ik_w = m_end_w @ (Matrix.Translation(p_off) @ r_off.to_matrix().to_4x4())
        _write_cached_world(spec.target_bone, m_ik_w)

        if spec.upper_role in idx and spec.mid_role in idx and spec.pole_bone in cache.ik_init_basis:
            p_up = Vector(world_pos[idx[spec.upper_role]])
            p_mid = Vector(world_pos[idx[spec.mid_role]])
            chord = p_end - p_up
            if chord.length > 1e-4:
                c_dir = chord.normalized()
                v_m = p_mid - p_up
                perp = v_m - c_dir * v_m.dot(c_dir)
                if perp.length > 1e-4:
                    pole_pos = p_mid + perp.normalized() * offs.pole_dist.get(lid, 0.45)
                    cur_rot = (cache.rig_world @ cache.ik_eval_arm_mat[spec.pole_bone]).to_3x3().normalized().to_quaternion()
                    _write_cached_world(spec.pole_bone, Matrix.Translation(pole_pos) @ cur_rot.to_matrix().to_4x4())
    return written


def apply_solved_pose(
    rig: bpy.types.Object,
    mapping: RigMapping,
    model: qp.ArticulatedModel,
    world_pos: np.ndarray,
    world_quat: np.ndarray,
    *,
    exact: bool = False,
    use_fast: bool = True,
    sync_ik: bool = True,
    ik_offsets: Optional[IKSyncOffsets] = None,
    drag_cache: Optional[FastDragCache] = None,
    skip_roles: Optional[Sequence[str]] = None,
) -> List[str]:
    """Write solved world transforms to FK control bones (and active IK bones) in topological order.

    In interactive mode (exact=False, use_fast=True, drag_cache provided): performs ZERO
    mid-loop depsgraph evaluations, writing bPoseChannel floats in ~0.15-0.35ms on 2300+ bone rigs
    while accurately preserving each bone's initial basis rotation and true MCH rotation parent.
    In exact mode (exact=True): refreshes view_layer per hierarchy depth for exact alignment.
    """
    written: List[str] = []
    protected = set(mapping.protected_bones)
    skip_set = set(skip_roles) if skip_roles else set()

    if not exact:
        cache = drag_cache or capture_fast_drag_cache(rig, mapping, model)
        W_inv = cache.rig_world_inv
        root_bname = mapping.role_to_bone[model.bone_names[0]]
        root_dq = Quaternion(world_quat[0]) @ cache.eval_world_quat[root_bname].inverted()
        root_dmat = root_dq.to_matrix()

        def _delta_quat_of(p_idx: int) -> Quaternion:
            if p_idx < 0:
                return Quaternion((1.0, 0.0, 0.0, 0.0))
            p_bn = mapping.role_to_bone[model.bone_names[p_idx]]
            dq = Quaternion(world_quat[p_idx]) @ cache.eval_world_quat[p_bn].inverted()
            if dq.w < 0.0:
                dq = -dq
            return dq

        for i, role in enumerate(model.bone_names):
            bname = mapping.role_to_bone[role]
            if bname in protected or bname not in rig.pose.bones:
                continue
            w_loc = cache.write_loc_flags[i]
            if role in skip_set:
                _apply_basis_to_bone(rig, None, bname, cache.init_basis[bname], write_location=w_loc, use_fast=use_fast)
                written.append(bname)
                continue
            p_w = Vector(world_pos[i])
            q_w = Quaternion(world_quat[i])
            m_des_w = Matrix.Translation(p_w) @ q_w.to_matrix().to_4x4()

            if i == 0:
                if (
                    (p_w - cache.eval_world_pos[bname]).length < 1e-6
                    and min((q_w - cache.eval_world_quat[bname]).magnitude, (q_w + cache.eval_world_quat[bname]).magnitude) < 1e-6
                ):
                    basis_new = cache.init_basis[bname]
                else:
                    des_arm = W_inv @ m_des_w
                    if rig.data.bones[bname].use_local_location:
                        delta_local = cache.eval_arm_inv[bname] @ des_arm
                        basis_new = cache.init_basis[bname] @ delta_local
                    else:
                        b_loc, b_rot, b_scl = cache.init_basis[bname].decompose()
                        cur_arm = cache.eval_arm_mat[bname]
                        cur_q = cur_arm.to_3x3().normalized().to_quaternion()
                        des_q = des_arm.to_3x3().normalized().to_quaternion()
                        n_rot = b_rot @ (cur_q.inverted() @ des_q)
                        n_loc = b_loc + (cache.eval_parent_3x3_inv[bname] @ (des_arm.translation - cur_arm.translation))
                        basis_new = Matrix.LocRotScale(n_loc, n_rot, b_scl)
                _apply_basis_to_bone(rig, None, bname, basis_new, write_location=True, use_fast=use_fast)
            else:
                base_rp, ov_rp, ov_infl = cache.rot_parent_blends[i]
                dq_base = _delta_quat_of(base_rp)
                if ov_infl > 1e-4:
                    dq_ov = _delta_quat_of(ov_rp)
                    if dq_base.dot(dq_ov) < 0.0:
                        dq_ov = -dq_ov
                    par_dq = dq_base.slerp(dq_ov, ov_infl)
                else:
                    par_dq = dq_base

                q_id = Quaternion((1.0, 0.0, 0.0, 0.0))
                if (
                    min((par_dq - q_id).magnitude, (par_dq + q_id).magnitude) < 1e-6
                    and min((q_w - cache.eval_world_quat[bname]).magnitude, (q_w + cache.eval_world_quat[bname]).magnitude) < 1e-6
                    and (not w_loc or (p_w - cache.eval_world_pos[bname]).length < 1e-6)
                ):
                    _apply_basis_to_bone(rig, None, bname, cache.init_basis[bname], write_location=w_loc, use_fast=use_fast)
                    written.append(bname)
                    continue

                cur_w_rot = cache.eval_world_rot[bname]
                b_loc, b_rot, b_scl = cache.init_basis[bname].decompose()
                b_rot_eff = cache.init_basis_eff_rot.get(bname, b_rot)
                gain = float(mapping.role_rot_gain.get(role, 1.0))

                if gain > 1.01:
                    # Multi-segment additive spline (e.g. C94 胸腔控制器 3x): divide world delta by gain
                    pred_tip_q = (par_dq @ cache.eval_world_quat[bname]).normalized()
                    dq_world = (q_w @ pred_tip_q.inverted()).normalized()
                    if dq_world.w < 0.0:
                        dq_world = -dq_world
                    dq_scaled = Quaternion((1.0, 0.0, 0.0, 0.0)).slerp(dq_world, 1.0 / gain)
                    pred_ctrl_q = (par_dq @ cache.ctrl_world_quat[bname]).normalized()
                    delta_local_q = (pred_ctrl_q.inverted() @ dq_scaled @ pred_ctrl_q).normalized()
                    new_rot_q = (b_rot_eff @ delta_local_q).normalized()
                    basis_new = Matrix.LocRotScale(b_loc, new_rot_q, b_scl)
                    _apply_basis_to_bone(rig, None, bname, basis_new, write_location=False, use_fast=use_fast)
                else:
                    pred_w_rot = par_dq.to_matrix() @ cur_w_rot
                    delta_rot = pred_w_rot.transposed() @ q_w.to_matrix()
                    new_rot_q = (b_rot_eff.to_matrix() @ delta_rot).to_quaternion()

                    if w_loc:
                        pred_p = Vector(world_pos[0]) + root_dmat @ (cache.eval_world_pos[bname] - cache.eval_world_pos[root_bname])
                        n_loc = b_loc + pred_w_rot.transposed() @ (p_w - pred_p)
                        basis_new = Matrix.LocRotScale(n_loc, new_rot_q, b_scl)
                        _apply_basis_to_bone(rig, None, bname, basis_new, write_location=True, use_fast=use_fast)
                    else:
                        basis_new = Matrix.LocRotScale(b_loc, new_rot_q, b_scl)
                        _apply_basis_to_bone(rig, None, bname, basis_new, write_location=False, use_fast=use_fast)
            written.append(bname)

        if sync_ik and mapping.ik_specs:
            written.extend(_fast_sync_ik_from_cache(
                rig, mapping, model, world_pos, world_quat, cache, ik_offsets, use_fast=use_fast,
            ))
        _tag_pose_geometry_only(rig)
        return written

    # Exact mode: level-by-level topological writeback with view_layer.update() per depth level
    depths: Dict[int, List[int]] = {}
    for i in range(model.n_bones):
        d = 0
        c = int(model.parent_idx[i])
        while c >= 0:
            d += 1
            c = int(model.parent_idx[c])
        depths.setdefault(d, []).append(i)

    wloc_flags = [_needs_translation_write(rig, mapping, model, i) for i in range(model.n_bones)]

    for depth in sorted(depths.keys()):
        bpy.context.view_layer.update()
        dg = bpy.context.evaluated_depsgraph_get()
        rig_eval = rig.evaluated_get(dg)
        for i in depths[depth]:
            role = model.bone_names[i]
            bname = mapping.role_to_bone[role]
            if bname in protected or bname not in rig.pose.bones or role in skip_set:
                continue
            p_w = Vector(world_pos[i])
            q_w = Quaternion(world_quat[i])
            gain = float(mapping.role_rot_gain.get(role, 1.0))
            if gain > 1.01 and role in mapping.role_tip_bone:
                cur_tip_q = role_eval_world_matrix(rig_eval, mapping, role).to_3x3().normalized().to_quaternion()
                dq_world = (q_w @ cur_tip_q.inverted()).normalized()
                if dq_world.w < 0.0:
                    dq_world = -dq_world
                dq_scaled = Quaternion((1.0, 0.0, 0.0, 0.0)).slerp(dq_world, 1.0 / gain)
                cur_ctrl_q = (rig_eval.matrix_world @ rig_eval.pose.bones[bname].matrix).to_3x3().normalized().to_quaternion()
                delta_local_q = (cur_ctrl_q.inverted() @ dq_scaled @ cur_ctrl_q).normalized()
                b_loc, b_rot, b_scl = rig.pose.bones[bname].matrix_basis.decompose()
                basis_new = Matrix.LocRotScale(b_loc, (b_rot @ delta_local_q).normalized(), b_scl)
                _apply_basis_to_bone(rig, rig_eval, bname, basis_new, write_location=False, use_fast=False)
            else:
                m_des_w = Matrix.Translation(p_w) @ q_w.to_matrix().to_4x4()
                w_loc = wloc_flags[i]
                basis_new = _world_to_basis_matrix(rig, rig_eval, bname, m_des_w, write_location=w_loc)
                _apply_basis_to_bone(rig, rig_eval, bname, basis_new, write_location=w_loc, use_fast=False)
            written.append(bname)

    bpy.context.view_layer.update()
    if sync_ik and mapping.ik_specs:
        written.extend(sync_active_ik_controllers(
            rig, mapping, model, world_pos, world_quat, ik_offsets, use_fast=False,
        ))
        bpy.context.view_layer.update()
    return written


def snapshot_bones(rig: bpy.types.Object, bone_names: Sequence[str]) -> Dict[str, dict]:
    snap = {}
    for bname in bone_names:
        pb = rig.pose.bones.get(bname)
        if pb is None:
            continue
        snap[bname] = {
            "location": tuple(float(v) for v in pb.location),
            "rotation_quaternion": tuple(float(v) for v in pb.rotation_quaternion),
            "rotation_euler": tuple(float(v) for v in pb.rotation_euler),
            "rotation_axis_angle": tuple(float(v) for v in pb.rotation_axis_angle),
            "rotation_mode": pb.rotation_mode,
        }
    return snap


def restore_bones(rig: bpy.types.Object, snap: Dict[str, dict]) -> None:
    for bname, vals in snap.items():
        pb = rig.pose.bones.get(bname)
        if pb is None:
            continue
        pb.location = vals["location"]
        pb.rotation_quaternion = vals["rotation_quaternion"]
        pb.rotation_euler = vals["rotation_euler"]
        pb.rotation_axis_angle = vals["rotation_axis_angle"]
    _tag_pose_geometry_only(rig)


def _ensure_action_and_bag(rig: bpy.types.Object, default_name: str = "FullBodyPose"):
    anim = rig.animation_data_create()
    action = anim.action
    if action is None:
        action = bpy.data.actions.new(name=default_name)
        anim.action = action
    slot = anim.action_slot
    if slot is None:
        slot = action.slots.new(id_type="OBJECT", name=rig.name)
        anim.action_slot = slot
    layer = action.layers[0] if action.layers else action.layers.new("Layer")
    strip = layer.strips[0] if layer.strips else layer.strips.new(type="KEYFRAME")
    bag = strip.channelbag(slot, ensure=True)
    return action, slot, bag


def keyframe_bones_to_action(
    rig: bpy.types.Object,
    bone_names: Sequence[str],
    frame: float,
    *,
    key_location_bones: Optional[set] = None,
    interpolation: str = "BEZIER",
    action_name: str = "FullBodyPose",
) -> int:
    """Insert clean keyframes onto active Blender 5.3 Action Slot for specified bones only."""
    _, _, bag = _ensure_action_and_bag(rig, default_name=action_name)
    loc_set = key_location_bones or set()
    written_curves = 0
    for bname in bone_names:
        pb = rig.pose.bones.get(bname)
        if pb is None:
            continue
        if bname in loc_set and not all(pb.lock_location):
            path = pb.path_from_id("location")
            for idx in range(3):
                if pb.lock_location[idx]:
                    continue
                fc = bag.fcurves.find(path, index=idx) or bag.fcurves.new(path, index=idx)
                kp = fc.keyframe_points.insert(frame, float(pb.location[idx]), options={"FAST"})
                kp.interpolation = interpolation
                fc.update()
                written_curves += 1
        if pb.rotation_mode == "QUATERNION":
            path = pb.path_from_id("rotation_quaternion")
            for idx in range(4):
                fc = bag.fcurves.find(path, index=idx) or bag.fcurves.new(path, index=idx)
                kp = fc.keyframe_points.insert(frame, float(pb.rotation_quaternion[idx]), options={"FAST"})
                kp.interpolation = interpolation
                fc.update()
                written_curves += 1
        elif pb.rotation_mode == "AXIS_ANGLE":
            path = pb.path_from_id("rotation_axis_angle")
            for idx in range(4):
                fc = bag.fcurves.find(path, index=idx) or bag.fcurves.new(path, index=idx)
                kp = fc.keyframe_points.insert(frame, float(pb.rotation_axis_angle[idx]), options={"FAST"})
                kp.interpolation = interpolation
                fc.update()
                written_curves += 1
        else:
            path = pb.path_from_id("rotation_euler")
            for idx in range(3):
                if pb.lock_rotation[idx]:
                    continue
                fc = bag.fcurves.find(path, index=idx) or bag.fcurves.new(path, index=idx)
                kp = fc.keyframe_points.insert(frame, float(pb.rotation_euler[idx]), options={"FAST"})
                kp.interpolation = interpolation
                fc.update()
                written_curves += 1
    return written_curves


def keyframe_bones_to_nla_layer(
    rig: bpy.types.Object,
    bone_names: Sequence[str],
    frame: float,
    before_snapshot: Dict[str, dict],
    *,
    key_location_bones: Optional[set] = None,
    layer_name: str = "FullBodyPose_Layer",
    blend_window: float = 4.0,
    relative_pose: bool = False,
) -> dict:
    """Commit pose delta non-destructively into a managed NLA correction layer via production_layers."""
    from .. import production_layers

    # A REPLACE strip containing the middle pose at both ends freezes a
    # moving target, causing a snap at the boundaries. For an IK correction
    # key a local offset that fades back to the live motion at both ends.
    loc_set = key_location_bones or set()
    channels = []
    start = float(frame) - max(1.0, float(blend_window))
    end = float(frame) + max(1.0, float(blend_window))

    for bname in bone_names:
        pb = rig.pose.bones.get(bname)
        prev = before_snapshot.get(bname)
        if pb is None or prev is None:
            continue
        if bname in loc_set and not all(pb.lock_location):
            path = pb.path_from_id("location")
            for idx in range(3):
                if pb.lock_location[idx]:
                    continue
                val = float(pb.location[idx])
                old = float(prev["location"][idx])
                if abs(val - old) > 1e-6:
                    channels.append({
                        "path": path, "index": idx, "interpolation": "BEZIER",
                        "keys": [{"frame": start, "value": old}, {"frame": float(frame), "value": val}, {"frame": end, "value": old}],
                    })
        if pb.rotation_mode == "QUATERNION":
            path = pb.path_from_id("rotation_quaternion")
            if any(abs(float(pb.rotation_quaternion[i]) - float(prev["rotation_quaternion"][i])) > 1e-6 for i in range(4)):
                for idx in range(4):
                    old = float(prev["rotation_quaternion"][idx])
                    val = float(pb.rotation_quaternion[idx])
                    channels.append({
                        "path": path, "index": idx, "interpolation": "BEZIER",
                        "keys": [{"frame": start, "value": old}, {"frame": float(frame), "value": val}, {"frame": end, "value": old}],
                    })
        elif pb.rotation_mode != "AXIS_ANGLE":
            path = pb.path_from_id("rotation_euler")
            for idx in range(3):
                if pb.lock_rotation[idx]:
                    continue
                val = float(pb.rotation_euler[idx])
                old = float(prev["rotation_euler"][idx])
                if abs(val - old) > 1e-6:
                    channels.append({
                        "path": path, "index": idx, "interpolation": "BEZIER",
                        "keys": [{"frame": start, "value": old}, {"frame": float(frame), "value": val}, {"frame": end, "value": old}],
                    })

    if not channels:
        return {"status": "unchanged", "layer": layer_name, "channels": 0}

    # Restore pre-solve pose so production_layers captures the clean baseline into its reference track,
    # guaranteeing muting the correction layer restores the exact original pose!
    solved_snap = snapshot_bones(rig, bone_names)
    restore_bones(rig, before_snapshot)
    bpy.context.view_layer.update()
    try:
        state = production_layers._state(rig)
        existing_layer = layer_name if (layer_name and layer_name in state.get("layers", {})) else None
        blend_type = "REPLACE"
        if relative_pose:
            if existing_layer:
                # A named edit already has its own blend mode and boundaries.
                # Preserve its actual side keys instead of copying the center.
                _, clip = production_layers._track(rig.animation_data, existing_layer)
                if clip.blend_type != "REPLACE":
                    from .. import native
                    native.fail("CONFLICT", "Use a new layer for a relative IK correction")
                scene = bpy.context.scene
                saved = (scene.frame_current, scene.frame_subframe)
                try:
                    for t, at in ((start, 0), (end, 2)):
                        scene.frame_set(math.floor(t), subframe=t % 1)
                        for channel in channels:
                            values = rig.path_resolve(channel["path"])
                            channel["keys"][at]["value"] = float(values[channel["index"]])
                finally:
                    scene.frame_set(saved[0], subframe=saved[1])
            else:
                blend_type = "COMBINE"
                quaternions = {}
                for channel in channels:
                    path, keys = channel["path"], channel["keys"]
                    if path.endswith(".rotation_quaternion"):
                        quaternions.setdefault(path, {})[channel["index"]] = keys
                        continue
                    delta = keys[1]["value"] - keys[0]["value"]
                    if path.endswith(".rotation_euler"):
                        delta = math.remainder(delta, math.tau)
                    keys[0]["value"] = keys[2]["value"] = 0.0
                    keys[1]["value"] = delta
                for components in quaternions.values():
                    a, b = (Quaternion([components[i][point]["value"] for i in range(4)])
                            for point in (0, 1))
                    delta = a.normalized().inverted() @ b.normalized()
                    if delta.w < 0:
                        delta.negate()
                    for i, keys in components.items():
                        keys[0]["value"] = keys[2]["value"] = float(i == 0)
                        keys[1]["value"] = float(delta[i])
        res = production_layers.apply(
            rig, start=start, end=end, channels=channels,
            layer_name=existing_layer, blend_type=blend_type,
        )
    except Exception:
        restore_bones(rig, solved_snap)
        raise
    return res

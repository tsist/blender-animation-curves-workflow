# SPDX-License-Identifier: GPL-3.0-or-later
"""Topology-agnostic Pink-style whole-body differential QP-IK solver.

Dispatches to native C99 + MIT DAQP DLL when available, with a mathematically aligned
pure-NumPy projected Gauss-Newton / penalty fallback for zero-binary portability.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from . import native_bridge as nb

JOINT_FREE_6DOF = 0
JOINT_EULER_XYZ = 1

TASK_POS_L3 = 0
TASK_ROT_L3 = 1
TASK_FRAME6D_L3 = 2
TASK_LOOKAT_L3 = 3
TASK_POS_L2_ANCHOR = 4
TASK_ROT_L2_ANCHOR = 5
TASK_FRAME6D_L2_ANCHOR = 6


@dataclass
class ArticulatedModel:
    """Topology-agnostic articulated tree (humanoid, C94, Rigify, generic FK, quadruped)."""
    bone_names: List[str]
    parent_idx: np.ndarray        # (B,) int32, parent[i] < i, root = -1
    joint_type: np.ndarray        # (B,) int32
    dof_offset: np.ndarray        # (B,) int32
    dof_count: np.ndarray         # (B,) int32
    dof_axis: np.ndarray          # (D,) int32
    rest_pos: np.ndarray          # (B, 3) float64
    rest_quat: np.ndarray         # (B, 4) float64 (wxyz)
    bone_mass: np.ndarray         # (B,) float64
    bone_com_local: np.ndarray    # (B, 3) float64
    q_min: np.ndarray             # (D,) float64
    q_max: np.ndarray             # (D,) float64
    stiffness: np.ndarray         # (D,) float64
    posture_weight: np.ndarray    # (D,) float64
    bone_index: Dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.parent_idx = np.ascontiguousarray(self.parent_idx, dtype=np.int32)
        self.joint_type = np.ascontiguousarray(self.joint_type, dtype=np.int32)
        self.dof_offset = np.ascontiguousarray(self.dof_offset, dtype=np.int32)
        self.dof_count = np.ascontiguousarray(self.dof_count, dtype=np.int32)
        self.dof_axis = np.ascontiguousarray(self.dof_axis, dtype=np.int32)
        self.rest_pos = np.ascontiguousarray(self.rest_pos, dtype=np.float64)
        self.rest_quat = np.ascontiguousarray(self.rest_quat, dtype=np.float64)
        self.bone_mass = np.ascontiguousarray(self.bone_mass, dtype=np.float64)
        self.bone_com_local = np.ascontiguousarray(self.bone_com_local, dtype=np.float64)
        self.q_min = np.ascontiguousarray(self.q_min, dtype=np.float64)
        self.q_max = np.ascontiguousarray(self.q_max, dtype=np.float64)
        self.stiffness = np.ascontiguousarray(self.stiffness, dtype=np.float64)
        self.posture_weight = np.ascontiguousarray(self.posture_weight, dtype=np.float64)
        if not self.bone_index:
            self.bone_index = {name: i for i, name in enumerate(self.bone_names)}

    @property
    def n_bones(self) -> int:
        return int(len(self.bone_names))

    @property
    def n_dofs(self) -> int:
        return int(len(self.dof_axis))


@dataclass
class SpatialTask:
    bone_idx: int
    task_type: int
    local_offset: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    target_pos: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    target_quat: Tuple[float, float, float, float] = (1.0, 0.0, 0.0, 0.0)
    weight_pos: float = 100.0
    weight_rot: float = 20.0


@dataclass
class FloorContactPoint:
    bone_idx: int
    local_offset: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    radius: float = 0.0


@dataclass
class BodyCapsule:
    bone_idx: int
    a_local: Tuple[float, float, float]
    b_local: Tuple[float, float, float]
    radius: float


@dataclass
class SelfCollisionPair:
    point_bone_idx: int
    point_local: Tuple[float, float, float]
    point_radius: float
    capsule_idx: int


@dataclass
class SolveConfig:
    max_iters: int = 8
    damping: float = 0.12
    max_pos_step: float = 0.25
    max_rot_step: float = 0.35
    tol_pos: float = 2e-4
    tol_rot: float = 1e-3
    use_com: bool = False
    com_target: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    com_weight_xy: float = 15.0
    com_weight_z: float = 0.0
    floor_z: float = 0.0
    prior_strength: float = 0.0
    force_numpy: bool = False


@dataclass
class SolveResult:
    ok: bool
    backend: str
    root_pos: np.ndarray
    root_quat: np.ndarray
    q: np.ndarray
    world_pos: np.ndarray
    world_quat: np.ndarray
    iters_done: int
    daqp_total_iters: int
    max_l2_pos_err_m: float
    max_l3_pos_err_m: float
    max_rot_err_rad: float
    min_floor_clearance_m: float
    min_self_col_clearance_m: float
    soft_fallback_count: int


# ---------------- Pure-NumPy math helpers (for fallback & utilities) ----------------

def quat_normalize_np(q: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(q))
    if n > 1e-12:
        return q / n
    return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64)


def quat_mul_np(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.array([
        a[0]*b[0] - a[1]*b[1] - a[2]*b[2] - a[3]*b[3],
        a[0]*b[1] + a[1]*b[0] + a[2]*b[3] - a[3]*b[2],
        a[0]*b[2] - a[1]*b[3] + a[2]*b[0] + a[3]*b[1],
        a[0]*b[3] + a[1]*b[2] - a[2]*b[1] + a[3]*b[0],
    ], dtype=np.float64)


def quat_exp_np(w: np.ndarray) -> np.ndarray:
    ang = float(np.linalg.norm(w))
    half = 0.5 * ang
    s = (math.sin(half) / ang) if ang > 1e-8 else (0.5 - ang * ang / 48.0)
    return quat_normalize_np(np.array([math.cos(half), w[0]*s, w[1]*s, w[2]*s], dtype=np.float64))


def quat_to_mat3_np(q: np.ndarray) -> np.ndarray:
    w, x, y, z = q
    xx, yy, zz = x*x, y*y, z*z
    xy, xz, yz = x*y, x*z, y*z
    wx, wy, wz = w*x, w*y, w*z
    return np.array([
        [1.0 - 2.0*(yy + zz), 2.0*(xy - wz),       2.0*(xz + wy)],
        [2.0*(xy + wz),       1.0 - 2.0*(xx + zz), 2.0*(yz - wx)],
        [2.0*(xz - wy),       2.0*(yz + wx),       1.0 - 2.0*(xx + yy)],
    ], dtype=np.float64)


def mat3_to_quat_np(R: np.ndarray) -> np.ndarray:
    tr = float(R[0, 0] + R[1, 1] + R[2, 2])
    if tr > 0.0:
        s = math.sqrt(tr + 1.0) * 2.0
        q = np.array([0.25*s, (R[2, 1] - R[1, 2])/s, (R[0, 2] - R[2, 0])/s, (R[1, 0] - R[0, 1])/s])
    elif R[0, 0] > R[1, 1] and R[0, 0] > R[2, 2]:
        s = math.sqrt(1.0 + R[0, 0] - R[1, 1] - R[2, 2]) * 2.0
        q = np.array([(R[2, 1] - R[1, 2])/s, 0.25*s, (R[0, 1] + R[1, 0])/s, (R[0, 2] + R[2, 0])/s])
    elif R[1, 1] > R[2, 2]:
        s = math.sqrt(1.0 + R[1, 1] - R[0, 0] - R[2, 2]) * 2.0
        q = np.array([(R[0, 2] - R[2, 0])/s, (R[0, 1] + R[1, 0])/s, 0.25*s, (R[1, 2] + R[2, 1])/s])
    else:
        s = math.sqrt(1.0 + R[2, 2] - R[0, 0] - R[1, 1]) * 2.0
        q = np.array([(R[1, 0] - R[0, 1])/s, (R[0, 2] + R[2, 0])/s, (R[1, 2] + R[2, 1])/s, 0.25*s])
    return quat_normalize_np(q)


def euler_xyz_to_mat3_np(ex: float, ey: float, ez: float) -> np.ndarray:
    cx, sx = math.cos(ex), math.sin(ex)
    cy, sy = math.cos(ey), math.sin(ey)
    cz, sz = math.cos(ez), math.sin(ez)
    return np.array([
        [cz*cy, cz*sy*sx - sz*cx, cz*sy*cx + sz*sx],
        [sz*cy, sz*sy*sx + cz*cx, sz*sy*cx - cz*sx],
        [-sy,   cy*sx,            cy*cx],
    ], dtype=np.float64)


def mat3_to_euler_xyz_np(R: np.ndarray) -> Tuple[float, float, float]:
    """Extract XYZ Euler (matching R = Rz @ Ry @ Rx) safely."""
    sy = max(-1.0, min(1.0, -float(R[2, 0])))
    ey = math.asin(sy)
    cy = math.cos(ey)
    if abs(cy) > 1e-6:
        ex = math.atan2(float(R[2, 1]), float(R[2, 2]))
        ez = math.atan2(float(R[1, 0]), float(R[0, 0]))
    else:
        ex = math.atan2(-float(R[1, 2]), float(R[1, 1]))
        ez = 0.0
    return ex, ey, ez


def rot_error_world_np(q_target: np.ndarray, q_cur: np.ndarray) -> np.ndarray:
    q_inv = np.array([q_cur[0], -q_cur[1], -q_cur[2], -q_cur[3]], dtype=np.float64)
    dq = quat_mul_np(q_target, q_inv)
    if dq[0] < 0.0:
        dq = -dq
    vn = float(np.linalg.norm(dq[1:]))
    if vn < 1e-10:
        return 2.0 * dq[1:]
    ang = 2.0 * math.atan2(vn, max(-1.0, min(1.0, float(dq[0]))))
    return dq[1:] * (ang / vn)


def _clamp_norm_np(v: np.ndarray, max_len: float) -> np.ndarray:
    n = float(np.linalg.norm(v))
    if n > max_len and n > 1e-12:
        return v * (max_len / n)
    return v


def compute_fk_np(
    model: ArticulatedModel,
    root_pos: np.ndarray,
    root_quat: np.ndarray,
    q: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    B, D = model.n_bones, model.n_dofs
    w_pos = np.zeros((B, 3), dtype=np.float64)
    w_rot = np.zeros((B, 3, 3), dtype=np.float64)
    w_quat = np.zeros((B, 4), dtype=np.float64)
    dof_u = np.zeros((D, 3), dtype=np.float64)

    for i in range(B):
        p = int(model.parent_idx[i])
        off = int(model.dof_offset[i])
        cnt = int(model.dof_count[i])
        if int(model.joint_type[i]) == JOINT_FREE_6DOF and p < 0:
            w_pos[i] = root_pos
            w_quat[i] = quat_normalize_np(root_quat)
            w_rot[i] = quat_to_mat3_np(w_quat[i])
            for k in range(cnt):
                ax = int(model.dof_axis[off + k])
                if 0 <= ax < 3:
                    dof_u[off + k, ax] = 1.0
                elif 3 <= ax < 6:
                    dof_u[off + k, ax - 3] = 1.0
            continue

        R_rest = quat_to_mat3_np(model.rest_quat[i])
        if p >= 0:
            w_pos[i] = w_pos[p] + w_rot[p] @ model.rest_pos[i]
            R_base = w_rot[p] @ R_rest
        else:
            w_pos[i] = model.rest_pos[i]
            R_base = R_rest

        ex = ey = ez = 0.0
        for k in range(cnt):
            ax = int(model.dof_axis[off + k])
            val = float(q[off + k])
            if ax == 0:
                ex = val
            elif ax == 1:
                ey = val
            elif ax == 2:
                ez = val
        R_loc = euler_xyz_to_mat3_np(ex, ey, ez)
        w_rot[i] = R_base @ R_loc
        w_quat[i] = mat3_to_quat_np(w_rot[i])

        cz, sz = math.cos(ez), math.sin(ez)
        cy, sy = math.cos(ey), math.sin(ey)
        axes_loc = (
            np.array([cz * cy, sz * cy, -sy], dtype=np.float64),
            np.array([-sz, cz, 0.0], dtype=np.float64),
            np.array([0.0, 0.0, 1.0], dtype=np.float64),
        )
        for k in range(cnt):
            ax = int(model.dof_axis[off + k])
            if 0 <= ax < 3:
                dof_u[off + k] = R_base @ axes_loc[ax]
    return w_pos, w_rot, w_quat, dof_u


def _point_jacobian_np(
    model: ArticulatedModel,
    b: int,
    p_eff: np.ndarray,
    w_pos: np.ndarray,
    dof_u: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray]:
    D = model.n_dofs
    Jp = np.zeros((3, D), dtype=np.float64)
    Jr = np.zeros((3, D), dtype=np.float64)
    cur = b
    while cur >= 0:
        off = int(model.dof_offset[cur])
        cnt = int(model.dof_count[cur])
        r = p_eff - w_pos[cur]
        is_free = int(model.joint_type[cur]) == JOINT_FREE_6DOF and int(model.parent_idx[cur]) < 0
        for k in range(cnt):
            j = off + k
            u = dof_u[j]
            ax = int(model.dof_axis[j])
            if is_free and ax < 3:
                Jp[:, j] = u
            else:
                Jp[:, j] = np.cross(u, r)
                Jr[:, j] = u
        cur = int(model.parent_idx[cur])
    return Jp, Jr


def _closest_pt_seg_np(P: np.ndarray, A: np.ndarray, B: np.ndarray) -> np.ndarray:
    ab = B - A
    ab2 = float(np.dot(ab, ab))
    t = max(0.0, min(1.0, float(np.dot(P - A, ab)) / ab2)) if ab2 > 1e-12 else 0.0
    return A + ab * t


def _solve_numpy_fallback(
    model: ArticulatedModel,
    root_pos: np.ndarray,
    root_quat: np.ndarray,
    q: np.ndarray,
    q_ref: Optional[np.ndarray],
    q_prior: Optional[np.ndarray],
    dof_frozen: Optional[np.ndarray],
    tasks: Sequence[SpatialTask],
    floor_points: Sequence[FloorContactPoint],
    capsules: Sequence[BodyCapsule],
    col_pairs: Sequence[SelfCollisionPair],
    cfg: SolveConfig,
) -> SolveResult:
    """Mathematically aligned pure-NumPy active-penalty fallback when C99 DLL is absent."""
    B, D = model.n_bones, model.n_dofs
    rpos = root_pos.astype(np.float64).copy()
    rquat = quat_normalize_np(root_quat.astype(np.float64).copy())
    q_cur = q.astype(np.float64).copy()
    total_mass = float(np.sum(np.maximum(model.bone_mass, 0.0)))
    prior_s = max(0.0, min(1.0, float(cfg.prior_strength)))

    iters_done = 0
    for it in range(max(1, cfg.max_iters)):
        w_pos, w_rot, w_quat, dof_u = compute_fk_np(model, rpos, rquat, q_cur)
        H = np.diag(cfg.damping * np.maximum(model.stiffness, 1e-4))
        f = np.zeros(D, dtype=np.float64)

        if q_ref is not None:
            tq = q_ref.copy()
            if q_prior is not None and prior_s > 0.0:
                tq = (1.0 - prior_s) * tq + prior_s * q_prior
            eq = np.clip(tq - q_cur, -cfg.max_rot_step, cfg.max_rot_step)
            H += np.diag(model.posture_weight)
            f -= model.posture_weight * eq

        if dof_frozen is not None:
            for j in range(D):
                if dof_frozen[j]:
                    H[j, j] += 1e6

        max_l2 = 0.0
        max_l3 = 0.0
        max_rot = 0.0

        for t in tasks:
            b = t.bone_idx
            if b < 0 or b >= B:
                continue
            off_w = w_rot[b] @ np.asarray(t.local_offset, dtype=np.float64)
            p_eff = w_pos[b] if t.task_type == TASK_LOOKAT_L3 else (w_pos[b] + off_w)
            Jp, Jr = _point_jacobian_np(model, b, p_eff, w_pos, dof_u)

            if t.task_type in (TASK_POS_L3, TASK_FRAME6D_L3, TASK_POS_L2_ANCHOR, TASK_FRAME6D_L2_ANCHOR):
                ep = np.asarray(t.target_pos, dtype=np.float64) - p_eff
                en = float(np.linalg.norm(ep))
                if t.task_type in (TASK_POS_L2_ANCHOR, TASK_FRAME6D_L2_ANCHOR):
                    max_l2 = max(max_l2, en)
                    w = max(t.weight_pos, 1e7)
                else:
                    max_l3 = max(max_l3, en)
                    w = t.weight_pos
                ep = _clamp_norm_np(ep, cfg.max_pos_step)
                H += w * (Jp.T @ Jp)
                f -= w * (Jp.T @ ep)

            if t.task_type in (TASK_ROT_L3, TASK_FRAME6D_L3, TASK_ROT_L2_ANCHOR, TASK_FRAME6D_L2_ANCHOR):
                er = rot_error_world_np(np.asarray(t.target_quat, dtype=np.float64), w_quat[b])
                max_rot = max(max_rot, float(np.linalg.norm(er)))
                w = max(t.weight_rot, 2e6) if t.task_type in (TASK_ROT_L2_ANCHOR, TASK_FRAME6D_L2_ANCHOR) else t.weight_rot
                er = _clamp_norm_np(er, cfg.max_rot_step)
                H += w * (Jr.T @ Jr)
                f -= w * (Jr.T @ er)

            if t.task_type == TASK_LOOKAT_L3:
                d_cur = w_rot[b] @ np.asarray(t.local_offset, dtype=np.float64)
                dn = float(np.linalg.norm(d_cur))
                to_tar = np.asarray(t.target_pos, dtype=np.float64) - p_eff
                tn = float(np.linalg.norm(to_tar))
                if dn > 1e-12 and tn > 1e-6:
                    d_cur /= dn
                    to_tar /= tn
                    c = np.cross(d_cur, to_tar)
                    s = float(np.linalg.norm(c))
                    dot = max(-1.0, min(1.0, float(np.dot(d_cur, to_tar))))
                    er = (c * (math.atan2(s, dot) / s)) if s > 1e-9 else np.zeros(3)
                    max_rot = max(max_rot, float(np.linalg.norm(er)))
                    er = _clamp_norm_np(er, cfg.max_rot_step)
                    w = t.weight_rot if t.weight_rot > 0 else t.weight_pos
                    H += w * (Jr.T @ Jr)
                    f -= w * (Jr.T @ er)

        if cfg.use_com and total_mass > 1e-12:
            com = np.zeros(3)
            Jcom = np.zeros((3, D))
            for i in range(B):
                mi = float(model.bone_mass[i])
                if mi <= 0.0:
                    continue
                wi = mi / total_mass
                pc = w_pos[i] + w_rot[i] @ model.bone_com_local[i]
                com += wi * pc
                Jp_c, _ = _point_jacobian_np(model, i, pc, w_pos, dof_u)
                Jcom += wi * Jp_c
            ecom = _clamp_norm_np(np.asarray(cfg.com_target, dtype=np.float64) - com, cfg.max_pos_step)
            if cfg.com_weight_xy > 0.0:
                H += cfg.com_weight_xy * (Jcom[:2].T @ Jcom[:2])
                f -= cfg.com_weight_xy * (Jcom[:2].T @ ecom[:2])
            if cfg.com_weight_z > 0.0:
                H += cfg.com_weight_z * np.outer(Jcom[2], Jcom[2])
                f -= cfg.com_weight_z * Jcom[2] * ecom[2]

        min_floor = 1e6
        for fp in floor_points:
            b = fp.bone_idx
            pw = w_pos[b] + w_rot[b] @ np.asarray(fp.local_offset, dtype=np.float64)
            clear = float(pw[2] - (cfg.floor_z + fp.radius))
            min_floor = min(min_floor, clear)
            if clear < 0.0:
                Jp_f, _ = _point_jacobian_np(model, b, pw, w_pos, dof_u)
                jz = Jp_f[2]
                req = min(-clear, cfg.max_pos_step)
                H += 1e6 * np.outer(jz, jz)
                f -= 1e6 * jz * req

        min_col = 1e6
        if capsules and col_pairs:
            cap_w = [
                (w_pos[c.bone_idx] + w_rot[c.bone_idx] @ np.asarray(c.a_local),
                 w_pos[c.bone_idx] + w_rot[c.bone_idx] @ np.asarray(c.b_local),
                 c.radius, c.bone_idx)
                for c in capsules
            ]
            for cp in col_pairs:
                ca, cb, crad, cbone = cap_w[cp.capsule_idx]
                pw = w_pos[cp.point_bone_idx] + w_rot[cp.point_bone_idx] @ np.asarray(cp.point_local)
                qw = _closest_pt_seg_np(pw, ca, cb)
                diff = pw - qw
                dist = float(np.linalg.norm(diff))
                clear = dist - (crad + cp.point_radius)
                min_col = min(min_col, clear)
                if clear < 0.0:
                    nrm = diff / dist if dist > 1e-6 else np.array([0.0, -1.0, 0.0])
                    Jp1, _ = _point_jacobian_np(model, cp.point_bone_idx, pw, w_pos, dof_u)
                    Jp2, _ = _point_jacobian_np(model, cbone, qw, w_pos, dof_u)
                    row = nrm @ (Jp1 - Jp2)
                    req = min(-clear, cfg.max_pos_step)
                    H += 5e4 * np.outer(row, row)
                    f -= 5e4 * row * req

        if it > 0 and max_l2 <= cfg.tol_pos and max_l3 <= cfg.tol_pos and max_rot <= cfg.tol_rot and min_floor >= -1e-4:
            break

        # Active-set box-bounded solve for pure-NumPy fallback (3 passes)
        lb = np.full(D, -cfg.max_rot_step, dtype=np.float64)
        ub = np.full(D, cfg.max_rot_step, dtype=np.float64)
        for i in range(B):
            off = int(model.dof_offset[i])
            cnt = int(model.dof_count[i])
            is_free = int(model.joint_type[i]) == JOINT_FREE_6DOF and int(model.parent_idx[i]) < 0
            for k in range(cnt):
                j = off + k
                ax = int(model.dof_axis[j])
                smax = cfg.max_pos_step if (is_free and ax < 3) else cfg.max_rot_step
                if dof_frozen is not None and dof_frozen[j]:
                    lb[j] = ub[j] = 0.0
                elif is_free:
                    lb[j], ub[j] = -smax, smax
                else:
                    lo = float(model.q_min[j] - q_cur[j])
                    hi = float(model.q_max[j] - q_cur[j])
                    lb[j] = max(-smax, min(smax, lo))
                    ub[j] = max(-smax, min(smax, hi))
                    if lb[j] > ub[j]:
                        lb[j] = ub[j]

        fixed = (ub - lb) < 1e-12
        dq = np.where(fixed, lb, 0.0)
        for _as in range(4):
            free_idx = np.flatnonzero(~fixed)
            if free_idx.size == 0:
                break
            H_ff = H[np.ix_(free_idx, free_idx)]
            rhs = -f[free_idx]
            if np.any(fixed):
                fix_idx = np.flatnonzero(fixed)
                rhs = rhs - H[np.ix_(free_idx, fix_idx)] @ dq[fix_idx]
            try:
                dq_f = np.linalg.solve(H_ff, rhs)
            except np.linalg.LinAlgError:
                dq_f = np.linalg.lstsq(H_ff + 1e-4 * np.eye(free_idx.size), rhs, rcond=None)[0]
            dq_f = np.nan_to_num(dq_f, nan=0.0, posinf=0.0, neginf=0.0)
            dq[free_idx] = dq_f
            viol_lo = (~fixed) & (dq < lb - 1e-9)
            viol_hi = (~fixed) & (dq > ub + 1e-9)
            if not (np.any(viol_lo) or np.any(viol_hi)):
                break
            dq[viol_lo] = lb[viol_lo]
            dq[viol_hi] = ub[viol_hi]
            fixed = fixed | viol_lo | viol_hi

        dq = np.clip(dq, lb, ub)
        iters_done = it + 1

        for i in range(B):
            off = int(model.dof_offset[i])
            cnt = int(model.dof_count[i])
            if int(model.joint_type[i]) == JOINT_FREE_6DOF and int(model.parent_idx[i]) < 0:
                dw = np.zeros(3)
                for k in range(cnt):
                    j = off + k
                    ax = int(model.dof_axis[j])
                    if ax < 3:
                        rpos[ax] += float(np.clip(dq[j], -cfg.max_pos_step, cfg.max_pos_step))
                    else:
                        dw[ax - 3] += float(np.clip(dq[j], -cfg.max_rot_step, cfg.max_rot_step))
                rquat = quat_normalize_np(quat_mul_np(quat_exp_np(dw), rquat))
            else:
                for k in range(cnt):
                    j = off + k
                    step = float(np.clip(dq[j], -cfg.max_rot_step, cfg.max_rot_step))
                    q_cur[j] = float(np.clip(q_cur[j] + step, model.q_min[j], model.q_max[j]))

        if float(np.max(np.abs(dq))) < 1e-6:
            break

    w_pos, w_rot, w_quat, _ = compute_fk_np(model, rpos, rquat, q_cur)
    max_l2 = max_l3 = max_rot = 0.0
    for t in tasks:
        b = t.bone_idx
        p_eff = w_pos[b] + w_rot[b] @ np.asarray(t.local_offset)
        if t.task_type in (TASK_POS_L2_ANCHOR, TASK_FRAME6D_L2_ANCHOR):
            max_l2 = max(max_l2, float(np.linalg.norm(np.asarray(t.target_pos) - p_eff)))
        if t.task_type in (TASK_POS_L3, TASK_FRAME6D_L3):
            max_l3 = max(max_l3, float(np.linalg.norm(np.asarray(t.target_pos) - p_eff)))
        if t.task_type in (TASK_ROT_L3, TASK_FRAME6D_L3, TASK_ROT_L2_ANCHOR, TASK_FRAME6D_L2_ANCHOR):
            max_rot = max(max_rot, float(np.linalg.norm(rot_error_world_np(np.asarray(t.target_quat), w_quat[b]))))
    min_floor = min(
        (float((w_pos[fp.bone_idx] + w_rot[fp.bone_idx] @ np.asarray(fp.local_offset))[2] - (cfg.floor_z + fp.radius))
         for fp in floor_points),
        default=1e6,
    )
    min_col = 1e6
    if capsules and col_pairs:
        cap_w = [
            (w_pos[c.bone_idx] + w_rot[c.bone_idx] @ np.asarray(c.a_local),
             w_pos[c.bone_idx] + w_rot[c.bone_idx] @ np.asarray(c.b_local), c.radius)
            for c in capsules
        ]
        for cp in col_pairs:
            ca, cb, crad = cap_w[cp.capsule_idx]
            pw = w_pos[cp.point_bone_idx] + w_rot[cp.point_bone_idx] @ np.asarray(cp.point_local)
            qw = _closest_pt_seg_np(pw, ca, cb)
            min_col = min(min_col, float(np.linalg.norm(pw - qw) - (crad + cp.point_radius)))

    return SolveResult(
        ok=True,
        backend="numpy_fallback",
        root_pos=rpos,
        root_quat=rquat,
        q=q_cur,
        world_pos=w_pos,
        world_quat=w_quat,
        iters_done=iters_done,
        daqp_total_iters=0,
        max_l2_pos_err_m=max_l2,
        max_l3_pos_err_m=max_l3,
        max_rot_err_rad=max_rot,
        min_floor_clearance_m=min_floor,
        min_self_col_clearance_m=min_col,
        soft_fallback_count=0,
    )


def solve_fullbody(
    model: ArticulatedModel,
    root_pos: Sequence[float],
    root_quat: Sequence[float],
    q: Sequence[float],
    *,
    q_ref: Optional[np.ndarray] = None,
    q_prior: Optional[np.ndarray] = None,
    dof_frozen: Optional[np.ndarray] = None,
    tasks: Sequence[SpatialTask] = (),
    floor_points: Sequence[FloorContactPoint] = (),
    capsules: Sequence[BodyCapsule] = (),
    col_pairs: Sequence[SelfCollisionPair] = (),
    config: Optional[SolveConfig] = None,
) -> SolveResult:
    """Solve whole-body differential QP-IK via native C99+DAQP (or transparent NumPy fallback)."""
    cfg = config or SolveConfig()
    rpos = np.ascontiguousarray(root_pos, dtype=np.float64).copy()
    rquat = np.ascontiguousarray(root_quat, dtype=np.float64).copy()
    q_arr = np.ascontiguousarray(q, dtype=np.float64).copy()
    q_ref_arr = np.ascontiguousarray(q_ref, dtype=np.float64) if q_ref is not None else q_arr.copy()
    q_prior_arr = np.ascontiguousarray(q_prior, dtype=np.float64) if q_prior is not None else None
    frozen_arr = (
        np.ascontiguousarray(dof_frozen, dtype=np.uint8)
        if dof_frozen is not None
        else np.zeros(model.n_dofs, dtype=np.uint8)
    )

    lib = None if cfg.force_numpy else nb.load_native_lib()
    if lib is None:
        return _solve_numpy_fallback(
            model, rpos, rquat, q_arr, q_ref_arr, q_prior_arr, frozen_arr,
            tasks, floor_points, capsules, col_pairs, cfg,
        )

    n_tasks = len(tasks)
    task_bone = np.ascontiguousarray([t.bone_idx for t in tasks], dtype=np.int32)
    task_type = np.ascontiguousarray([t.task_type for t in tasks], dtype=np.int32)
    task_local = np.ascontiguousarray([t.local_offset for t in tasks], dtype=np.float64).reshape(-1) if n_tasks else np.zeros(0, dtype=np.float64)
    task_tpos = np.ascontiguousarray([t.target_pos for t in tasks], dtype=np.float64).reshape(-1) if n_tasks else np.zeros(0, dtype=np.float64)
    task_tquat = np.ascontiguousarray([t.target_quat for t in tasks], dtype=np.float64).reshape(-1) if n_tasks else np.zeros(0, dtype=np.float64)
    task_wpos = np.ascontiguousarray([t.weight_pos for t in tasks], dtype=np.float64)
    task_wrot = np.ascontiguousarray([t.weight_rot for t in tasks], dtype=np.float64)

    com_t = np.ascontiguousarray(cfg.com_target, dtype=np.float64)

    n_fp = len(floor_points)
    fp_bone = np.ascontiguousarray([fp.bone_idx for fp in floor_points], dtype=np.int32)
    fp_local = np.ascontiguousarray([fp.local_offset for fp in floor_points], dtype=np.float64).reshape(-1) if n_fp else np.zeros(0, dtype=np.float64)
    fp_rad = np.ascontiguousarray([fp.radius for fp in floor_points], dtype=np.float64)

    n_cap = len(capsules)
    cap_bone = np.ascontiguousarray([c.bone_idx for c in capsules], dtype=np.int32)
    cap_a = np.ascontiguousarray([c.a_local for c in capsules], dtype=np.float64).reshape(-1) if n_cap else np.zeros(0, dtype=np.float64)
    cap_b = np.ascontiguousarray([c.b_local for c in capsules], dtype=np.float64).reshape(-1) if n_cap else np.zeros(0, dtype=np.float64)
    cap_r = np.ascontiguousarray([c.radius for c in capsules], dtype=np.float64)

    n_cp = len(col_pairs)
    cp_bone = np.ascontiguousarray([cp.point_bone_idx for cp in col_pairs], dtype=np.int32)
    cp_loc = np.ascontiguousarray([cp.point_local for cp in col_pairs], dtype=np.float64).reshape(-1) if n_cp else np.zeros(0, dtype=np.float64)
    cp_rad = np.ascontiguousarray([cp.point_radius for cp in col_pairs], dtype=np.float64)
    cp_cidx = np.ascontiguousarray([cp.capsule_idx for cp in col_pairs], dtype=np.int32)

    out_wpos = np.zeros((model.n_bones, 3), dtype=np.float64)
    out_wquat = np.zeros((model.n_bones, 4), dtype=np.float64)
    out_stats = np.zeros(8, dtype=np.float64)

    rc = int(lib.fbik_solve_fullbody(
        model.n_bones, model.n_dofs,
        nb._i32ptr(model.parent_idx), nb._i32ptr(model.joint_type),
        nb._i32ptr(model.dof_offset), nb._i32ptr(model.dof_count), nb._i32ptr(model.dof_axis),
        nb._dptr(model.rest_pos), nb._dptr(model.rest_quat),
        nb._dptr(model.bone_mass), nb._dptr(model.bone_com_local),
        nb._dptr(rpos), nb._dptr(rquat), nb._dptr(q_arr),
        nb._dptr(model.q_min), nb._dptr(model.q_max),
        nb._dptr(q_ref_arr), nb._dptr(q_prior_arr), float(cfg.prior_strength),
        nb._dptr(model.stiffness), nb._dptr(model.posture_weight), nb._u8ptr(frozen_arr),
        n_tasks, nb._i32ptr(task_bone), nb._i32ptr(task_type),
        nb._dptr(task_local), nb._dptr(task_tpos), nb._dptr(task_tquat),
        nb._dptr(task_wpos), nb._dptr(task_wrot),
        1 if cfg.use_com else 0, nb._dptr(com_t), float(cfg.com_weight_xy), float(cfg.com_weight_z),
        n_fp, nb._i32ptr(fp_bone), nb._dptr(fp_local), nb._dptr(fp_rad), float(cfg.floor_z),
        n_cap, nb._i32ptr(cap_bone), nb._dptr(cap_a), nb._dptr(cap_b), nb._dptr(cap_r),
        n_cp, nb._i32ptr(cp_bone), nb._dptr(cp_loc), nb._dptr(cp_rad), nb._i32ptr(cp_cidx),
        int(cfg.max_iters), float(cfg.damping), float(cfg.max_pos_step), float(cfg.max_rot_step),
        float(cfg.tol_pos), float(cfg.tol_rot),
        nb._dptr(out_wpos), nb._dptr(out_wquat), nb._dptr(out_stats),
    ))

    return SolveResult(
        ok=(rc > 0),
        backend="c99_daqp",
        root_pos=rpos,
        root_quat=rquat,
        q=q_arr,
        world_pos=out_wpos,
        world_quat=out_wquat,
        iters_done=int(out_stats[0]),
        daqp_total_iters=int(out_stats[1]),
        max_l2_pos_err_m=float(out_stats[2]),
        max_l3_pos_err_m=float(out_stats[3]),
        max_rot_err_rad=float(out_stats[4]),
        min_floor_clearance_m=float(out_stats[5]),
        min_self_col_clearance_m=float(out_stats[6]),
        soft_fallback_count=int(out_stats[7]),
    )

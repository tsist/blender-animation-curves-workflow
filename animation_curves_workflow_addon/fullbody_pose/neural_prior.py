# SPDX-License-Identifier: GPL-3.0-or-later
"""Load the FBP1 pose prior and translate its predictions into soft solver tasks.

The model uses an upright, pelvis-centered frame with the floor at Z=0. With a
reference pose, only the difference between two predictions steers the solve.
The geometric solver remains responsible for constraints and rig writeback.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import struct
from typing import Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from . import native_bridge as nb
from . import qp_solver as qp
from .rig_adapter import CANONICAL_TREE

PRIOR_ROLES: Tuple[str, ...] = tuple(r for r, *_ in CANONICAL_TREE)
PRIOR_PARENT: Tuple[int, ...] = tuple(
    -1 if p is None else PRIOR_ROLES.index(p) for _, p, *_ in CANONICAL_TREE
)
ROLE_TO_PRIOR_IDX: Dict[str, int] = {r: i for i, r in enumerate(PRIOR_ROLES)}
N_PRIOR_ROLES = len(PRIOR_ROLES)  # 22
CANON_HEIGHT_M = 1.65
_HIPS = ROLE_TO_PRIOR_IDX["hips"]
_CHEST = ROLE_TO_PRIOR_IDX["chest"]
_HEAD = ROLE_TO_PRIOR_IDX["head"]
_FEET = (ROLE_TO_PRIOR_IDX["foot.L"], ROLE_TO_PRIOR_IDX["foot.R"])
_MIN_VECTOR_LENGTH = 1e-8

PRIOR_IN_DIM = 168
PRIOR_OUT_DIM = 84
_FBP1_MAGIC = b"FBP1"

# Calibrated low-weight L3 guidance scales (strictly below L3 user drag ~220 & L2 anchors 1e7)
_PRIOR_ROLE_WEIGHTS: Dict[str, float] = {
    "hips": 7.5,
    "spine": 6.5,
    "chest": 7.0,
    "upper_chest": 6.5,
    "neck": 5.0,
    "head": 5.5,
    "shoulder.L": 5.5,
    "shoulder.R": 5.5,
    "upper_arm.L": 3.2,
    "upper_arm.R": 3.2,
    "forearm.L": 6.5,    # Natural elbow bend plane
    "forearm.R": 6.5,
    "hand.L": 3.8,       # Subtle free-arm counter-balance
    "hand.R": 3.8,
    "thigh.L": 3.2,
    "thigh.R": 3.2,
    "shin.L": 6.0,       # Natural knee flexion plane
    "shin.R": 6.0,
    "foot.L": 2.2,
    "foot.R": 2.2,
    "toe.L": 1.0,
    "toe.R": 1.0,
}


@dataclass
class NeuralPosePriorWeights:
    path: Path
    in_dim: int
    hidden_dim: int
    out_dim: int
    n_blocks: int
    x_mean: np.ndarray
    x_std: np.ndarray
    y_mean: np.ndarray
    y_std: np.ndarray
    w_in: np.ndarray
    b_in: np.ndarray
    w_blk1: np.ndarray
    b_blk1: np.ndarray
    w_blk2: np.ndarray
    b_blk2: np.ndarray
    w_out: np.ndarray
    b_out: np.ndarray


_CACHED_WEIGHTS: Optional[NeuralPosePriorWeights] = None
_TRIED_PATH: Optional[str] = None
_LOAD_ERROR: str = ""
_STROKE_BASE_PRED_CACHE: Optional[
    Tuple[NeuralPosePriorWeights, bytes, Tuple[np.ndarray, np.ndarray]]
] = None


def default_weights_path() -> Path:
    return Path(__file__).resolve().parent / "weights" / "pose_prior_v1.bin"


def load_weights(weights_path: Optional[Path] = None, *, force_reload: bool = False) -> Optional[NeuralPosePriorWeights]:
    global _CACHED_WEIGHTS, _TRIED_PATH, _LOAD_ERROR
    target = Path(weights_path) if weights_path is not None else default_weights_path()
    key = str(target)
    if not force_reload and _TRIED_PATH == key:
        return _CACHED_WEIGHTS
    _TRIED_PATH = key
    if not target.is_file():
        _CACHED_WEIGHTS = None
        _LOAD_ERROR = f"weights file not found: {target.name}"
        return None
    try:
        blob = target.read_bytes()
        if len(blob) < 24 or blob[:4] != _FBP1_MAGIC:
            raise ValueError("invalid FBP1 weight magic header")
        ver, in_dim, hidden_dim, out_dim, n_blocks = struct.unpack_from("<5I", blob, 4)
        if (ver != 1 or in_dim != PRIOR_IN_DIM or out_dim != PRIOR_OUT_DIM
                or not 0 < hidden_dim <= 1024 or not 0 < n_blocks <= 16):
            raise ValueError(f"unsupported FBP1 header: ver={ver} in={in_dim} out={out_dim}")
        off = 24

        def take(shape: Tuple[int, ...]) -> np.ndarray:
            nonlocal off
            n = 1
            for s in shape:
                n *= s
            nbytes = n * 4
            if off + nbytes > len(blob):
                raise ValueError("truncated FBP1 weights file")
            arr = np.frombuffer(blob, dtype="<f4", count=n, offset=off).copy().reshape(shape)
            if not np.all(np.isfinite(arr)):
                raise ValueError("non-finite FBP1 weights")
            off += nbytes
            return np.ascontiguousarray(arr, dtype=np.float32)

        x_mean = take((in_dim,))
        x_std = np.maximum(take((in_dim,)), 1e-4)
        y_mean = take((out_dim,))
        y_std = take((out_dim,))
        w_in = take((hidden_dim, in_dim))
        b_in = take((hidden_dim,))
        w_blk1 = take((n_blocks, hidden_dim, hidden_dim))
        b_blk1 = take((n_blocks, hidden_dim))
        w_blk2 = take((n_blocks, hidden_dim, hidden_dim))
        b_blk2 = take((n_blocks, hidden_dim))
        w_out = take((out_dim, hidden_dim))
        b_out = take((out_dim,))
        if off != len(blob):
            raise ValueError("unexpected data after FBP1 weights")

        _CACHED_WEIGHTS = NeuralPosePriorWeights(
            path=target,
            in_dim=in_dim,
            hidden_dim=hidden_dim,
            out_dim=out_dim,
            n_blocks=n_blocks,
            x_mean=x_mean,
            x_std=x_std,
            y_mean=y_mean,
            y_std=y_std,
            w_in=w_in,
            b_in=b_in,
            w_blk1=w_blk1,
            b_blk1=b_blk1,
            w_blk2=w_blk2,
            b_blk2=b_blk2,
            w_out=w_out,
            b_out=b_out,
        )
        _LOAD_ERROR = ""
        return _CACHED_WEIGHTS
    except Exception as exc:
        _CACHED_WEIGHTS = None
        _LOAD_ERROR = str(exc)
        return None


def prior_status() -> dict:
    w = load_weights()
    return {
        "available": w is not None,
        "path": str(w.path) if w is not None else str(default_weights_path()),
        "hidden_dim": w.hidden_dim if w is not None else 0,
        "n_blocks": w.n_blocks if w is not None else 0,
        "error": _LOAD_ERROR,
    }


def compute_heading_frame(
    canon_world_pos: np.ndarray,
    floor_z: float,
    height_m: float,
    fallback_front_world: Tuple[float, float, float] = (0.0, -1.0, 0.0),
) -> Tuple[np.ndarray, np.ndarray, float]:
    """Compute rig-agnostic upright character heading frame (ground origin, R_yaw, scale).

    Canonical axes: +X = character left, -Y = character forward, +Z = world up.
    """
    hips_p = canon_world_pos[0]
    origin_ground = np.array([float(hips_p[0]), float(hips_p[1]), float(floor_z)], dtype=np.float64)

    # Compute horizontal left vector from thighs + upper arms (100% bone-roll independent)
    v_left = np.zeros(2, dtype=np.float64)
    p_th_l, p_th_r = canon_world_pos[14], canon_world_pos[18]
    p_ua_l, p_ua_r = canon_world_pos[7], canon_world_pos[11]
    d_th = (p_th_l - p_th_r)[:2]
    d_ua = (p_ua_l - p_ua_r)[:2]
    if np.linalg.norm(d_th) > 1e-4:
        v_left += d_th / np.linalg.norm(d_th)
    if np.linalg.norm(d_ua) > 1e-4:
        v_left += d_ua / np.linalg.norm(d_ua)

    n = float(np.linalg.norm(v_left))
    if n > 1e-4:
        lx, ly = v_left[0] / n, v_left[1] / n
    else:
        fx, fy = float(fallback_front_world[0]), float(fallback_front_world[1])
        fn = float(np.hypot(fx, fy))
        if fn > 1e-4:
            # front = (lx, ly) x (0, 0, 1) = (ly, -lx) => lx = -fy, ly = fx
            lx, ly = -fy / fn, fx / fn
        else:
            lx, ly = 1.0, 0.0

    # Right-handed Z-rotation: col0 = +X_canon (left), col1 = +Y_canon (back = -fwd), col2 = +Z (up)
    R_yaw = np.array([
        [lx, -ly, 0.0],
        [ly,  lx, 0.0],
        [0.0, 0.0, 1.0],
    ], dtype=np.float64)
    scale = CANON_HEIGHT_M / max(0.35, float(height_m))
    return origin_ground, R_yaw, scale


def extract_22role_world_positions(model: qp.ArticulatedModel, world_pos: np.ndarray) -> np.ndarray:
    """Project arbitrary humanoid model bone world positions onto the 22 canonical roles."""
    out = np.zeros((N_PRIOR_ROLES, 3), dtype=np.float64)
    present = np.zeros(N_PRIOR_ROLES, dtype=bool)
    for role, pi in ROLE_TO_PRIOR_IDX.items():
        bi = model.bone_index.get(role)
        if bi is not None:
            out[pi] = world_pos[bi]
            present[pi] = True

    # The training data places a missing upper chest on the spine, even on
    # rigs where a clavicle is the first mapped descendant of upper_chest.
    upper_chest = ROLE_TO_PRIOR_IDX["upper_chest"]
    neck = ROLE_TO_PRIOR_IDX["neck"]
    if not present[upper_chest] and present[_CHEST] and present[neck]:
        out[upper_chest] = 0.5 * (out[_CHEST] + out[neck])
        present[upper_chest] = True

    # Estimate optional links in the canonical tree without adding solver bones.
    for pi in range(N_PRIOR_ROLES):
        if present[pi]:
            continue
        p = PRIOR_PARENT[pi]
        while p >= 0 and not present[p]:
            p = PRIOR_PARENT[p]
        child = next((i for i in range(pi + 1, N_PRIOR_ROLES)
                      if PRIOR_PARENT[i] == pi and present[i]), -1)
        if p >= 0 and child >= 0:
            out[pi] = 0.5 * (out[p] + out[child])
        elif p >= 0:
            out[pi] = out[p].copy()
        elif child >= 0:
            out[pi] = out[child].copy()
        present[pi] = True
    return out


def _model_input(
    cur_pos_canon: np.ndarray,
    target_pos_canon: np.ndarray,
    pos_mask: np.ndarray,
    *,
    head_look_dir_canon: Optional[np.ndarray] = None,
    foot_planted_lr: Tuple[float, float] = (0.0, 0.0),
    com_target_canon: Optional[np.ndarray] = None,
    has_cur_pose: bool = True,
) -> np.ndarray:
    x = np.zeros(PRIOR_IN_DIM, dtype=np.float32)
    x[0:66] = (target_pos_canon * pos_mask[:, None]).reshape(66).astype(np.float32)
    x[66:88] = pos_mask.astype(np.float32)
    if has_cur_pose:
        x[88:154] = cur_pos_canon.reshape(66).astype(np.float32)
    if head_look_dir_canon is not None:
        v = np.asarray(head_look_dir_canon, dtype=np.float64)
        n = float(np.linalg.norm(v))
        if n > 1e-5:
            x[154:157] = (v / n).astype(np.float32)
            x[157] = 1.0
    x[158] = float(foot_planted_lr[0])
    x[159] = float(foot_planted_lr[1])

    # Pelvis up vector cue from hips -> chest
    pup = cur_pos_canon[_CHEST] - cur_pos_canon[_HIPS]
    pn = float(np.linalg.norm(pup))
    if has_cur_pose and pn > 1e-5:
        x[160:163] = (pup / pn).astype(np.float32)
    else:
        x[162] = 1.0

    if com_target_canon is None:
        # The training batches always include the ankles' midpoint and the
        # pelvis height, independent of whether these joints are constrained.
        completed = np.where(pos_mask[:, None] > 0.5, target_pos_canon, cur_pos_canon)
        x[163:165] = 0.5 * (completed[_FEET[0], :2] + completed[_FEET[1], :2])
        x[165] = completed[_HIPS, 2]
    else:
        x[163:166] = com_target_canon
    x[166] = 1.0 if has_cur_pose else 0.0
    return x


def _run_prediction(weights: NeuralPosePriorWeights, x: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:

    x_norm = ((x - weights.x_mean) / weights.x_std).astype(np.float32)
    y_norm = nb.run_mlp_forward(
        x_norm,
        weights.w_in, weights.b_in,
        weights.w_blk1, weights.b_blk1,
        weights.w_blk2, weights.b_blk2,
        weights.w_out, weights.b_out,
    )
    y = y_norm * weights.y_std + weights.y_mean
    pred_pos = y[0:66].reshape(N_PRIOR_ROLES, 3).astype(np.float64)
    pred_dirs = y[66:84].reshape(6, 3).astype(np.float64)
    return pred_pos, pred_dirs


def predict_canonical_pose(
    weights: NeuralPosePriorWeights,
    cur_pos_canon: np.ndarray,
    target_pos_canon: np.ndarray,
    pos_mask: np.ndarray,
    *,
    head_look_dir_canon: Optional[np.ndarray] = None,
    foot_planted_lr: Tuple[float, float] = (0.0, 0.0),
    com_target_canon: Optional[np.ndarray] = None,
    has_cur_pose: bool = True,
) -> Tuple[np.ndarray, np.ndarray]:
    """Return 22 joint positions and six anatomical directions in model space."""
    return _run_prediction(weights, _model_input(
        cur_pos_canon, target_pos_canon, pos_mask,
        head_look_dir_canon=head_look_dir_canon,
        foot_planted_lr=foot_planted_lr,
        com_target_canon=com_target_canon,
        has_cur_pose=has_cur_pose,
    ))


def _unit(vector: np.ndarray) -> Optional[np.ndarray]:
    length = float(np.linalg.norm(vector))
    return vector / length if length > _MIN_VECTOR_LENGTH else None


def _transport_segment(
    current: np.ndarray, baseline: np.ndarray, predicted: np.ndarray, alpha: float,
) -> np.ndarray:
    """Apply the learned swing to the actual segment, retaining its length."""
    start, end = _unit(baseline), _unit(predicted)
    if start is None or end is None:
        return current
    axis = np.cross(start, end)
    angle_sine = float(np.linalg.norm(axis))
    angle_cosine = float(np.clip(np.dot(start, end), -1.0, 1.0))
    if angle_sine > _MIN_VECTOR_LENGTH:
        axis /= angle_sine
    elif angle_cosine < 0.0:
        perpendicular = np.eye(3)[int(np.argmin(np.abs(start)))]
        axis = np.cross(start, perpendicular)
        axis /= np.linalg.norm(axis)
    else:
        return current
    swing = qp.quat_exp_np(axis * (math.atan2(angle_sine, angle_cosine) * alpha))
    return qp.quat_to_mat3_np(swing) @ current


def _orientation_frame(forward: np.ndarray, up: np.ndarray) -> Optional[np.ndarray]:
    left = _unit(np.cross(up, forward))
    forward_axis = _unit(forward)
    if left is None or forward_axis is None:
        return None
    return np.column_stack((left, -forward_axis, np.cross(forward_axis, left)))


def retarget_predicted_positions_to_model(
    model: qp.ArticulatedModel,
    pred_pos_canon: np.ndarray,
    origin_ground: np.ndarray,
    R_yaw: np.ndarray,
    scale: float,
    cur_world_pos: np.ndarray,
    *,
    base_pred_pos_canon: Optional[np.ndarray] = None,
    delta_blend: float = 1.0,
) -> np.ndarray:
    """Reconstruct the model tree from learned changes and its evaluated segment lengths."""
    inv_scale = 1.0 / max(1e-4, scale)
    pred_world_22 = origin_ground[None, :] + (pred_pos_canon @ R_yaw.T) * inv_scale
    base_world_22 = (
        origin_ground[None, :] + (base_pred_pos_canon @ R_yaw.T) * inv_scale
        if base_pred_pos_canon is not None else None
    )
    alpha = max(0.0, min(1.0, float(delta_blend)))

    retargeted = cur_world_pos.copy()
    for i in range(model.n_bones):
        role = model.bone_names[i]
        pi = ROLE_TO_PRIOR_IDX.get(role)
        p_idx = int(model.parent_idx[i])
        if p_idx < 0:
            if pi is not None:
                if base_world_22 is not None:
                    # Training centers every frame on its own pelvis XY.
                    # Its height is meaningful, world translation comes from IK.
                    retargeted[i, 2] += (pred_world_22[pi, 2] - base_world_22[pi, 2]) * alpha
                else:
                    # Single-shot CLI: keep character's own standing pelvis Z baseline while using XY & vertical delta
                    retargeted[i] = cur_world_pos[i] + (pred_world_22[pi] - cur_world_pos[i]) * np.array([0.75, 0.75, 0.35]) * alpha
            continue

        cur_seg = cur_world_pos[i] - cur_world_pos[p_idx]
        p_pi = ROLE_TO_PRIOR_IDX.get(model.bone_names[p_idx])
        segment = cur_seg
        if pi is not None and p_pi is not None:
            predicted_segment = pred_world_22[pi] - pred_world_22[p_pi]
            baseline_segment = (
                base_world_22[pi] - base_world_22[p_pi] if base_world_22 is not None else cur_seg
            )
            segment = _transport_segment(cur_seg, baseline_segment, predicted_segment, alpha)
        retargeted[i] = retargeted[p_idx] + segment
    return retargeted


def _project_constraints(
    model: qp.ArticulatedModel,
    positions: np.ndarray,
    rotations: np.ndarray,
    tasks: Sequence[qp.SpatialTask],
    active_bones: Optional[Set[int]],
    head_forward_local: Optional[Tuple[float, float, float]],
):
    """Reduce the solver's local-offset constraints to one input per model joint."""
    target_sums = np.zeros((2, N_PRIOR_ROLES, 3), dtype=np.float64)
    reference_sums = np.zeros_like(target_sums)
    position_weights = np.zeros((2, N_PRIOR_ROLES), dtype=np.float64)
    head_target = np.zeros((2, 3), dtype=np.float64)
    head_reference = np.zeros_like(head_target)
    head_weights = np.zeros(2, dtype=np.float64)
    constrained = set()
    active_roles = set()

    for task in tasks:
        bi = task.bone_idx
        if not 0 <= bi < model.n_bones:
            continue
        role = model.bone_names[bi]
        pi = ROLE_TO_PRIOR_IDX.get(role)
        if pi is None:
            continue
        kind = task.task_type
        anchored = kind in (qp.TASK_POS_L2_ANCHOR, qp.TASK_FRAME6D_L2_ANCHOR, qp.TASK_ROT_L2_ANCHOR)
        active = not anchored and (active_bones is None or bi in active_bones)
        if not (active or anchored or kind == qp.TASK_LOOKAT_L3):
            continue

        priority = int(anchored)
        has_rotation = kind in (qp.TASK_ROT_L3, qp.TASK_FRAME6D_L3,
                                qp.TASK_ROT_L2_ANCHOR, qp.TASK_FRAME6D_L2_ANCHOR)
        target_rot = rotations[bi]
        if has_rotation and task.weight_rot > 0.0:
            target_rot = qp.quat_to_mat3_np(np.asarray(task.target_quat, dtype=np.float64))
            constrained.add(bi)
        if kind in (qp.TASK_POS_L3, qp.TASK_FRAME6D_L3,
                    qp.TASK_POS_L2_ANCHOR, qp.TASK_FRAME6D_L2_ANCHOR) and task.weight_pos > 0.0:
            local_offset = np.asarray(task.local_offset, dtype=np.float64)
            joint_target = np.asarray(task.target_pos, dtype=np.float64) - target_rot @ local_offset
            # Reduce corresponding joint origins with their knot weights so
            # heel/ball/toe insertion order does not change the model input.
            target_sums[priority, pi] += task.weight_pos * joint_target
            reference = positions[bi] if active else joint_target
            reference_sums[priority, pi] += task.weight_pos * reference
            position_weights[priority, pi] += task.weight_pos
            constrained.add(bi)
            if active:
                active_roles.add(role)

        if kind == qp.TASK_LOOKAT_L3:
            local_direction = np.asarray(task.local_offset, dtype=np.float64)
            direction = np.asarray(task.target_pos, dtype=np.float64) - positions[bi]
            direction_weight = task.weight_rot if task.weight_rot > 0 else task.weight_pos
        elif pi == _HEAD and has_rotation and head_forward_local is not None:
            local_direction = np.asarray(head_forward_local, dtype=np.float64)
            direction = target_rot @ local_direction
            direction_weight = task.weight_rot
        else:
            continue
        if direction_weight <= 0.0:
            continue
        target_direction = _unit(direction)
        current_direction = _unit(rotations[bi] @ local_direction)
        if target_direction is None or current_direction is None:
            continue
        constrained.add(bi)
        if pi != _HEAD:
            continue
        # Only head facing is represented in the FBP1 input schema.
        head_target[priority] += direction_weight * target_direction
        head_reference[priority] += direction_weight * (current_direction if active else target_direction)
        head_weights[priority] += direction_weight
        if active:
            active_roles.add(role)

    indices = np.arange(N_PRIOR_ROLES)
    best = (position_weights[1] > 0.0).astype(np.intp)
    weights = position_weights[best, indices]
    mask = weights > 0.0
    divisor = np.where(mask, weights, 1.0)[:, None]
    targets = target_sums[best, indices] / divisor
    references = reference_sums[best, indices] / divisor
    head_priority = int(head_weights[1] > 0.0)
    aim = _unit(head_target[head_priority])
    ref_aim = _unit(head_reference[head_priority])
    if aim is None or ref_aim is None:
        aim = ref_aim = None
    return targets, references, mask, aim, ref_aim, position_weights[1] > 0.0, constrained, active_roles


def _canonical_targets(
    world_targets: np.ndarray, mask: np.ndarray, origin: np.ndarray, yaw: np.ndarray, scale: float,
) -> np.ndarray:
    target_origin = origin.copy()
    if mask[_HIPS]:
        target_origin[:2] = world_targets[_HIPS, :2]
    return (world_targets - target_origin) @ yaw * scale


def _foot_features(
    targets: np.ndarray,
    mask: np.ndarray,
    anchors: np.ndarray,
    override: Optional[Tuple[float, float]],
) -> Tuple[float, float]:
    # Training's foot cue is conditioned on the ankle position being present.
    sides = []
    for i, ankle in enumerate(_FEET):
        planted = bool(anchors[ankle] or anchors[ankle + 1]) if override is None else bool(override[i])
        sides.append(float(planted and mask[ankle] and targets[ankle, 2] < 0.14))
    return sides[0], sides[1]


def _rotation_guidance(
    bi: int,
    role: str,
    weight: float,
    prediction: np.ndarray,
    baseline: np.ndarray,
    heading: np.ndarray,
    cur_rotation: np.ndarray,
) -> Optional[qp.SpatialTask]:
    offset = {"hips": 0, "chest": 2, "head": 4}.get(role)
    if offset is None:
        return None
    ref_frame = _orientation_frame(*baseline[offset:offset + 2])
    target_frame = _orientation_frame(*prediction[offset:offset + 2])
    if ref_frame is None or target_frame is None:
        return None
    relative_world = heading @ target_frame @ ref_frame.T @ heading.T
    return qp.SpatialTask(
        bi, qp.TASK_ROT_L3,
        target_quat=tuple(qp.mat3_to_quat_np(relative_world @ cur_rotation)),
        weight_rot=weight * 0.1,
    )


def build_prior_guidance_tasks(
    model: qp.ArticulatedModel,
    cur_world_pos: np.ndarray,
    cur_world_rot: np.ndarray,
    user_tasks: Sequence[qp.SpatialTask],
    *,
    prior_strength: float,
    floor_z: float,
    height_m: float,
    front_axis_world: Tuple[float, float, float] = (0.0, -1.0, 0.0),
    dof_frozen: Optional[np.ndarray] = None,
    com_target: Optional[Tuple[float, float, float]] = None,
    weights_path: Optional[Path] = None,
    interactive_baseline: bool = False,
    active_bones: Optional[Set[int]] = None,
    baseline_com_target: Optional[Tuple[float, float, float]] = None,
    head_forward_local: Optional[Tuple[float, float, float]] = None,
    foot_planted_lr: Optional[Tuple[float, float]] = None,
) -> Tuple[List[qp.SpatialTask], Optional[np.ndarray]]:
    """Predict soft joint goals with the same fixed constraints in both passes."""
    strength = float(np.clip(prior_strength, 0.0, 1.0))
    if not math.isfinite(strength) or strength <= 1e-4:
        return [], None
    weights = load_weights(weights_path)
    if weights is None:
        return [], None

    targets_w, baseline_w, mask, head_w, head_baseline_w, anchors, constrained, active_roles = (
        _project_constraints(model, cur_world_pos, cur_world_rot, user_tasks, active_bones, head_forward_local)
    )
    cur_22_w = extract_22role_world_positions(model, cur_world_pos)
    origin, yaw, scale = compute_heading_frame(cur_22_w, floor_z, height_m, front_axis_world)
    current = (cur_22_w - origin) @ yaw * scale
    mean_positions = weights.y_mean[:66].reshape(N_PRIOR_ROLES, 3)
    for ankle in _FEET:
        toe = ankle + 1
        if PRIOR_ROLES[toe] not in model.bone_index:
            current[toe] = current[ankle] + mean_positions[toe] - mean_positions[ankle]

    target = _canonical_targets(targets_w, mask, origin, yaw, scale)
    reference = _canonical_targets(baseline_w, mask, origin, yaw, scale)
    head = yaw.T @ head_w if head_w is not None else None
    ref_head = yaw.T @ head_baseline_w if head_baseline_w is not None else None

    confidence = 1.0
    if interactive_baseline:
        motion = float(np.linalg.norm((targets_w - baseline_w)[mask] * scale, axis=1).max(initial=0.0))
        if head is not None and ref_head is not None:
            motion = max(motion, 0.18 * float(np.linalg.norm(head - ref_head)))
        if motion <= _MIN_VECTOR_LENGTH:
            return [], cur_world_pos.copy()
        t = min(1.0, motion / 0.08)
        confidence = t * t * (3.0 - 2.0 * t)

    def support_feature(hint, pose):
        if hint is None:
            return None
        feature = (np.asarray(hint, dtype=np.float64) - origin) @ yaw * scale
        # Training's vertical channel is pelvis height, not physical CoM height.
        feature[2] = pose[_HIPS, 2] if mask[_HIPS] else current[_HIPS, 2]
        return feature

    contact = _foot_features(target, mask, anchors, foot_planted_lr)
    model_input = _model_input(
        current, target, mask, head_look_dir_canon=head, foot_planted_lr=contact,
        com_target_canon=support_feature(com_target, target),
    )
    if not np.all(np.isfinite(model_input)):
        return [], None
    predicted_pos, predicted_dirs = _run_prediction(weights, model_input)

    baseline_pos = baseline_dirs = None
    if interactive_baseline:
        reference_input = _model_input(
            current, reference, mask, head_look_dir_canon=ref_head,
            foot_planted_lr=_foot_features(reference, mask, anchors, foot_planted_lr),
            com_target_canon=support_feature(
                baseline_com_target if baseline_com_target is not None else com_target, reference,
            ),
        )
        if not np.all(np.isfinite(reference_input)):
            return [], None
        global _STROKE_BASE_PRED_CACHE
        key = reference_input.tobytes()
        cached = _STROKE_BASE_PRED_CACHE
        if cached is not None and cached[0] is weights and cached[1] == key:
            baseline_pos, baseline_dirs = cached[2]
        else:
            baseline_pos, baseline_dirs = _run_prediction(weights, reference_input)
            _STROKE_BASE_PRED_CACHE = (weights, key, (baseline_pos, baseline_dirs))
        if not np.all(np.isfinite(baseline_pos)) or not np.all(np.isfinite(baseline_dirs)):
            return [], None
    if not np.all(np.isfinite(predicted_pos)) or not np.all(np.isfinite(predicted_dirs)):
        return [], None

    retargeted = retarget_predicted_positions_to_model(
        model, predicted_pos, origin, yaw, scale, cur_world_pos,
        base_pred_pos_canon=baseline_pos,
    )
    core = {"hips", "spine", "chest", "upper_chest", "neck", "head"}
    arm_roles = {"shoulder", "upper_arm", "forearm", "hand"}
    leg_roles = {"thigh", "shin", "foot", "toe"}
    enabled = set(core)
    for side, planted in zip(("L", "R"), contact):
        arm = {f"{r}.{side}" for r in arm_roles}
        leg = {f"{r}.{side}" for r in leg_roles}
        if arm & active_roles:
            enabled.update(arm)
        if leg & active_roles:
            enabled.update(leg)
        elif planted:
            enabled.update((f"thigh.{side}", f"shin.{side}"))

    guidance = []
    for i, role in enumerate(model.bone_names):
        if i in constrained or (interactive_baseline and role not in enabled):
            continue
        if dof_frozen is not None:
            start = int(model.dof_offset[i])
            end = start + int(model.dof_count[i])
            if end > start and np.all(dof_frozen[start:end] != 0):
                continue
        weight = _PRIOR_ROLE_WEIGHTS.get(role, 0.0) * strength * confidence
        if weight <= 0.0:
            continue
        guidance.append(qp.SpatialTask(
            i, qp.TASK_POS_L3, target_pos=tuple(retargeted[i]), weight_pos=weight,
        ))
        if baseline_dirs is not None:
            rotation = _rotation_guidance(
                i, role, weight, predicted_dirs, baseline_dirs, yaw, cur_world_rot[i],
            )
            if rotation is not None:
                guidance.append(rotation)
    return guidance, retargeted

# SPDX-License-Identifier: GPL-3.0-or-later
"""Hot-pluggable pure-C99 AVX2 neural pose prior (ProtoRes-style residual MLP, v0.7.0).

Zero PyTorch/ONNX runtime dependency: loads compact FBP1 binary weights (~1.8 MB) trained
offline on commercially clean CMU Mocap + 100STYLE (CC-BY-4.0), runs ~0.29 ms forward pass
via fbik_kernel_win64.dll (with pure-NumPy fallback), and emits rig-proportion-exact low-weight
L3 postural guidance tasks that strictly obey L1 hard walls > L2 anchors > L3 user drag.
"""
from __future__ import annotations

from dataclasses import dataclass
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
_STROKE_FRAME_CACHE: Optional[Tuple[bytes, float, float, Tuple[float, float, float], np.ndarray, np.ndarray, np.ndarray, float]] = None
_STROKE_BASE_PRED_CACHE: Optional[Tuple[bytes, bytes, float, float, Optional[Tuple[float, float, float]], np.ndarray]] = None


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
        if ver != 1 or in_dim != PRIOR_IN_DIM or out_dim != PRIOR_OUT_DIM:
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


def extract_22role_world_positions(
    model: qp.ArticulatedModel,
    world_pos: np.ndarray,
) -> np.ndarray:
    """Project arbitrary humanoid model bone world positions onto the 22 canonical roles."""
    out = np.zeros((N_PRIOR_ROLES, 3), dtype=np.float64)
    present = np.zeros(N_PRIOR_ROLES, dtype=bool)
    for role, pi in ROLE_TO_PRIOR_IDX.items():
        bi = model.bone_index.get(role)
        if bi is not None:
            out[pi] = world_pos[bi]
            present[pi] = True

    # Fill any absent optional roles (e.g. upper_chest on C94, shoulder/toe on CesiumMan) cleanly
    # by interpolating between nearest present ancestor & descendant.
    for pi in range(N_PRIOR_ROLES):
        if present[pi]:
            continue
        p = PRIOR_PARENT[pi]
        while p >= 0 and not present[p]:
            p = PRIOR_PARENT[p]
        child = -1
        for ci in range(pi + 1, N_PRIOR_ROLES):
            if PRIOR_PARENT[ci] == pi and present[ci]:
                child = ci
                break
        if p >= 0 and child >= 0:
            out[pi] = 0.5 * (out[p] + out[child])
        elif p >= 0:
            out[pi] = out[p].copy()
        elif child >= 0:
            out[pi] = out[child].copy()
        present[pi] = True
    return out


def predict_canonical_pose(
    weights: NeuralPosePriorWeights,
    cur_pos_canon: np.ndarray,      # (22, 3) float64
    target_pos_canon: np.ndarray,   # (22, 3) float64
    pos_mask: np.ndarray,           # (22,) float64 in {0, 1}
    *,
    head_look_dir_canon: Optional[np.ndarray] = None,
    foot_planted_lr: Tuple[float, float] = (0.0, 0.0),
    com_target_canon: Optional[np.ndarray] = None,
    has_cur_pose: bool = True,
) -> Tuple[np.ndarray, np.ndarray]:
    """Run C99 AVX2 residual MLP inference -> (pred_pos_canon[22,3], pred_dirs_canon[6,3])."""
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
    pup = cur_pos_canon[2] - cur_pos_canon[0]
    pn = float(np.linalg.norm(pup))
    if pn > 1e-5:
        x[160:163] = (pup / pn).astype(np.float32)
    else:
        x[162] = 1.0

    if com_target_canon is not None:
        x[163:166] = np.asarray(com_target_canon, dtype=np.float32)[:3]
    x[166] = 1.0 if has_cur_pose else 0.0
    x[167] = 0.0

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
    """Reconstruct exact rig-bone-length world positions along the user's ArticulatedModel tree.

    When base_pred_pos_canon is provided (interactive dragging), applies ONLY the relative
    pelvis shift & bone-direction change induced by the user's drag so long-legged anime rigs
    (e.g. C94 anime rigs with hips_z=1.03m) never sink toward adult-mocap pelvis height and zero drag
    produces 0.0 mm sudden body jump.
    """
    inv_scale = 1.0 / max(1e-4, scale)
    pred_world_22 = origin_ground[None, :] + (pred_pos_canon @ R_yaw.T) * inv_scale
    base_world_22 = (
        origin_ground[None, :] + (base_pred_pos_canon @ R_yaw.T) * inv_scale
        if base_pred_pos_canon is not None else None
    )
    alpha = max(0.0, min(1.0, float(delta_blend)))

    B = model.n_bones
    retargeted = cur_world_pos.copy()
    for i in range(B):
        role = model.bone_names[i]
        pi = ROLE_TO_PRIOR_IDX.get(role)
        p_idx = int(model.parent_idx[i])
        if p_idx < 0:
            if pi is not None:
                if base_world_22 is not None:
                    # Relative pelvis balance / squat shift from baseline (proportion-safe!)
                    d_hips = pred_world_22[pi] - base_world_22[pi]
                    retargeted[i] = cur_world_pos[i] + d_hips * alpha
                else:
                    # Single-shot CLI: keep character's own standing pelvis Z baseline while using XY & vertical delta
                    retargeted[i] = cur_world_pos[i] + (pred_world_22[pi] - cur_world_pos[i]) * np.array([0.75, 0.75, 0.35]) * alpha
            continue

        seg_len = float(np.linalg.norm(model.rest_pos[i]))
        if seg_len < 1e-5:
            retargeted[i] = retargeted[p_idx].copy()
            continue

        cur_seg = cur_world_pos[i] - cur_world_pos[p_idx]
        cur_n = float(np.linalg.norm(cur_seg))
        u_cur = (cur_seg / cur_n) if cur_n > 1e-5 else np.array([0.0, 0.0, 1.0])

        p_role = model.bone_names[p_idx]
        p_pi = ROLE_TO_PRIOR_IDX.get(p_role)
        if pi is not None and p_pi is not None:
            d_pred = pred_world_22[pi] - pred_world_22[p_pi]
            dn = float(np.linalg.norm(d_pred))
            if dn > 1e-5:
                u_pred = d_pred / dn
                if base_world_22 is not None:
                    # Pure relative directional delta from baseline: zero drag => zero jump,
                    # and never bleeds arbitrary absolute mocap arm poses onto the character!
                    d_base = base_world_22[pi] - base_world_22[p_pi]
                    bn = float(np.linalg.norm(d_base))
                    if bn > 1e-5:
                        u_base = d_base / bn
                        u_goal = u_cur + (u_pred - u_base) * alpha
                        gn = float(np.linalg.norm(u_goal))
                        u_final = (u_goal / gn) if gn > 1e-5 else u_cur
                        retargeted[i] = retargeted[p_idx] + u_final * seg_len
                        continue
                u_blend = (1.0 - alpha) * u_cur + alpha * u_pred
                bn2 = float(np.linalg.norm(u_blend))
                retargeted[i] = retargeted[p_idx] + ((u_blend / bn2) if bn2 > 1e-5 else u_cur) * seg_len
                continue
        retargeted[i] = retargeted[p_idx] + u_cur * seg_len
    return retargeted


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
) -> Tuple[List[qp.SpatialTask], Optional[np.ndarray]]:
    """Evaluate C99 AVX2 neural pose prior and return low-weight L3 guidance tasks.

    Returns (guidance_tasks, retargeted_world_pos). Returns ([], None) immediately when
    prior_strength <= 0 or weights are absent so M1 pure-numerical path has zero overhead.
    When interactive_baseline=True (viewport drag), evaluates a relative baseline at 0 drag
    and ramps smoothly with drag displacement so clicking never jerks the character.
    """
    strength = max(0.0, min(1.0, float(prior_strength)))
    if strength <= 1e-4:
        return [], None
    weights = load_weights(weights_path)
    if weights is None:
        return [], None

    global _STROKE_FRAME_CACHE, _STROKE_BASE_PRED_CACHE
    wpos_key = cur_world_pos.tobytes()
    if (
        _STROKE_FRAME_CACHE is not None
        and _STROKE_FRAME_CACHE[0] == wpos_key
        and _STROKE_FRAME_CACHE[1] == float(floor_z)
        and _STROKE_FRAME_CACHE[2] == float(height_m)
        and _STROKE_FRAME_CACHE[3] == front_axis_world
    ):
        _, _, _, _, cur_22_c, origin_g, R_yaw, scale = _STROKE_FRAME_CACHE
    else:
        cur_22_w = extract_22role_world_positions(model, cur_world_pos)
        origin_g, R_yaw, scale = compute_heading_frame(
            cur_22_w, floor_z=floor_z, height_m=height_m, fallback_front_world=front_axis_world,
        )
        cur_22_c = ((cur_22_w - origin_g[None, :]) @ R_yaw) * scale
        _STROKE_FRAME_CACHE = (wpos_key, float(floor_z), float(height_m), front_axis_world, cur_22_c, origin_g, R_yaw, scale)

    target_22_c = np.zeros((N_PRIOR_ROLES, 3), dtype=np.float64)
    pos_mask = np.zeros(N_PRIOR_ROLES, dtype=np.float64)
    constrained_bones: Set[int] = set()
    foot_l_planted = 0.0
    foot_r_planted = 0.0
    head_look_c: Optional[np.ndarray] = None
    max_drag_disp_m = 0.0

    for t in user_tasks:
        bi = int(t.bone_idx)
        if bi < 0 or bi >= model.n_bones:
            continue
        role = model.bone_names[bi]
        pi = ROLE_TO_PRIOR_IDX.get(role)

        if t.task_type in (
            qp.TASK_POS_L3, qp.TASK_FRAME6D_L3,
            qp.TASK_POS_L2_ANCHOR, qp.TASK_FRAME6D_L2_ANCHOR,
        ):
            constrained_bones.add(bi)
            if pi is not None:
                off_w = cur_world_rot[bi] @ np.asarray(t.local_offset, dtype=np.float64)
                head_target_w = np.asarray(t.target_pos, dtype=np.float64) - off_w
                if t.task_type in (qp.TASK_POS_L3, qp.TASK_FRAME6D_L3):
                    disp = float(np.linalg.norm(head_target_w - cur_world_pos[bi]))
                    if disp > max_drag_disp_m:
                        max_drag_disp_m = disp
                head_target_c = (R_yaw.T @ (head_target_w - origin_g)) * scale
                if pos_mask[pi] > 0.5:
                    target_22_c[pi] = 0.5 * (target_22_c[pi] + head_target_c)
                else:
                    target_22_c[pi] = head_target_c
                    pos_mask[pi] = 1.0
            if role in ("foot.L", "toe.L") and t.task_type in (qp.TASK_POS_L2_ANCHOR, qp.TASK_FRAME6D_L2_ANCHOR):
                foot_l_planted = 1.0
            if role in ("foot.R", "toe.R") and t.task_type in (qp.TASK_POS_L2_ANCHOR, qp.TASK_FRAME6D_L2_ANCHOR):
                foot_r_planted = 1.0

        elif t.task_type == qp.TASK_LOOKAT_L3:
            constrained_bones.add(bi)
            if role == "head":
                to_tar = np.asarray(t.target_pos, dtype=np.float64) - cur_world_pos[bi]
                n = float(np.linalg.norm(to_tar))
                if n > 1e-4:
                    head_look_c = R_yaw.T @ (to_tar / n)
                    max_drag_disp_m = max(max_drag_disp_m, 0.15)

    if interactive_baseline and max_drag_disp_m < 1e-4:
        return [], cur_world_pos.copy()

    com_c = None
    if com_target is not None:
        com_c = (R_yaw.T @ (np.asarray(com_target, dtype=np.float64) - origin_g)) * scale

    pred_pos_c, _ = predict_canonical_pose(
        weights, cur_22_c, target_22_c, pos_mask,
        head_look_dir_canon=head_look_c,
        foot_planted_lr=(foot_l_planted, foot_r_planted),
        com_target_canon=com_c,
        has_cur_pose=True,
    )

    base_pred_c = None
    delta_blend = 1.0
    if interactive_baseline:
        # Cache zero-drag baseline MLP pass across the entire drag stroke (cuts drag inference time by ~50%!)
        mask_key = pos_mask.tobytes()
        com_key = (round(float(com_c[0]), 4), round(float(com_c[1]), 4), round(float(com_c[2]), 4)) if com_c is not None else None
        if (
            _STROKE_BASE_PRED_CACHE is not None
            and _STROKE_BASE_PRED_CACHE[0] == wpos_key
            and _STROKE_BASE_PRED_CACHE[1] == mask_key
            and _STROKE_BASE_PRED_CACHE[2] == foot_l_planted
            and _STROKE_BASE_PRED_CACHE[3] == foot_r_planted
            and _STROKE_BASE_PRED_CACHE[4] == com_key
        ):
            base_pred_c = _STROKE_BASE_PRED_CACHE[5]
        else:
            base_pred_c, _ = predict_canonical_pose(
                weights, cur_22_c, cur_22_c * pos_mask[:, None], pos_mask,
                head_look_dir_canon=None,
                foot_planted_lr=(foot_l_planted, foot_r_planted),
                com_target_canon=com_c,
                has_cur_pose=True,
            )
            _STROKE_BASE_PRED_CACHE = (wpos_key, mask_key, foot_l_planted, foot_r_planted, com_key, base_pred_c)
        # Smoothstep ramp from 0 at 0cm drag to 1.0 at 15cm drag -> silky smooth control
        t_ramp = max(0.0, min(1.0, max_drag_disp_m / 0.15))
        delta_blend = t_ramp * t_ramp * (3.0 - 2.0 * t_ramp)

    retargeted_w = retarget_predicted_positions_to_model(
        model, pred_pos_c, origin_g, R_yaw, scale, cur_world_pos,
        base_pred_pos_canon=base_pred_c,
        delta_blend=delta_blend,
    )

    # During interactive viewport drag, determine which limb chains the user is actively dragging
    # so untouched opposite arms/legs are NEVER hijacked into unwanted zombie poses!
    active_limb_roles: Set[str] = set()
    if interactive_baseline:
        for t in user_tasks:
            if t.task_type in (qp.TASK_POS_L3, qp.TASK_FRAME6D_L3, qp.TASK_ROT_L3, qp.TASK_LOOKAT_L3):
                bi = int(t.bone_idx)
                if 0 <= bi < model.n_bones:
                    r = model.bone_names[bi]
                    if r.endswith(".L") and any(r.startswith(p) for p in ("shoulder", "upper_arm", "forearm", "hand")):
                        active_limb_roles.update(("shoulder.L", "upper_arm.L", "forearm.L", "hand.L"))
                    elif r.endswith(".R") and any(r.startswith(p) for p in ("shoulder", "upper_arm", "forearm", "hand")):
                        active_limb_roles.update(("shoulder.R", "upper_arm.R", "forearm.R", "hand.R"))
                    elif r.endswith(".L") and any(r.startswith(p) for p in ("thigh", "shin", "foot", "toe")):
                        active_limb_roles.update(("thigh.L", "shin.L", "foot.L", "toe.L"))
                    elif r.endswith(".R") and any(r.startswith(p) for p in ("thigh", "shin", "foot", "toe")):
                        active_limb_roles.update(("thigh.R", "shin.R", "foot.R", "toe.R"))

    _CORE_INTERACTIVE_ROLES = {"hips", "spine", "chest", "upper_chest", "neck", "head", "shoulder.L", "shoulder.R"}
    _LEG_SUPPORT_ROLES = {"thigh.L", "thigh.R", "shin.L", "shin.R"}

    guidance: List[qp.SpatialTask] = []
    for i in range(model.n_bones):
        if i in constrained_bones:
            continue
        if dof_frozen is not None:
            off = int(model.dof_offset[i])
            cnt = int(model.dof_count[i])
            if cnt > 0 and np.all(dof_frozen[off:off + cnt] != 0):
                continue
        role = model.bone_names[i]
        base_w = _PRIOR_ROLE_WEIGHTS.get(role, 0.0)
        if base_w <= 0.0:
            continue
        if interactive_baseline:
            if role in _CORE_INTERACTIVE_ROLES or role in active_limb_roles:
                role_scale = 1.0
            elif role in _LEG_SUPPORT_ROLES:
                role_scale = 0.55
            else:
                # Never hijack untouched opposite arms/hands or free feet during interactive posing!
                continue
        else:
            role_scale = 1.0
        w_eff = base_w * role_scale * strength * (delta_blend if interactive_baseline else 1.0)
        if w_eff <= 1e-3:
            continue
        p_t = retargeted_w[i]
        p_t_safe = (float(p_t[0]), float(p_t[1]), max(float(floor_z) + 0.02, float(p_t[2])))
        guidance.append(qp.SpatialTask(
            bone_idx=i,
            task_type=qp.TASK_POS_L3,
            local_offset=(0.0, 0.0, 0.0),
            target_pos=p_t_safe,
            weight_pos=w_eff,
        ))
    return guidance, retargeted_w

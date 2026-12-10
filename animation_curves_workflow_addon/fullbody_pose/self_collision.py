# SPDX-License-Identifier: GPL-3.0-or-later
"""Automatic body proxy capsule fitting and self-collision pair generation.

Follows the analytic capsule collider paradigm from bone_physics/colliders.py so arms
and limbs smoothly glide around torso, head, hips, and opposite legs without clipping.
"""
from __future__ import annotations

from typing import List, Tuple

import bpy
from mathutils import Vector
import numpy as np

from . import qp_solver as qp
from .rig_adapter import RigMapping


def build_body_self_collision(
    rig: bpy.types.Object,
    mapping: RigMapping,
    model: qp.ArticulatedModel,
    *,
    radius_scale: float = 1.0,
) -> Tuple[List[qp.BodyCapsule], List[qp.SelfCollisionPair]]:
    """Fit proportional proxy capsules for torso/head/hips/legs and build limb avoidance pairs."""
    h = max(0.5, float(mapping.height_m))
    s = (h / 1.65) * max(0.3, float(radius_scale))
    idx = model.bone_index

    def _bone_len(role: str, fallback: float) -> float:
        bname = mapping.role_to_bone.get(role)
        if bname and bname in rig.data.bones:
            l = float(rig.data.bones[bname].length) * float(rig.matrix_world.to_scale().y)
            if l > 0.02:
                return l
        return fallback * (h / 1.65)

    capsules: List[qp.BodyCapsule] = []
    cap_by_role = {}

    # 1. Chest / torso capsule
    chest_role = "chest" if "chest" in idx else ("spine" if "spine" in idx else None)
    if chest_role is not None:
        L = _bone_len(chest_role, 0.24)
        cap_by_role["chest"] = len(capsules)
        capsules.append(qp.BodyCapsule(
            bone_idx=idx[chest_role],
            a_local=(0.0, 0.02 * L, 0.0),
            b_local=(0.0, 1.10 * L, 0.0),
            radius=0.125 * s,
        ))

    # 2. Hips / pelvis capsule
    if "hips" in idx:
        L = _bone_len("hips", 0.16)
        cap_by_role["hips"] = len(capsules)
        capsules.append(qp.BodyCapsule(
            bone_idx=idx["hips"],
            a_local=(0.0, -0.25 * L, 0.0),
            b_local=(0.0, 0.65 * L, 0.0),
            radius=0.120 * s,
        ))

    # 3. Head capsule
    if "head" in idx:
        L = _bone_len("head", 0.18)
        cap_by_role["head"] = len(capsules)
        capsules.append(qp.BodyCapsule(
            bone_idx=idx["head"],
            a_local=(0.0, 0.25 * L, 0.0),
            b_local=(0.0, 0.85 * L, 0.0),
            radius=0.095 * s,
        ))

    # 4. Thighs & shins
    for side in ("L", "R"):
        tr = f"thigh.{side}"
        if tr in idx:
            L = _bone_len(tr, 0.40)
            cap_by_role[tr] = len(capsules)
            capsules.append(qp.BodyCapsule(
                bone_idx=idx[tr],
                a_local=(0.0, 0.15 * L, 0.0),
                b_local=(0.0, 0.90 * L, 0.0),
                radius=0.070 * s,
            ))
        sr = f"shin.{side}"
        if sr in idx:
            L = _bone_len(sr, 0.38)
            cap_by_role[sr] = len(capsules)
            capsules.append(qp.BodyCapsule(
                bone_idx=idx[sr],
                a_local=(0.0, 0.10 * L, 0.0),
                b_local=(0.0, 1.05 * L, 0.0),
                radius=0.056 * s,
            ))

    pairs: List[qp.SelfCollisionPair] = []
    # Arms & hands avoid chest, head, hips, and thighs
    for side in ("L", "R"):
        hand_r = f"hand.{side}"
        fore_r = f"forearm.{side}"
        if hand_r in idx:
            Lh = _bone_len(hand_r, 0.12)
            for target_cap in ("chest", "head", "hips", f"thigh.{side}", f"thigh.{'R' if side == 'L' else 'L'}"):
                if target_cap in cap_by_role:
                    pairs.append(qp.SelfCollisionPair(
                        point_bone_idx=idx[hand_r],
                        point_local=(0.0, 0.45 * Lh, 0.0),
                        point_radius=0.036 * s,
                        capsule_idx=cap_by_role[target_cap],
                    ))
        if fore_r in idx:
            Lf = _bone_len(fore_r, 0.24)
            for target_cap in ("chest", "hips"):
                if target_cap in cap_by_role:
                    pairs.append(qp.SelfCollisionPair(
                        point_bone_idx=idx[fore_r],
                        point_local=(0.0, 0.55 * Lf, 0.0),
                        point_radius=0.038 * s,
                        capsule_idx=cap_by_role[target_cap],
                    ))

    # Knees, calves & feet avoid opposite leg (prevents calf/ankle crossover clipping)
    for side, opp in (("L", "R"), ("R", "L")):
        if f"shin.{side}" in idx and f"thigh.{opp}" in cap_by_role:
            pairs.append(qp.SelfCollisionPair(
                point_bone_idx=idx[f"shin.{side}"],
                point_local=(0.0, 0.05, 0.0),
                point_radius=0.052 * s,
                capsule_idx=cap_by_role[f"thigh.{opp}"],
            ))
        if f"shin.{side}" in idx and f"shin.{opp}" in cap_by_role:
            Ls = _bone_len(f"shin.{side}", 0.38)
            pairs.append(qp.SelfCollisionPair(
                point_bone_idx=idx[f"shin.{side}"],
                point_local=(0.0, 0.55 * Ls, 0.0),
                point_radius=0.052 * s,
                capsule_idx=cap_by_role[f"shin.{opp}"],
            ))
        if f"foot.{side}" in idx and f"shin.{opp}" in cap_by_role:
            pairs.append(qp.SelfCollisionPair(
                point_bone_idx=idx[f"foot.{side}"],
                point_local=(0.0, 0.0, 0.0),
                point_radius=0.055 * s,
                capsule_idx=cap_by_role[f"shin.{opp}"],
            ))
            pairs.append(qp.SelfCollisionPair(
                point_bone_idx=idx[f"foot.{side}"],
                point_local=(0.0, 0.08 * s, 0.0),
                point_radius=0.050 * s,
                capsule_idx=cap_by_role[f"shin.{opp}"],
            ))

    return capsules, pairs


def world_capsules_for_overlay(
    capsules: List[qp.BodyCapsule],
    world_pos: np.ndarray,
    world_quat: np.ndarray,
) -> List[Tuple[Tuple[float, float, float], Tuple[float, float, float], float]]:
    """Compute world-space capsule endpoints (a, b, radius) for GPU wireframe visualization."""
    out = []
    for cap in capsules:
        b = cap.bone_idx
        R = qp.quat_to_mat3_np(world_quat[b])
        p = world_pos[b]
        a_w = p + R @ np.asarray(cap.a_local, dtype=np.float64)
        b_w = p + R @ np.asarray(cap.b_local, dtype=np.float64)
        out.append((
            (float(a_w[0]), float(a_w[1]), float(a_w[2])),
            (float(b_w[0]), float(b_w[1]), float(b_w[2])),
            float(cap.radius),
        ))
    return out

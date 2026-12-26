# SPDX-License-Identifier: GPL-3.0-or-later
"""Universal humanoid rig adapter with presets, custom mapping, T-pose calibration, and IK detection.

Zero-config support for:
  - Modular Human / Rigify (Blender 4.x / 5.x)
  - C94 stylized anime rigs (2300+ bone production rigs)
  - Auto-Rig Pro, CloudRig, Mixamo / BVH, VRM / MMD
  - Arbitrary custom FK rigs via persisted rig["acw_fullbody_map_v1"] JSON + T-pose calibration

All 30 finger bones and facial controls are strictly excluded from writeback.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Dict, List, Optional, Sequence, Tuple

import bpy
from mathutils import Matrix, Quaternion, Vector
import numpy as np

from . import qp_solver as qp

MAP_PROP_KEY = "acw_fullbody_map_v1"

# Canonical 22-role humanoid semantic tree (parent order guarantees parent_idx < idx)
CANONICAL_TREE: Tuple[Tuple[str, Optional[str], float, float, float], ...] = (
    # (role, parent_role, default_mass_kg, default_stiffness, default_posture_w)
    ("hips",        None,          14.0, 1.0, 0.00),
    ("spine",       "hips",        10.0, 2.2, 0.35),
    ("chest",       "spine",       12.0, 2.0, 0.35),
    ("upper_chest", "chest",        8.0, 1.8, 0.35),
    ("neck",        "upper_chest",  2.0, 1.3, 0.25),
    ("head",        "neck",         4.5, 1.0, 0.20),
    ("shoulder.L",  "upper_chest",  1.5, 2.6, 0.65),
    ("upper_arm.L", "shoulder.L",   2.2, 1.0, 0.15),
    ("forearm.L",   "upper_arm.L",  1.4, 0.9, 0.12),
    ("hand.L",      "forearm.L",    0.6, 0.8, 0.10),
    ("shoulder.R",  "upper_chest",  1.5, 2.6, 0.65),
    ("upper_arm.R", "shoulder.R",   2.2, 1.0, 0.15),
    ("forearm.R",   "upper_arm.R",  1.4, 0.9, 0.12),
    ("hand.R",      "forearm.R",    0.6, 0.8, 0.10),
    ("thigh.L",     "hips",         7.0, 1.2, 0.15),
    ("shin.L",      "thigh.L",      3.5, 1.0, 0.10),
    ("foot.L",      "shin.L",       1.0, 1.0, 0.10),
    ("toe.L",       "foot.L",       0.3, 1.2, 0.10),
    ("thigh.R",     "hips",         7.0, 1.2, 0.15),
    ("shin.R",      "thigh.R",      3.5, 1.0, 0.10),
    ("foot.R",      "shin.R",       1.0, 1.0, 0.10),
    ("toe.R",       "foot.R",       0.3, 1.2, 0.10),
)

ROLE_LABELS_ZH: Dict[str, str] = {
    "hips": "骨盆/躯干", "spine": "腰椎", "chest": "胸腔", "upper_chest": "上胸",
    "neck": "颈部", "head": "头部",
    "shoulder.L": "左肩", "upper_arm.L": "左上臂", "forearm.L": "左前臂", "hand.L": "左手",
    "shoulder.R": "右肩", "upper_arm.R": "右上臂", "forearm.R": "右前臂", "hand.R": "右手",
    "thigh.L": "左大腿", "shin.L": "左小腿", "foot.L": "左脚", "toe.L": "左脚趾",
    "thigh.R": "右大腿", "shin.R": "右小腿", "foot.R": "右脚", "toe.R": "右脚趾",
}

# Anatomical default symmetrical angle envelopes (deg) per role
_DEFAULT_LIMITS_DEG: Dict[str, Tuple[Tuple[float, float, float], Tuple[float, float, float]]] = {
    "spine":       ((-35, -30, -35), (45, 30, 35)),
    "chest":       ((-30, -25, -35), (40, 25, 35)),
    "upper_chest": ((-25, -20, -30), (35, 20, 30)),
    "neck":        ((-40, -35, -45), (45, 35, 45)),
    "head":        ((-45, -35, -55), (45, 35, 55)),
    "shoulder.L":  ((-25, -25, -30), (35, 25, 30)),
    "shoulder.R":  ((-25, -25, -30), (35, 25, 30)),
    "upper_arm.L": ((-160, -120, -110), (160, 120, 110)),
    "upper_arm.R": ((-160, -120, -110), (160, 120, 110)),
    "forearm.L":   ((-15, -100, -15), (150, 100, 15)),
    "forearm.R":   ((-15, -100, -15), (150, 100, 15)),
    "hand.L":      ((-80, -40, -75), (80, 40, 75)),
    "hand.R":      ((-80, -40, -75), (80, 40, 75)),
    "thigh.L":     ((-130, -70, -60), (60, 70, 60)),
    "thigh.R":     ((-130, -70, -60), (60, 70, 60)),
    "shin.L":      ((-10, -20, -10), (150, 20, 10)),
    "shin.R":      ((-10, -20, -10), (150, 20, 10)),
    "foot.L":      ((-60, -30, -35), (55, 30, 35)),
    "foot.R":      ((-60, -30, -35), (55, 30, 35)),
    "toe.L":       ((-45, -15, -15), (70, 15, 15)),
    "toe.R":       ((-45, -15, -15), (70, 15, 15)),
}


@dataclass
class LimbIKSpec:
    """Describes how to detect and sync a limb's native IK controller and pole target."""
    limb_id: str                 # arm.L, arm.R, leg.L, leg.R
    switch_bone: str
    switch_prop: str
    ik_active_value: float       # e.g. 0.0 for Rigify IK_FK, 1.0 for C94 FK-IK (or detected)
    target_bone: str
    pole_bone: str
    upper_role: str
    mid_role: str
    end_role: str
    twist_bone: str = ""         # e.g. C94 手掌IK扭转-目标.L


@dataclass
class RigMapping:
    preset: str                                 # C94, RIGIFY, ARP, CLOUDRIG, MIXAMO, VRM_MMD, CUSTOM
    role_to_bone: Dict[str, str]                # semantic role -> Blender pose bone name
    bone_to_role: Dict[str, str]                # Blender bone name -> semantic role
    deform_to_role: Dict[str, str] = field(default_factory=dict)  # mesh vertex group -> semantic role
    ik_specs: Dict[str, LimbIKSpec] = field(default_factory=dict)
    front_axis_world: Tuple[float, float, float] = (0.0, -1.0, 0.0)
    up_axis_world: Tuple[float, float, float] = (0.0, 0.0, 1.0)
    height_m: float = 1.65
    calibrated: bool = False
    protected_bones: List[str] = field(default_factory=list)
    role_rot_gain: Dict[str, float] = field(default_factory=dict)
    role_pivot_bone: Dict[str, str] = field(default_factory=dict)
    role_tip_bone: Dict[str, str] = field(default_factory=dict)


def _pick(bones, *candidates: str) -> Optional[str]:
    for name in candidates:
        if name in bones:
            return name
    return None


def _pick_ci(bones, *candidates: str) -> Optional[str]:
    low = {b.lower(): b for b in bones}
    for name in candidates:
        hit = low.get(name.lower())
        if hit is not None:
            return hit
    return None


def _detect_protected_bones(rig: bpy.types.Object, used: set) -> List[str]:
    """Identify finger and facial bones that must never be modified by body posing."""
    protected = []
    tokens = (
        "thumb", "index", "middle", "ring", "pinky", "f_", "finger",
        "大拇指", "食指", "中指", "无名指", "小拇指", "手指",
        "eye", "brow", "lid", "lip", "jaw", "cheek", "nose", "tongue", "teeth", "ear",
        "眼", "眉", "嘴", "唇", "舌", "下巴", "脸", "耳", "表情",
    )
    for pb in rig.pose.bones:
        if pb.name in used:
            continue
        low = pb.name.lower()
        if any(tok in low for tok in tokens):
            protected.append(pb.name)
    return protected


_C94_BODY_CONTROLS = frozenset({
    "根骨骼", "盆骨控制器", "躯干", "腰椎控制器", "胸腔控制器", "颈椎控制器", "头颅控制器",
    *(f"{name}.{side}" for side in "LR" for name in (
        "肩膀", "大臂FK", "小臂FK", "手掌FK", "大腿FK", "膝盖FK", "小腿FK", "脚掌FK",
        "手掌IK-目标", "大臂IK-极点", "手掌IK扭转-目标", "腿部IK-目标", "腿部IK-极点",
    )),
})


def _is_c94_body(rig: bpy.types.Object) -> bool:
    bones = rig.pose.bones
    return ("盆骨控制器" in bones or "躯干" in bones) and (
        "骨架设置" in bones or ("手掌FK.L" in bones and "脚掌FK.L" in bones))


def _c94_control(rig: bpy.types.Object, name: str) -> bool:
    bone = rig.data.bones.get(name)
    return (name in _C94_BODY_CONTROLS and bone is not None and not bone.use_deform
            and not any(mark in col.name for col in bone.collections
                        for mark in ("形变", "变形", "接续", "传递", "机制", "物理骨骼")))


def _detect_c94(rig: bpy.types.Object) -> Optional[RigMapping]:
    bones = rig.pose.bones
    if "盆骨控制器" not in bones and "躯干" not in bones:
        return None
    roles: Dict[str, str] = {}
    root = _pick(bones, "躯干", "盆骨控制器")
    if not root:
        return None
    roles["hips"] = root
    mapping_candidates = {
        "spine": ("腰椎控制器",),
        "chest": ("胸腔控制器",),
        "neck": ("颈椎控制器",),
        "head": ("头颅控制器",),
        "shoulder.L": ("肩膀.L",), "shoulder.R": ("肩膀.R",),
        "upper_arm.L": ("大臂FK.L",), "upper_arm.R": ("大臂FK.R",),
        "forearm.L": ("小臂FK.L",), "forearm.R": ("小臂FK.R",),
        "hand.L": ("手掌FK.L",), "hand.R": ("手掌FK.R",),
        "thigh.L": ("大腿FK.L",), "thigh.R": ("大腿FK.R",),
        "shin.L": ("小腿FK.L", "膝盖FK.L"), "shin.R": ("小腿FK.R", "膝盖FK.R"),
        "foot.L": ("脚掌FK.L",), "foot.R": ("脚掌FK.R",),
    }
    # C94 脚趾.L/R are relay bones even when their collection is visible.
    for role, cands in mapping_candidates.items():
        hit = _pick(bones, *cands)
        if hit:
            roles[role] = hit
    if len(roles) < 8:
        return None

    ik_specs: Dict[str, LimbIKSpec] = {}
    if "骨架设置" in bones:
        for side, cn in (("L", "左"), ("R", "右")):
            arm_t = _pick(bones, f"手掌IK-目标.{side}")
            arm_p = _pick(bones, f"大臂IK-极点.{side}")
            if arm_t and arm_p and f"{cn}臂FK-IK" in bones["骨架设置"]:
                # In C94, FK-IK=1.0 is IK, 0.0 is FK (check COPY_TRANSFORMS convention: 0=FK, 1=IK)
                ik_specs[f"arm.{side}"] = LimbIKSpec(
                    limb_id=f"arm.{side}",
                    switch_bone="骨架设置",
                    switch_prop=f"{cn}臂FK-IK",
                    ik_active_value=1.0,
                    target_bone=arm_t,
                    pole_bone=arm_p,
                    upper_role=f"upper_arm.{side}",
                    mid_role=f"forearm.{side}",
                    end_role=f"hand.{side}",
                    twist_bone=_pick(bones, f"手掌IK扭转-目标.{side}") or "",
                )
            leg_t = _pick(bones, f"腿部IK-目标.{side}")
            leg_p = _pick(bones, f"腿部IK-极点.{side}")
            if leg_t and leg_p and f"{cn}腿FK-IK" in bones["骨架设置"]:
                ik_specs[f"leg.{side}"] = LimbIKSpec(
                    limb_id=f"leg.{side}",
                    switch_bone="骨架设置",
                    switch_prop=f"{cn}腿FK-IK",
                    ik_active_value=1.0,
                    target_bone=leg_t,
                    pole_bone=leg_p,
                    upper_role=f"thigh.{side}",
                    mid_role=f"shin.{side}",
                    end_role=f"foot.{side}",
                )

    return _finalize_mapping(rig, "C94", roles, ik_specs)


def _detect_rigify(rig: bpy.types.Object) -> Optional[RigMapping]:
    bones = rig.pose.bones
    if not ("torso" in bones and ("upper_arm_fk.L" in bones or "thigh_fk.L" in bones)):
        return None
    roles: Dict[str, str] = {"hips": "torso"}
    # Note: In standard Rigify, spine_fk.001 is an INVERTED lower-spine control whose
    # children include thigh_fk.L/R, whereas spine_fk.002 -> spine_fk.003 form the clean
    # forward upper-body hierarchy (neck, head, shoulder.L/R) without disturbing the legs.
    cands = {
        "spine": ("spine_fk.002", "chest"),
        "chest": ("spine_fk.003",),
        "neck": ("neck",),
        "head": ("head",),
        "shoulder.L": ("shoulder.L",), "shoulder.R": ("shoulder.R",),
        "upper_arm.L": ("upper_arm_fk.L",), "upper_arm.R": ("upper_arm_fk.R",),
        "forearm.L": ("forearm_fk.L",), "forearm.R": ("forearm_fk.R",),
        "hand.L": ("hand_fk.L",), "hand.R": ("hand_fk.R",),
        "thigh.L": ("thigh_fk.L",), "thigh.R": ("thigh_fk.R",),
        "shin.L": ("shin_fk.L",), "shin.R": ("shin_fk.R",),
        "foot.L": ("foot_fk.L",), "foot.R": ("foot_fk.R",),
        "toe.L": ("toe_fk.L", "toe.L"), "toe.R": ("toe_fk.R", "toe.R"),
    }
    for role, cs in cands.items():
        hit = _pick(bones, *cs)
        if hit and hit not in roles.values():
            roles[role] = hit

    ik_specs: Dict[str, LimbIKSpec] = {}
    for side in ("L", "R"):
        sw_arm = _pick(bones, f"upper_arm_parent.{side}")
        t_arm = _pick(bones, f"hand_ik.{side}")
        p_arm = _pick(bones, f"upper_arm_ik_target.{side}")
        if sw_arm and t_arm and p_arm and "IK_FK" in bones[sw_arm]:
            ik_specs[f"arm.{side}"] = LimbIKSpec(
                limb_id=f"arm.{side}", switch_bone=sw_arm, switch_prop="IK_FK",
                ik_active_value=0.0, target_bone=t_arm, pole_bone=p_arm,
                upper_role=f"upper_arm.{side}", mid_role=f"forearm.{side}", end_role=f"hand.{side}",
            )
        sw_leg = _pick(bones, f"thigh_parent.{side}")
        t_leg = _pick(bones, f"foot_ik.{side}")
        p_leg = _pick(bones, f"thigh_ik_target.{side}")
        if sw_leg and t_leg and p_leg and "IK_FK" in bones[sw_leg]:
            ik_specs[f"leg.{side}"] = LimbIKSpec(
                limb_id=f"leg.{side}", switch_bone=sw_leg, switch_prop="IK_FK",
                ik_active_value=0.0, target_bone=t_leg, pole_bone=p_leg,
                upper_role=f"thigh.{side}", mid_role=f"shin.{side}", end_role=f"foot.{side}",
            )
    preset = "MODULAR_HUMAN" if "rigging_modular_v1" in rig else "RIGIFY"
    return _finalize_mapping(rig, preset, roles, ik_specs)


def _detect_arp(rig: bpy.types.Object) -> Optional[RigMapping]:
    bones = rig.pose.bones
    if "c_root_master.x" not in bones:
        return None
    cands = {
        "hips": ("c_root_master.x",),
        "spine": ("c_spine_01.x",),
        "chest": ("c_spine_02.x",),
        "upper_chest": ("c_spine_03.x",),
        "neck": ("c_neck.x",),
        "head": ("c_head.x",),
        "shoulder.L": ("c_shoulder.l",), "shoulder.R": ("c_shoulder.r",),
        "upper_arm.L": ("c_arm_fk.l",), "upper_arm.R": ("c_arm_fk.r",),
        "forearm.L": ("c_forearm_fk.l",), "forearm.R": ("c_forearm_fk.r",),
        "hand.L": ("c_hand_fk.l",), "hand.R": ("c_hand_fk.r",),
        "thigh.L": ("c_thigh_fk.l",), "thigh.R": ("c_thigh_fk.r",),
        "shin.L": ("c_leg_fk.l",), "shin.R": ("c_leg_fk.r",),
        "foot.L": ("c_foot_fk.l",), "foot.R": ("c_foot_fk.r",),
        "toe.L": ("c_toes_fk.l",), "toe.R": ("c_toes_fk.r",),
    }
    roles = {r: hit for r, cs in cands.items() if (hit := _pick(bones, *cs))}
    if len(roles) < 8:
        return None
    ik_specs: Dict[str, LimbIKSpec] = {}
    for side, s in (("L", "l"), ("R", "r")):
        t_a, p_a = _pick(bones, f"c_hand_ik.{s}"), _pick(bones, f"c_arms_pole.{s}")
        if t_a and p_a and "ik_fk_switch" in bones[t_a]:
            ik_specs[f"arm.{side}"] = LimbIKSpec(
                f"arm.{side}", t_a, "ik_fk_switch", 0.0, t_a, p_a,
                f"upper_arm.{side}", f"forearm.{side}", f"hand.{side}",
            )
        t_l, p_l = _pick(bones, f"c_foot_ik.{s}"), _pick(bones, f"c_leg_pole.{s}")
        if t_l and p_l and "ik_fk_switch" in bones[t_l]:
            ik_specs[f"leg.{side}"] = LimbIKSpec(
                f"leg.{side}", t_l, "ik_fk_switch", 0.0, t_l, p_l,
                f"thigh.{side}", f"shin.{side}", f"foot.{side}",
            )
    return _finalize_mapping(rig, "ARP", roles, ik_specs)


def _detect_cloudrig(rig: bpy.types.Object) -> Optional[RigMapping]:
    bones = rig.pose.bones
    if "TORSO" not in bones and "FK-Spine1" not in bones:
        return None
    cands = {
        "hips": ("TORSO", "HIPS"),
        "spine": ("SPINE-1", "FK-Spine1"),
        "chest": ("CHEST", "FK-Spine2"),
        "neck": ("NECK", "FK-Neck"),
        "head": ("HEAD", "FK-Head"),
        "shoulder.L": ("CLAVICLE.L", "Shoulder.L"), "shoulder.R": ("CLAVICLE.R", "Shoulder.R"),
        "upper_arm.L": ("FK-UpperArm.L",), "upper_arm.R": ("FK-UpperArm.R",),
        "forearm.L": ("FK-Forearm.L",), "forearm.R": ("FK-Forearm.R",),
        "hand.L": ("FK-Hand.L",), "hand.R": ("FK-Hand.R",),
        "thigh.L": ("FK-Thigh.L",), "thigh.R": ("FK-Thigh.R",),
        "shin.L": ("FK-Shin.L",), "shin.R": ("FK-Shin.R",),
        "foot.L": ("FK-Foot.L",), "foot.R": ("FK-Foot.R",),
        "toe.L": ("FK-Toe.L",), "toe.R": ("FK-Toe.R",),
    }
    roles = {r: hit for r, cs in cands.items() if (hit := _pick(bones, *cs))}
    if len(roles) < 8:
        return None
    return _finalize_mapping(rig, "CLOUDRIG", roles, {})


def _detect_mixamo_bvh_vrm(rig: bpy.types.Object) -> Optional[RigMapping]:
    bones = [b.name for b in rig.pose.bones]
    cands = {
        "hips": ("mixamorig:Hips", "Hips", "pelvis", "hips", "センター", "下半身", "J_Bip_C_Hips"),
        "spine": ("mixamorig:Spine", "LowerBack", "Spine", "spine", "上半身", "J_Bip_C_Spine"),
        "chest": ("mixamorig:Spine1", "Spine1", "chest", "上半身2", "J_Bip_C_Chest"),
        "upper_chest": ("mixamorig:Spine2", "Spine2", "UpperChest", "J_Bip_C_UpperChest"),
        "neck": ("mixamorig:Neck", "Neck", "Neck1", "首", "J_Bip_C_Neck"),
        "head": ("mixamorig:Head", "Head", "頭", "J_Bip_C_Head"),
        "shoulder.L": ("mixamorig:LeftShoulder", "LeftShoulder", "肩.L", "左肩", "J_Bip_L_Shoulder"),
        "upper_arm.L": ("mixamorig:LeftArm", "LeftArm", "腕.L", "左腕", "J_Bip_L_UpperArm"),
        "forearm.L": ("mixamorig:LeftForeArm", "LeftForeArm", "ひじ.L", "左ひじ", "J_Bip_L_LowerArm"),
        "hand.L": ("mixamorig:LeftHand", "LeftHand", "手首.L", "左手首", "J_Bip_L_Hand"),
        "shoulder.R": ("mixamorig:RightShoulder", "RightShoulder", "肩.R", "右肩", "J_Bip_R_Shoulder"),
        "upper_arm.R": ("mixamorig:RightArm", "RightArm", "腕.R", "右腕", "J_Bip_R_UpperArm"),
        "forearm.R": ("mixamorig:RightForeArm", "RightForeArm", "ひじ.R", "右ひじ", "J_Bip_R_LowerArm"),
        "hand.R": ("mixamorig:RightHand", "RightHand", "手首.R", "右手首", "J_Bip_R_Hand"),
        "thigh.L": ("mixamorig:LeftUpLeg", "LeftUpLeg", "足.L", "左足", "J_Bip_L_UpperLeg"),
        "shin.L": ("mixamorig:LeftLeg", "LeftLeg", "ひざ.L", "左ひざ", "J_Bip_L_LowerLeg"),
        "foot.L": ("mixamorig:LeftFoot", "LeftFoot", "足首.L", "左足首", "J_Bip_L_Foot"),
        "toe.L": ("mixamorig:LeftToeBase", "LeftToeBase", "つま先.L", "左つま先", "J_Bip_L_ToeBase"),
        "thigh.R": ("mixamorig:RightUpLeg", "RightUpLeg", "足.R", "右足", "J_Bip_R_UpperLeg"),
        "shin.R": ("mixamorig:RightLeg", "RightLeg", "ひざ.R", "右ひざ", "J_Bip_R_LowerLeg"),
        "foot.R": ("mixamorig:RightFoot", "RightFoot", "足首.R", "右足首", "J_Bip_R_Foot"),
        "toe.R": ("mixamorig:RightToeBase", "RightToeBase", "つま先.R", "右つま先", "J_Bip_R_ToeBase"),
    }
    roles: Dict[str, str] = {}
    used = set()
    for role, cs in cands.items():
        hit = _pick_ci(bones, *cs)
        if hit and hit not in used:
            roles[role] = hit
            used.add(hit)
    if "hips" not in roles or len(roles) < 8:
        return None
    preset = "VRM_MMD" if any(k in roles.get("hips", "") for k in ("センター", "下半身", "J_Bip")) else "MIXAMO_BVH"
    return _finalize_mapping(rig, preset, roles, {})


def _detect_generic_heuristic(rig: bpy.types.Object) -> Optional[RigMapping]:
    """Fallback heuristic for arbitrary humanoid FK rigs (e.g. CesiumMan)."""
    bones = [b for b in rig.data.bones]
    if len(bones) < 6:
        return None
    names = [b.name for b in bones]
    roles: Dict[str, str] = {}
    used = set()

    def _find_by_tokens(include: Sequence[str], side_tok: Optional[str] = None) -> Optional[str]:
        for b in bones:
            if b.name in used:
                continue
            low = b.name.lower()
            if not any(t in low for t in include):
                continue
            if side_tok == "L":
                if not any(s in low for s in ("_l_", ".l", "_l", "left", "l_")):
                    continue
                if any(s in low for s in ("_r_", ".r", "right")):
                    continue
            elif side_tok == "R":
                if not any(s in low for s in ("_r_", ".r", "_r", "right", "r_")):
                    continue
                if any(s in low for s in ("_l_", ".l", "left")):
                    continue
            return b.name
        return None

    # Sort root candidates by hierarchy depth (shallowest first)
    def _depth(b):
        d = 0
        c = b.parent
        while c is not None:
            d += 1
            c = c.parent
        return d

    bones_by_depth = sorted(bones, key=_depth)
    torso_bones = [b for b in bones_by_depth if any(t in b.name.lower() for t in ("torso", "hip", "pelvis", "spine", "root"))]
    if torso_bones:
        roles["hips"] = torso_bones[0].name
        used.add(torso_bones[0].name)
        if len(torso_bones) >= 2:
            roles["spine"] = torso_bones[1].name
            used.add(torso_bones[1].name)
        if len(torso_bones) >= 3:
            roles["chest"] = torso_bones[2].name
            used.add(torso_bones[2].name)
    else:
        roles["hips"] = bones_by_depth[0].name
        used.add(bones_by_depth[0].name)

    neck_bones = [b for b in bones_by_depth if b.name not in used and any(t in b.name.lower() for t in ("neck", "head"))]
    if len(neck_bones) >= 2:
        roles["neck"] = neck_bones[0].name
        roles["head"] = neck_bones[-1].name
        used.update((neck_bones[0].name, neck_bones[-1].name))
    elif len(neck_bones) == 1:
        roles["head"] = neck_bones[0].name
        used.add(neck_bones[0].name)

    # Side limbs sorted by hierarchy depth
    for side in ("L", "R"):
        s_toks = (("_l_", ".l", "left", "_l"), ("_r_", ".r", "right", "_r"))[0 if side == "L" else 1]
        o_toks = (("_r_", ".r", "right", "_r"), ("_l_", ".l", "left", "_l"))[0 if side == "L" else 1]

        def _is_side(nm: str) -> bool:
            low = nm.lower()
            return any(t in low for t in s_toks) and not any(t in low for t in o_toks)

        arms = [b for b in bones_by_depth if b.name not in used and _is_side(b.name)
                and any(t in b.name.lower() for t in ("arm", "shoulder", "elbow", "hand", "wrist"))]
        if len(arms) >= 3:
            roles[f"upper_arm.{side}"] = arms[0].name
            roles[f"forearm.{side}"] = arms[1].name
            roles[f"hand.{side}"] = arms[2].name
            used.update(b.name for b in arms[:3])
        elif len(arms) == 2:
            roles[f"upper_arm.{side}"] = arms[0].name
            roles[f"forearm.{side}"] = arms[1].name
            used.update(b.name for b in arms[:2])

        legs = [b for b in bones_by_depth if b.name not in used and _is_side(b.name)
                and any(t in b.name.lower() for t in ("leg", "thigh", "knee", "shin", "calf", "foot", "ankle", "toe"))]
        if len(legs) >= 4:
            roles[f"thigh.{side}"] = legs[0].name
            roles[f"shin.{side}"] = legs[1].name
            roles[f"foot.{side}"] = legs[2].name
            roles[f"toe.{side}"] = legs[3].name
            used.update(b.name for b in legs[:4])
        elif len(legs) == 3:
            roles[f"thigh.{side}"] = legs[0].name
            roles[f"shin.{side}"] = legs[1].name
            roles[f"foot.{side}"] = legs[2].name
            used.update(b.name for b in legs[:3])

    if len(roles) < 6:
        return None
    return _finalize_mapping(rig, "CUSTOM_HEURISTIC", roles, {})


def _classify_deform_bone_by_name(name: str, valid_roles: set) -> Optional[str]:
    """Classify a deform/vertex-group bone directly from its anatomical name & side before parent walking."""
    low = name.lower()
    side = ""
    if (low.endswith((".l", "_l", "-l")) or ".l." in low or "_l_" in low
            or "left" in low or "左" in name):
        side = ".L"
    elif (low.endswith((".r", "_r", "-r")) or ".r." in low or "_r_" in low
            or "right" in low or "右" in name):
        side = ".R"

    if side:
        rules = (
            (("thumb", "index", "middle", "ring", "pinky", "finger", "hand", "wrist", "palm", "metacarp",
              "手掌", "掌骨", "大拇指", "食指", "中指", "无名指", "小拇指", "手指"), f"hand{side}"),
            (("forearm", "lowerarm", "elbow", "小臂", "前臂", "肘"), f"forearm{side}"),
            (("upper_arm", "upperarm", "bicep", "deltoid", "大臂", "上臂"), f"upper_arm{side}"),
            (("shoulder", "clavicle", "collar", "肩膀", "锁骨", "肩"), f"shoulder{side}"),
            (("toe", "脚趾", "趾"), f"toe{side}"),
            (("foot", "ankle", "heel", "ball", "metatars", "脚掌", "脚跟", "跖骨", "脚"), f"foot{side}"),
            (("shin", "calf", "lowerleg", "knee", "小腿", "膝盖", "膝"), f"shin{side}"),
            (("thigh", "upperleg", "femur", "大腿"), f"thigh{side}"),
        )
        for toks, target_role in rules:
            if target_role in valid_roles and any(t in low or t in name for t in toks):
                return target_role

    mid_rules = (
        (("head", "skull", "face", "jaw", "eye", "brow", "ear", "lip", "cheek", "hair",
          "头颅", "头", "脸", "眼", "眉", "嘴", "耳", "发"), "head"),
        (("neck", "颈椎", "颈", "脖"), "neck"),
        (("upper_chest", "spine.003", "spine3", "上胸", "胸腔2"), "upper_chest"),
        (("chest", "breast", "rib", "pector", "spine.002", "spine2", "胸腔", "胸部", "胸", "脊柱2"), "chest"),
        (("spine", "waist", "abdomen", "belly", "腰椎", "腰", "腹", "脊柱1", "脊柱"), "spine"),
        (("hips", "pelvis", "butt", "glute", "hip", "sacrum", "盆骨", "骨盆", "髋", "臀", "骶骨"), "hips"),
    )
    for toks, target_role in mid_rules:
        if target_role in valid_roles and any(t in low or t in name for t in toks):
            return target_role
    if "chest" in valid_roles and any(t in low or t in name for t in ("胸腔2", "上胸", "spine3", "spine.003")):
        return "chest"
    return None


def _build_deform_to_role(rig: bpy.types.Object, role_to_bone: Dict[str, str]) -> Dict[str, str]:
    """Map every deform bone in the armature to its true anatomical role (for Puppet Mode mesh picking)."""
    bone_to_role = {bname: role for role, bname in role_to_bone.items()}
    valid_roles = set(role_to_bone.keys())
    deform_map: Dict[str, str] = {}

    # 1. Exact control bone & direct DEF-/ORG-/形变- stem match
    for role, bname in role_to_bone.items():
        deform_map[bname] = role
        stem = bname.replace("_fk", "").replace("FK", "")
        for cand in (f"DEF-{stem}", f"ORG-{stem}", f"形变-{stem}", stem):
            if cand in rig.data.bones:
                deform_map[cand] = role

    # 2. Semantic name + side classification FIRST (fixes C94 形变-扭转-小臂 / 形变-扭转-小腿 / 形变-膝盖!)
    for db in rig.data.bones:
        if db.name in deform_map:
            continue
        sem = _classify_deform_bone_by_name(db.name, valid_roles)
        if sem is not None:
            deform_map[db.name] = sem

    # 3. Walk ancestor chain or spatial proximity ONLY for remaining obscure/custom bone names
    role_heads = {
        role: rig.data.bones[bname].head_local.copy()
        for role, bname in role_to_bone.items()
        if bname in rig.data.bones
    }
    for db in rig.data.bones:
        if db.name in deform_map:
            continue
        cur = db.parent
        found_role = None
        while cur is not None:
            if cur.name in bone_to_role:
                found_role = bone_to_role[cur.name]
                break
            if cur.name in deform_map:
                found_role = deform_map[cur.name]
                break
            cur = cur.parent
        if found_role is None and role_heads and db.use_deform:
            mid = 0.5 * (db.head_local + db.tail_local)
            low = db.name.lower()
            side = ".L" if (low.endswith(".l") or "left" in low or "_l_" in low) else (
                ".R" if (low.endswith(".r") or "right" in low or "_r_" in low) else ""
            )
            best_r, best_d = None, 1e9
            for r, hpos in role_heads.items():
                if side and (r.endswith(".L") or r.endswith(".R")) and not r.endswith(side):
                    continue
                d = (mid - hpos).length
                if d < best_d:
                    best_d, best_r = d, r
            found_role = best_r
        if found_role:
            deform_map[db.name] = found_role
    return deform_map


def _estimate_height_and_axes(
    rig: bpy.types.Object, role_to_bone: Dict[str, str]
) -> Tuple[float, Tuple[float, float, float], Tuple[float, float, float]]:
    W = rig.matrix_world
    zs = []
    for bname in role_to_bone.values():
        b = rig.data.bones.get(bname)
        if b:
            zs.append((W @ b.head_local).z)
            zs.append((W @ b.tail_local).z)
    height = max(0.4, (max(zs) - min(zs))) if zs else 1.65

    # Infer front vector from left->right shoulder/hip vector crossed with +Z
    up = Vector((0.0, 0.0, 1.0))
    front = Vector((0.0, -1.0, 0.0))
    l_name = role_to_bone.get("thigh.L") or role_to_bone.get("upper_arm.L") or role_to_bone.get("shoulder.L")
    r_name = role_to_bone.get("thigh.R") or role_to_bone.get("upper_arm.R") or role_to_bone.get("shoulder.R")
    if l_name and r_name and l_name in rig.data.bones and r_name in rig.data.bones:
        pL = W @ rig.data.bones[l_name].head_local
        pR = W @ rig.data.bones[r_name].head_local
        right_to_left = (pL - pR)
        right_to_left.z = 0.0
        if right_to_left.length > 1e-4:
            right_to_left.normalize()
            # In standard Blender (-Y front, +Z up), +X is character's LEFT: (+X) x (+Z) = (0, -1, 0) = -Y!
            cand = right_to_left.cross(up)
            if cand.length > 1e-4:
                front = cand.normalized()
    return height, (float(front.x), float(front.y), float(front.z)), (0.0, 0.0, 1.0)


_BONE_PATH_RE = re.compile(r'pose\.bones\["([^"]+)"\]')


def _resolve_driven_control_bone(rig: bpy.types.Object, bname: str) -> str:
    """If a bone's transform channels are driven by an outer wrapper control bone (e.g. Modular
    Rig CTRL-Torso -> torso via SINGLE_PROP driver), follow the driver to the editable control."""
    anim = rig.animation_data
    if anim is None or not anim.drivers:
        return bname
    prefix = f'pose.bones["{bname}"].'
    candidates: Dict[str, int] = {}
    for fc in anim.drivers:
        dp = fc.data_path
        if not dp.startswith(prefix) or ".constraints[" in dp:
            continue
        prop = dp[len(prefix):]
        if prop not in ("location", "rotation_quaternion", "rotation_euler", "rotation_axis_angle"):
            continue
        expr = fc.driver.expression or ""
        for var in fc.driver.variables:
            if var.name and var.name not in expr:
                continue
            for tgt in var.targets:
                if tgt.id != rig:
                    continue
                src_b = tgt.bone_target
                if not src_b and tgt.data_path:
                    m = _BONE_PATH_RE.search(tgt.data_path)
                    if m:
                        src_b = m.group(1)
                if src_b and src_b != bname and src_b in rig.pose.bones:
                    candidates[src_b] = candidates.get(src_b, 0) + 1
    if not candidates:
        return bname
    return max(candidates.items(), key=lambda kv: kv[1])[0]


def _detect_spline_rot_gains(
    rig: bpy.types.Object, role_to_bone: Dict[str, str]
) -> Tuple[Dict[str, float], Dict[str, str], Dict[str, str]]:
    """Auto-detect multi-segment additive-spline torso controls (e.g. C94 胸腔控制器 -> 3x spline).

    When a torso control drives chained descendants with ADD COPY_ROTATION constraints targeting
    that control, rotating the control by theta actually bends the upper ribcage/shoulders/neck
    by gain * theta. Recording (gain, pivot_bone, tip_bone) lets both FK modeling and writeback
    match Blender's real spline kinematics within a few millimeters.
    """
    rot_gain: Dict[str, float] = {}
    pivot_bone: Dict[str, str] = {}
    tip_bone: Dict[str, str] = {}
    mapped_set = set(role_to_bone.values())

    children_map: Dict[str, List[str]] = {}
    for db in rig.data.bones:
        if db.parent is not None:
            children_map.setdefault(db.parent.name, []).append(db.name)

    for role in ("spine", "chest", "upper_chest", "neck"):
        ctrl = role_to_bone.get(role)
        if not ctrl or ctrl not in rig.pose.bones:
            continue
        # BFS along bone descendants accumulating ADD COPY_ROTATION targeting ctrl
        queue: List[Tuple[str, float, List[str]]] = [(ctrl, 1.0, [ctrl])]
        best_gain = 1.0
        best_path: List[str] = [ctrl]
        visited = {ctrl}
        while queue:
            cur, g_cur, path = queue.pop(0)
            if len(path) >= 6:
                continue
            for ch in children_map.get(cur, ()):
                if ch in visited or ch in mapped_set:
                    continue
                visited.add(ch)
                pb_ch = rig.pose.bones.get(ch)
                if pb_ch is None:
                    continue
                add_g = 0.0
                for con in pb_ch.constraints:
                    if (
                        con.type == "COPY_ROTATION"
                        and not con.mute
                        and con.influence > 0.25
                        and getattr(con, "subtarget", "") == ctrl
                        and getattr(con, "mix_mode", "") == "ADD"
                    ):
                        add_g += float(con.influence)
                g_next = g_cur + add_g
                p_next = path + [ch]
                if g_next > best_gain + 1e-3:
                    best_gain = g_next
                    best_path = p_next
                queue.append((ch, g_next, p_next))

        if best_gain > 1.5 and len(best_path) >= 3:
            rot_gain[role] = best_gain
            tip_bone[role] = best_path[-1]
            # Use mid-chain spline segment as effective kinematic pivot (avoids 0-len overlap with hips)
            piv = best_path[max(1, len(best_path) - 2)]
            pivot_bone[role] = piv
    return rot_gain, pivot_bone, tip_bone


def role_eval_world_matrix(
    rig_eval: bpy.types.Object, mapping: RigMapping, role: str
) -> Matrix:
    """Return clean world LocRot matrix representing a role's effective kinematic frame."""
    bname = mapping.role_to_bone[role]
    W = rig_eval.matrix_world
    tip_bn = mapping.role_tip_bone.get(role)
    if tip_bn and tip_bn in rig_eval.pose.bones:
        piv_bn = mapping.role_pivot_bone.get(role, bname)
        pb_piv = rig_eval.pose.bones.get(piv_bn, rig_eval.pose.bones[bname])
        pb_tip = rig_eval.pose.bones[tip_bn]
        loc = (W @ pb_piv.matrix).translation
        rot = (W @ pb_tip.matrix).to_3x3().normalized().to_quaternion()
        return Matrix.Translation(loc) @ rot.to_matrix().to_4x4()
    me = W @ rig_eval.pose.bones[bname].matrix
    eloc, erot, _ = me.decompose()
    return Matrix.Translation(eloc) @ erot.to_matrix().to_4x4()


def _finalize_mapping(
    rig: bpy.types.Object,
    preset: str,
    role_to_bone: Dict[str, str],
    ik_specs: Dict[str, LimbIKSpec],
    *,
    calibrated: bool = False,
) -> RigMapping:
    # Auto-resolve any driver-wrapped controls (e.g. Modular Human CTRL-* driving Rigify bones)
    resolved_roles: Dict[str, str] = {}
    used_bones = set()
    for role, bname in role_to_bone.items():
        real_b = _resolve_driven_control_bone(rig, bname)
        if real_b not in used_bones:
            resolved_roles[role] = real_b
            used_bones.add(real_b)
        elif bname not in used_bones:
            resolved_roles[role] = bname
            used_bones.add(bname)

    resolved_ik: Dict[str, LimbIKSpec] = {}
    for lid, spec in ik_specs.items():
        resolved_ik[lid] = LimbIKSpec(
            limb_id=spec.limb_id,
            switch_bone=spec.switch_bone,
            switch_prop=spec.switch_prop,
            ik_active_value=spec.ik_active_value,
            target_bone=_resolve_driven_control_bone(rig, spec.target_bone),
            pole_bone=_resolve_driven_control_bone(rig, spec.pole_bone),
            upper_role=spec.upper_role,
            mid_role=spec.mid_role,
            end_role=spec.end_role,
            twist_bone=_resolve_driven_control_bone(rig, spec.twist_bone) if spec.twist_bone else "",
        )

    # Check both ends of driver resolution. Saved and override maps can use
    # arbitrary preset names, so also identify the actual rig.
    if preset == "C94" or _is_c94_body(rig):
        targets = set(role_to_bone.values()) | set(resolved_roles.values())
        for spec in (*ik_specs.values(), *resolved_ik.values()):
            targets.update(n for n in (spec.target_bone, spec.pole_bone, spec.twist_bone) if n)
        unsafe = sorted(name for name in targets if not _c94_control(rig, name))
        if unsafe:
            raise ValueError("C94 全身姿势只能映射原生身体控制器，已拒绝 " + ", ".join(unsafe))

    bone_to_role = {b: r for r, b in resolved_roles.items()}
    deform_to_role = _build_deform_to_role(rig, resolved_roles)
    height, front, up = _estimate_height_and_axes(rig, resolved_roles)
    protected = _detect_protected_bones(rig, set(resolved_roles.values()))
    rot_gain, pivot_bone, tip_bone = _detect_spline_rot_gains(rig, resolved_roles)
    return RigMapping(
        preset=preset,
        role_to_bone=resolved_roles,
        bone_to_role=bone_to_role,
        deform_to_role=deform_to_role,
        ik_specs=resolved_ik,
        front_axis_world=front,
        up_axis_world=up,
        height_m=height,
        calibrated=calibrated,
        protected_bones=protected,
        role_rot_gain=rot_gain,
        role_pivot_bone=pivot_bone,
        role_tip_bone=tip_bone,
    )


def save_custom_mapping(rig: bpy.types.Object, mapping: RigMapping) -> None:
    payload = {
        "schema": "acw.fullbody.map.v1",
        "preset": mapping.preset,
        "role_to_bone": mapping.role_to_bone,
        "front_axis_world": list(mapping.front_axis_world),
        "up_axis_world": list(mapping.up_axis_world),
        "calibrated": mapping.calibrated,
    }
    rig[MAP_PROP_KEY] = json.dumps(payload, ensure_ascii=False)


def load_custom_mapping(rig: bpy.types.Object) -> Optional[RigMapping]:
    raw = rig.get(MAP_PROP_KEY)
    if not raw or not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("schema") != "acw.fullbody.map.v1":
            return None
        r2b = {
            r: b for r, b in data.get("role_to_bone", {}).items()
            if isinstance(r, str) and isinstance(b, str) and b in rig.pose.bones
        }
        if "hips" not in r2b:
            return None
        # Re-detect native IK specs if preset matches a known family
        auto = _detect_c94(rig) or _detect_rigify(rig) or _detect_arp(rig)
        ik_specs = auto.ik_specs if auto else {}
        m = _finalize_mapping(rig, str(data.get("preset", "CUSTOM")), r2b, ik_specs, calibrated=bool(data.get("calibrated", False)))
        if isinstance(data.get("front_axis_world"), list) and len(data["front_axis_world"]) == 3:
            m.front_axis_world = tuple(float(v) for v in data["front_axis_world"])
        return m
    except Exception:
        return None


def detect_mapping(rig: bpy.types.Object, override_roles: Optional[Dict[str, str]] = None) -> RigMapping:
    """Resolve full-body semantic mapping for any humanoid rig (custom persisted -> auto presets -> heuristic)."""
    if rig is None or rig.type != "ARMATURE":
        raise ValueError("请选择一个角色骨架对象（Armature）")

    if override_roles:
        valid = {r: b for r, b in override_roles.items() if b in rig.pose.bones}
        if "hips" not in valid:
            raise ValueError("自定义映射必须包含 hips（骨盆/躯干）主控骨")
        auto = _detect_c94(rig) or _detect_rigify(rig) or _detect_arp(rig)
        return _finalize_mapping(rig, "CUSTOM_OVERRIDE", valid, auto.ik_specs if auto else {}, calibrated=True)

    saved = load_custom_mapping(rig)
    if saved is not None:
        return saved

    for detector in (_detect_c94, _detect_rigify, _detect_arp, _detect_cloudrig, _detect_mixamo_bvh_vrm, _detect_generic_heuristic):
        found = detector(rig)
        if found is not None:
            return found
    raise ValueError("未能自动识别该骨架的人形结构，请在面板中指定自定义骨骼映射")


def calibrate_tpose_baseline(rig: bpy.types.Object, mapping: Optional[RigMapping] = None) -> RigMapping:
    """Calibrate front/up axes and persist mapping onto rig custom property."""
    m = mapping or detect_mapping(rig)
    m.calibrated = True
    save_custom_mapping(rig, m)
    return m


def is_limb_ik_active(rig: bpy.types.Object, spec: LimbIKSpec) -> bool:
    pb = rig.pose.bones.get(spec.switch_bone)
    if pb is None or spec.switch_prop not in pb:
        return False
    try:
        val = float(pb[spec.switch_prop])
        return abs(val - spec.ik_active_value) < 0.5
    except Exception:
        return False


def _infer_hinge_limits(
    rig: bpy.types.Object,
    role: str,
    bname: str,
    front_world: Vector,
    up_world: Vector,
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
    """Auto-detect which local bone axis bends anatomically backward (knee) or forward/inward (elbow)."""
    lo_deg, hi_deg = _DEFAULT_LIMITS_DEG.get(role, ((-90, -90, -90), (90, 90, 90)))
    if not (role.startswith("shin.") or role.startswith("forearm.")):
        return lo_deg, hi_deg

    b = rig.data.bones.get(bname)
    if b is None:
        return lo_deg, hi_deg
    R_w = (rig.matrix_world @ b.matrix_local).to_3x3().normalized()
    bone_dir = (R_w @ Vector((0.0, 1.0, 0.0))).normalized()  # Blender bone +Y points head->tail

    if role.startswith("shin."):
        # Knee bends backward: shin vector rotates toward -front_world (away from front)
        # Desired rotation axis u satisfies: u x bone_dir points toward -front_world
        desired_axis = bone_dir.cross(-front_world)
        max_flex = 148.0
        lo_list, hi_list = [-8.0, -15.0, -8.0], [8.0, 15.0, 8.0]
    else:
        # Elbow bends forward (toward front_world)
        desired_axis = bone_dir.cross(front_world)
        max_flex = 145.0
        lo_list, hi_list = [-15.0, -95.0, -15.0], [15.0, 95.0, 15.0]

    if desired_axis.length < 1e-4:
        return lo_deg, hi_deg
    desired_axis.normalize()

    # Find which local axis (0=X, 1=Y, 2=Z) aligns best with desired_axis
    best_ax = 0
    best_dot = 0.0
    for ax in range(3):
        axis_w = R_w.col[ax].normalized()
        d = float(axis_w.dot(desired_axis))
        if abs(d) > abs(best_dot):
            best_dot = d
            best_ax = ax

    if abs(best_dot) > 0.45:
        if best_dot > 0:
            lo_list[best_ax] = -1.0
            hi_list[best_ax] = max_flex
        else:
            lo_list[best_ax] = -max_flex
            hi_list[best_ax] = 1.0
        return tuple(lo_list), tuple(hi_list)
    return lo_deg, hi_deg


def _apply_native_rotation_limits(
    pb: bpy.types.PoseBone,
    lo_rad: List[float],
    hi_rad: List[float],
    cur_euler_rad: Tuple[float, float, float],
    rot_gain: float = 1.0,
    zero_basis_frame: bool = False,
    intersect_anatomical: bool = False,
) -> None:
    """Intersect inferred anatomical limits with enabled LOCAL LIMIT_ROTATION constraints.

    When zero_basis_frame=True (exact un-scrambled PoseBone basis frame, where q == pb.rotation_euler),
    native basis-space limits [min, max] apply DIRECTLY without subtracting cur_euler_rad so bent knees
    and elbows (-95..-140 deg) NEVER scramble their locked Z/Y axes against Blender's LIMIT_ROTATION!
    For hinge joints (intersect_anatomical=True), intersects native limits with anatomical anti-hyperextension
    bounds so loose rig limits (e.g. C94 shin +20 deg hyper-extension) NEVER flip knees backward!
    """
    has_native = [False, False, False]
    n_lo = [-math.pi, -math.pi, -math.pi]
    n_hi = [math.pi, math.pi, math.pi]
    for con in pb.constraints:
        if con.type != "LIMIT_ROTATION" or con.mute or con.influence < 0.5:
            continue
        if con.owner_space not in ("LOCAL", "LOCAL_WITH_PARENT"):
            continue
        if con.use_limit_x:
            has_native[0] = True
            if zero_basis_frame:
                n_lo[0] = max(n_lo[0], float(con.min_x))
                n_hi[0] = min(n_hi[0], float(con.max_x))
            else:
                c0 = max(float(con.min_x), min(float(con.max_x), cur_euler_rad[0]))
                n_lo[0] = max(n_lo[0], (float(con.min_x) - c0) * rot_gain)
                n_hi[0] = min(n_hi[0], (float(con.max_x) - c0) * rot_gain)
        if con.use_limit_y:
            has_native[1] = True
            if zero_basis_frame:
                n_lo[1] = max(n_lo[1], float(con.min_y))
                n_hi[1] = min(n_hi[1], float(con.max_y))
            else:
                c1 = max(float(con.min_y), min(float(con.max_y), cur_euler_rad[1]))
                n_lo[1] = max(n_lo[1], (float(con.min_y) - c1) * rot_gain)
                n_hi[1] = min(n_hi[1], (float(con.max_y) - c1) * rot_gain)
        if con.use_limit_z:
            has_native[2] = True
            if zero_basis_frame:
                n_lo[2] = max(n_lo[2], float(con.min_z))
                n_hi[2] = min(n_hi[2], float(con.max_z))
            else:
                c2 = max(float(con.min_z), min(float(con.max_z), cur_euler_rad[2]))
                n_lo[2] = max(n_lo[2], (float(con.min_z) - c2) * rot_gain)
                n_hi[2] = min(n_hi[2], (float(con.max_z) - c2) * rot_gain)
    for k in range(3):
        if has_native[k]:
            if zero_basis_frame:
                if intersect_anatomical and n_lo[k] < n_hi[k] - 1e-4:
                    i_lo = max(lo_rad[k], n_lo[k])
                    i_hi = min(hi_rad[k], n_hi[k])
                    if i_lo <= i_hi:
                        lo_rad[k], hi_rad[k] = i_lo, i_hi
                    else:
                        lo_rad[k], hi_rad[k] = n_lo[k], n_hi[k]
                else:
                    lo_rad[k] = n_lo[k]
                    hi_rad[k] = n_hi[k]
            elif rot_gain > 1.01:
                lo_rad[k] = max(lo_rad[k] - cur_euler_rad[k] * rot_gain, n_lo[k])
                hi_rad[k] = min(hi_rad[k] - cur_euler_rad[k] * rot_gain, n_hi[k])
            else:
                lo_rad[k] = n_lo[k]
                hi_rad[k] = n_hi[k]
        elif not zero_basis_frame:
            lo_rad[k] = lo_rad[k] - cur_euler_rad[k] * rot_gain
            hi_rad[k] = hi_rad[k] - cur_euler_rad[k] * rot_gain
        # Zero-delta invariance: current pose q0 MUST always lie inside [lo_rad, hi_rad]!
        q_cur_k = cur_euler_rad[k] if zero_basis_frame else 0.0
        if lo_rad[k] > q_cur_k:
            lo_rad[k] = q_cur_k
        if hi_rad[k] < q_cur_k:
            hi_rad[k] = q_cur_k
        if lo_rad[k] > hi_rad[k]:
            lo_rad[k] = hi_rad[k] = q_cur_k


_NON_RESET_PREFIXES = (
    "绑定零点-", "绑定校准-", "绑定机制-", "机制-", "形变-", "拉伸-",
    "MCH-", "ORG-", "DEF-", "VIS-", "WGT-",
)


def collect_resettable_body_bones(rig: bpy.types.Object, mapping: RigMapping) -> List[str]:
    """Return all editable body + IK control bones (including intermediate FK bones like C94 膝盖FK/盆骨控制器/根骨骼),
    strictly excluding protected finger/face bones and internal calibration/MCH/deform bones."""
    protected = set(mapping.protected_bones)
    ordered: List[str] = []
    seen: Set[str] = set()

    c94 = mapping.preset == "C94" or _is_c94_body(rig)

    def _add(bn: str) -> None:
        if not bn or bn in seen or bn in protected or bn not in rig.pose.bones:
            return
        if bn.startswith(_NON_RESET_PREFIXES) or (c94 and not _c94_control(rig, bn)):
            return
        seen.add(bn)
        ordered.append(bn)

    for bn in mapping.role_to_bone.values():
        _add(bn)
        cur = rig.data.bones.get(bn)
        cur = cur.parent if cur is not None else None
        while cur is not None:
            if not cur.use_deform and not cur.name.startswith(_NON_RESET_PREFIXES):
                _add(cur.name)
            cur = cur.parent
    for spec in mapping.ik_specs.values():
        _add(spec.target_bone)
        _add(spec.pole_bone)
        if spec.twist_bone:
            _add(spec.twist_bone)
    return ordered


def _is_bone_descendant_of(rig: bpy.types.Object, child_bn: str, anc_bn: str) -> bool:
    if child_bn not in rig.data.bones or anc_bn not in rig.data.bones:
        return False
    cur = rig.data.bones[child_bn].parent
    while cur is not None:
        if cur.name == anc_bn:
            return True
        cur = cur.parent
    return False


def build_articulated_model(
    rig: bpy.types.Object,
    mapping: RigMapping,
    *,
    depsgraph=None,
) -> Tuple[qp.ArticulatedModel, List[str]]:
    """Build a topology-agnostic ArticulatedModel directly from a live Blender rig's rest geometry."""
    dg = depsgraph or bpy.context.evaluated_depsgraph_get()
    rig_eval = rig.evaluated_get(dg)
    W = rig_eval.matrix_world

    # Keep only mapped roles in parent-first canonical order
    active_roles: List[Tuple[str, Optional[str], float, float, float]] = []
    present = set(mapping.role_to_bone.keys())
    for role, p_role, mass, stiff, pw in CANONICAL_TREE:
        if role not in present:
            continue
        # Walk up canonical tree if an intermediate role (like upper_chest or shoulder) is absent
        anc = p_role
        while anc is not None and anc not in present:
            anc = next((pr for r, pr, *_ in CANONICAL_TREE if r == anc), None)
        # If chest is a direct child of hips in Blender (not a descendant of spine, e.g. C94 胸腔控制器 -> 躯干),
        # parent chest directly under hips so waist/pelvis tilt doesn't falsely drive the upper chest!
        if role == "chest" and anc == "spine" and "hips" in present:
            ch_bn = mapping.role_to_bone["chest"]
            sp_bn = mapping.role_to_bone["spine"]
            hp_bn = mapping.role_to_bone["hips"]
            if not _is_bone_descendant_of(rig, ch_bn, sp_bn) and _is_bone_descendant_of(rig, ch_bn, hp_bn):
                anc = "hips"
        active_roles.append((role, anc, mass, stiff, pw))

    role_names = [r[0] for r in active_roles]
    bone_names = [mapping.role_to_bone[r] for r in role_names]
    role_idx = {r: i for i, r in enumerate(role_names)}

    B = len(active_roles)
    parent_idx = np.full(B, -1, dtype=np.int32)
    joint_type = np.full(B, qp.JOINT_EULER_XYZ, dtype=np.int32)
    dof_offset = np.zeros(B, dtype=np.int32)
    dof_count = np.zeros(B, dtype=np.int32)
    dof_axis_list: List[int] = []
    q_min_list: List[float] = []
    q_max_list: List[float] = []
    stiff_list: List[float] = []
    posture_list: List[float] = []

    rest_pos = np.zeros((B, 3), dtype=np.float64)
    rest_quat = np.zeros((B, 4), dtype=np.float64)
    bone_mass = np.zeros(B, dtype=np.float64)
    bone_com = np.zeros((B, 3), dtype=np.float64)

    # Capture both Edit-Mode rest world rotations (for anatomical limits) and current
    # evaluated relative bone positions (so non-zero constraints/intermediate bones such
    # as C94 knee helpers and 3x spline chest start with exact 0.000mm FK parity).
    rest_world_mats: List[Matrix] = []
    eval_world_mats: List[Matrix] = []
    for role, bname in zip(role_names, bone_names):
        db = rig.data.bones[bname]
        mw = W @ db.matrix_local
        loc, rot, _ = mw.decompose()
        rest_world_mats.append(Matrix.Translation(loc) @ rot.to_matrix().to_4x4())
        eval_world_mats.append(role_eval_world_matrix(rig_eval, mapping, role))

    front_v = Vector(mapping.front_axis_world)
    up_v = Vector(mapping.up_axis_world)

    off = 0
    for i, (role, anc, mass, stiff, pw) in enumerate(active_roles):
        bname = bone_names[i]
        db = rig.data.bones[bname]
        bone_mass[i] = mass
        bone_com[i] = (0.0, 0.5 * float(db.length) * float(W.to_scale().y), 0.0)

        if anc is None:
            parent_idx[i] = -1
            joint_type[i] = qp.JOINT_FREE_6DOF
            loc, rot, _ = eval_world_mats[i].decompose()
            rest_pos[i] = (loc.x, loc.y, loc.z)
            rest_quat[i] = (rot.w, rot.x, rot.y, rot.z)
            axes = (0, 1, 2, 3, 4, 5)
            dof_offset[i] = off
            dof_count[i] = 6
            dof_axis_list.extend(axes)
            q_min_list.extend([-10.0] * 6)
            q_max_list.extend([10.0] * 6)
            stiff_list.extend([stiff] * 6)
            posture_list.extend([0.0] * 6)
            off += 6
        else:
            p = role_idx[anc]
            parent_idx[i] = p
            joint_type[i] = qp.JOINT_EULER_XYZ
            pb = rig.pose.bones[bname]
            gain = float(mapping.role_rot_gain.get(role, 1.0))
            R_basis = pb.matrix_basis.to_3x3().normalized()
            cur_eul = R_basis.to_euler("XYZ")
            # Clamp cur_eul by active LOCAL LIMIT_ROTATION constraints so R_zero_i matches the exact
            # post-constraint rotation Blender evaluated into eval_world_mats[i] (even if pb.rotation_euler
            # holds pre-clamped values like Z=+4.7deg on a Z=[0,0] locked knee or elbow!).
            ce_x, ce_y, ce_z = float(cur_eul.x), float(cur_eul.y), float(cur_eul.z)
            for _con in pb.constraints:
                if _con.type == "LIMIT_ROTATION" and not _con.mute and _con.influence >= 0.5 and _con.owner_space in ("LOCAL", "LOCAL_WITH_PARENT"):
                    if _con.use_limit_x:
                        ce_x = max(float(_con.min_x), min(float(_con.max_x), ce_x))
                    if _con.use_limit_y:
                        ce_y = max(float(_con.min_y), min(float(_con.max_y), ce_y))
                    if _con.use_limit_z:
                        ce_z = max(float(_con.min_z), min(float(_con.max_z), ce_z))
            R_basis_eff = Matrix(qp.euler_xyz_to_mat3_np(ce_x, ce_y, ce_z).tolist())
            # For standard 1:1 joints away from Euler Y gimbal lock (including deeply bent -140 deg knees/elbows!),
            # anchor rest_quat to the EXACT zero-basis orientation (R_eval @ R_basis_eff^-1) so q == effective
            # pb.rotation_euler and Blender's LOCAL LIMIT_ROTATION axes stay 100% aligned at every pose!
            use_zero_basis = (
                gain <= 1.01
                and not any(pb.lock_rotation)
                and abs(ce_y) < math.radians(80.0)
            )
            rel_eval = eval_world_mats[p].inverted() @ eval_world_mats[i]
            eloc, erot, _ = rel_eval.decompose()
            rest_pos[i] = (eloc.x, eloc.y, eloc.z)
            if use_zero_basis:
                R_eval_p = eval_world_mats[p].to_3x3().normalized()
                R_eval_i = eval_world_mats[i].to_3x3().normalized()
                R_zero_i = (R_eval_i @ R_basis_eff.transposed()).normalized()
                zrot = (R_eval_p.transposed() @ R_zero_i).to_quaternion().normalized()
                rest_quat[i] = (zrot.w, zrot.x, zrot.y, zrot.z)
            else:
                rest_quat[i] = (erot.w, erot.x, erot.y, erot.z)

            lo_deg, hi_deg = _infer_hinge_limits(rig, role, bname, front_v, up_v)
            lo_rad = [math.radians(v) for v in lo_deg]
            hi_rad = [math.radians(v) for v in hi_deg]
            _apply_native_rotation_limits(
                pb, lo_rad, hi_rad,
                (ce_x, ce_y, ce_z),
                rot_gain=gain,
                zero_basis_frame=use_zero_basis,
                intersect_anatomical=role.startswith(("shin.", "forearm.")),
            )
            axes = [ax for ax in range(3) if not pb.lock_rotation[ax]]
            if not axes:
                axes = [0, 1, 2]
            dof_offset[i] = off
            dof_count[i] = len(axes)
            dof_axis_list.extend(axes)
            for ax in axes:
                q_min_list.append(lo_rad[ax])
                q_max_list.append(hi_rad[ax])
                stiff_list.append(stiff)
                posture_list.append(pw)
            off += len(axes)

    model = qp.ArticulatedModel(
        bone_names=role_names,
        parent_idx=parent_idx,
        joint_type=joint_type,
        dof_offset=dof_offset,
        dof_count=dof_count,
        dof_axis=np.array(dof_axis_list, dtype=np.int32),
        rest_pos=rest_pos,
        rest_quat=rest_quat,
        bone_mass=bone_mass,
        bone_com_local=bone_com,
        q_min=np.array(q_min_list, dtype=np.float64),
        q_max=np.array(q_max_list, dtype=np.float64),
        stiffness=np.array(stiff_list, dtype=np.float64),
        posture_weight=np.array(posture_list, dtype=np.float64),
    )
    return model, bone_names


def extract_solver_state(
    rig: bpy.types.Object,
    mapping: RigMapping,
    model: qp.ArticulatedModel,
    *,
    depsgraph=None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Read current evaluated Blender pose into (root_pos, root_quat, q) matching ArticulatedModel exactly."""
    dg = depsgraph or bpy.context.evaluated_depsgraph_get()
    rig_eval = rig.evaluated_get(dg)

    # Gather current world rotation & position of each mapped role
    cur_world_rot: List[np.ndarray] = []
    cur_world_pos: List[np.ndarray] = []
    for role in model.bone_names:
        mw = role_eval_world_matrix(rig_eval, mapping, role)
        loc, rot, _ = mw.decompose()
        cur_world_pos.append(np.array([loc.x, loc.y, loc.z], dtype=np.float64))
        cur_world_rot.append(qp.quat_to_mat3_np(np.array([rot.w, rot.x, rot.y, rot.z], dtype=np.float64)))

    root_pos = cur_world_pos[0].copy()
    root_quat = qp.mat3_to_quat_np(cur_world_rot[0])
    q = np.zeros(model.n_dofs, dtype=np.float64)

    for i in range(1, model.n_bones):
        p = int(model.parent_idx[i])
        R_rest = qp.quat_to_mat3_np(model.rest_quat[i])
        R_base = (cur_world_rot[p] @ R_rest) if p >= 0 else R_rest
        R_loc = R_base.T @ cur_world_rot[i]
        ex, ey, ez = qp.mat3_to_euler_xyz_np(R_loc)
        vals = (ex, ey, ez)
        off = int(model.dof_offset[i])
        cnt = int(model.dof_count[i])
        for k in range(cnt):
            ax = int(model.dof_axis[off + k])
            q[off + k] = vals[ax]
    return root_pos, root_quat, q

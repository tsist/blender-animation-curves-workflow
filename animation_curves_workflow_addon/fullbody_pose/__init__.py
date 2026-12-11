# SPDX-License-Identifier: GPL-3.0-or-later
"""Whole-body differential QP-IK posing, universal foot grounding, and daily pose tools."""
from __future__ import annotations

import bpy

from . import cli_ops, daily_pose_ui, fast_writeback, finger_direction, finger_pose, foot_contact, hand_overlap, native_bridge, neural_prior, overlay_gpu, prop_contact, puppet_modal, qp_solver, rig_adapter, self_collision

_REGISTERED = []
_PROPS_REGISTERED = False


def register():
    global _PROPS_REGISTERED
    if _REGISTERED:
        raise RuntimeError("fullbody_pose already registered")
    try:
        for cls in (*daily_pose_ui.CLASSES, *finger_pose.CLASSES, finger_direction.ACW_OT_turn_held_fingertip,
                    *hand_overlap.CLASSES):
            bpy.utils.register_class(cls)
            _REGISTERED.append(cls)
        prop_contact.register()
        _PROPS_REGISTERED = True
    except Exception:
        unregister()
        raise


def unregister():
    global _PROPS_REGISTERED
    hand_overlap.stop_scan()
    if _PROPS_REGISTERED:
        prop_contact.unregister()
        _PROPS_REGISTERED = False
    puppet_modal.force_clear_session_state()
    overlay_gpu.set_overlay_state(None)
    while _REGISTERED:
        bpy.utils.unregister_class(_REGISTERED[-1])
        _REGISTERED.pop()


__all__ = [
    "cli_ops", "daily_pose_ui", "fast_writeback", "foot_contact", "native_bridge",
    "neural_prior", "overlay_gpu", "puppet_modal", "qp_solver", "rig_adapter", "self_collision",
    "register", "unregister",
]

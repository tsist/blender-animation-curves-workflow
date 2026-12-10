# SPDX-License-Identifier: GPL-3.0-or-later
"""Whole-body differential QP-IK posing, universal foot grounding, and daily pose tools."""
from __future__ import annotations

import bpy

from . import cli_ops, daily_pose_ui, fast_writeback, foot_contact, native_bridge, neural_prior, overlay_gpu, puppet_modal, qp_solver, rig_adapter, self_collision

_REGISTERED = []


def register():
    if _REGISTERED:
        raise RuntimeError("fullbody_pose already registered")
    try:
        for cls in daily_pose_ui.CLASSES:
            bpy.utils.register_class(cls)
            _REGISTERED.append(cls)
    except Exception:
        unregister()
        raise


def unregister():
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

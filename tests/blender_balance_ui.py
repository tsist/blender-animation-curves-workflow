# SPDX-License-Identifier: GPL-3.0-or-later
"""Headless Blender 5.3 lifecycle & no-scipy test for balance_ui."""
from __future__ import annotations

from pathlib import Path
import sys

import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import animation_curves_workflow_addon as acw

OPS = (
    "balance_measure",
    "balance_load_analysis",
    "balance_jump_issue",
    "balance_clear",
)


def _check_registered():
    for name in OPS:
        assert hasattr(bpy.ops.acw, name), f"missing operator acw.{name}"
    assert hasattr(bpy.types, "ACW_PT_balance_current"), "missing panel ACW_PT_balance_current"
    assert "scipy" not in sys.modules, "scipy must not be imported"


def _check_unregistered():
    assert not hasattr(bpy.types, "ACW_PT_balance_current"), "panel leaked after unregister"


acw.register()
_check_registered()
acw.unregister()
_check_unregistered()
acw.register()
_check_registered()
acw.unregister()
_check_unregistered()

# Verify op=balance validation works inside Blender's bundled Python (no scipy)
from animation_curves_workflow_addon.balance import api
from animation_curves_workflow_addon.balance.core.loads import assess_loads

res = assess_loads(
    [0.0, 0.0, 1.0],
    [
        {"id": "L", "point": [0.1, 0.0, 0.0], "normal": [0.0, 0.0, 1.0], "mu": 0.5,
         "patch": [[0.05, -0.08, 0.0], [0.15, -0.08, 0.0], [0.15, 0.08, 0.0], [0.05, 0.08, 0.0]]},
        {"id": "R", "point": [-0.1, 0.0, 0.0], "normal": [0.0, 0.0, 1.0], "mu": 0.5,
         "patch": [[-0.15, -0.08, 0.0], [-0.05, -0.08, 0.0], [-0.05, 0.08, 0.0], [-0.15, 0.08, 0.0]]},
    ],
    gravity=(0.0, 0.0, -9.81),
)
assert res["status"] == "feasible"
assert "scipy" not in sys.modules, "scipy unexpectedly loaded inside Blender"
assert api.SCHEMA == "animation.balance.v1"
req = {
    "op": "balance",
    "schema": api.SCHEMA,
    "command": "inspect",
    "target": {"object": "Rig", "rig": "C94", "base": {"action": "Walk", "slot": "OBSlot"}},
    "frames": [1, 24],
    "intent": "verify contract inside Blender",
    "surfaces": ["Ground"],
}
assert api.validate_request(req) == req
print("blender_balance_ui: OK (register/unregister/re-register, no scipy)")

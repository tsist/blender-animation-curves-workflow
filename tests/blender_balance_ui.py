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
from animation_curves_workflow_addon import native
from animation_curves_workflow_addon.balance import api, batch, validate_layer, writeback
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
assert validate_layer.timestamps(2, 4) == [1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5]
assert batch.execute
for invalid in ({"protected_frames": [1, 25]}, {"protected_frames": [1, 1]},
                {"contacts": [dict(part="knee.L", surface="Ground", mode="kneel",
                                   span=[2, 2], bearing=True, open_start=True)]}):
    try:
        api.validate_request({**req, **invalid})
    except native.WorkflowError as exc:
        assert exc.code == "INVALID_REQUEST"
    else:
        raise AssertionError(f"accepted invalid input {invalid}")


def check_local_splice():
    # Two axes have different keys. Verification probes and the other axis'
    # keys must not become extra knots outside the edited window.
    cube = bpy.data.objects["Cube"]
    cube.keyframe_insert("location", index=0, frame=1)
    ad = cube.animation_data
    action, slot = ad.action, ad.action_slot
    bag = action.layers[0].strips[0].channelbag(slot)
    path = 'pose.bones["Control"].location'
    channels = []
    for axis, middle in enumerate((2, 8)):
        curve = bag.fcurves.new(path, index=axis)
        for f in (1, middle, 10):
            curve.keyframe_points.insert(f, f + axis).interpolation = "LINEAR"
        channels.append(dict(path=path, index=axis, interpolation="LINEAR",
                             keys=[dict(frame=f, value=-f) for f in range(1, 11)]))
    ad.action = None
    strip = ad.nla_tracks.new().strips.new("Base", 1, action)
    strip.action_slot = slot
    strip.blend_type = "COMBINE"
    old = dict(strip=strip, blend_type="COMBINE", influence=1., start=1, end=10)
    result = writeback._retain_location_keys(channels, [old], 4, 6)
    assert [[k["frame"] for k in c["keys"]] for c in result] == [[1, 2, 4, 5, 6, 10], [1, 4, 5, 6, 8, 10]]
    for axis, channel in enumerate(result):
        for k in channel["keys"]:
            f = k["frame"]
            assert k["value"] == (-f if 4 <= f <= 6 else f + axis)
    assert writeback._retain_location_keys(channels, [old, old], 4, 6) == channels
    assert all(len(c["keys"]) == 10 for c in channels)


check_local_splice()
print("blender_balance_ui: OK (register/unregister/re-register, no scipy)")

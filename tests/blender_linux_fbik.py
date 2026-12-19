# SPDX-License-Identifier: GPL-3.0-or-later
"""Cold smoke: run after installing and enabling the Linux ZIP in a fresh profile."""
import importlib
from pathlib import Path

import bpy
import numpy as np

addons = [entry.module for entry in bpy.context.preferences.addons
          if entry.module == "animation_curves_workflow_addon"
          or entry.module.endswith(".animation_curves_workflow_addon")]
assert len(addons) == 1, "Enable exactly one Animation Curves Workflow first"
bridge = importlib.import_module(addons[0] + ".fullbody_pose.native_bridge")
qp = importlib.import_module(addons[0] + ".fullbody_pose.qp_solver")
info = bridge.backend_info()
assert info["native_loaded"] and info["has_daqp"], info
assert Path(info["path"]).name == "libfbik_kernel_linux64.so", info

rig = qp.ArticulatedModel(
    bone_names=["root", "effector"], parent_idx=[-1, 0],
    joint_type=[qp.JOINT_FREE_6DOF, qp.JOINT_EULER_XYZ],
    dof_offset=[0, 6], dof_count=[6, 3], dof_axis=[0, 1, 2, 3, 4, 5, 0, 1, 2],
    rest_pos=[[0, 0, 0], [0, 0, 1]], rest_quat=[[1, 0, 0, 0]] * 2,
    bone_mass=[1, 1], bone_com_local=[[0, 0, 0]] * 2,
    q_min=[-1] * 9, q_max=[1] * 9, stiffness=[1] * 9, posture_weight=[0] * 9,
)
target = (0.125, -0.04, 1.02)
task = qp.SpatialTask(1, qp.TASK_POS_L3, target_pos=target)
opts = dict(tasks=[task])
native = qp.solve_fullbody(rig, [0, 0, 0], [1, 0, 0, 0], [0] * 9, **opts)
fallback = qp.solve_fullbody(
    rig, [0, 0, 0], [1, 0, 0, 0], [0] * 9,
    config=qp.SolveConfig(force_numpy=True), **opts,
)
assert native.ok and native.backend == "c99_daqp" and native.daqp_total_iters > 0, native
assert fallback.ok and fallback.backend != native.backend, fallback
assert np.linalg.norm(native.world_pos[1] - target) < 2e-4, native
assert np.linalg.norm(fallback.world_pos[1] - target) < 2e-4, fallback
assert np.allclose(native.world_pos, fallback.world_pos, atol=2e-4, rtol=0)
print("PASS: installed Linux FBIK solved two-bone target with C99 DAQP; matched NumPy")

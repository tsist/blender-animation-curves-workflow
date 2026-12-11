# SPDX-License-Identifier: GPL-3.0-or-later
"""Change the direction of a distal phalanx around a stationary skin point."""
from math import degrees, radians

import bpy
import numpy as np
from bpy.props import BoolProperty, EnumProperty, FloatProperty
from mathutils import Quaternion, Vector

from . import finger_pose as fp


def turn_fingertip(context, hand, digit, angle, keyframe=None):
    rig = hand.rig
    if rig.library or rig.override_library:
        raise ValueError('请在本地可编辑的角色上调整指向')
    chain = hand.digits[digit]
    names = (chain.palm_control, *chain.controls) if chain.palm_control else chain.controls
    bones = [rig.pose.bones[name] for name in names]
    saved = [bone.matrix_basis.copy() for bone in bones]
    graph = context.evaluated_depsgraph_get()
    rig_eval = rig.evaluated_get(graph)
    last = rig_eval.pose.bones[chain.deform[-1]]
    heading = (rig_eval.matrix_world.to_3x3() @ (last.tail - last.head)).normalized()
    tail = rig_eval.matrix_world @ last.tail
    inward = fp._basis(hand, rig_eval)[-1]
    region = digit + '_tip'
    rows = fp._mesh_regions(hand, context, graph).get(region)
    if rows is None or not len(rows):
        raise ValueError('请显示已蒙皮的指腹网格')
    held = fp._fixed_targets(hand).get(digit)
    spot = held.point if held else fp._pad_point(rows, tail, heading, inward, True)
    index = int(np.argmin(np.linalg.norm(rows - np.asarray(spot), axis=1)))
    if held and (Vector(rows[index]) - spot).length > .002:
        raise ValueError('已固定的指腹不在当前位置，请先恢复接触或解除旧固定')
    anchor = Vector(rows[index])
    limits = np.asarray([fp._angle_limits(bone, bone.name == chain.palm_control) for bone in bones])
    axes = np.argwhere(limits[:, :, 1] - limits[:, :, 0] > 1e-6)
    last_axes = [j for i, j in axes if i == len(bones)-1]
    if not last_axes:
        raise ValueError('末节没有可转动的通道')
    distal = fp._bone_world(rig_eval, bones[-1].name).to_quaternion()
    hinge = max((distal @ fp._AXES[j] for j in last_axes),
                key=lambda axis: abs(axis.cross(heading).dot(inward)))
    if hinge.cross(heading).dot(inward) < 0.:
        hinge.negate()
    desired = Quaternion(hinge, angle) @ heading
    arm = .010  # Ten millimetres trades off directional error against pad drift.

    def sample():
        evaluated = rig.evaluated_get(context.evaluated_depsgraph_get())
        tip = evaluated.pose.bones[chain.deform[-1]]
        direction = (evaluated.matrix_world.to_3x3() @ (tip.tail - tip.head)).normalized()
        patch = fp._mesh_regions(hand, context, context.evaluated_depsgraph_get())[region]
        return Vector(patch[index]), direction

    def residual(point, direction):
        return np.asarray((*(anchor - point), *((desired - direction) * arm)))

    try:
        for _ in range(12):
            point, direction = sample()
            error = residual(point, direction)
            if (point - anchor).length < .00020 and direction.angle(desired) < radians(.6):
                break
            values = np.asarray([tuple(fp._bone_angles(bone)) for bone in bones])
            columns = []
            for i, j in axes:
                trial = values[i].copy()
                eps = -.005 if trial[j] > limits[i,j,1]-.006 else .005
                trial[j] += eps
                fp._set_angles(bones[i], trial)
                context.view_layer.update()
                perturbed_point, perturbed_direction = sample()
                columns.append((error - residual(perturbed_point, perturbed_direction))/eps)
                fp._set_angles(bones[i], values[i])
            jac = np.asarray(columns).T
            free = np.ones(len(axes), dtype=bool)
            channels = tuple(axes.T)
            lower = np.maximum(-.25, limits[:, :, 0][channels] - values[channels])
            upper = np.minimum(.25, limits[:, :, 1][channels] - values[channels])
            delta = np.zeros(len(axes))
            for _constraint in range(len(axes)):
                matrix = jac[:,free]
                rhs = error - jac[:,~free] @ delta[~free]
                delta[free] = matrix.T @ np.linalg.solve(matrix @ matrix.T + np.eye(6) * 1e-8, rhs)
                overflow = np.maximum(lower-delta, delta-upper)
                joint = int(np.argmax(np.where(free, overflow, -np.inf)))
                if overflow[joint] <= 0.:
                    break
                delta[joint] = np.clip(delta[joint], lower[joint], upper[joint])
                free[joint] = False
            for rate in (1., .4, .15):
                trial = values.copy()
                trial[tuple(axes.T)] += delta * rate
                trial = np.clip(trial, limits[:, :, 0], limits[:, :, 1])
                for bone, angles in zip(bones, trial):
                    fp._set_angles(bone, angles)
                context.view_layer.update()
                new_point, new_direction = sample()
                if np.linalg.norm(residual(new_point, new_direction)) + 1e-7 < np.linalg.norm(error):
                    break
            else:
                for bone, angles in zip(bones, values):
                    fp._set_angles(bone, angles)
                context.view_layer.update()
                break
        point, direction = sample()
        drift, remaining = (point - anchor).length, direction.angle(desired)
        if drift > .0008 or remaining > max(radians(1.), abs(angle) * .35):
            raise ValueError('这个角度超过当前指节可达范围，请减小角度或先弯曲手指')
        if keyframe is not None:
            fp.write_pose_keys(rig, names, keyframe)
        return {'skin_drift_mm': drift * 1000, 'turned_deg': degrees(heading.angle(direction)),
                'direction_error_deg': degrees(remaining)}
    except Exception:
        for bone, matrix in zip(bones, saved):
            bone.matrix_basis = matrix
        context.view_layer.update()
        raise


class ACW_OT_turn_held_fingertip(bpy.types.Operator):
    bl_idname = 'animation_curves.turn_held_fingertip'
    bl_label = '固定指腹并调整指向'
    bl_options = {'REGISTER', 'UNDO'}

    side: EnumProperty(name='手', items=fp._SIDE, default='R')
    digit: EnumProperty(name='手指', items=fp._DIGIT, default='index')
    angle: FloatProperty(name='转角', subtype='ANGLE', min=radians(-70), max=radians(70), default=radians(5))
    insert_keys: BoolProperty(name='为结果插键', default=False)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        try:
            result = turn_fingertip(context, fp.resolve_hand(context.object, self.side), self.digit, self.angle,
                                    context.scene.frame_current_final if self.insert_keys else None)
        except (ValueError, RuntimeError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f"指向转动 {result['turned_deg']:.1f}°，指腹位移 {result['skin_drift_mm']:.2f} 毫米")
        return {'FINISHED'}

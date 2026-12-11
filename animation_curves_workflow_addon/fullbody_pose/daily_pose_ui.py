# SPDX-License-Identifier: GPL-3.0-or-later
"""Artist-facing daily pose tools, custom rig mapping UI, and universal foot-planting operators.

Surfaces existing production_pose capabilities (Breakdown/Push/Relax with optional hip follow,
one-click Mirror Paste, local Pose Asset capture/apply, Motion Paths) plus full-body posing
and three-mode keyframe foot planting directly inside the A·动画 workbench sidebar.
"""
from __future__ import annotations

from typing import List

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, StringProperty

from . import foot_contact as fc
from . import native_bridge as nb
from . import neural_prior as npr
from . import puppet_modal
from .rig_adapter import (
    CANONICAL_TREE,
    ROLE_LABELS_ZH,
    calibrate_tpose_baseline,
    collect_resettable_body_bones,
    detect_mapping,
    save_custom_mapping,
)


def _pose_bone_targets(context, rig: bpy.types.Object, include_hips: bool = False) -> List[str]:
    selected = [pb.name for pb in rig.pose.bones if pb.select]
    if not selected:
        try:
            mapping = detect_mapping(rig)
            selected = list(mapping.role_to_bone.values())
        except Exception:
            selected = [pb.name for pb in rig.pose.bones]
    if include_hips:
        try:
            hips = detect_mapping(rig).role_to_bone.get("hips")
            if hips and hips not in selected:
                selected.insert(0, hips)
        except Exception:
            pass
    return list(dict.fromkeys(selected))


class ACW_OT_daily_pose_blend(bpy.types.Operator):
    """Apply Breakdown, Push, or Relax on selected/body bones with optional hip follow."""
    bl_idname = "animation_curves.daily_pose_blend"
    bl_label = "应用姿态补间"
    bl_description = "在当前帧对所选或全身控制骨执行中间帧、夸张推姿或缓和松弛"
    bl_options = {"REGISTER", "UNDO"}

    tool: EnumProperty(
        items=(
            ("breakdown", "中间过渡", "在前后关键帧之间插值过渡"),
            ("push", "夸张推姿", "放大当前姿态相对前后帧的趋势"),
            ("relax", "柔化松弛", "向前后关键帧中线柔化收拢"),
        ),
        default="breakdown",
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE"

    def execute(self, context):
        from .. import production_pose, workbench_tools
        rig = context.active_object
        props = workbench_tools.settings(context)
        try:
            bones = _pose_bone_targets(context, rig, include_hips=bool(props.fbp_inbetween_hip_follow))
            res = production_pose.apply(
                context, rig,
                tool=self.tool,
                bones=bones,
                frame=float(context.scene.frame_current) + float(context.scene.frame_subframe),
                options={"factor": float(props.fbp_inbetween_factor)},
            )
            if res.get("status") == "unchanged":
                return workbench_tools.report(self, context, "当前帧与前后关键帧一致，未产生变化", "INFO")
            return workbench_tools.report(self, context, f"已应用补间（影响 {res.get('channels', 0)} 条曲线，已保留原动作）")
        except Exception as exc:
            return workbench_tools.failed(self, context, exc)


class ACW_OT_daily_mirror_pose(bpy.types.Operator):
    """One-click left/right mirrored pose paste."""
    bl_idname = "animation_curves.daily_mirror_pose"
    bl_label = "一键左右镜像姿态"
    bl_description = "把当前所选（或全身）姿态镜像粘贴到对称侧并保留原动作"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE"

    def execute(self, context):
        from .. import production_pose, workbench_tools
        rig = context.active_object
        try:
            src_bones = _pose_bone_targets(context, rig, include_hips=True)
            dst_bones = []
            for bn in src_bones:
                flipped = bpy.utils.flip_name(bn)
                if flipped in rig.pose.bones:
                    dst_bones.append(flipped)
                else:
                    dst_bones.append(bn)
            dst_bones = list(dict.fromkeys(dst_bones))
            ad = rig.animation_data
            has_active_action = bool(ad and ad.action and not getattr(ad, "is_tweakmode", False))
            if has_active_action:
                res = production_pose.apply(
                    context, rig,
                    tool="mirror_paste",
                    bones=dst_bones,
                    frame=float(context.scene.frame_current) + float(context.scene.frame_subframe),
                    options={"source_bones": src_bones, "factor": 1.0},
                )
                return workbench_tools.report(self, context, f"已镜像姿态（写入 {res.get('channels', 0)} 条曲线）")

            # Live Pose Mode mirror without requiring a pre-existing Action:
            # snapshot source transforms first so bidirectional L<->R swaps never clobber each other.
            snaps = {}
            for bn in src_bones:
                pb = rig.pose.bones.get(bn)
                if pb is not None:
                    snaps[bn] = (
                        pb.location.copy(),
                        pb.rotation_quaternion.copy(),
                        pb.rotation_euler.copy(),
                        pb.scale.copy(),
                        pb.rotation_mode,
                    )
            mirrored = 0
            for bn, (loc, q, eul, scl, rmode) in snaps.items():
                flipped = bpy.utils.flip_name(bn)
                dst_pb = rig.pose.bones.get(flipped if flipped in rig.pose.bones else bn)
                if dst_pb is None:
                    continue
                if not all(dst_pb.lock_location):
                    dst_pb.location = (-loc.x, loc.y, loc.z)
                if dst_pb.rotation_mode == "QUATERNION":
                    dst_pb.rotation_quaternion = (q.w, q.x, -q.y, -q.z)
                elif dst_pb.rotation_mode == "AXIS_ANGLE":
                    from mathutils import Quaternion
                    qm = Quaternion((q.w, q.x, -q.y, -q.z)).normalized()
                    ax, ang = qm.to_axis_angle()
                    dst_pb.rotation_axis_angle = (ang, ax.x, ax.y, ax.z)
                else:
                    if rmode == "QUATERNION":
                        from mathutils import Quaternion
                        em = Quaternion((q.w, q.x, -q.y, -q.z)).normalized().to_euler(dst_pb.rotation_mode)
                        dst_pb.rotation_euler = (em.x, em.y, em.z)
                    else:
                        dst_pb.rotation_euler = (eul.x, -eul.y, -eul.z)
                mirrored += 1
            bpy.context.view_layer.update()
            return workbench_tools.report(self, context, f"已镜像 {mirrored} 根骨骼姿态（实时姿态模式）")
        except Exception as exc:
            return workbench_tools.failed(self, context, exc)


class ACW_OT_daily_pose_asset(bpy.types.Operator):
    """Capture or apply a local Pose Library asset Action."""
    bl_idname = "animation_curves.daily_pose_asset"
    bl_label = "本地姿态库操作"
    bl_description = "保存当前全身/所选姿态为本地姿态资产，或从已有姿态资产一键套用"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(
        items=(
            ("capture", "保存当前姿态", "将当前姿态保存为本地姿态资产"),
            ("apply", "套用姿态资产", "将指定本地姿态资产应用到当前帧"),
        ),
        default="capture",
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE"

    def execute(self, context):
        from .. import production_pose, workbench_tools
        rig = context.active_object
        props = workbench_tools.settings(context)
        name = (props.fbp_pose_asset_name or "").strip()
        if not name:
            return workbench_tools.report(self, context, "请先输入姿态资产名称", "ERROR")
        try:
            bones = _pose_bone_targets(context, rig, include_hips=True)
            res = production_pose.pose_asset(
                context, rig,
                tool=self.action,
                bones=bones,
                asset_name=name,
                frame=float(context.scene.frame_current) + float(context.scene.frame_subframe),
            )
            verb = "已保存本地姿态资产" if self.action == "capture" else "已套用姿态资产"
            return workbench_tools.report(self, context, f"{verb}：{res.get('asset_name', name)}")
        except Exception as exc:
            return workbench_tools.failed(self, context, exc)


class ACW_OT_daily_motion_paths(bpy.types.Operator):
    """Toggle native Blender motion paths for selected/body bones."""
    bl_idname = "animation_curves.daily_motion_paths"
    bl_label = "开关骨骼运动轨迹"
    bl_options = {"REGISTER", "UNDO"}

    enabled: BoolProperty(default=True)

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE"

    def execute(self, context):
        from .. import production_pose, workbench_tools
        rig = context.active_object
        try:
            bones = _pose_bone_targets(context, rig, include_hips=False)
            production_pose.motion_paths(context, rig, bones=bones, enabled=bool(self.enabled))
            msg = f"已计算 {len(bones)} 根骨骼运动轨迹" if self.enabled else "已清除所选骨骼运动轨迹"
            return workbench_tools.report(self, context, msg)
        except Exception as exc:
            return workbench_tools.failed(self, context, exc)


class ACW_OT_calibrate_rig_mapping(bpy.types.Operator):
    """Auto-detect or calibrate T-pose baseline and store mapping on active rig."""
    bl_idname = "animation_curves.calibrate_rig_mapping"
    bl_label = "自动识别并校准骨架映射"
    bl_description = "自动识别人形控制骨预设并把正面朝向与映射表固化到当前骨架（跨工程生效）"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE"

    def execute(self, context):
        from .. import workbench_tools
        rig = context.active_object
        try:
            m = calibrate_tpose_baseline(rig)
            return workbench_tools.report(
                self, context,
                f"已校准 {m.preset}（匹配 {len(m.role_to_bone)} 个身体部位，保护 {len(m.protected_bones)} 根指面骨）",
            )
        except Exception as exc:
            return workbench_tools.failed(self, context, exc)


class ACW_OT_assign_custom_role_bone(bpy.types.Operator):
    """Assign currently active pose bone to a chosen semantic role for custom FK rigs."""
    bl_idname = "animation_curves.assign_custom_role_bone"
    bl_label = "绑定当前骨到所选部位"
    bl_description = "将姿态模式下当前选中的骨骼手动指定到目标身体部位（适用于任意自定义骨架）"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if obj is None or obj.type != "ARMATURE":
            return False
        return context.active_pose_bone is not None or obj.data.bones.active is not None

    def execute(self, context):
        from .. import workbench_tools
        rig = context.active_object
        props = workbench_tools.settings(context)
        pb = context.active_pose_bone
        if pb is None and rig.data.bones.active is not None:
            pb = rig.pose.bones.get(rig.data.bones.active.name)
        if pb is None:
            return workbench_tools.report(self, context, "请先选中一根目标骨骼", "ERROR")
        role = props.fbp_custom_role
        try:
            try:
                m = detect_mapping(rig)
                roles = dict(m.role_to_bone)
            except Exception:
                roles = {}
            roles[role] = pb.name
            if "hips" not in roles:
                roles["hips"] = pb.name
            m_new = detect_mapping(rig, override_roles=roles)
            save_custom_mapping(rig, m_new)
            return workbench_tools.report(self, context, f"已将 {pb.name} 映射为「{ROLE_LABELS_ZH.get(role, role)}」")
        except Exception as exc:
            return workbench_tools.failed(self, context, exc)


class ACW_OT_universal_foot_plant(bpy.types.Operator):
    """Apply universal three-mode keyframe interval foot planting on active rig."""
    bl_idname = "animation_curves.universal_foot_plant"
    bl_label = "一键踩实双脚防滑"
    bl_description = "在指定帧区间内锁定脚掌接触地面并平滑过渡，支持平脚、脚尖翻滚和脚跟枢轴，兼容已有动作"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE"

    def execute(self, context):
        from .. import workbench_tools
        rig = context.active_object
        props = workbench_tools.settings(context)
        sides = []
        if props.fbp_plant_left:
            sides.append("L")
        if props.fbp_plant_right:
            sides.append("R")
        if not sides:
            return workbench_tools.report(self, context, "请至少勾选左脚或右脚", "ERROR")
        try:
            res = fc.plant_feet_interval(
                context, rig,
                sides=sides,
                frame_start=int(props.fbp_plant_start),
                frame_end=int(props.fbp_plant_end),
                mode=props.fbp_plant_mode,
                floor_z=None if props.fbp_auto_floor_z else float(props.fbp_floor_z),
                blend_in=int(props.fbp_plant_blend_in),
                blend_out=int(props.fbp_plant_blend_out),
                write_mode=props.fbp_write_mode,
                layer_name=props.fbp_nla_layer or "FootPlant_Layer",
                use_self_collision=bool(props.fbp_self_collision),
            )
            return workbench_tools.report(
                self, context,
                f"已踩实 {','.join(sides)} 脚（帧 {res['frame_range'][0]}–{res['frame_range'][1]}，"
                f"最大水平误差 {res['max_horizontal_error_mm']:.2f}mm / 垂直 {res['max_vertical_error_mm']:.2f}mm）",
            )
        except Exception as exc:
            return workbench_tools.failed(self, context, exc)


class ACW_OT_reset_fullbody_pose(bpy.types.Operator):
    """Reset all full-body pose control bones and active IK targets/poles cleanly to rest pose."""
    bl_idname = "animation_curves.reset_fullbody_pose"
    bl_label = "一键复位全身姿态"
    bl_description = "将所有全身摆姿控制骨及四肢 IK/FK 控制器一次性还原到默认静息姿态（含隐藏骨骼集合，保留全部手指与面部）"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE"

    def execute(self, context):
        from .. import workbench_tools
        rig = context.active_object
        try:
            if puppet_modal.reset_active_session(context, rig):
                return {"FINISHED"}
            mapping = detect_mapping(rig)
            target_bones = collect_resettable_body_bones(rig, mapping)
            protected = set(mapping.protected_bones)
            reset_cnt = 0
            for bn in target_bones:
                if bn in protected or bn not in rig.pose.bones:
                    continue
                pb = rig.pose.bones[bn]
                pb.location = (0.0, 0.0, 0.0)
                pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
                pb.rotation_euler = (0.0, 0.0, 0.0)
                pb.rotation_axis_angle = (0.0, 0.0, 1.0, 0.0)
                pb.scale = (1.0, 1.0, 1.0)
                reset_cnt += 1
            bpy.context.view_layer.update()
            return workbench_tools.report(self, context, f"已复位 {reset_cnt} 根全身控制骨至默认姿态（保留全部手指与面部）")
        except Exception as exc:
            return workbench_tools.failed(self, context, exc)


ROLE_ITEMS = tuple((r, ROLE_LABELS_ZH.get(r, r), "") for r, *_ in CANONICAL_TREE)
FOOT_MODE_ITEMS = (
    ("FLAT", "平脚踏实", "脚跟与脚掌共面锁地"),
    ("TOE_ROLL", "脚尖翻滚", "脚球与脚尖贴地，脚跟自然抬起滚转"),
    ("HEEL_PIVOT", "脚跟枢轴", "脚跟咬死地面，脚掌绕脚跟仰俯"),
    ("NONE", "不锁定", "自由悬空"),
)
PLANT_MODE_ITEMS = FOOT_MODE_ITEMS[:3]
INTERACTION_MODE_ITEMS = (
    ("PUPPET", "人偶模式（抓网格）", "直接悬停并拖拽角色身体表面"),
    ("HANDLES", "控制柄模式", "在关键关节显示叠加球柄"),
)
LINK_SCOPE_ITEMS = (
    ("SMART", "全身平滑联动（推荐）", "移动头、手或腿时，在联动范围内用姿态先验辅助躯干和四肢响应，并维持本帧已放置的点"),
    ("LOCAL", "仅当前肢体", "手/臂只动当前手臂、脚/腿只动当前腿、头/颈只动头颈，不带动骨盆与其他部位"),
    ("FULLBODY", "全身深度先验", "叠加高强度神经姿态先验驱动全身大幅协同摆姿"),
)
WRITE_MODE_ITEMS = (
    ("AUTO_FK_IK", "自动 FK/IK 同步", "写回原 FK 控骨，并自动同步当前激活的 IK 目标与极点"),
    ("ACTION", "仅写 FK 关键帧", "只向活动动作槽写入正向控制骨关键帧"),
    ("NLA_LAYER", "独立 NLA 修正层", "写入非破坏独立修正层，随时可静音或调权重"),
)


def draw_fullbody_pose_section(layout, context, props, advanced: bool, icons) -> None:
    """Draw the whole-body QP-IK posing & daily pose tools inside A·动画 -> 姿态."""
    from .._ui_kit import primary_button, prop_column, section_panel

    info = nb.backend_info()
    p_info = npr.prior_status()
    if info["native_loaded"] and p_info["available"]:
        engine_lbl = "C99+神经先验就绪"
    elif info["native_loaded"]:
        engine_lbl = "C99+DAQP 加速就绪"
    else:
        engine_lbl = "NumPy 回退模式"

    box = layout.box()
    row = box.row(align=True)
    row.label(text="全身联动摆姿（人偶 / 控制柄）", icon="OUTLINER_OB_ARMATURE")
    row.label(text=engine_lbl)
    if puppet_modal.is_session_active():
        stop_row = box.row(align=True)
        stop_row.scale_y = 1.25
        stop_row.alert = True
        stop_row.operator(
            "animation_curves.fullbody_pose_session",
            text="结束全身联动摆姿（Esc）",
            icon="CANCEL",
        )
        hint = box.row(align=True)
        hint.label(text="松手保留本帧蓝点。选中后按 Shift+Z 解除", icon="INFO")
        box.label(text="C 清空约束，Shift+Enter 从当前姿态重新开始")
    else:
        primary_button(
            box, "animation_curves.fullbody_pose_session", "启动全身联动摆姿",
            icon="POSE_HLT", icon_value=icons.action_id("curve_filter"),
        )
    col = prop_column(box, align=True)
    col.prop(props, "fbp_interaction_mode", text="交互模式")
    col.prop(props, "fbp_link_scope", text="联动范围")
    col.prop(props, "fbp_write_mode", text="写回方式")
    if p_info["available"] and props.fbp_link_scope != "LOCAL":
        col.prop(props, "fbp_prior_strength", text="神经姿态先验", slider=True)
    row = box.row(align=True)
    row.prop(props, "fbp_foot_mode_l", text="左脚")
    row.prop(props, "fbp_foot_mode_r", text="右脚")
    row = box.row(align=True)
    row.prop(props, "fbp_com_balance", text="质心平衡", toggle=True)
    row.prop(props, "fbp_floor_collision", text="防穿地", toggle=True)
    row.prop(props, "fbp_self_collision", text="防自穿", toggle=True)
    row.prop(props, "fbp_surface_snap", text="表面触碰", toggle=True)
    active_obj = context.active_object
    if active_obj is not None and active_obj.type == "ARMATURE" and active_obj.pose is not None:
        row = box.row(align=True)
        row.prop(active_obj.pose, "use_mirror_x", text="X轴对称摆姿（同步姿态镜像）", toggle=True, icon="MOD_MIRROR")
    row = box.row(align=True)
    row.prop(props, "fbp_drag_sensitivity", text="拖动灵敏度")
    row.prop(props, "fbp_auto_key", text="松手插键", toggle=True)
    box.operator("animation_curves.reset_fullbody_pose", text="一键复位全身姿态（还原默认）", icon="LOOP_BACK")

    # Daily in-between / mirror / pose library / motion paths (surfaces production_pose.py)
    from . import finger_pose, prop_contact
    finger_pose.draw(layout, context)
    prop_contact.draw(layout, context)

    _, daily = section_panel(layout, "ACW_SEC_daily_pose", "日常补间、镜像与姿态库", icon="POSE_HLT", default_closed=False)
    if daily is not None:
        row = daily.row(align=True)
        row.prop(props, "fbp_inbetween_factor", text="补间比例")
        row.prop(props, "fbp_inbetween_hip_follow", text="骨盆跟随", toggle=True)
        row = daily.row(align=True)
        row.operator("animation_curves.daily_pose_blend", text="中间过渡").tool = "breakdown"
        row.operator("animation_curves.daily_pose_blend", text="夸张推姿").tool = "push"
        row.operator("animation_curves.daily_pose_blend", text="柔化松弛").tool = "relax"
        row = daily.row(align=True)
        row.operator("animation_curves.daily_mirror_pose", text="左右镜像姿态", icon="MOD_MIRROR")
        row.operator("animation_curves.daily_motion_paths", text="显示轨迹", icon="ANIM_DATA").enabled = True
        row.operator("animation_curves.daily_motion_paths", text="", icon="X").enabled = False
        row = daily.row(align=True)
        row.prop(props, "fbp_pose_asset_name", text="姿态名")
        row.operator("animation_curves.daily_pose_asset", text="保存", icon="ADD").action = "capture"
        row.operator("animation_curves.daily_pose_asset", text="套用", icon="CHECKMARK").action = "apply"

    if advanced:
        _, adv = section_panel(layout, "ACW_SEC_fbp_adv", "全身摆姿校准、胶囊与先验设置", icon="PREFERENCES", default_closed=True)
        if adv is not None:
            col = prop_column(adv, align=True)
            col.prop(props, "fbp_auto_floor_z", text="自动探测地面高度")
            if not props.fbp_auto_floor_z:
                col.prop(props, "fbp_floor_z", text="地面高度 (m)")
            col.prop(props, "fbp_capsule_scale", text="自碰撞胶囊缩放")
            col.prop(props, "fbp_show_capsules", text="显示胶囊线框")
            if not p_info["available"]:
                col.prop(props, "fbp_prior_strength", text="神经姿态先验（未检出权重文件）")
            if props.fbp_write_mode == "NLA_LAYER":
                col.prop(props, "fbp_nla_layer", text="NLA 修正层名")
            adv.separator()
            adv.operator("animation_curves.calibrate_rig_mapping", icon="ARMATURE_DATA")
            row = adv.row(align=True)
            row.prop(props, "fbp_custom_role", text="部位")
            row.operator("animation_curves.assign_custom_role_bone", text="指定所选骨")


def draw_universal_foot_plant_section(layout, context, props, icons) -> None:
    """Draw the universal three-mode keyframe foot planting card inside A·动画 -> 支撑."""
    from .._ui_kit import primary_button, prop_column

    box = layout.box()
    box.label(text="通用脚掌落地防滑（支持全人形与贝塞尔曲线）", icon="CON_FLOOR")
    col = prop_column(box, align=True)
    col.prop(props, "fbp_plant_mode", text="接触模式")
    row = box.row(align=True)
    row.prop(props, "fbp_plant_left", text="左脚", toggle=True)
    row.prop(props, "fbp_plant_right", text="右脚", toggle=True)
    row = box.row(align=True)
    row.prop(props, "fbp_plant_start", text="起帧")
    row.prop(props, "fbp_plant_end", text="止帧")
    row = box.row(align=True)
    row.prop(props, "fbp_plant_blend_in", text="渐入帧")
    row.prop(props, "fbp_plant_blend_out", text="渐出帧")
    primary_button(
        box, "animation_curves.universal_foot_plant", "一键踩实双脚防滑",
        icon="ANCHOR_BOTTOM", icon_value=icons.action_id("foot_support"),
    )


CLASSES = (
    puppet_modal.ACW_OT_fullbody_pose_session,
    ACW_OT_reset_fullbody_pose,
    ACW_OT_daily_pose_blend,
    ACW_OT_daily_mirror_pose,
    ACW_OT_daily_pose_asset,
    ACW_OT_daily_motion_paths,
    ACW_OT_calibrate_rig_mapping,
    ACW_OT_assign_custom_role_bone,
    ACW_OT_universal_foot_plant,
)

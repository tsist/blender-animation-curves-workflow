# SPDX-License-Identifier: GPL-3.0-or-later
"""Dual-mode (Puppet Mode + Handles Mode) real-time whole-body posing Modal Operator.

Supports BOTH direct AutoPose click-drag AND native Blender Select -> Hotkey workflows:
  - Direct Click-and-Drag: press & drag any body part or joint handle, release to place.
  - Click-to-Select + Blender Hotkeys:
      * Left-Click selects a body part (gold highlight + Blender PoseBone sync)
      * G  : View-plane Grab/Move (move mouse freely; Left-Click/Enter confirms, RMB/Esc cancels)
      * GG : Slide along the bone/limb longitudinal axis (cyan guide line)
      * R  : Blender-style screen-plane Rotate with 2D radial tether
      * RR : 3D Trackball free Rotate
      * L  : Look-At gaze/aim target
      * X / Y / Z       : World axis lock  |  XX / YY / ZZ : Local bone axis lock
      * Shift + X/Y/Z   : Plane lock (World -> Local -> Off)
      * Shift + Z idle  : Release the selected position or look-at target
      * Hold Shift      : 0.22x fine precision control during transform
      * Alt+X           : Toggle X-Mirror symmetry (synced 1:1 with Blender rig.pose.use_mirror_x!)
      * Alt+R / Alt+G   : Reset selected bone rotation / hips translation (with Ctrl+Z undo)
      * F / Shift+F / C : Explicit Pin/Freeze, Lock, Clear pins
      * M / K / Ctrl+Z  : Mode toggle, Keyframe commit, In-session multi-step undo
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

import bpy
from bpy_extras import view3d_utils
from mathutils import Quaternion, Vector
from mathutils.bvhtree import BVHTree
import numpy as np

from ..contract import WorkflowError
from . import fast_writeback as fw
from . import foot_contact as fc
from . import neural_prior as npr
from . import overlay_gpu
from . import qp_solver as qp
from . import rig_adapter as ra
from . import self_collision as sc
from . import skin_contact
from .rig_adapter import ROLE_LABELS_ZH, RigMapping, build_articulated_model, detect_mapping, extract_solver_state

_PICKER_TOPO_CACHE: Dict[
    Tuple[str, int, int, int],
    Tuple[List[Optional[str]], np.ndarray, Dict[str, np.ndarray]],
] = {}

_Point = Tuple[float, float, float]
_CurveAddress = Tuple[str, int]
_KeyState = Tuple
_KEY_ATTRIBUTES = (
    "interpolation", "easing", "type", "back", "amplitude", "period",
    "handle_left_type", "handle_right_type", "select_control_point",
    "select_left_handle", "select_right_handle",
)
_TARGETS_PROPERTY = "_acw_pose_targets_v1"


@dataclass(frozen=True)
class _PositionTarget:
    point: _Point
    offset: _Point


@dataclass
class _FrameTargets:
    positions: Dict[str, _PositionTarget]
    lookat: Dict[str, _Point]
    fixed: Dict[str, _Point]

    def copy(self) -> _FrameTargets:
        return _FrameTargets(self.positions.copy(), self.lookat.copy(), self.fixed.copy())

    def __bool__(self) -> bool:
        return bool(self.positions or self.lookat or self.fixed)


def _world_point(value) -> _Point:
    if not isinstance(value, list) or len(value) != 3 or not all(
        isinstance(v, (int, float)) and math.isfinite(v) for v in value
    ):
        raise ValueError("Invalid pose point")
    return tuple(float(v) for v in value)


def _decode_frame_targets(raw: Optional[str], bindings: Dict[str, str]) -> Dict[Tuple[int, float], _FrameTargets]:
    if raw is None:
        return {}
    record = json.loads(raw)
    if not isinstance(record, dict) or record.get("version") != 1:
        raise ValueError("Unsupported pose target format")
    valid_roles = {role for role, bn in record["bindings"].items() if bindings.get(role) == bn}
    frames = {}
    for entry in record["frames"]:
        frame, subframe = entry["frame"]
        if not isinstance(frame, int) or not isinstance(subframe, (int, float)) or not 0.0 <= subframe < 1.0:
            raise ValueError("Invalid pose keyframe")
        targets = _FrameTargets(
            {role: _PositionTarget(_world_point(v["point"]), _world_point(v["offset"]))
             for role, v in entry["positions"].items() if role in valid_roles},
            {role: _world_point(v) for role, v in entry["lookat"].items() if role in valid_roles},
            {role: _world_point(v) for role, v in entry["fixed"].items() if role in valid_roles},
        )
        if targets:
            frames[(frame, float(subframe))] = targets
    return frames


def _encode_frame_targets(frames: Dict[Tuple[int, float], _FrameTargets], bindings: Dict[str, str]) -> str:
    return json.dumps({
        "version": 1,
        "bindings": bindings,
        "frames": [{
            "frame": frame,
            "positions": {role: {"point": target.point, "offset": target.offset}
                          for role, target in targets.positions.items()},
            "lookat": targets.lookat,
            "fixed": targets.fixed,
        } for frame, targets in sorted(frames.items())],
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass
class _ActionKeyEdit:
    previous_action: Optional[bpy.types.Action]
    previous_slot: str
    written_action: bpy.types.Action
    written_slot: str
    frame: float
    before: Dict[_CurveAddress, Optional[_KeyState]]
    after: Dict[_CurveAddress, Optional[_KeyState]]


@dataclass
class _PoseUndo:
    bones: Dict[str, dict]
    scales: Dict[str, _Point]
    targets: _FrameTargets
    locked: Set[str]
    foot_points: Dict[str, Tuple[np.ndarray, np.ndarray, np.ndarray]]
    foot_modes: Dict[str, str]
    auto_unlocked_feet: Dict[str, str]
    action_edit: Optional[_ActionKeyEdit] = None


def _active_key_bag(action, slot):
    if action is not None and slot is not None and action.layers and action.layers[0].strips:
        strip = action.layers[0].strips[0]
        if strip.type == "KEYFRAME":
            return strip.channelbag(slot)
    return None


def _key_at_frame(curve, frame):
    return next((key for key in curve.keyframe_points if abs(float(key.co.x) - frame) <= 1e-5), None)


def _key_states(bag, frame, addresses) -> Dict[_CurveAddress, Optional[_KeyState]]:
    states = {}
    for path, index in addresses:
        curve = bag.fcurves.find(path, index=index) if bag is not None else None
        key = _key_at_frame(curve, frame) if curve is not None else None
        states[(path, index)] = None if curve is None else () if key is None else (
            tuple(key.co), tuple(key.handle_left), tuple(key.handle_right),
            *(getattr(key, name) for name in _KEY_ATTRIBUTES),
        )
    return states


def _mirror_role(role: Optional[str]) -> Optional[str]:
    if not role:
        return None
    if role.endswith(".L"):
        return role[:-2] + ".R"
    if role.endswith(".R"):
        return role[:-2] + ".L"
    return None


class _MeshPuppetPicker:
    """High-speed evaluated-mesh BVHTree picker & NumPy per-role highlight slicer for Puppet Mode."""

    def __init__(self, rig: bpy.types.Object, mapping: RigMapping):
        self.rig = rig
        self.mapping = mapping
        self.entries: List[Tuple[
            bpy.types.Object, BVHTree, List[Optional[str]], np.ndarray,
            Dict[str, np.ndarray], np.ndarray, Dict[str, np.ndarray]
        ]] = []
        self.refresh()

    def _build_or_get_topology(
        self, obj: bpy.types.Object, me: bpy.types.Mesh, vg_to_role: Dict[int, str]
    ) -> Tuple[List[Optional[str]], np.ndarray, Dict[str, np.ndarray]]:
        nv = len(me.vertices)
        np_cnt = len(me.polygons)
        key = (obj.name, nv, np_cnt, len(vg_to_role))
        cached = _PICKER_TOPO_CACHE.get(key)
        if cached is not None:
            return cached

        unique_roles = sorted(set(vg_to_role.values()))
        role_to_id = {r: idx + 1 for idx, r in enumerate(unique_roles)}
        id_to_role: List[Optional[str]] = [None] + unique_roles
        vg_to_id = {vg_i: role_to_id[r] for vg_i, r in vg_to_role.items()}

        v_role_id = np.zeros(nv, dtype=np.int16)
        for vi, v in enumerate(me.vertices):
            groups = v.groups
            n_g = len(groups)
            if n_g == 0:
                continue
            if n_g == 1:
                g0 = groups[0]
                if g0.weight > 0.0:
                    rid = vg_to_id.get(g0.group, 0)
                    if rid:
                        v_role_id[vi] = rid
                continue
            best_r = 0
            best_w = 0.0
            acc: Dict[int, float] = {}
            for g in groups:
                w = g.weight
                if w <= 0.0:
                    continue
                rid = vg_to_id.get(g.group, 0)
                if not rid:
                    continue
                nw = acc.get(rid, 0.0) + w
                acc[rid] = nw
                if nw > best_w:
                    best_w = nw
                    best_r = rid
            if best_r:
                v_role_id[vi] = best_r

        n_loops = len(me.loops)
        l_verts = np.empty(n_loops, dtype=np.int32)
        me.loops.foreach_get("vertex_index", l_verts)
        p_starts = np.empty(np_cnt, dtype=np.int32)
        p_totals = np.empty(np_cnt, dtype=np.int32)
        me.polygons.foreach_get("loop_start", p_starts)
        me.polygons.foreach_get("loop_total", p_totals)

        poly_role_id = v_role_id[l_verts[p_starts]]
        zero_mask = (poly_role_id == 0) & (p_totals >= 2)
        if np.any(zero_mask):
            poly_role_id[zero_mask] = v_role_id[l_verts[p_starts[zero_mask] + 1]]
        zero_mask = (poly_role_id == 0) & (p_totals >= 3)
        if np.any(zero_mask):
            poly_role_id[zero_mask] = v_role_id[l_verts[p_starts[zero_mask] + 2]]

        me.calc_loop_triangles()
        n_tris = len(me.loop_triangles)
        lt_verts = np.empty(n_tris * 3, dtype=np.int32)
        lt_polys = np.empty(n_tris, dtype=np.int32)
        me.loop_triangles.foreach_get("vertices", lt_verts)
        me.loop_triangles.foreach_get("polygon_index", lt_polys)
        lt_verts = lt_verts.reshape(n_tris, 3)

        stride = max(1, n_tris // 9000)
        sub_verts = lt_verts[::stride]
        sub_roles = poly_role_id[lt_polys[::stride]]

        role_tri_vidx: Dict[str, np.ndarray] = {}
        for rid in range(1, len(id_to_role)):
            sel = sub_verts[sub_roles == rid]
            if sel.size > 0:
                role_tri_vidx[id_to_role[rid]] = np.ascontiguousarray(sel.reshape(-1), dtype=np.int32)

        result = (id_to_role, poly_role_id, role_tri_vidx)
        if len(_PICKER_TOPO_CACHE) > 24:
            _PICKER_TOPO_CACHE.clear()
        _PICKER_TOPO_CACHE[key] = result
        return result

    def refresh(self) -> None:
        self.entries.clear()
        dg = bpy.context.evaluated_depsgraph_get()
        for obj in bpy.context.view_layer.objects:
            if obj.type != "MESH" or obj.hide_viewport:
                continue
            is_bound = (obj.parent == self.rig) or any(
                m.type == "ARMATURE" and m.object == self.rig for m in obj.modifiers
            )
            if not is_bound:
                continue
            vg_to_role: Dict[int, str] = {}
            for vg in obj.vertex_groups:
                role = self.mapping.deform_to_role.get(vg.name)
                if role:
                    vg_to_role[vg.index] = role
            if not vg_to_role:
                continue

            m_eval = obj.evaluated_get(dg)
            me = m_eval.data
            nv = len(me.vertices)
            np_cnt = len(me.polygons)
            if nv == 0 or np_cnt == 0:
                continue

            key = (obj.name, nv, np_cnt, len(vg_to_role))
            if key in _PICKER_TOPO_CACHE:
                id_to_role, poly_role_id, role_tri_vidx = _PICKER_TOPO_CACHE[key]
            else:
                me_tmp = m_eval.to_mesh()
                if me_tmp is None or len(me_tmp.polygons) == 0:
                    if me_tmp is not None:
                        m_eval.to_mesh_clear()
                    continue
                try:
                    id_to_role, poly_role_id, role_tri_vidx = self._build_or_get_topology(obj, me_tmp, vg_to_role)
                finally:
                    m_eval.to_mesh_clear()

            co_flat = np.empty(nv * 3, dtype=np.float32)
            me.vertices.foreach_get("co", co_flat)
            co = co_flat.reshape(nv, 3)
            W = m_eval.matrix_world
            R = np.array(W.to_3x3(), dtype=np.float32)
            t = np.array(W.translation, dtype=np.float32)
            world_co_f32 = np.ascontiguousarray(co @ R.T + t[None, :], dtype=np.float32)

            bvh = BVHTree.FromObject(obj, dg)
            self.entries.append((obj, bvh, id_to_role, poly_role_id, role_tri_vidx, world_co_f32, {}))

    def raycast(self, origin: Vector, direction: Vector) -> Tuple[Optional[str], Optional[Vector]]:
        best_dist = 1e9
        best_role: Optional[str] = None
        best_hit: Optional[Vector] = None
        for obj, bvh, id_to_role, poly_role_id, _, _, _ in self.entries:
            W = obj.matrix_world
            W_inv = W.inverted()
            ro = W_inv @ origin
            rd = (W_inv.to_3x3() @ direction).normalized()
            loc, _nrm, poly_idx, _dist = bvh.ray_cast(ro, rd)
            if loc is not None and poly_idx is not None and 0 <= poly_idx < len(poly_role_id):
                rid = int(poly_role_id[poly_idx])
                if rid > 0:
                    hit_w = W @ loc
                    d_w = (hit_w - origin).length
                    if d_w < best_dist:
                        best_dist = d_w
                        best_role = id_to_role[rid]
                        best_hit = hit_w
        return best_role, best_hit

    def triangles_for_role(self, role: Optional[str]) -> Optional[np.ndarray]:
        if not role:
            return None
        chunks: List[np.ndarray] = []
        for _, _, _, _, role_tri_vidx, world_co_f32, tri_cache in self.entries:
            cached = tri_cache.get(role)
            if cached is not None:
                chunks.append(cached)
                continue
            vidx = role_tri_vidx.get(role)
            if vidx is not None and vidx.size > 0:
                arr = np.ascontiguousarray(world_co_f32[vidx], dtype=np.float32)
                tri_cache[role] = arr
                chunks.append(arr)
        if not chunks:
            return None
        return chunks[0] if len(chunks) == 1 else np.concatenate(chunks, axis=0)


_ACTIVE_SESSION: Optional["ACW_OT_fullbody_pose_session"] = None
_REQUEST_STOP: bool = False


def is_session_active() -> bool:
    return _ACTIVE_SESSION is not None


def reset_active_session(context, rig) -> bool:
    session = _ACTIVE_SESSION
    if session is None or session.rig != rig:
        return False
    session._sync_frame(context)
    if session.dragging:
        session._cancel_transform(context)
    session._reset_selected_transform(context, "ALL", all_bones=True)
    return True


def request_stop_session() -> None:
    global _REQUEST_STOP
    if _ACTIVE_SESSION is not None:
        _REQUEST_STOP = True
        overlay_gpu._tag_redraw_view3d()


def force_clear_session_state() -> None:
    global _ACTIVE_SESSION, _REQUEST_STOP
    _ACTIVE_SESSION = None
    _REQUEST_STOP = False
    overlay_gpu.set_overlay_state(None)


def _tag_redraw_all_view3d_regions() -> None:
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for win in wm.windows:
        if win.screen is None:
            continue
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


class ACW_OT_fullbody_pose_session(bpy.types.Operator):
    """Interactive dual-mode (Puppet + Handles) whole-body QP-IK posing with full Blender hotkeys."""
    bl_idname = "animation_curves.fullbody_pose_session"
    bl_label = "启动全身联动摆姿"
    bl_description = "进入人偶/控制柄双模全身联动摆姿（支持点选后 G/GG/R/RR/L、轴向锁定、X轴对称与撤销）"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE" and context.area and context.area.type == "VIEW_3D"

    def _find_view3d_window(self, context, event=None):
        area = self._target_area
        if event is not None and context.screen is not None:
            mx_abs, my_abs = event.mouse_x, event.mouse_y
            for a in context.screen.areas:
                if a.type == "VIEW_3D" and a.x <= mx_abs <= a.x + a.width and a.y <= my_abs <= a.y + a.height:
                    area = a
                    self._target_area = a
                    break
        if area is None or area.type != "VIEW_3D":
            return None, None, None, False, 0.0, 0.0

        win_reg = next((r for r in area.regions if r.type == "WINDOW"), None)
        rv3d = area.spaces.active.region_3d if (area.spaces and area.spaces.active and area.spaces.active.type == "VIEW_3D") else None
        if win_reg is None or rv3d is None:
            return area, None, None, False, 0.0, 0.0

        if event is None:
            return area, win_reg, rv3d, True, 0.0, 0.0

        mx_abs, my_abs = event.mouse_x, event.mouse_y
        in_area = (area.x <= mx_abs <= area.x + area.width) and (area.y <= my_abs <= area.y + area.height)
        over_chrome = False
        if in_area:
            for r in area.regions:
                if r.type != "WINDOW" and r.width > 1 and r.height > 1:
                    if r.x <= mx_abs <= r.x + r.width and r.y <= my_abs <= r.y + r.height:
                        over_chrome = True
                        break
        in_win = in_area and not over_chrome and (
            win_reg.x <= mx_abs <= win_reg.x + win_reg.width
            and win_reg.y <= my_abs <= win_reg.y + win_reg.height
        )
        lx = float(mx_abs - win_reg.x)
        ly = float(my_abs - win_reg.y)
        return area, win_reg, rv3d, in_win, lx, ly

    def _pose_signature(self) -> Tuple[float, ...]:
        sig: List[float] = [round(cell, 4) for row in self.rig.matrix_world for cell in row]
        p_bones = self.rig.pose.bones
        for bn in self.mapping.role_to_bone.values():
            pb = p_bones.get(bn)
            if pb is None:
                continue
            sig.extend(round(v, 4) for v in pb.location)
            sig.extend(round(v, 4) for v in pb.scale)
            if pb.rotation_mode == "QUATERNION":
                orientation = pb.rotation_quaternion
            elif pb.rotation_mode == "AXIS_ANGLE":
                orientation = pb.rotation_axis_angle
            else:
                orientation = pb.rotation_euler
            sig.extend(round(v, 4) for v in orientation)
        return tuple(sig)

    def _reanchor_from_evaluated_rig(self, *, init_anchors: bool = False, update_view_layer: bool = True) -> None:
        if update_view_layer:
            bpy.context.view_layer.update()
        dg = bpy.context.evaluated_depsgraph_get()
        self.model, _ = build_articulated_model(self.rig, self.mapping, depsgraph=dg)
        self.rpos, self.rquat, self.q = extract_solver_state(self.rig, self.mapping, self.model, depsgraph=dg)
        self.q_ref = self.q.copy()
        self.w_pos, self.w_rot, self.w_quat, _ = qp.compute_fk_np(self.model, self.rpos, self.rquat, self.q)
        if init_anchors or not getattr(self, "anchors", None):
            self.anchors = fc.detect_foot_anchors(self.rig, self.mapping, self.model, depsgraph=dg)
            self.floor_pts = fc.build_default_floor_points(self.model, self.anchors, height_m=self.mapping.height_m)
        self.capsules, self.col_pairs = sc.build_body_self_collision(
            self.rig, self.mapping, self.model,
            radius_scale=float(getattr(self.props, "fbp_capsule_scale", 1.0)),
        )
        self.drag_cache = fw.capture_fast_drag_cache(self.rig, self.mapping, self.model)
        self._anchored_sig = self._pose_signature()

    def _select_role(self, role: Optional[str]) -> None:
        """Select semantic role AND sync Blender's active/selected PoseBone cleanly."""
        self.all_selected = False
        self.selected_role = role
        if self.rig is None or self.rig.data is None or self.rig.pose is None:
            return
        try:
            for pb in self.rig.pose.bones:
                pb.select = False
            if role and role in self.mapping.role_to_bone:
                bname = self.mapping.role_to_bone[role]
                pb = self.rig.pose.bones.get(bname)
                if pb is not None:
                    pb.select = True
                    self.rig.data.bones.active = self.rig.data.bones.get(bname)
        except Exception:
            pass

    def _ensure_active_fk_collections_visible(self) -> None:
        """Ensure compact FK control collections (e.g. C94's 16-bone 'FK' collection) are visible
        when those limbs are actively in FK mode so Blender's Pose Mode 'A + Alt+G/R/S' can always
        select and reset every driven control bone!"""
        if self.rig is None or self.rig.data is None:
            return
        ik_active_roles: Set[str] = set()
        for spec in self.mapping.ik_specs.values():
            if fw.is_limb_ik_active(self.rig, spec):
                ik_active_roles.update((spec.upper_role, spec.mid_role, spec.end_role))
        for role, bname in self.mapping.role_to_bone.items():
            if role in ik_active_roles:
                continue
            db = self.rig.data.bones.get(bname)
            if db is None:
                continue
            cols = list(db.collections)
            if not cols or any(c.is_visible for c in cols):
                continue
            # Only unhide compact user-facing control collections (never giant internal helper collections)
            compact = [c for c in cols if len(c.bones) <= 32]
            if compact:
                compact[0].is_visible = True

    def _stop_drag_timer(self, context) -> None:
        tm = getattr(self, "_drag_timer", None)
        if tm is not None:
            try:
                context.window_manager.event_timer_remove(tm)
            except Exception:
                pass
            self._drag_timer = None

    def _finish_session(self, context, *, report_msg: str = "已结束全身联动摆姿会话") -> None:
        global _ACTIVE_SESSION, _REQUEST_STOP
        self._stop_drag_timer(context)
        if _ACTIVE_SESSION is self:
            _ACTIVE_SESSION = None
        _REQUEST_STOP = False
        overlay_gpu.set_overlay_state(None)
        _tag_redraw_all_view3d_regions()
        if report_msg:
            self.report({"INFO"}, report_msg)

    def _capture_undo(self) -> _PoseUndo:
        return _PoseUndo(
            fw.snapshot_bones(self.rig, self.all_bones),
            {bn: tuple(self.rig.pose.bones[bn].scale) for bn in self.all_bones if bn in self.rig.pose.bones},
            self._targets.copy(), self.locked_roles.copy(),
            self.foot_ref_pts.copy(),
            {side: getattr(self.props, f"fbp_foot_mode_{side.lower()}", "NONE") for side in self.anchors},
            self._auto_unlocked_feet.copy(),
        )

    def _remember_undo(self, snapshot: _PoseUndo) -> None:
        self.undo_stack.append(snapshot)
        if len(self.undo_stack) > 30:
            self.undo_stack.pop(0)

    def _refresh_picker(self) -> None:
        self._picker_dirty = self.ui_mode != "PUPPET"
        if not self._picker_dirty:
            self.picker.refresh()

    def _persist_targets(self) -> None:
        if self._targets:
            self._frame_targets[self._frame] = self._targets
        else:
            self._frame_targets.pop(self._frame, None)
        if not self._target_storage_ok:
            return
        if self.rig.get(_TARGETS_PROPERTY) != self._stored_targets:
            self._target_storage_ok = False
            self.report({"WARNING"}, "骨架上的摆姿约束已被其他操作修改，本会话改动留在视口内")
            return
        raw = _encode_frame_targets(self._frame_targets, self.mapping.role_to_bone) if self._frame_targets else None
        if raw == self._stored_targets:
            return
        try:
            if raw is None:
                del self.rig[_TARGETS_PROPERTY]
            else:
                self.rig[_TARGETS_PROPERTY] = raw
        except (RuntimeError, TypeError):
            self._target_storage_ok = False
            self.report({"WARNING"}, "骨架无法保存摆姿约束，本会话改动留在视口内")
            return
        self._stored_targets = raw

    def _sync_frame(self, context) -> bool:
        frame = (context.scene.frame_current, context.scene.frame_subframe)
        if frame == self._frame:
            return False
        if self.dragging:
            # Reset the preview on unkeyed channels, then evaluate the newly
            # selected frame so its animation supplies all keyed channels.
            self._cancel_transform(context, redraw=False)
            context.scene.frame_set(frame[0], subframe=frame[1])
        self._frame = frame
        self._targets = self._frame_targets.get(frame, _FrameTargets({}, {}, {}))
        self.undo_stack.clear()
        self._nla_undo_boundary = False
        self._restore_automatic_foot_modes()
        self._reanchor_from_evaluated_rig(update_view_layer=True)
        self.initial_snapshot = fw.snapshot_bones(self.rig, self.all_bones)
        self._sync_foot_refs_from_current_pose()
        self._refresh_picker()
        return True

    def invoke(self, context, event):
        global _ACTIVE_SESSION, _REQUEST_STOP
        if _ACTIVE_SESSION is not None:
            request_stop_session()
            _tag_redraw_all_view3d_regions()
            return {"CANCELLED"}

        from .. import workbench_tools
        self.rig = context.active_object
        self.props = workbench_tools.settings(context)
        self._target_area = context.area
        self._drag_timer = None
        self.anchors = {}
        self._skin_surfaces = {}
        self._skin_pose = None
        self.floor_pts = []
        self._anchored_sig = ()

        try:
            self.mapping = detect_mapping(self.rig)
            self._ensure_active_fk_collections_visible()
            self.ik_offsets = fw.capture_ik_sync_offsets(self.rig, self.mapping)
            self._reanchor_from_evaluated_rig(init_anchors=True)
        except Exception as exc:
            self.report({"ERROR"}, f"无法启动全身联动摆姿：{exc}")
            return {"CANCELLED"}

        self.all_bones = ra.collect_resettable_body_bones(self.rig, self.mapping)
        self.initial_snapshot = fw.snapshot_bones(self.rig, self.all_bones)
        self.undo_stack: List[_PoseUndo] = []
        self._nla_undo_boundary = False
        self._frame = (context.scene.frame_current, context.scene.frame_subframe)
        self._stored_targets = self.rig.get(_TARGETS_PROPERTY)
        self._target_storage_ok = True
        try:
            self._frame_targets = _decode_frame_targets(self._stored_targets, self.mapping.role_to_bone)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            self._frame_targets = {}
            self._target_storage_ok = False
            self.report({"WARNING"}, "骨架上的摆姿约束无法读取，本会话改动留在视口内")
        self._targets = self._frame_targets.get(self._frame, _FrameTargets({}, {}, {}))

        # Session state synced live with Blender Pose Mode rig.pose.use_mirror_x!
        self.ui_mode = getattr(self.props, "fbp_interaction_mode", "PUPPET")
        self.mirror_x = bool(self.rig.pose.use_mirror_x) if self.rig.pose else False
        self.hover_role: Optional[str] = None
        self.selected_role: Optional[str] = None
        self.all_selected: bool = False
        self.drag_start_ctrl_wrot: Dict[str, np.ndarray] = {}
        # Sync initial selected_role if user already selected a mapped pose bone before entering session
        if self.rig.data and self.rig.data.bones.active:
            init_r = self.mapping.bone_to_role.get(self.rig.data.bones.active.name)
            if init_r and init_r in self.model.bone_index:
                self.selected_role = init_r

        # Active transform state (supports BOTH direct mouse drag AND Blender G/GG/R/RR/L keyboard modal!)
        self.active_role: Optional[str] = None
        self.mirror_active_role: Optional[str] = None
        self.dragging = False
        self.transform_trigger = ""     # "MOUSE" | "KEYBOARD"
        self.transform_mode = "POS"     # "POS" | "SLIDE" | "ROT_VIEW" | "ROT_TRACKBALL" | "LOOKAT"
        self.axis_lock_axis = ""        # "", "X", "Y", "Z", "YZ", "XZ", "XY"
        self.axis_lock_space = ""       # "", "WORLD", "LOCAL"
        self._stroke_moved = False
        self._pending_mouse: Optional[Tuple[float, float, bool]] = None
        self._last_solve_t = 0.0
        self._picker_dirty = False
        self._last_mouse_canvas = (0.0, 0.0)

        # Immutable per-stroke baseline
        self.drag_start_bones_snap: Optional[Dict[str, dict]] = None
        self._drag_undo_state: Optional[_PoseUndo] = None
        self._drag_overrides: List[Tuple] = []
        self.drag_start_rpos: Optional[np.ndarray] = None
        self.drag_start_rquat: Optional[np.ndarray] = None
        self.drag_start_q: Optional[np.ndarray] = None
        self.drag_start_wpos: Optional[np.ndarray] = None
        self.drag_start_wrot: Optional[np.ndarray] = None
        self.drag_start_wquat: Optional[np.ndarray] = None
        self.drag_start_hit: Optional[Vector] = None
        self.drag_start_joint_pos: Optional[Vector] = None
        self.drag_start_target_pos: Optional[Vector] = None
        self.drag_start_joint_quat: Optional[Quaternion] = None
        self.drag_local_offset: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.drag_slide_axis_world = Vector((0.0, 0.0, 1.0))

        self.drag_start_mirror_joint_pos: Optional[Vector] = None
        self.drag_start_mirror_target_pos: Optional[Vector] = None
        self.drag_start_mirror_quat: Optional[Quaternion] = None
        self.drag_mirror_local_offset: Tuple[float, float, float] = (0.0, 0.0, 0.0)

        self.drag_start_mouse = (0.0, 0.0)
        self.drag_prev_mouse = (0.0, 0.0)
        self.drag_plane_nrm = Vector((0.0, 1.0, 0.0))
        self.drag_plane_pt = Vector((0.0, 0.0, 0.0))
        self.rot_pivot_2d: Optional[Vector] = None
        self.rot_prev_angle = 0.0
        self.rot_accum_angle = 0.0
        self.tb_accum_x = 0.0
        self.tb_accum_y = 0.0
        self.pos_accum_delta = Vector((0.0, 0.0, 0.0))
        self.drag_prev_hit: Optional[Vector] = None

        self.last_ms = 0.0
        self._last_ui_sig = ()

        self.locked_roles: Set[str] = set()
        self._auto_unlocked_feet: Dict[str, str] = {}

        self.floor_z = float(getattr(self.props, "fbp_floor_z", 0.0))
        if getattr(self.props, "fbp_auto_floor_z", True) and self.anchors:
            self.floor_z = min(a.floor_z_detected for a in self.anchors.values())
            self.props.fbp_floor_z = self.floor_z
        self.foot_ref_pts: Dict[str, Tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
        for side, anc in self.anchors.items():
            self.foot_ref_pts[side] = fc.anchor_world_points(anc, self.w_pos, self.w_quat)

        self.picker = _MeshPuppetPicker(self.rig, self.mapping)
        _ACTIVE_SESSION = self
        _REQUEST_STOP = False
        self._push_overlay(context)
        _tag_redraw_all_view3d_regions()
        context.window_manager.modal_handler_add(self)
        self.report({"INFO"}, f"已进入全身联动摆姿（{self.mapping.preset}，点选后可用 G/GG/R/RR/L，或左键直接拖动）")
        return {"RUNNING_MODAL"}

    def _restore_automatic_foot_modes(self) -> None:
        for side, previous_mode in self._auto_unlocked_feet.items():
            name = f"fbp_foot_mode_{side.lower()}"
            if getattr(self.props, name) == "NONE":
                setattr(self.props, name, previous_mode)
        self._auto_unlocked_feet.clear()

    def _sync_foot_refs_from_current_pose(self, sides: Optional[Set[str]] = None) -> None:
        """Re-sync foot_ref_pts to the live evaluated foot positions, auto-unlock lifted feet,
        and auto-re-ground feet placed back onto the floor.
        """
        if not getattr(self, "anchors", None):
            return
        for side, anc in self.anchors.items():
            if sides is not None and side not in sides:
                continue
            h_new, b_new, t_new = fc.anchor_world_points(anc, self.w_pos, self.w_quat)
            self.foot_ref_pts[side] = (h_new, b_new, t_new)
            prop_name = f"fbp_foot_mode_{side.lower()}"
            cur_mode = getattr(self.props, prop_name, "NONE")
            min_z = min(float(h_new[2]), float(b_new[2]))
            if min_z > self.floor_z + 0.035:
                if cur_mode != "NONE":
                    self._auto_unlocked_feet[side] = cur_mode
                    setattr(self.props, prop_name, "NONE")
            elif min_z <= self.floor_z + 0.025 and cur_mode == "NONE" and side in self._auto_unlocked_feet:
                setattr(self.props, prop_name, self._auto_unlocked_feet.pop(side))

    def _compute_current_com(self, wpos: np.ndarray, wrot: np.ndarray) -> np.ndarray:
        """Compute current whole-body Center of Mass world position matching fbik_kernel.c."""
        total_m = float(np.sum(self.model.bone_mass))
        if total_m <= 1e-9:
            return wpos[0].copy()
        com = np.zeros(3, dtype=np.float64)
        for i in range(self.model.n_bones):
            mi = float(self.model.bone_mass[i])
            if mi > 0.0:
                pc = wpos[i] + wrot[i] @ self.model.bone_com_local[i]
                com += (mi / total_m) * pc
        return com

    def _sync_live_props(self) -> bool:
        """Pull live sidebar, Blender Pose Mode X-mirror (rig.pose.use_mirror_x), and external edits."""
        pose_changed = False
        if not self.dragging and self._pose_signature() != self._anchored_sig:
            self._reanchor_from_evaluated_rig(update_view_layer=True)
            self._sync_foot_refs_from_current_pose()
            self._refresh_picker()
            pose_changed = True
        new_mode = getattr(self.props, "fbp_interaction_mode", "PUPPET")
        if new_mode == "PUPPET" and self._picker_dirty and not self.dragging:
            self.picker.refresh()
            self._picker_dirty = False
        self.ui_mode = new_mode
        # Critically read Blender's Pose Mode X-Mirror property (top-right butterfly X icon in Pose Mode!)
        self.mirror_x = bool(self.rig.pose.use_mirror_x) if (self.rig and self.rig.pose) else False
        if not getattr(self.props, "fbp_auto_floor_z", True):
            self.floor_z = float(getattr(self.props, "fbp_floor_z", 0.0))
        sig = (
            self.ui_mode,
            self.mirror_x,
            getattr(self.props, "fbp_foot_mode_l", "FLAT"),
            getattr(self.props, "fbp_foot_mode_r", "FLAT"),
            round(float(getattr(self.props, "fbp_prior_strength", 0.0)), 3),
            getattr(self.props, "fbp_link_scope", "SMART"),
            bool(getattr(self.props, "fbp_show_capsules", False)),
            bool(getattr(self.props, "fbp_com_balance", True)),
            round(self.floor_z, 4),
        )
        changed = pose_changed or (sig != self._last_ui_sig)
        self._last_ui_sig = sig
        return changed

    def _compute_com_target(
        self,
        rpos_ref: np.ndarray,
        active_role_set: Optional[Set[str]] = None,
        stance_blend: float = 1.0,
    ) -> Tuple[float, float, float]:
        """Compute balanced CoM target over grounded feet; smoothly shifts toward the standing foot when lifting one leg."""
        all_pts = []
        grounded_pts = []
        act = active_role_set or set()
        for side in self.anchors:
            mode = getattr(self.props, f"fbp_foot_mode_{side.lower()}", "FLAT")
            if mode != "NONE" and side in self.foot_ref_pts:
                h, b, _ = self.foot_ref_pts[side]
                mid = 0.5 * (h + b)
                all_pts.append(mid)
                leg_roles = {f"foot.{side}", f"toe.{side}", f"shin.{side}", f"thigh.{side}"}
                if not (act & leg_roles):
                    grounded_pts.append(mid)
        if grounded_pts and len(grounded_pts) < len(all_pts):
            c_all = sum(all_pts) / len(all_pts)
            c_one = sum(grounded_pts) / len(grounded_pts)
            alpha = max(0.0, min(1.0, float(stance_blend)))
            c = (1.0 - alpha) * c_all + alpha * c_one
            return (float(c[0]), float(c[1]), float(rpos_ref[2]))
        if grounded_pts:
            c = sum(grounded_pts) / len(grounded_pts)
            return (float(c[0]), float(c[1]), float(rpos_ref[2]))
        if all_pts:
            c = sum(all_pts) / len(all_pts)
            return (float(c[0]), float(c[1]), float(rpos_ref[2]))
        return (float(rpos_ref[0]), float(rpos_ref[1]), float(rpos_ref[2]))

    def _detect_fingertip_local_offset(self, role: str, rig_eval, W_now: Matrix) -> Tuple[float, float, float]:
        """Find exact index-fingertip position expressed in the hand model frame for surface touching."""
        if role not in ("hand.L", "hand.R") or role not in self.model.bone_index:
            return (0.0, 0.0, 0.0)
        side = role[-1]
        hi = self.model.bone_index[role]
        p_hand = Vector(self.w_pos[hi])
        R_hand = self.w_rot[hi]
        side_lo = side.lower()
        side_word = "left" if side == "L" else "right"
        best_deform_tip: Optional[Vector] = None
        best_deform_dist = 0.0
        best_ctrl_tip: Optional[Vector] = None
        best_ctrl_dist = 0.0
        for pb in rig_eval.pose.bones:
            n_lo = pb.name.lower()
            is_idx = ("食指" in pb.name) or ("index" in n_lo)
            if not is_idx or "ik" in n_lo:
                continue
            matches_side = (
                pb.name.endswith(f".{side}") or pb.name.endswith(f"_{side}")
                or n_lo.endswith(f".{side_lo}") or n_lo.endswith(f"_{side_lo}")
                or side_word in n_lo
            )
            if not matches_side:
                continue
            p_tail = W_now @ pb.tail
            d = (p_tail - p_hand).length
            if not (0.04 < d < 0.24):
                continue
            if pb.bone.use_deform:
                if d > best_deform_dist:
                    best_deform_dist = d
                    best_deform_tip = p_tail
            elif ("3" in pb.name or "tip" in n_lo) and d > best_ctrl_dist:
                best_ctrl_dist = d
                best_ctrl_tip = p_tail
        best_tip = best_deform_tip or best_ctrl_tip
        if best_tip is None:
            bn = self.mapping.role_to_bone.get(role, "")
            pb_h = rig_eval.pose.bones.get(bn)
            if pb_h is not None:
                best_tip = W_now @ pb_h.tail
        if best_tip is None:
            return (0.0, 0.0, 0.0)
        d_w = best_tip - p_hand
        loc = R_hand.T @ np.array([d_w.x, d_w.y, d_w.z], dtype=np.float64)
        return (float(loc[0]), float(loc[1]), float(loc[2]))

    def _raycast_scene_surface(
        self, context, win_reg, rv3d, lx: float, ly: float
    ) -> Optional[Tuple[Vector, Vector, str]]:
        """Raycast onto any visible non-character scene mesh (complex props, tables, sculptures, ledges)."""
        ro = view3d_utils.region_2d_to_origin_3d(win_reg, rv3d, (lx, ly))
        rd = view3d_utils.region_2d_to_vector_3d(win_reg, rv3d, (lx, ly)).normalized()
        best_dist = 1e9
        best_hit: Optional[Tuple[Vector, Vector, str]] = None
        for name, (tree, M, M_inv) in self._stroke_surfaces.items():
            ro_loc = M_inv @ ro
            rd_loc = (M_inv.to_3x3() @ rd)
            if rd_loc.length < 1e-8:
                continue
            rd_loc.normalize()
            loc_l, nrm_l, _face, _distance = tree.ray_cast(ro_loc, rd_loc)
            if loc_l is None:
                continue
            hit_w = M @ loc_l
            dist = (hit_w - ro).length
            if dist < best_dist:
                nrm_w = (M_inv.to_3x3().transposed() @ nrm_l).normalized()
                if nrm_w.dot(rd) > 0.0:
                    nrm_w = -nrm_w
                best_dist = dist
                best_hit = (hit_w, nrm_w, name)
        return best_hit

    def _build_scene_obstacle_tasks(
        self,
        context,
        obstacle_obj_name: Optional[str],
        wpos_cur: np.ndarray,
        wrot_cur: np.ndarray,
        skip_roles: Set[str],
    ) -> List[qp.SpatialTask]:
        """Query the same evaluated surface used by the stroke's picking ray."""
        if obstacle_obj_name not in self._stroke_surfaces:
            return []
        tree, M, M_inv = self._stroke_surfaces[obstacle_obj_name]
        N_mat = M_inv.to_3x3().transposed()
        idx = self.model.bone_index
        h_scale = max(0.55, self.mapping.height_m / 1.65)

        # (role, child_role_for_mid, frac, radius_m, weight_pos)
        probes = [
            ("head",        None,          0.0, 0.115 * h_scale, 3000.0),
            ("chest",       "neck",        0.45, 0.135 * h_scale, 3200.0),
            ("chest",       "neck",        0.80, 0.125 * h_scale, 3200.0),
            ("hips",        None,          0.0, 0.135 * h_scale, 2800.0),
            ("upper_arm.R", "forearm.R",   0.50, 0.055 * h_scale, 2400.0),
            ("forearm.R",   "hand.R",      0.00, 0.052 * h_scale, 2600.0),
            ("forearm.R",   "hand.R",      0.45, 0.048 * h_scale, 2600.0),
            ("forearm.R",   "hand.R",      0.78, 0.042 * h_scale, 2400.0),
            ("hand.R",      None,          0.0, 0.025 * h_scale,  800.0),
            ("upper_arm.L", "forearm.L",   0.50, 0.055 * h_scale, 2400.0),
            ("forearm.L",   "hand.L",      0.45, 0.048 * h_scale, 2600.0),
            ("thigh.R",     "shin.R",      0.50, 0.080 * h_scale, 2400.0),
            ("shin.R",      "foot.R",      0.50, 0.060 * h_scale, 2400.0),
            ("thigh.L",     "shin.L",      0.50, 0.080 * h_scale, 2400.0),
            ("shin.L",      "foot.L",      0.50, 0.060 * h_scale, 2400.0),
        ]
        obs_tasks: List[qp.SpatialTask] = []
        for role, child_r, frac, rad, w_push in probes:
            if role not in idx or (role in skip_roles and role != "head"):
                continue
            bi = idx[role]
            if child_r and child_r in idx and frac > 1e-4:
                ci = idx[child_r]
                p_w_arr = (1.0 - frac) * wpos_cur[bi] + frac * wpos_cur[ci]
                loc_off = wrot_cur[bi].T @ (p_w_arr - wpos_cur[bi])
            else:
                p_w_arr = wpos_cur[bi]
                loc_off = np.zeros(3, dtype=np.float64)
            if role == "head":
                # Probe at center of cranium (~7cm up from atlanto-occipital pivot)
                p_w_arr = wpos_cur[bi] + np.array([0.0, 0.0, 0.07 * h_scale], dtype=np.float64)
                loc_off = wrot_cur[bi].T @ (p_w_arr - wpos_cur[bi])

            p_v = Vector((float(p_w_arr[0]), float(p_w_arr[1]), float(p_w_arr[2])))
            loc_l, nrm_l, _, _ = tree.find_nearest(M_inv @ p_v)
            if loc_l is None:
                continue
            q_w = M @ loc_l
            n_w = (N_mat @ nrm_l).normalized()
            diff = p_v - q_w
            dist = diff.length
            signed = diff.dot(n_w)
            # Inside mesh (signed < 0) OR sphere overlapping surface (signed < rad)
            if signed < rad + 0.008:
                # Choose outward direction: face normal when deeply inside or nearly on surface
                push_dir = n_w if (signed < 0.015 or dist < 1e-5) else diff.normalized()
                if push_dir.dot(n_w) < 0.0:
                    push_dir = n_w
                target_out = q_w + push_dir * (rad + 0.016)
                obs_tasks.append(qp.SpatialTask(
                    bi, qp.TASK_POS_L3,
                    (float(loc_off[0]), float(loc_off[1]), float(loc_off[2])),
                    (float(target_out.x), float(target_out.y), float(target_out.z)),
                    weight_pos=w_push,
                ))
        return obs_tasks

    def _pick_handle_2d(self, win_reg, rv3d, lx: float, ly: float, max_px: float = 34.0) -> Tuple[Optional[str], Optional[Vector]]:
        cam_pos = rv3d.view_matrix.inverted().translation
        best_score = 1e9
        best_role = None
        best_pos = None
        for i, role in enumerate(self.model.bone_names):
            if role in self.locked_roles:
                continue
            p_w = Vector(self.w_pos[i])
            co_2d = view3d_utils.location_3d_to_region_2d(win_reg, rv3d, p_w)
            if co_2d is None:
                continue
            d_px = math.hypot(co_2d.x - lx, co_2d.y - ly)
            if d_px <= max_px:
                cam_d = (p_w - cam_pos).length
                score = d_px + 0.8 * cam_d
                if score < best_score:
                    best_score = score
                    best_role = role
                    best_pos = p_w
        return best_role, best_pos

    def _pick_at_canvas(self, win_reg, rv3d, lx: float, ly: float) -> Tuple[Optional[str], Optional[Vector]]:
        closest = 12.0
        picked = None
        for role, target in self._targets.positions.items():
            if role in self.locked_roles or role not in self.model.bone_index:
                continue
            pixel = view3d_utils.location_3d_to_region_2d(win_reg, rv3d, Vector(target.point))
            if pixel is not None:
                distance = math.hypot(lx - pixel.x, ly - pixel.y)
                if distance < closest:
                    bi = self.model.bone_index[role]
                    picked = role, Vector(self.w_pos[bi] + self.w_rot[bi] @ np.asarray(target.offset))
                    closest = distance
        if picked is not None:
            return picked
        if self.ui_mode == "HANDLES":
            return self._pick_handle_2d(win_reg, rv3d, lx, ly, max_px=36.0)
        if self.picker.entries:
            origin = view3d_utils.region_2d_to_origin_3d(win_reg, rv3d, (lx, ly))
            direction = view3d_utils.region_2d_to_vector_3d(win_reg, rv3d, (lx, ly))
            role, hit = self.picker.raycast(origin, direction)
            if role and role not in self.locked_roles and role in self.model.bone_index:
                return role, hit
        return self._pick_handle_2d(win_reg, rv3d, lx, ly, max_px=26.0)

    def _axis_unit_vector(self, axis_char: str, space: str) -> Vector:
        """Return world unit vector for WORLD or exact evaluated PoseBone LOCAL X/Y/Z axis."""
        idx_map = {"X": 0, "Y": 1, "Z": 2}
        k = idx_map.get(axis_char, 0)
        if space == "LOCAL" and self.active_role:
            R_ctrl = getattr(self, "drag_start_ctrl_wrot", {}).get(self.active_role)
            if R_ctrl is not None:
                v = Vector((float(R_ctrl[0, k]), float(R_ctrl[1, k]), float(R_ctrl[2, k])))
                if v.length > 1e-5:
                    return v.normalized()
            if self.drag_start_wrot is not None and self.active_role in self.model.bone_index:
                R = self.drag_start_wrot[self.model.bone_index[self.active_role]]
                v = Vector((float(R[0, k]), float(R[1, k]), float(R[2, k])))
                if v.length > 1e-5:
                    return v.normalized()
        e = [0.0, 0.0, 0.0]
        e[k] = 1.0
        return Vector(e)

    def _compute_slide_axis(self, role: str) -> Vector:
        """Compute natural longitudinal bone/limb axis for GG slide."""
        if role == "hips" or role not in self.model.bone_index:
            return Vector((0.0, 0.0, 1.0))
        ai = self.model.bone_index[role]
        p_idx = int(self.model.parent_idx[ai])
        if p_idx >= 0 and self.drag_start_wpos is not None:
            v = Vector(self.drag_start_wpos[ai] - self.drag_start_wpos[p_idx])
            if v.length > 0.025:
                return v.normalized()
        if self.drag_start_wrot is not None:
            R = self.drag_start_wrot[ai]
            v = Vector((float(R[0, 1]), float(R[1, 1]), float(R[2, 1])))
            if v.length > 1e-5:
                return v.normalized()
        return Vector((0.0, 0.0, 1.0))

    def _ray_plane_hit(self, win_reg, rv3d, lx: float, ly: float) -> Optional[Vector]:
        ro = view3d_utils.region_2d_to_origin_3d(win_reg, rv3d, (lx, ly))
        rd = view3d_utils.region_2d_to_vector_3d(win_reg, rv3d, (lx, ly))
        # Choose plane normal matching plane locks cleanly (Shift+X/Y/Z -> YZ/XZ/XY)
        if self.axis_lock_axis == "YZ":
            n = self._axis_unit_vector("X", self.axis_lock_space)
        elif self.axis_lock_axis == "XZ":
            n = self._axis_unit_vector("Y", self.axis_lock_space)
        elif self.axis_lock_axis == "XY":
            n = self._axis_unit_vector("Z", self.axis_lock_space)
        else:
            n = self.drag_plane_nrm
        denom = rd.dot(n)
        if abs(denom) < 1e-4:
            # Viewing nearly edge-on to locked plane: fall back to camera plane then project
            n = self.drag_plane_nrm
            denom = rd.dot(n)
            if abs(denom) < 1e-6:
                return None
        t = (self.drag_plane_pt - ro).dot(n) / denom
        if getattr(rv3d, "is_perspective", True) and t < 0.0:
            return None
        return ro + rd * t

    def _mirror_vector_world(self, v_world: Vector) -> Vector:
        R = self.rig.matrix_world.to_3x3().normalized()
        v_loc = R.transposed() @ v_world
        return R @ Vector((-v_loc.x, v_loc.y, v_loc.z))

    def _mirror_point_world(self, p_world: Vector) -> Vector:
        W = self.rig.matrix_world
        p_loc = W.inverted() @ p_world
        return W @ Vector((-p_loc.x, p_loc.y, p_loc.z))

    def _mirror_rot_delta_world(self, q_delta_world: Quaternion) -> Quaternion:
        Rq = self.rig.matrix_world.to_3x3().normalized().to_quaternion()
        q_loc = (Rq.inverted() @ q_delta_world @ Rq).normalized()
        q_loc_m = Quaternion((q_loc.w, q_loc.x, -q_loc.y, -q_loc.z)).normalized()
        return (Rq @ q_loc_m @ Rq.inverted()).normalized()

    def _begin_transform(
        self,
        context,
        win_reg,
        rv3d,
        role: str,
        mode: str,
        trigger: str,
        lx: float,
        ly: float,
        hit_pt: Optional[Vector] = None,
    ) -> bool:
        """Initialize a clean deterministic transform stroke (from mouse drag or G/R/L hotkey)."""
        if role not in self.model.bone_index or role in self.locked_roles:
            return False

        if self._pose_signature() != self._anchored_sig:
            self._reanchor_from_evaluated_rig(update_view_layer=True)
        self._drag_undo_state = self._capture_undo()
        self.drag_start_bones_snap = self._drag_undo_state.bones
        self._drag_overrides = []

        self.drag_start_rpos = self.rpos.copy()
        self.drag_start_rquat = self.rquat.copy()
        self.drag_start_q = self.q.copy()
        self.drag_start_wpos = self.w_pos.copy()
        self.drag_start_wrot = self.w_rot.copy()
        self.drag_start_wquat = self.w_quat.copy()
        # Capture exact evaluated control-bone local rotation frames so LOCAL X/Y/Z matches Blender's Local gizmo 1:1
        dg_now = bpy.context.evaluated_depsgraph_get()
        # Sample the posed scene once per stroke so the ray cast need not
        # evaluate the character again after each preview write.
        self._stroke_surfaces = {}
        if mode == "POS" and role in ("hand.L", "hand.R", "foot.L", "foot.R"):
            excluded = {entry[0].name for entry in self.picker.entries}
            for obj in context.visible_objects:
                if obj.type != "MESH" or obj.name in excluded:
                    continue
                matrix = obj.evaluated_get(dg_now).matrix_world.copy()
                try:
                    inverse = matrix.inverted()
                except ValueError:
                    continue
                self._stroke_surfaces[obj.name] = (BVHTree.FromObject(obj, dg_now), matrix, inverse)
        re_now = self.rig.evaluated_get(dg_now)
        W_now = re_now.matrix_world
        self.drag_start_ctrl_wrot = {}
        for r_key, bn in self.mapping.role_to_bone.items():
            pb_e = re_now.pose.bones.get(bn)
            if pb_e is not None:
                rm = (W_now @ pb_e.matrix).to_3x3().normalized()
                self.drag_start_ctrl_wrot[r_key] = np.array(rm, dtype=np.float64)
        self.drag_fingertip_local_offset = {
            r_h: self._detect_fingertip_local_offset(r_h, re_now, W_now)
            for r_h in ("hand.L", "hand.R") if r_h in self.model.bone_index
        }
        self._skin_pose = None
        if role.startswith("hand."):
            if role not in self._skin_surfaces:
                self._skin_surfaces[role] = skin_contact.find_hand_surface(
                    (entry[0] for entry in self.picker.entries), role[-1], dg_now,
                )
            surface = self._skin_surfaces[role]
            if surface is not None:
                points = surface.points(dg_now)
                if points is not None:
                    bi = self.model.bone_index[role]
                    self._skin_pose = skin_contact.PointingPose(surface, points, self.w_pos[bi], self.w_rot[bi])
        self.surface_snap_hit = None
        self._last_surface_touch = None

        self._select_role(role)
        self.active_role = role
        m_role = _mirror_role(role) if self.mirror_x else None
        if m_role and (m_role not in self.model.bone_index or m_role in self.locked_roles):
            m_role = None
        self.mirror_active_role = m_role

        self.dragging = True
        self.transform_trigger = trigger
        self.transform_mode = mode
        self.axis_lock_axis = ""
        self.axis_lock_space = ""
        self._stroke_moved = False
        self._pending_mouse = None
        self._last_solve_t = 0.0

        ai = self.model.bone_index[role]
        self.drag_start_joint_pos = Vector(self.w_pos[ai])
        self.drag_start_joint_quat = Quaternion(self.w_quat[ai])
        self.drag_slide_axis_world = self._compute_slide_axis(role)
        self.drag_start_mouse = (lx, ly)
        self.drag_prev_mouse = (lx, ly)
        self.pos_accum_delta = Vector((0.0, 0.0, 0.0))

        # Puppet surface offset ONLY on direct mouse-drag POS (keyboard G/GG/R/RR pivots cleanly on joint)
        if (
            trigger == "MOUSE" and hit_pt is not None and role != "hips" and mode == "POS"
            and (self.ui_mode == "PUPPET" or role in self._targets.positions)
        ):
            w_off = hit_pt - self.drag_start_joint_pos
            max_off = 0.10 if (role.startswith("hand.") or role.startswith("foot.") or role in ("neck", "toe.L", "toe.R")) else 0.22
            if w_off.length > max_off:
                w_off = w_off.normalized() * max_off
            loc_arr = self.drag_start_wrot[ai].T @ np.array([w_off.x, w_off.y, w_off.z], dtype=np.float64)
            self.drag_local_offset = (float(loc_arr[0]), float(loc_arr[1]), float(loc_arr[2]))
            self.drag_start_target_pos = self.drag_start_joint_pos + w_off
        else:
            w_off = Vector((0.0, 0.0, 0.0))
            self.drag_local_offset = (0.0, 0.0, 0.0)
            self.drag_start_target_pos = self.drag_start_joint_pos.copy()

        if m_role is not None:
            mi = self.model.bone_index[m_role]
            self.drag_start_mirror_joint_pos = Vector(self.w_pos[mi])
            self.drag_start_mirror_quat = Quaternion(self.w_quat[mi])
            if w_off.length > 1e-5:
                w_off_m = self._mirror_vector_world(w_off)
                mloc_arr = self.drag_start_wrot[mi].T @ np.array([w_off_m.x, w_off_m.y, w_off_m.z], dtype=np.float64)
                self.drag_mirror_local_offset = (float(mloc_arr[0]), float(mloc_arr[1]), float(mloc_arr[2]))
                self.drag_start_mirror_target_pos = self.drag_start_mirror_joint_pos + w_off_m
            else:
                self.drag_mirror_local_offset = (0.0, 0.0, 0.0)
                self.drag_start_mirror_target_pos = self.drag_start_mirror_joint_pos.copy()
        else:
            self.drag_start_mirror_joint_pos = None
            self.drag_start_mirror_target_pos = None
            self.drag_start_mirror_quat = None
            self.drag_mirror_local_offset = (0.0, 0.0, 0.0)

        view_dir = (rv3d.view_rotation @ Vector((0.0, 0.0, -1.0))).normalized()
        self.drag_plane_nrm = view_dir
        self.drag_plane_pt = hit_pt.copy() if hit_pt is not None else self.drag_start_target_pos.copy()
        self.drag_start_hit = self._ray_plane_hit(win_reg, rv3d, lx, ly) or self.drag_plane_pt.copy()
        self.drag_prev_hit = self.drag_start_hit.copy()

        # Init rotation dial pivot & continuous angle
        p2d = view3d_utils.location_3d_to_region_2d(win_reg, rv3d, self.drag_start_joint_pos)
        self.rot_pivot_2d = p2d if p2d is not None else Vector((lx - 50.0, ly))
        self.rot_prev_angle = math.atan2(ly - self.rot_pivot_2d.y, lx - self.rot_pivot_2d.x)
        self.rot_accum_angle = 0.0
        self.tb_accum_x = 0.0
        self.tb_accum_y = 0.0

        self._stop_drag_timer(context)
        self._drag_timer = context.window_manager.event_timer_add(0.016, window=context.window)

        init_vis = [(role, self.drag_local_offset, self.drag_start_target_pos)]
        if m_role is not None and self.drag_start_mirror_target_pos is not None:
            init_vis.append((m_role, self.drag_mirror_local_offset, self.drag_start_mirror_target_pos))
        self._push_overlay(context, init_vis, mouse_2d=(lx, ly))
        return True

    def _switch_transform_mode_in_flight(self, context, win_reg, rv3d, new_mode: str, lx: float, ly: float) -> None:
        """Switch transform mode mid-stroke (e.g. G->GG, R->RR, G->R) keeping the exact pre-stroke baseline."""
        self.transform_mode = new_mode
        if new_mode in ("POS", "SLIDE"):
            self.pos_accum_delta = Vector((0.0, 0.0, 0.0))
            self.drag_start_hit = self._ray_plane_hit(win_reg, rv3d, lx, ly) or self.drag_plane_pt.copy()
            self.drag_prev_hit = self.drag_start_hit.copy()
        elif new_mode in ("ROT_VIEW", "ROT_TRACKBALL"):
            self.rot_accum_angle = 0.0
            self.tb_accum_x = 0.0
            self.tb_accum_y = 0.0
            if self.rot_pivot_2d is not None:
                self.rot_prev_angle = math.atan2(ly - self.rot_pivot_2d.y, lx - self.rot_pivot_2d.x)
        self.drag_start_mouse = (lx, ly)
        self.drag_prev_mouse = (lx, ly)
        self._pending_mouse = None
        self._drag_overrides = []
        self._last_surface_touch = None
        self._stroke_moved = False
        if self.drag_start_bones_snap is not None:
            self._restore_stroke_pose()
        self._push_overlay(context, mouse_2d=(lx, ly))

    def _restore_stroke_pose(self) -> None:
        fw.restore_bones(self.rig, self.drag_start_bones_snap)
        self.rpos = self.drag_start_rpos.copy()
        self.rquat = self.drag_start_rquat.copy()
        self.q = self.drag_start_q.copy()
        self.w_pos = self.drag_start_wpos.copy()
        self.w_rot = self.drag_start_wrot.copy()
        self.w_quat = self.drag_start_wquat.copy()

    def _confirm_transform(self, context, win_reg, rv3d) -> None:
        """Confirm and commit active mouse-drag or keyboard-modal transform cleanly."""
        if self._pending_mouse is not None and win_reg is not None and rv3d is not None:
            pm_t = self._pending_mouse
            self._pending_mouse = None
            plx, ply, pshift = pm_t[0], pm_t[1], pm_t[2]
            pctrl = pm_t[3] if len(pm_t) >= 4 else False
            self._solve_drag_at_mouse(context, win_reg, rv3d, plx, ply, pshift, pctrl)
        self._stop_drag_timer(context)

        overrides = self._drag_overrides
        did_move = self._stroke_moved and bool(overrides)
        released_feet = {
            side for side in self.anchors
            if self._foot_released_by_overrides(side, overrides, self.drag_start_wpos, self.drag_start_wrot)
        } if did_move else set()
        last_touch = getattr(self, "_last_surface_touch", None)
        self._last_surface_touch = None

        # Closed-loop outer Newton refinement for SURFACE_TOUCH: eliminates 100% of spline-IK / stretch-bone
        # kinematic mismatch AND iteratively clears complex scene-mesh obstacles via native C BVH so
        # chest, head, and forearm wrap cleanly around the sculpture while the fingertip stays locked!
        if did_move and last_touch is not None and self._skin_pose is not None:
            self._polish_skin_contact(context, overrides, last_touch, released_feet)
        elif did_move and last_touch is not None:
            t_role, t_pos, t_nrm, t_obs_name = last_touch
            for _cl in range(5):
                self._reanchor_from_evaluated_rig(update_view_layer=True)
                dg_cl = bpy.context.evaluated_depsgraph_get()
                re_cl = self.rig.evaluated_get(dg_cl)
                W_cl = re_cl.matrix_world
                tip_off_cl = (
                    self._detect_fingertip_local_offset(t_role, re_cl, W_cl)
                    if t_role.startswith("hand.") else (0.0, 0.0, 0.0)
                )
                bi_cl = self.model.bone_index[t_role]
                q_cur_cl = self.w_quat[bi_cl].copy()
                p_cur_tip = self.w_pos[bi_cl] + self.w_rot[bi_cl] @ np.asarray(tip_off_cl, dtype=np.float64)
                tip_err = float(np.linalg.norm(t_pos - p_cur_tip))
                sole_err = 0.0
                for s_f, anc_f in self.anchors.items():
                    if getattr(self.props, f"fbp_foot_mode_{s_f.lower()}", "FLAT") != "NONE" and s_f in self.foot_ref_pts:
                        hc, bc, _ = fc.anchor_world_points(anc_f, self.w_pos, self.w_quat)
                        hr, br, _ = self.foot_ref_pts[s_f]
                        sole_err = max(sole_err, float(np.linalg.norm(hc - hr)), float(np.linalg.norm(bc - br)))
                obs_cl = self._build_scene_obstacle_tasks(context, t_obs_name, self.w_pos, self.w_rot, set())
                if tip_err < 0.0015 and sole_err < 0.004 and not obs_cl:
                    break
                self._solve_from_baseline(
                    [(t_role, "SURFACE_TOUCH", t_pos, q_cur_cl, tip_off_cl, t_nrm, t_obs_name)],
                    rpos0=self.rpos.copy(), rquat0=self.rquat.copy(),
                    q0=self.q.copy(), wpos0=self.w_pos.copy(), wrot0=self.w_rot.copy(),
                    max_iters=20, exact=(_cl >= 3),
                )
        elif did_move and all(override[1] == "POS" for override in overrides):
            if getattr(self.props, "fbp_link_scope", "SMART") != "LOCAL":
                self._polish_position_targets(overrides, released_feet)

        self.dragging = False
        self.transform_trigger = ""
        self._stroke_moved = False
        self.active_role = None
        self.mirror_active_role = None
        self.axis_lock_axis = ""
        self.axis_lock_space = ""
        self.drag_local_offset = (0.0, 0.0, 0.0)
        self.drag_mirror_local_offset = (0.0, 0.0, 0.0)
        snapshot = self._drag_undo_state
        self._drag_undo_state = None
        self._drag_overrides = []

        if not did_move:
            self._push_overlay(context)
            return

        if snapshot is not None:
            self._remember_undo(snapshot)
        self._reanchor_from_evaluated_rig(update_view_layer=True)
        self._sync_foot_refs_from_current_pose(released_feet)
        for role, kind, point, _, offset, *_ in overrides:
            if kind == "LOOKAT":
                self._targets.lookat[role] = tuple(float(v) for v in point)
            elif kind in ("POS", "SURFACE_TOUCH"):
                bi = self.model.bone_index[role]
                # Keep the point the evaluated rig actually reached, even when the
                # requested cursor position was outside its range of motion.
                attained = self.w_pos[bi] + self.w_rot[bi] @ np.asarray(offset, dtype=np.float64)
                self._targets.positions[role] = _PositionTarget(tuple(float(v) for v in attained), offset)
        if any(override[1] != "ROT" for override in overrides):
            self._persist_targets()
        self._refresh_picker()

        if getattr(self.props, "fbp_auto_key", False):
            self._commit_keys(context, undo=snapshot)
        self._push_overlay(context)

    def _cancel_transform(self, context, *, redraw: bool = True) -> None:
        """Cancel active transform and restore exact pre-stroke pose."""
        self._stop_drag_timer(context)
        self._pending_mouse = None
        if self.drag_start_bones_snap is not None:
            self._restore_stroke_pose()
            self._reanchor_from_evaluated_rig(update_view_layer=True)
        self._drag_undo_state = None
        self._drag_overrides = []
        self._last_surface_touch = None
        self.dragging = False
        self.transform_trigger = ""
        self._stroke_moved = False
        self.active_role = None
        self.mirror_active_role = None
        self.axis_lock_axis = ""
        self.axis_lock_space = ""
        if redraw:
            self._push_overlay(context)

    def _preferred_transform_space(self, context) -> str:
        """Read Blender's active 3D Viewport Transform Orientation (Global vs Local)."""
        try:
            slots = context.scene.transform_orientation_slots
            if slots and slots[0].type in ("LOCAL", "GIMBAL", "NORMAL"):
                return "LOCAL"
        except Exception:
            pass
        return "WORLD"

    def _cycle_axis_lock(self, key: str, is_shift: bool, preferred_space: str = "WORLD") -> None:
        """Match Blender's native Transform Orientation cycle:
        - In GLOBAL orientation: 1st tap = WORLD, 2nd tap (XX) = LOCAL, 3rd tap = Off.
        - In LOCAL orientation : 1st tap = LOCAL, 2nd tap (XX) = WORLD, 3rd tap = Off.
        """
        first_sp = "LOCAL" if preferred_space == "LOCAL" else "WORLD"
        second_sp = "WORLD" if first_sp == "LOCAL" else "LOCAL"
        target = {"X": "YZ", "Y": "XZ", "Z": "XY"}[key] if is_shift else key
        if self.axis_lock_axis != target:
            self.axis_lock_axis = target
            self.axis_lock_space = first_sp
        elif self.axis_lock_space == first_sp:
            self.axis_lock_space = second_sp
        else:
            self.axis_lock_axis = ""
            self.axis_lock_space = ""

    def _apply_axis_constraint_pos(self, delta: Vector) -> Vector:
        if not self.axis_lock_axis:
            return delta
        if self.axis_lock_axis in ("X", "Y", "Z"):
            u = self._axis_unit_vector(self.axis_lock_axis, self.axis_lock_space)
            return u * delta.dot(u)
        # Plane lock: remove component along the excluded normal axis
        excl = {"YZ": "X", "XZ": "Y", "XY": "Z"}[self.axis_lock_axis]
        n = self._axis_unit_vector(excl, self.axis_lock_space)
        return delta - n * delta.dot(n)

    def _foot_released_by_overrides(self, side, overrides, wpos, wrot) -> bool:
        for override in overrides:
            role, kind, point = override[:3]
            if role not in self.model.bone_index:
                continue
            if role in (f"foot.{side}", f"toe.{side}") and kind != "LOOKAT":
                return True
            if role in (f"shin.{side}", f"thigh.{side}") and kind in ("POS", "SURFACE_TOUCH"):
                bi = self.model.bone_index[role]
                offset = override[4] if len(override) >= 5 else (0.0, 0.0, 0.0)
                start = wpos[bi] + wrot[bi] @ np.asarray(offset, dtype=np.float64)
                if float(point[2] - start[2]) > 0.08:
                    return True
        return False

    def _forward_local(self, role: str) -> _Point:
        bone = self.rig.data.bones[self.mapping.role_to_bone[role]]
        rest = (self.rig.matrix_world @ bone.matrix_local).to_3x3().normalized()
        return tuple(rest.transposed() @ Vector(self.mapping.front_axis_world))

    def _pose_target_errors(self, overrides, released_feet) -> Tuple[float, float]:
        index = self.model.bone_index
        moved = {override[0] for override in overrides}
        held = [
            (index[role], target.offset, target.point)
            for role, target in self._targets.positions.items() if role not in moved and role in index
        ]
        held.extend((index[role], (0, 0, 0), point)
                    for role, point in self._targets.fixed.items() if role not in moved and role in index)
        for side, anchor in self.anchors.items():
            mode = getattr(self.props, f"fbp_foot_mode_{side.lower()}", "NONE")
            if mode != "NONE" and side not in released_feet and side in self.foot_ref_pts:
                heel, ball, toe = self.foot_ref_pts[side]
                held.extend((task.bone_idx, task.local_offset, task.target_pos) for task in fc.build_foot_contact_tasks(
                    anchor, mode, heel, ball, toe, self.floor_z, preserve_z=True,
                ))

        def error(bi, offset, point):
            return float(np.linalg.norm(self.w_pos[bi] + self.w_rot[bi] @ np.asarray(offset) - point))

        return (
            max((error(bi, off, point) for bi, off, point in held), default=0.0),
            max(error(index[role], off, point) for role, _, point, _, off, *_ in overrides),
        )

    def _polish_position_targets(self, overrides, released_feet) -> None:
        self._reanchor_from_evaluated_rig(update_view_layer=True)
        current = self._pose_target_errors(overrides, released_feet)
        for _ in range(2):
            if max(current) < 0.002:
                return
            before = fw.snapshot_bones(self.rig, self.all_bones)
            report = self._solve_from_baseline(
                overrides, rpos0=self.rpos.copy(), rquat0=self.rquat.copy(), q0=self.q.copy(),
                wpos0=self.w_pos.copy(), wrot0=self.w_rot.copy(), max_iters=16,
                exact=True, refine=True, released_feet=released_feet,
            )
            self._reanchor_from_evaluated_rig(update_view_layer=True)
            candidate = self._pose_target_errors(overrides, released_feet)
            if not report.ok or max(candidate) > max(current) - 0.0001 or candidate[0] > max(0.001, current[0]):
                fw.restore_bones(self.rig, before)
                self._reanchor_from_evaluated_rig(update_view_layer=True)
                return
            current = candidate

    def _polish_skin_contact(self, context, overrides, touch, released_feet):
        from . import prop_contact
        role, hit, normal, _ = touch
        arm = {r + role[-2:] for r in ("shoulder", "upper_arm", "forearm", "hand")}
        if arm & (self.locked_roles | self._targets.fixed.keys() | (self._targets.positions.keys() - {role})):
            return
        graph = context.evaluated_depsgraph_get()
        result = self._skin_pose.measure(graph, hit, normal)
        if result is None:
            return
        side = role[-1]
        wrist_name = prop_contact.hand_bone(self.rig, side, self.mapping)
        for _ in range(3):
            leading, error, clearance, nearest = result
            depth = max(0.0, -clearance)
            if error < 0.00195 and depth < 0.0006:
                break
            margin = .00035 + min(.0015, .055 * max(0., depth-.003))
            target = hit + normal * max(margin, float((leading-hit) @ normal) - clearance + margin)
            before = fw.snapshot_bones(self.rig, self.all_bones)
            wrist = prop_contact.hand_matrix(self.rig.evaluated_get(graph), wrist_name).copy()
            wrist.translation += Vector(target - leading)
            try:
                prop_contact.move_wrists(context, self.rig, {side: wrist}, mapping=self.mapping,
                                         wrist_bones={side: wrist_name}, position_tolerance=.0006,
                                         rotation_tolerance=.06, max_passes=1, batch_fk=True)
            except prop_contact.ContactError:
                fw.restore_bones(self.rig, before)
                break
            new = self._skin_pose.measure(graph, hit, normal)
            if (new is None or new[1] > error + 0.0001 or max(0.0, -new[2]) > depth + 0.0001
                    or new[1] + max(0.0, -new[2]) >= error + depth - 0.00005):
                fw.restore_bones(self.rig, before)
                break
            result = new
        self._reanchor_from_evaluated_rig()
        nearest = result[3]
        bi = self.model.bone_index[role]
        actual_offset = self.w_rot[bi].T @ (nearest - self.w_pos[bi])
        overrides[0] = (role, "SURFACE_TOUCH", hit, overrides[0][3], tuple(actual_offset), normal, touch[3])

    def _solve_from_baseline(
        self,
        active_overrides: Optional[Sequence[Tuple]],
        *,
        rpos0: np.ndarray,
        rquat0: np.ndarray,
        q0: np.ndarray,
        wpos0: np.ndarray,
        wrot0: np.ndarray,
        max_iters: int = 14,
        exact: bool = False,
        refine: bool = False,
        released_feet: Optional[Set[str]] = None,
    ) -> qp.SolveResult:
        if active_overrides is None:
            ov_list: List[Tuple] = []
        elif isinstance(active_overrides, tuple) and len(active_overrides) >= 4 and isinstance(active_overrides[0], str):
            ov_list = [active_overrides]
        else:
            ov_list = list(active_overrides)

        active_role_set = {ov[0] for ov in ov_list}
        idx = self.model.bone_index
        stance_tasks: List[qp.SpatialTask] = []
        planted_sides: Set[str] = set()
        if released_feet is None:
            released_feet = {
                side for side in self.anchors if self._foot_released_by_overrides(side, ov_list, wpos0, wrot0)
            }

        for side, anc in self.anchors.items():
            mode = getattr(self.props, f"fbp_foot_mode_{side.lower()}", "FLAT")
            if mode != "NONE" and side in self.foot_ref_pts:
                if side not in released_feet:
                    hr, br, tr = self.foot_ref_pts[side]
                    stance_tasks.extend(fc.build_foot_contact_tasks(
                        anc, mode, hr, br, tr, self.floor_z, weight_pos=1e5, preserve_z=True,
                    ))
                    planted_sides.add(side)

        tasks = list(stance_tasks)
        user_inputs: List[qp.SpatialTask] = []
        fixed_inputs: List[qp.SpatialTask] = []

        dof_frozen = np.zeros(self.model.n_dofs, dtype=np.uint8)

        def _freeze_role_dofs(r_name: str) -> None:
            bi_f = idx.get(r_name)
            if bi_f is not None:
                off_f = int(self.model.dof_offset[bi_f])
                cnt_f = int(self.model.dof_count[bi_f])
                dof_frozen[off_f:off_f + cnt_f] = 1

        # Hierarchical Cascade AutoPose + Kinematic Isolation:
        # - Pure rotation (R/RR) rotates ONLY the active joint cleanly in place (0.000mm body drift).
        # - In SMART mode (default): true top-down (head/hand -> torso -> hips -> planted legs)
        #   and bottom-up (foot -> leg -> hips -> planted standing leg + upright torso) cascade
        #   governed by smooth proximal stiffness springs, while ALWAYS protecting untouched arms
        #   from chaotic flailing or C94 crucifix tilt!
        # - In LOCAL mode: strict single-limb isolation (0.000mm hips/torso drift).
        # - In FULLBODY mode: full-body neural pose prior + untouched-arm protection.
        _ARM_L = {"shoulder.L", "upper_arm.L", "forearm.L", "hand.L"}
        _ARM_R = {"shoulder.R", "upper_arm.R", "forearm.R", "hand.R"}
        _LEG_L = {"thigh.L", "shin.L", "foot.L", "toe.L"}
        _LEG_R = {"thigh.R", "shin.R", "foot.R", "toe.R"}
        _TORSO = {"spine", "chest", "upper_chest"}
        _ARMS_ALL = _ARM_L | _ARM_R
        _LEGS_ALL = _LEG_L | _LEG_R

        link_scope = str(getattr(self.props, "fbp_link_scope", "SMART"))
        is_pure_rot = bool(ov_list) and all(ov[1] == "ROT" for ov in ov_list)
        is_head_neck_only = bool(active_role_set) and active_role_set.issubset({"head", "neck"})
        is_arm_only = bool(active_role_set) and not is_pure_rot and active_role_set.issubset(_ARMS_ALL)
        is_leg_only = bool(active_role_set) and not is_pure_rot and active_role_set.issubset(_LEGS_ALL)
        is_torso_or_hips = bool(active_role_set) and not is_pure_rot and active_role_set.issubset(_TORSO | {"hips"})
        is_local_rot_mode = False
        suppress_prior = False
        hips_spring_wpos = 0.0
        hips_spring_wrot = 0.0
        torso_spring_wrot = 0.0
        knee_seed_strength = 0.0
        want_leg_knee_seed = False
        scope_frozen_roles: Set[str] = set()
        held_roles = (self._targets.positions.keys() & idx.keys()) - active_role_set if not is_pure_rot else set()
        held_chain_roles: Set[str] = set()
        if link_scope != "LOCAL":
            for chain in (_ARM_L, _ARM_R, _LEG_L, _LEG_R, {"neck", "head"}):
                if (held_roles | self._targets.fixed.keys()) & chain:
                    held_chain_roles.update(chain)

        def _freeze_except(allowed_set: Set[str]) -> None:
            for r_all in self.model.bone_names:
                if r_all not in allowed_set and r_all not in held_chain_roles:
                    _freeze_role_dofs(r_all)
                    scope_frozen_roles.add(r_all)

        # Determine which legs are currently grounded vs lifted in mid-air:
        # ungrounded airborne legs behave like untouched limbs during head/hand/torso drags
        # so CoM balance never swings a posed raised leg wildly like a counterweight!
        grounded_legs: Set[str] = set()
        for _s_lg, _leg_set in (("L", _LEG_L), ("R", _LEG_R)):
            if getattr(self.props, f"fbp_foot_mode_{_s_lg.lower()}", "FLAT") != "NONE":
                grounded_legs.update(_leg_set)

        if is_head_neck_only:
            if is_pure_rot:
                allowed_upper = set(active_role_set) if getattr(self, "axis_lock_axis", "") in ("X", "Y", "Z") else {"neck", "head"}
                is_local_rot_mode = True
                suppress_prior = True
                _freeze_except(allowed_upper)
            elif link_scope == "LOCAL":
                suppress_prior = True
                _freeze_except(_TORSO | {"neck", "head"})
            elif link_scope == "SMART":
                # Top-down cascade: head -> neck -> chest/spine -> hips -> grounded legs only.
                # If BOTH feet are airborne (grounded_legs empty), keep hips anchored so head drag doesn't float the whole body!
                if grounded_legs:
                    torso_spring_wrot = 3.0
                    hips_spring_wpos = 120.0
                    hips_spring_wrot = 45.0
                    _freeze_except(_TORSO | {"neck", "head", "hips"} | grounded_legs)
                else:
                    _freeze_except(_TORSO | {"neck", "head"})
            else:
                # FULLBODY: allow neural prior + keep arms and ungrounded legs naturally posed
                _freeze_except(_TORSO | {"neck", "head", "hips"} | grounded_legs)
        elif is_pure_rot and "hips" not in active_role_set:
            is_local_rot_mode = True
            suppress_prior = True
            allowed_rot: Set[str] = set(active_role_set)
            for r_a in active_role_set:
                if r_a in _TORSO:
                    allowed_rot.update(_TORSO & set(self.model.bone_names))
                elif r_a.startswith("forearm."):
                    if not (getattr(self, "axis_lock_space", "") == "LOCAL" and getattr(self, "axis_lock_axis", "") in ("X", "Y", "Z")):
                        allowed_rot.add("upper_arm." + r_a[-1])
                elif r_a.startswith("shin."):
                    if not (getattr(self, "axis_lock_space", "") == "LOCAL" and getattr(self, "axis_lock_axis", "") in ("X", "Y", "Z")):
                        allowed_rot.add("thigh." + r_a[-1])
            _freeze_except(allowed_rot)
        elif is_pure_rot and "hips" in active_role_set:
            suppress_prior = True
            _freeze_except({"hips"} | _LEGS_ALL)
        elif is_arm_only:
            active_sides = {r[-1] for r in active_role_set if r.endswith((".L", ".R"))}
            allowed_arm: Set[str] = set()
            for ov in ov_list:
                r_ov, _, p_t, _ = ov[:4]
                loc_o = ov[4] if len(ov) >= 5 else (0.0, 0.0, 0.0)
                if not r_ov.endswith((".L", ".R")):
                    continue
                s = r_ov[-1]
                if r_ov == f"hand.{s}":
                    allowed_arm.update({f"shoulder.{s}", f"upper_arm.{s}", f"forearm.{s}", f"hand.{s}"})
                elif r_ov == f"forearm.{s}":
                    allowed_arm.update({f"shoulder.{s}", f"upper_arm.{s}", f"forearm.{s}"})
                elif r_ov == f"upper_arm.{s}":
                    allowed_arm.update({f"shoulder.{s}", f"upper_arm.{s}"})
                else:
                    allowed_arm.add(f"shoulder.{s}")

                sh_i = idx.get(f"upper_arm.{s}", idx.get(f"shoulder.{s}"))
                if r_ov in (f"hand.{s}", f"forearm.{s}") and sh_i is not None and r_ov in idx:
                    p_anchor = wpos0[sh_i]
                    p_goal = np.asarray(p_t, dtype=np.float64)
                    off_len = float(np.linalg.norm(np.asarray(loc_o, dtype=np.float64)))
                    fa_i = idx.get(f"forearm.{s}")
                    ha_i = idx.get(f"hand.{s}")
                    if r_ov == f"hand.{s}" and fa_i is not None and ha_i is not None:
                        c_len = float(np.linalg.norm(wpos0[fa_i] - wpos0[sh_i])) + float(np.linalg.norm(wpos0[ha_i] - wpos0[fa_i])) + off_len
                    elif fa_i is not None:
                        c_len = float(np.linalg.norm(wpos0[fa_i] - wpos0[sh_i])) + off_len
                    else:
                        c_len = 0.50
                    over_ratio = float(np.linalg.norm(p_goal - p_anchor)) / max(0.15, c_len)
                    if over_ratio > 0.90:
                        knee_seed_strength = max(knee_seed_strength, min(1.0, (over_ratio - 0.90) / 0.14))
                    hip_drop_thresh = float(wpos0[0][2]) - 0.05
                    if float(p_goal[2]) < hip_drop_thresh:
                        knee_seed_strength = max(knee_seed_strength, min(1.0, (hip_drop_thresh - float(p_goal[2])) / 0.20))

            if link_scope == "LOCAL":
                suppress_prior = True
                _freeze_except(allowed_arm)
            elif link_scope == "SMART":
                # Top-down cascade: arm (0.5) << shoulder (13) < torso (24) << hips (110) << drag (800).
                # If BOTH feet are airborne (grounded_legs empty), keep hips anchored so hand drag doesn't teleport the whole floating body!
                if grounded_legs:
                    torso_spring_wrot = 10.0
                    hips_spring_wpos = 110.0
                    hips_spring_wrot = 45.0
                    _freeze_except(allowed_arm | _TORSO | {"hips"} | grounded_legs)
                else:
                    torso_spring_wrot = 16.0
                    _freeze_except(allowed_arm | _TORSO)
            else:
                # FULLBODY: allow neural prior + keep untouched opposite arm clean
                untouched = set()
                if "L" not in active_sides:
                    untouched.update(_ARM_L)
                if "R" not in active_sides:
                    untouched.update(_ARM_R)
                for r_u in untouched - held_chain_roles:
                    if r_u in idx:
                        _freeze_role_dofs(r_u)
                        scope_frozen_roles.add(r_u)
        elif is_leg_only:
            if link_scope == "LOCAL":
                allowed_leg: Set[str] = set()
                for r_ov in active_role_set:
                    s = r_ov[-1]
                    if r_ov in (f"foot.{s}", f"toe.{s}"):
                        allowed_leg.update({f"thigh.{s}", f"shin.{s}", f"foot.{s}", f"toe.{s}"})
                    elif r_ov == f"shin.{s}":
                        allowed_leg.update({f"thigh.{s}", f"shin.{s}"})
                    else:
                        allowed_leg.add(f"thigh.{s}")
                suppress_prior = True
                _freeze_except(allowed_leg)
            elif link_scope == "SMART":
                # Bottom-up cascade: active leg -> hips -> planted standing leg + upright torso!
                # Never swing an untouched airborne opposite leg like a pendulum!
                active_leg_set: Set[str] = set()
                for r_ov in active_role_set:
                    if r_ov.endswith(".L"):
                        active_leg_set.update(_LEG_L)
                    elif r_ov.endswith(".R"):
                        active_leg_set.update(_LEG_R)
                is_direct_foot = bool(active_role_set & {"foot.L", "foot.R", "toe.L", "toe.R"})
                hips_spring_wpos = 24.0 if is_direct_foot else 65.0
                hips_spring_wrot = 22.0 if is_direct_foot else 45.0
                torso_spring_wrot = 28.0
                want_leg_knee_seed = True
                _freeze_except(active_leg_set | grounded_legs | {"hips"} | _TORSO)
            else:
                for r_u in _ARMS_ALL - held_chain_roles:
                    if r_u in idx:
                        _freeze_role_dofs(r_u)
                        scope_frozen_roles.add(r_u)
                want_leg_knee_seed = True
        elif is_torso_or_hips:
            want_leg_knee_seed = True
            if link_scope == "LOCAL" and "hips" not in active_role_set:
                suppress_prior = True
                _freeze_except(_TORSO)
            elif link_scope == "SMART":
                for r_u in _ARMS_ALL - held_chain_roles:
                    if r_u in idx:
                        _freeze_role_dofs(r_u)
                        scope_frozen_roles.add(r_u)

        hips_frozen = bool(dof_frozen[:6].all()) if self.model.n_dofs >= 6 else False
        for role, point in self._targets.fixed.items():
            if role in active_role_set:
                continue
            if role in idx:
                bi = idx[role]
                fixed = qp.SpatialTask(
                    bi, qp.TASK_POS_L2_ANCHOR, (0.0, 0.0, 0.0), point, weight_pos=1e5,
                )
                tasks.append(fixed)
                fixed_inputs.append(fixed)
                _freeze_role_dofs(role)

        for role in held_roles:
            target = self._targets.positions[role]
            anchor = qp.SpatialTask(
                idx[role], qp.TASK_POS_L2_ANCHOR, target.offset, target.point, weight_pos=1e5,
            )
            tasks.append(anchor)
            user_inputs.append(anchor)

        for role, target_p in self._targets.lookat.items():
            if role in active_role_set or role not in idx:
                continue
            aim = qp.SpatialTask(idx[role], qp.TASK_LOOKAT_L3, self._forward_local(role), target_p, weight_rot=35.0)
            tasks.append(aim)
            user_inputs.append(aim)

        max_drag_disp = 0.0
        obstacle_obj_name: Optional[str] = None
        for ov in ov_list:
            role, kind, p_tar, q_tar = ov[:4]
            loc_off = ov[4] if len(ov) >= 5 else (0.0, 0.0, 0.0)
            surf_nrm = ov[5] if len(ov) >= 6 else None
            if len(ov) >= 7 and ov[6]:
                obstacle_obj_name = str(ov[6])
            if role not in idx:
                continue
            bi = idx[role]
            if kind == "LOOKAT":
                aim = qp.SpatialTask(bi, qp.TASK_LOOKAT_L3, self._forward_local(role),
                                     tuple(float(v) for v in p_tar), weight_rot=60.0)
                tasks.append(aim)
                user_inputs.append(aim)
            elif kind == "ROT":
                tasks.append(qp.SpatialTask(
                    bi, qp.TASK_ROT_L3, (0.0, 0.0, 0.0),
                    tuple(float(v) for v in p_tar), tuple(float(v) for v in q_tar),
                    weight_rot=140.0,
                ))
            elif kind == "SURFACE_TOUCH":
                # High-precision fingertip / foot-sole touch on a complex 3D surface with outward approach!
                loc_arr = np.asarray(loc_off, dtype=np.float64)
                p_cur = wpos0[bi] + wrot0[bi] @ loc_arr
                disp = float(np.linalg.norm(np.asarray(p_tar, dtype=np.float64) - p_cur))
                if disp > max_drag_disp:
                    max_drag_disp = disp
                if self._skin_pose is None:
                    max_iters = max(max_iters, 24)
                knee_seed_strength = 1.0
                goal = qp.SpatialTask(
                    bi, qp.TASK_POS_L3, tuple(float(v) for v in loc_off),
                    tuple(float(v) for v in p_tar), tuple(float(v) for v in q_tar),
                    weight_pos=8000.0,
                )
                tasks.append(goal)
                user_inputs.append(goal)
                loc_n = float(np.linalg.norm(loc_arr))
                if self._skin_pose is not None and role.startswith("hand."):
                    orientation = qp.SpatialTask(
                        bi, qp.TASK_ROT_L3, target_quat=tuple(q_tar), weight_rot=210.0,
                    )
                    tasks.append(orientation)
                    if refine:
                        user_inputs.append(orientation)
                elif surf_nrm is not None and role.startswith("hand.") and loc_n > 0.03:
                    u_f = loc_arr / loc_n
                    n_arr = np.asarray(surf_nrm, dtype=np.float64)
                    aim_pt = np.asarray(p_tar, dtype=np.float64) - n_arr * 0.35
                    tasks.append(qp.SpatialTask(
                        bi, qp.TASK_LOOKAT_L3,
                        (float(u_f[0]), float(u_f[1]), float(u_f[2])),
                        (float(aim_pt[0]), float(aim_pt[1]), float(aim_pt[2])),
                        weight_rot=24.0,
                    ))
            else:
                loc_arr = np.asarray(loc_off, dtype=np.float64)
                p_cur = wpos0[bi] + wrot0[bi] @ loc_arr
                disp = float(np.linalg.norm(np.asarray(p_tar, dtype=np.float64) - p_cur))
                if disp > max_drag_disp:
                    max_drag_disp = disp
                if role == "head":
                    head_drop = float(p_cur[2]) - float(p_tar[2])
                    if head_drop > 0.04:
                        knee_seed_strength = max(knee_seed_strength, min(1.0, (head_drop - 0.04) / 0.14))
                    if disp > 0.16:
                        knee_seed_strength = max(knee_seed_strength, min(1.0, (disp - 0.16) / 0.16))
                goal = qp.SpatialTask(
                    bi, qp.TASK_POS_L3, tuple(float(v) for v in loc_off),
                    tuple(float(v) for v in p_tar), tuple(float(v) for v in q_tar),
                    weight_pos=800.0,
                )
                tasks.append(goal)
                user_inputs.append(goal)
                # Natural upper-body curve + head-leveling reflex when translating head
                if role == "head":
                    tasks.append(qp.SpatialTask(
                        bi, qp.TASK_ROT_L3, (0.0, 0.0, 0.0),
                        tuple(float(v) for v in p_tar), tuple(float(v) for v in q_tar),
                        weight_rot=6.0,
                    ))
                    ni = idx.get("neck")
                    if ni is not None and "neck" not in scope_frozen_roles:
                        q_neck0 = qp.mat3_to_quat_np(wrot0[ni])
                        tasks.append(qp.SpatialTask(
                            ni, qp.TASK_ROT_L3, (0.0, 0.0, 0.0),
                            tuple(float(v) for v in wpos0[ni]),
                            tuple(float(v) for v in q_neck0),
                            weight_rot=22.0,
                        ))
                # Calm clavicle regularizer when moving hand/forearm
                elif role.startswith(("hand.", "forearm.")):
                    sh_role = "shoulder." + role[-1]
                    shi = idx.get(sh_role)
                    if shi is not None and sh_role not in scope_frozen_roles:
                        q_sh0 = qp.mat3_to_quat_np(wrot0[shi])
                        tasks.append(qp.SpatialTask(
                            shi, qp.TASK_ROT_L3, (0.0, 0.0, 0.0),
                            tuple(float(v) for v in wpos0[shi]),
                            tuple(float(v) for v in q_sh0),
                            weight_rot=4.0,
                        ))

        # Hierarchical proximal springs: distal limb moves smoothly first, then cascades organically into torso & hips!
        if torso_spring_wrot > 0.0:
            for t_role in ("chest", "spine"):
                ti = idx.get(t_role)
                if ti is not None and t_role not in scope_frozen_roles:
                    q_t0 = qp.mat3_to_quat_np(wrot0[ti])
                    tasks.append(qp.SpatialTask(
                        ti, qp.TASK_ROT_L3, (0.0, 0.0, 0.0),
                        tuple(float(v) for v in wpos0[ti]),
                        tuple(float(v) for v in q_t0),
                        weight_rot=torso_spring_wrot,
                    ))
        hips_spring = None
        if hips_spring_wpos > 0.0 and not hips_frozen:
            q_h0 = qp.mat3_to_quat_np(wrot0[0])
            hips_spring = qp.SpatialTask(
                0, qp.TASK_FRAME6D_L3, (0.0, 0.0, 0.0),
                tuple(float(v) for v in wpos0[0]),
                tuple(float(v) for v in q_h0),
                weight_pos=hips_spring_wpos,
                weight_rot=hips_spring_wrot,
            )
            tasks.append(hips_spring)

        use_floor = bool(getattr(self.props, "fbp_floor_collision", True)) and (not hips_frozen or is_leg_only)
        use_self = bool(getattr(self.props, "fbp_self_collision", True)) and not is_local_rot_mode
        use_com = bool(getattr(self.props, "fbp_com_balance", True)) and not hips_frozen and not is_local_rot_mode
        if active_role_set & {"hips", "chest"}:
            use_com = False
        prior_s = 0.0 if (refine or is_local_rot_mode or suppress_prior) else float(getattr(self.props, "fbp_prior_strength", 0.0))
        com_blend = min(1.0, max_drag_disp / 0.20) if is_leg_only else 1.0
        com_support = self._compute_com_target(rpos0, active_role_set=active_role_set, stance_blend=com_blend)
        com_start = self._compute_current_com(wpos0, wrot0)
        if link_scope == "SMART" and (is_arm_only or is_head_neck_only):
            # Preserve the user's current posed stance CoM during upper-body drags so asymmetric leg/hip
            # stances NEVER yank the entire body sideways toward a single standing foot!
            com_t = (float(com_start[0]), float(com_start[1]), float(rpos0[2]))
            com_w_xy = 8.0
        else:
            # Zero-delta CoM invariance: anchor CoM target at stroke-start CoM when drag=0 and smoothly
            # blend toward support polygon over 0..20cm drag so multi-stroke poses NEVER snap!
            t_com = max(0.0, min(1.0, max_drag_disp / 0.20))
            com_ramp = t_com * t_com * (3.0 - 2.0 * t_com)
            com_t = (
                float((1.0 - com_ramp) * com_start[0] + com_ramp * com_support[0]),
                float((1.0 - com_ramp) * com_start[1] + com_ramp * com_support[1]),
                float(rpos0[2]),
            )
            is_direct_foot_c = bool(active_role_set & {"foot.L", "foot.R", "toe.L", "toe.R"})
            com_w_xy = (22.0 if is_direct_foot_c else 12.0) if is_leg_only else 12.0

        t0 = time.perf_counter()
        solve_tasks = [*stance_tasks, *fixed_inputs, *user_inputs] if refine else list(tasks)
        if obstacle_obj_name:
            obs_tasks = self._build_scene_obstacle_tasks(bpy.context, obstacle_obj_name, wpos0, wrot0, scope_frozen_roles)
            if obs_tasks:
                solve_tasks.extend(obs_tasks)
        if prior_s > 1e-4 and ov_list:
            p_tasks, _ = npr.build_prior_guidance_tasks(
                self.model, wpos0, wrot0, (*stance_tasks, *user_inputs),
                prior_strength=prior_s,
                floor_z=self.floor_z,
                height_m=self.mapping.height_m,
                front_axis_world=self.mapping.front_axis_world,
                dof_frozen=dof_frozen,
                com_target=com_t if use_com else None,
                interactive_baseline=True,
                active_bones={idx[role] for role in active_role_set if role in idx},
                baseline_com_target=tuple(float(v) for v in com_start) if use_com else None,
                head_forward_local=self._forward_local("head") if "head" in idx else None,
                foot_planted_lr=(float("L" in planted_sides), float("R" in planted_sides)),
            )
            if p_tasks:
                solve_tasks.extend(p_tasks)
                reach_tasks = fc.build_supported_reach_tasks(
                    self.model, wpos0, wrot0, (*user_inputs, *fixed_inputs), stance_tasks,
                    front_axis_world=self.mapping.front_axis_world, height_m=self.mapping.height_m,
                    strength=prior_s, dof_frozen=dof_frozen,
                )
                if hips_spring is not None:
                    for reach in reach_tasks:
                        if reach.bone_idx == hips_spring.bone_idx:
                            hips_spring.target_pos = (*hips_spring.target_pos[:2], reach.target_pos[2])
                            break
                solve_tasks.extend(reach_tasks)

        cfg = qp.SolveConfig(
            max_iters=max_iters,
            damping=0.12 if refine else 0.04,
            max_pos_step=0.25,
            max_rot_step=0.45,
            use_com=use_com and not refine,
            com_target=com_t,
            com_weight_xy=com_w_xy,
            com_weight_z=0.0,
            floor_z=self.floor_z,
            prior_strength=prior_s,
        )

        # Smooth continuous warm-seed for genuinely straight elbows & knees (zero discontinuous cliff!)
        q_init = q0.copy()
        if want_leg_knee_seed and max_drag_disp > 0.015:
            knee_seed_strength = max(knee_seed_strength, min(1.0, (max_drag_disp - 0.015) / 0.06))
        if not refine and max_drag_disp > 0.015:
            seed_scale = min(1.0, (max_drag_disp - 0.015) / 0.06)
            seed_items: List[Tuple[str, float, float]] = []
            if active_role_set & {"hand.L", "forearm.L"}:
                seed_items.append(("forearm.L", 6.0 * seed_scale, 10.0))
            if active_role_set & {"hand.R", "forearm.R"}:
                seed_items.append(("forearm.R", 6.0 * seed_scale, 10.0))
            if knee_seed_strength > 1e-3:
                if not is_leg_only or (active_role_set & _LEG_L) or max_drag_disp > 0.10:
                    seed_items.append(("shin.L", 4.0 * knee_seed_strength, 8.0))
                if not is_leg_only or (active_role_set & _LEG_R) or max_drag_disp > 0.10:
                    seed_items.append(("shin.R", 4.0 * knee_seed_strength, 8.0))
            for h_role, amp_deg, max_straight_deg in seed_items:
                if h_role not in idx or h_role in self._targets.fixed or h_role in scope_frozen_roles:
                    continue
                hi_idx = idx[h_role]
                off_h = int(self.model.dof_offset[hi_idx])
                cnt_h = int(self.model.dof_count[hi_idx])
                best_j = -1
                best_span = 1.0
                best_sign = 0.0
                for kk in range(cnt_h):
                    jj = off_h + kk
                    if dof_frozen[jj]:
                        continue
                    lo_j = float(self.model.q_min[jj])
                    hi_j = float(self.model.q_max[jj])
                    span = hi_j - lo_j
                    if span > best_span and abs(abs(hi_j) - abs(lo_j)) > 0.35:
                        best_span = span
                        best_j = jj
                        best_sign = 1.0 if abs(hi_j) > abs(lo_j) else -1.0
                if best_j >= 0 and abs(float(q0[best_j])) < math.radians(max_straight_deg):
                    cand = float(q_init[best_j]) + best_sign * math.radians(amp_deg)
                    q_init[best_j] = max(float(self.model.q_min[best_j]), min(float(self.model.q_max[best_j]), cand))

        # Zero-delta floor & self-collision barriers: never pop already-resting limbs on a 0mm nudge!
        active_floor_pts_list: List[qp.FloorContactPoint] = []
        if use_floor:
            for fp in self.floor_pts:
                if self.model.bone_names[fp.bone_idx] in scope_frozen_roles:
                    continue
                p0_fp = wpos0[fp.bone_idx] + wrot0[fp.bone_idx] @ np.asarray(fp.local_offset, dtype=np.float64)
                eff_r = fp.radius
                if float(p0_fp[2]) - eff_r < self.floor_z:
                    eff_r = float(p0_fp[2]) - self.floor_z
                active_floor_pts_list.append(qp.FloorContactPoint(fp.bone_idx, fp.local_offset, eff_r))
        active_floor_pts = tuple(active_floor_pts_list)

        active_col_pairs_list: List[qp.SelfCollisionPair] = []
        if use_self and self.capsules and self.col_pairs:
            cap_w0 = [
                (wpos0[c.bone_idx] + wrot0[c.bone_idx] @ np.asarray(c.a_local, dtype=np.float64),
                 wpos0[c.bone_idx] + wrot0[c.bone_idx] @ np.asarray(c.b_local, dtype=np.float64),
                 float(c.radius))
                for c in self.capsules
            ]
            for cp in self.col_pairs:
                p_role_c = self.model.bone_names[cp.point_bone_idx]
                c_role_c = self.model.bone_names[self.capsules[cp.capsule_idx].bone_idx]
                # Never let an untouched frozen limb (e.g. left hand resting on hip) shove the torso/hips!
                if p_role_c in scope_frozen_roles:
                    continue
                if p_role_c in scope_frozen_roles and c_role_c in scope_frozen_roles:
                    continue
                # Clamp effective clearance if pair already starts close at stroke start (zero-delta invariance)
                ca0, cb0, crad0 = cap_w0[cp.capsule_idx]
                pw0 = wpos0[cp.point_bone_idx] + wrot0[cp.point_bone_idx] @ np.asarray(cp.point_local, dtype=np.float64)
                ab0 = cb0 - ca0
                ab2 = float(np.dot(ab0, ab0))
                t0_seg = max(0.0, min(1.0, float(np.dot(pw0 - ca0, ab0) / ab2))) if ab2 > 1e-12 else 0.0
                dist0 = float(np.linalg.norm(pw0 - (ca0 + t0_seg * ab0)))
                if dist0 < crad0 + cp.point_radius:
                    # Skip already-touching pairs unless user is actively moving the point bone farther in
                    if p_role_c not in active_role_set:
                        continue
                    eff_pr = max(0.0, dist0 - crad0 - 0.002)
                    if eff_pr <= 1e-4:
                        continue
                    active_col_pairs_list.append(qp.SelfCollisionPair(
                        cp.point_bone_idx, cp.point_local, eff_pr, cp.capsule_idx,
                    ))
                else:
                    active_col_pairs_list.append(cp)
        active_col_pairs = tuple(active_col_pairs_list)

        res = qp.solve_fullbody(
            self.model, rpos0, rquat0, q_init,
            q_ref=q0, dof_frozen=dof_frozen,
            tasks=solve_tasks,
            floor_points=active_floor_pts,
            capsules=self.capsules if active_col_pairs else (),
            col_pairs=active_col_pairs,
            config=cfg,
        )
        # Hard-enforce 0.000mm/0.000deg invariance on frozen DOFs (native DAQP uses soft freeze penalty)
        if np.any(dof_frozen):
            if self.model.n_dofs >= 6 and dof_frozen[:6].all():
                res.root_pos = rpos0.copy()
                res.root_quat = rquat0.copy()
            else:
                for k in range(min(3, self.model.n_dofs)):
                    if dof_frozen[k]:
                        res.root_pos[k] = rpos0[k]
                if self.model.n_dofs >= 6 and dof_frozen[3:6].all():
                    res.root_quat = rquat0.copy()
            fz_mask = dof_frozen.astype(bool)
            if self.model.n_dofs >= 6:
                fz_mask[:6] = False
            res.q[fz_mask] = q0[fz_mask]

        self.rpos, self.rquat, self.q = res.root_pos, res.root_quat, res.q
        self.w_pos, self.w_rot, self.w_quat, _ = qp.compute_fk_np(self.model, self.rpos, self.rquat, self.q)

        if self._skin_pose is not None and len(ov_list) == 1 and ov_list[0][1] == "SURFACE_TOUCH":
            role, _, point, rotation, offset = ov_list[0][:5]
            arm = {r + role[-2:] for r in ("upper_arm", "forearm", "hand")}
            if not (arm & (self.locked_roles | self._targets.fixed.keys() | (self._targets.positions.keys() - {role}))):
                wrist = Vector(point) - Quaternion(rotation) @ Vector(offset)
                if skin_contact.place_arm(idx, self.w_pos, self.w_quat, role[-1], wrist, rotation):
                    for joint in arm:
                        i = idx[joint]
                        self.w_rot[i] = qp.quat_to_mat3_np(self.w_quat[i])
        fw.apply_solved_pose(
            self.rig, self.mapping, self.model, self.w_pos, self.w_quat,
            exact=exact, use_fast=False,
            sync_ik=True, ik_offsets=self.ik_offsets,
            drag_cache=self.drag_cache,
            skip_roles=scope_frozen_roles if scope_frozen_roles else None,
        )
        # Zero-depsgraph visual parity sync for skipped subtrees whose Blender MCH rotation parent differs
        # from canonical parent (e.g. C94 大臂FK follows hips instead of chest; 大腿FK follows WORLD):
        # keeps 3D overlay handles tightly aligned to the real mesh during drags (<0.02ms)!
        if scope_frozen_roles and self.drag_cache is not None:
            dc = self.drag_cache
            for i_s, r_s in enumerate(self.model.bone_names):
                if i_s == 0 or r_s not in scope_frozen_roles:
                    continue
                p_s = int(self.model.parent_idx[i_s])
                if p_s >= 0:
                    d_loc0 = wrot0[p_s].T @ (wpos0[i_s] - wpos0[p_s])
                    self.w_pos[i_s] = self.w_pos[p_s] + self.w_rot[p_s] @ d_loc0
                b_rp, ov_rp, ov_inf = dc.rot_parent_blends[i_s]
                def _dq_of(pi: int) -> Quaternion:
                    if pi < 0:
                        return Quaternion((1.0, 0.0, 0.0, 0.0))
                    pbn = self.mapping.role_to_bone[self.model.bone_names[pi]]
                    dq = Quaternion(self.w_quat[pi]) @ dc.eval_world_quat[pbn].inverted()
                    return -dq if dq.w < 0.0 else dq
                dq_b = _dq_of(b_rp)
                if ov_inf > 1e-4:
                    dq_o = _dq_of(ov_rp)
                    if dq_b.dot(dq_o) < 0.0:
                        dq_o = -dq_o
                    par_dq_s = dq_b.slerp(dq_o, ov_inf)
                else:
                    par_dq_s = dq_b
                bn_s = self.mapping.role_to_bone[r_s]
                q_real = (par_dq_s @ dc.eval_world_quat[bn_s]).normalized()
                self.w_quat[i_s] = (q_real.w, q_real.x, q_real.y, q_real.z)
                self.w_rot[i_s] = qp.quat_to_mat3_np(self.w_quat[i_s])
        self.last_ms = (time.perf_counter() - t0) * 1000.0
        return res

    def _solve_drag_at_mouse(
        self,
        context,
        win_reg,
        rv3d,
        lx: float,
        ly: float,
        shift_precision: bool = False,
        ctrl_snap: bool = False,
    ) -> None:
        if not self.dragging or not self.active_role:
            return
        sens = float(getattr(self.props, "fbp_drag_sensitivity", 1.0)) * (0.22 if shift_precision else 1.0)
        m_role = self.mirror_active_role if self.mirror_x else None
        overrides: List[Tuple] = []
        drag_targets_vis: List[Tuple[str, Tuple[float, float, float], Vector]] = []
        self.surface_snap_hit = None

        dx_px = lx - self.drag_prev_mouse[0]
        dy_px = ly - self.drag_prev_mouse[1]
        self.drag_prev_mouse = (lx, ly)

        if self.transform_mode in ("ROT_VIEW", "ROT_TRACKBALL"):
            if self.transform_mode == "ROT_TRACKBALL" and self.axis_lock_axis not in ("X", "Y", "Z"):
                self.tb_accum_x += dx_px * 0.010 * sens
                self.tb_accum_y += dy_px * 0.010 * sens
                v_up = (rv3d.view_rotation @ Vector((0.0, 1.0, 0.0))).normalized()
                v_right = (rv3d.view_rotation @ Vector((1.0, 0.0, 0.0))).normalized()
                q_delta = (Quaternion(v_up, self.tb_accum_x) @ Quaternion(v_right, -self.tb_accum_y)).normalized()
            else:
                # Native Blender R screen-angle rotation around view axis (or locked World/Local X/Y/Z axis!)
                piv = self.rot_pivot_2d or Vector((lx - 50.0, ly))
                ang_now = math.atan2(ly - piv.y, lx - piv.x)
                da = ang_now - self.rot_prev_angle
                while da > math.pi:
                    da -= 2.0 * math.pi
                while da < -math.pi:
                    da += 2.0 * math.pi
                self.rot_prev_angle = ang_now
                self.rot_accum_angle += da * sens

                view_plus_z = (rv3d.view_rotation @ Vector((0.0, 0.0, 1.0))).normalized()
                if self.axis_lock_axis in ("X", "Y", "Z"):
                    rot_axis = self._axis_unit_vector(self.axis_lock_axis, self.axis_lock_space)
                    sign = -1.0 if rot_axis.dot(view_plus_z) < 0.0 else 1.0
                    q_delta = Quaternion(rot_axis, self.rot_accum_angle * sign).normalized()
                else:
                    q_delta = Quaternion(view_plus_z, self.rot_accum_angle).normalized()

            q_tar = (q_delta @ self.drag_start_joint_quat).normalized()
            p_arr = np.array(self.drag_start_joint_pos, dtype=np.float64)
            q_arr = np.array([q_tar.w, q_tar.x, q_tar.y, q_tar.z], dtype=np.float64)
            overrides.append((self.active_role, "ROT", p_arr, q_arr, (0.0, 0.0, 0.0)))
            drag_targets_vis.append((self.active_role, (0.0, 0.0, 0.0), self.drag_start_joint_pos))

            if m_role and self.drag_start_mirror_joint_pos is not None and self.drag_start_mirror_quat is not None:
                q_delta_m = self._mirror_rot_delta_world(q_delta)
                q_tar_m = (q_delta_m @ self.drag_start_mirror_quat).normalized()
                pm_arr = np.array(self.drag_start_mirror_joint_pos, dtype=np.float64)
                qm_arr = np.array([q_tar_m.w, q_tar_m.x, q_tar_m.y, q_tar_m.z], dtype=np.float64)
                overrides.append((m_role, "ROT", pm_arr, qm_arr, (0.0, 0.0, 0.0)))
                drag_targets_vis.append((m_role, (0.0, 0.0, 0.0), self.drag_start_mirror_joint_pos))
        else:
            hit = self._ray_plane_hit(win_reg, rv3d, lx, ly)
            if hit is None:
                return
            if self.drag_prev_hit is None:
                self.drag_prev_hit = hit.copy()
            step_delta = (hit - self.drag_prev_hit) * sens
            self.drag_prev_hit = hit.copy()
            self.pos_accum_delta += step_delta

            if self.transform_mode == "SLIDE":
                u_s = self.drag_slide_axis_world
                if abs(u_s.dot(self.drag_plane_nrm)) < 0.90:
                    delta = u_s * self.pos_accum_delta.dot(u_s)
                else:
                    delta = u_s * ((ly - self.drag_start_mouse[1]) * 0.0028 * sens)
            else:
                delta = self._apply_axis_constraint_pos(self.pos_accum_delta)

            tar = self.drag_start_target_pos + delta
            p_arr = np.array([tar.x, tar.y, tar.z], dtype=np.float64)
            q_arr = np.array([
                self.drag_start_joint_quat.w, self.drag_start_joint_quat.x,
                self.drag_start_joint_quat.y, self.drag_start_joint_quat.z,
            ], dtype=np.float64)

            if self.transform_mode == "LOOKAT":
                overrides.append((self.active_role, "LOOKAT", p_arr, q_arr, (0.0, 0.0, 0.0)))
                drag_targets_vis.append((self.active_role, (0.0, 0.0, 0.0), tar))
                if m_role and self.drag_start_mirror_quat is not None:
                    tar_m = self._mirror_point_world(tar)
                    pm_arr = np.array([tar_m.x, tar_m.y, tar_m.z], dtype=np.float64)
                    qm_arr = np.array([
                        self.drag_start_mirror_quat.w, self.drag_start_mirror_quat.x,
                        self.drag_start_mirror_quat.y, self.drag_start_mirror_quat.z,
                    ], dtype=np.float64)
                    overrides.append((m_role, "LOOKAT", pm_arr, qm_arr, (0.0, 0.0, 0.0)))
                    drag_targets_vis.append((m_role, (0.0, 0.0, 0.0), tar_m))
            else:
                want_snap = (ctrl_snap or bool(getattr(self.props, "fbp_surface_snap", False))) and (
                    self.transform_mode == "POS"
                    and not self.axis_lock_axis
                    and self.active_role in ("hand.L", "hand.R", "foot.L", "foot.R")
                )
                surf_hit = self._raycast_scene_surface(context, win_reg, rv3d, lx, ly) if want_snap else None
                if surf_hit is not None:
                    hit_w, nrm_w, obj_name = surf_hit
                    self.surface_snap_hit = obj_name
                    pad = 0.0 if self._skin_pose is not None else 0.004
                    tar_s = hit_w + nrm_w * pad
                    p_s = np.array([tar_s.x, tar_s.y, tar_s.z], dtype=np.float64)
                    n_s = np.array([nrm_w.x, nrm_w.y, nrm_w.z], dtype=np.float64)
                    tip_off = (
                        getattr(self, "drag_fingertip_local_offset", {}).get(self.active_role, (0.0, 0.0, 0.0))
                        if self.active_role.startswith("hand.") else (0.0, 0.0, 0.0)
                    )
                    if self._skin_pose is not None:
                        elbow = self.drag_start_wpos[self.model.bone_index.get(
                            "forearm" + self.active_role[-2:], self.model.bone_index[self.active_role])]
                        tip_off, rotation = self._skin_pose.target(nrm_w, self.drag_start_joint_quat, hit_w, elbow)
                        q_arr = np.asarray(rotation)
                    overrides.append((self.active_role, "SURFACE_TOUCH", p_s, q_arr, tip_off, n_s, obj_name))
                    drag_targets_vis.append((self.active_role, tip_off, tar_s))
                    self._last_surface_touch = (self.active_role, p_s.copy(), n_s.copy(), obj_name)
                else:
                    self._last_surface_touch = None
                    overrides.append((self.active_role, "POS", p_arr, q_arr, self.drag_local_offset))
                    drag_targets_vis.append((self.active_role, self.drag_local_offset, tar))
                    if m_role and self.drag_start_mirror_target_pos is not None and self.drag_start_mirror_quat is not None:
                        delta_m = self._mirror_vector_world(delta)
                        tar_m = self.drag_start_mirror_target_pos + delta_m
                        pm_arr = np.array([tar_m.x, tar_m.y, tar_m.z], dtype=np.float64)
                        qm_arr = np.array([
                            self.drag_start_mirror_quat.w, self.drag_start_mirror_quat.x,
                            self.drag_start_mirror_quat.y, self.drag_start_mirror_quat.z,
                        ], dtype=np.float64)
                        overrides.append((m_role, "POS", pm_arr, qm_arr, self.drag_mirror_local_offset))
                        drag_targets_vis.append((m_role, self.drag_mirror_local_offset, tar_m))

        changed = False
        for role, kind, target, rotation, offset, *_ in overrides:
            bi = self.model.bone_index[role]
            if kind == "ROT":
                changed = abs(float(np.dot(rotation, self.drag_start_wquat[bi]))) < 1.0 - 1e-8
            else:
                start = self.drag_start_wpos[bi] + self.drag_start_wrot[bi] @ np.asarray(offset)
                changed = float(np.linalg.norm(target - start)) > 1e-5
            if changed:
                break
        if not changed:
            if self._drag_overrides:
                self._restore_stroke_pose()
            self._drag_overrides = []
            self._push_overlay(context, drag_targets_vis, mouse_2d=(lx, ly))
            return

        self._solve_from_baseline(
            overrides,
            rpos0=self.drag_start_rpos, rquat0=self.drag_start_rquat,
            q0=self.drag_start_q, wpos0=self.drag_start_wpos, wrot0=self.drag_start_wrot,
            max_iters=14, exact=False,
        )
        self._drag_overrides = overrides
        self._stroke_moved = True
        self._last_solve_t = time.perf_counter()
        self._push_overlay(context, drag_targets_vis, mouse_2d=(lx, ly))

    def _reset_selected_transform(self, context, reset_kind: str, *, all_bones: bool = False) -> None:
        """Blender Alt+G / Alt+R / Alt+S reset: resets ALL body+IK bones when all-selected (A) or
        multi-selected, or resets just the active selected role (+ mirrored twin if X-Mirror ON)."""
        n_bl_sel = sum(1 for pb in self.rig.pose.bones if pb.select) if (self.rig and self.rig.pose) else 0
        reset_all = all_bones or self.all_selected or n_bl_sel > 1 or not (self.selected_role or self.hover_role)

        protected = set(self.mapping.protected_bones)
        if reset_all:
            target_bones = ra.collect_resettable_body_bones(self.rig, self.mapping)
            # Also include any currently selected non-protected non-calibration pose bone
            for pb in self.rig.pose.bones:
                if (
                    not all_bones
                    and pb.select
                    and pb.name not in protected
                    and not pb.name.startswith(ra._NON_RESET_PREFIXES)
                    and pb.name not in target_bones
                ):
                    target_bones.append(pb.name)
        else:
            tgt = self.selected_role or self.hover_role
            if not tgt or tgt not in self.mapping.role_to_bone:
                return
            roles_r = [tgt]
            m_tgt = _mirror_role(tgt) if self.mirror_x else None
            if m_tgt and m_tgt in self.mapping.role_to_bone:
                roles_r.append(m_tgt)
            target_bones = [self.mapping.role_to_bone[r] for r in roles_r if self.mapping.role_to_bone[r] in self.rig.pose.bones]

        snap = self._capture_undo()
        extra_bones = [bn for bn in target_bones if bn not in snap.bones]
        snap.bones.update(fw.snapshot_bones(self.rig, extra_bones))
        snap.scales.update((bn, tuple(self.rig.pose.bones[bn].scale)) for bn in extra_bones if bn in self.rig.pose.bones)
        self._remember_undo(snap)
        for bn in target_bones:
            pb = self.rig.pose.bones.get(bn)
            if pb is None:
                continue
            if reset_kind in ("ALL", "ROT"):
                pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
                pb.rotation_euler = (0.0, 0.0, 0.0)
                pb.rotation_axis_angle = (0.0, 0.0, 1.0, 0.0)
            if reset_kind in ("ALL", "SCALE"):
                pb.scale = (1.0, 1.0, 1.0)
            if reset_kind in ("ALL", "LOC"):
                pb.location = (0.0, 0.0, 0.0)

        self._reanchor_from_evaluated_rig(init_anchors=reset_all, update_view_layer=True)
        if reset_all:
            self._targets = _FrameTargets({}, {}, {})
            if getattr(self.props, "fbp_auto_floor_z", True) and self.anchors:
                self.floor_z = min(a.floor_z_detected for a in self.anchors.values())
                self.props.fbp_floor_z = self.floor_z
            self._restore_automatic_foot_modes()
            for side, anc in self.anchors.items():
                self.foot_ref_pts[side] = fc.anchor_world_points(anc, self.w_pos, self.w_quat)
        else:
            for role in roles_r:
                self._targets.positions.pop(role, None)
                self._targets.lookat.pop(role, None)
                self._targets.fixed.pop(role, None)
            self._sync_foot_refs_from_current_pose()
        self._persist_targets()
        self._refresh_picker()
        self._push_overlay(context)
        verb = {"ROT": "旋转", "SCALE": "缩放", "LOC": "位移"}.get(reset_kind, "变换")
        if reset_all:
            self.report({"INFO"}, f"已重置全身 {len(target_bones)} 根控制骨{verb}")
        else:
            lbl = ROLE_LABELS_ZH.get(tgt, tgt)
            self.report({"INFO"}, f"已重置「{lbl}」{'（含对称侧）' if len(target_bones) > 1 else ''}{verb}")

    def _start_fresh(self) -> None:
        self._remember_undo(self._capture_undo())
        self._targets = _FrameTargets({}, {}, {})
        self._persist_targets()
        self._reanchor_from_evaluated_rig(init_anchors=True, update_view_layer=True)
        for side, anc in self.anchors.items():
            self.foot_ref_pts[side] = fc.anchor_world_points(anc, self.w_pos, self.w_quat)
        self._refresh_picker()
        self.report({"INFO"}, "已将当前姿态锁定为新起点并清空钉子与约束")

    def _undo_stroke(self) -> None:
        if not self.undo_stack:
            message = (
                "已写入 NLA 修正层。结束摆姿会话后可使用 Blender 的撤销"
                if self._nla_undo_boundary else "当前帧没有可撤销的摆姿步骤"
            )
            self.report({"INFO"}, message)
            return
        snap = self.undo_stack[-1]
        if snap.action_edit is not None and not self._restore_action_keys(snap.action_edit):
            self.report({"WARNING"}, "动作或关键帧已被其他操作改动，本次未撤销")
            return
        self.undo_stack.pop()
        fw.restore_bones(self.rig, snap.bones)
        for bn, scale in snap.scales.items():
            if bn in self.rig.pose.bones:
                self.rig.pose.bones[bn].scale = scale
        self._targets = snap.targets
        self._persist_targets()
        self.locked_roles = snap.locked
        self.foot_ref_pts = snap.foot_points
        self._auto_unlocked_feet = snap.auto_unlocked_feet
        for side, mode in snap.foot_modes.items():
            setattr(self.props, f"fbp_foot_mode_{side.lower()}", mode)
        self._reanchor_from_evaluated_rig(update_view_layer=True)
        self._refresh_picker()
        self.report({"INFO"}, f"已撤销上一步摆姿（剩余可撤销 {len(self.undo_stack)} 步）")

    def _restore_action_keys(self, edit: _ActionKeyEdit) -> bool:
        anim = self.rig.animation_data
        if anim is None or anim.action != edit.written_action or anim.action_slot is None:
            return False
        slot = anim.action_slot
        if slot.identifier != edit.written_slot:
            return False
        bag = _active_key_bag(anim.action, slot)
        if bag is None or _key_states(bag, edit.frame, edit.after) != edit.after:
            return False
        for (path, index), state in edit.before.items():
            if state is not None:
                continue
            curve = bag.fcurves.find(path, index=index)
            expected_count = int(bool(edit.after[(path, index)]))
            if curve is not None and (len(curve.keyframe_points) > expected_count or curve.modifiers or curve.sampled_points):
                return False
        if anim.action != edit.previous_action:
            if edit.previous_action is None and any(
                (curve.data_path, curve.array_index) not in edit.after for curve in bag.fcurves
            ):
                return False
            previous_slot = None
            if edit.previous_action is not None and edit.previous_slot:
                previous_slot = next(
                    (item for item in edit.previous_action.slots if item.identifier == edit.previous_slot), None,
                )
                if previous_slot is None:
                    return False
            anim.action = edit.previous_action
            if previous_slot is not None:
                anim.action_slot = previous_slot
            return True

        for (path, index), state in edit.before.items():
            curve = bag.fcurves.find(path, index=index)
            if state is None:
                if curve is not None:
                    bag.fcurves.remove(curve)
                continue
            key = _key_at_frame(curve, edit.frame)
            if not state:
                if key is not None:
                    curve.keyframe_points.remove(key, fast=True)
            else:
                co, left, right, *attrs = state
                if key is None:
                    key = curve.keyframe_points.insert(*co, options={"FAST"})
                key.co = co
                for name, value in zip(_KEY_ATTRIBUTES, attrs):
                    setattr(key, name, value)
                key.handle_left = left
                key.handle_right = right
            curve.update()
        anim.action.update_tag()
        return True

    def _write_action_keys(self, frame, key_bones, key_loc, undo: _PoseUndo) -> int:
        addresses = set()
        for name in key_bones:
            bone = self.rig.pose.bones.get(name)
            if bone is None:
                continue
            if name in key_loc:
                addresses.update((bone.path_from_id("location"), i) for i in range(3) if not bone.lock_location[i])
            if bone.rotation_mode == "QUATERNION":
                addresses.update((bone.path_from_id("rotation_quaternion"), i) for i in range(4))
            elif bone.rotation_mode == "AXIS_ANGLE":
                addresses.update((bone.path_from_id("rotation_axis_angle"), i) for i in range(4))
            else:
                addresses.update((bone.path_from_id("rotation_euler"), i) for i in range(3) if not bone.lock_rotation[i])

        anim = self.rig.animation_data_create()
        previous_action = anim.action
        previous_slot = anim.action_slot.identifier if anim.action_slot is not None else ""
        bag = _active_key_bag(anim.action, anim.action_slot)
        before = _key_states(bag, frame, addresses)
        # A shared or structurally incomplete Action needs its own copy so the
        # write and undo never rebuild the Action used by another object.
        if previous_action is not None and (previous_action.users > 1 or bag is None):
            anim.action = previous_action.copy()
            if previous_slot:
                anim.action_slot = next(slot for slot in anim.action.slots if slot.identifier == previous_slot)
        try:
            return fw.keyframe_bones_to_action(
                self.rig, key_bones, frame, key_location_bones=key_loc, interpolation="BEZIER",
            )
        finally:
            action, slot = anim.action, anim.action_slot
            bag = _active_key_bag(action, slot)
            if bag is not None:
                undo.action_edit = _ActionKeyEdit(
                    previous_action, previous_slot, action, slot.identifier, frame,
                    before, _key_states(bag, frame, addresses),
                )

    def _commit_keys(self, context, *, undo: Optional[_PoseUndo] = None) -> None:
        bpy.context.view_layer.update()
        frame = float(context.scene.frame_current) + float(context.scene.frame_subframe)
        write_mode = getattr(self.props, "fbp_write_mode", "AUTO_FK_IK")
        key_bones = list(dict.fromkeys([
            *self.mapping.role_to_bone.values(),
            *(spec.target_bone for spec in self.mapping.ik_specs.values() if fw.is_limb_ik_active(self.rig, spec)),
            *(spec.pole_bone for spec in self.mapping.ik_specs.values() if fw.is_limb_ik_active(self.rig, spec)),
        ]))
        key_loc = {
            self.mapping.role_to_bone[self.model.bone_names[i]]
            for i in range(self.model.n_bones)
            if fw._needs_translation_write(self.rig, self.mapping, self.model, i)
        }
        for spec in self.mapping.ik_specs.values():
            if fw.is_limb_ik_active(self.rig, spec):
                key_loc.add(spec.target_bone)
                key_loc.add(spec.pole_bone)

        if write_mode == "NLA_LAYER":
            try:
                res = fw.keyframe_bones_to_nla_layer(
                    self.rig, key_bones, frame, self.initial_snapshot,
                    key_location_bones=key_loc,
                    layer_name=getattr(self.props, "fbp_nla_layer", "FullBodyPose_Layer") or "FullBodyPose_Layer",
                )
            except (RuntimeError, ValueError, WorkflowError) as error:
                self.report({"WARNING"}, f"修正层写入失败，当前摆姿已保留。{error}")
                return
            if res.get("status") == "unchanged":
                self.report({"INFO"}, "当前姿态没有需要写入修正层的变动")
            else:
                self.undo_stack.clear()
                self._nla_undo_boundary = True
                self._reanchor_from_evaluated_rig(update_view_layer=True)
                self._refresh_picker()
                self._push_overlay(context)
                self.report({"INFO"}, f"已写入独立 NLA 修正层：{res.get('layer')}")
        else:
            snapshot = undo or self._capture_undo()
            try:
                n_curves = self._write_action_keys(frame, key_bones, key_loc, snapshot)
            except (AttributeError, RuntimeError, TypeError, ValueError) as error:
                restored = True
                if snapshot.action_edit is not None:
                    if self._restore_action_keys(snapshot.action_edit):
                        snapshot.action_edit = None
                    else:
                        restored = False
                        if undo is None:
                            self._remember_undo(snapshot)
                warning = "改动已回滚" if restored else "部分曲线可能已改动，请检查动作"
                self.report({"WARNING"}, f"第 {frame:g} 帧关键帧写入失败，{warning}。{error}")
                return
            if undo is None and snapshot.action_edit is not None:
                self._remember_undo(snapshot)
            self.report({"INFO"}, f"已于第 {frame:g} 帧写入 {n_curves} 条关键帧曲线（已保留全部手指与面部通道）")

    def _build_axis_guides(self) -> List[Tuple[Tuple[float, float, float, float], List[Tuple[float, float, float]]]]:
        if not self.dragging or not self.active_role or self.drag_start_joint_pos is None:
            return []
        guides: List[Tuple[Tuple[float, float, float, float], List[Tuple[float, float, float]]]] = []
        p_c = self.drag_start_target_pos or self.drag_start_joint_pos
        col_map = {
            "X": (1.0, 0.28, 0.28, 0.90),
            "Y": (0.28, 0.95, 0.36, 0.90),
            "Z": (0.30, 0.62, 1.0, 0.90),
        }
        if self.transform_mode == "SLIDE":
            u = self.drag_slide_axis_world
            a, b = p_c - u * 0.9, p_c + u * 0.9
            guides.append(((0.22, 0.92, 1.0, 0.92), [(a.x, a.y, a.z), (b.x, b.y, b.z)]))
            if self.mirror_x and self.mirror_active_role and self.drag_start_mirror_target_pos is not None:
                um = self._mirror_vector_world(u)
                pm = self.drag_start_mirror_target_pos
                am, bm = pm - um * 0.9, pm + um * 0.9
                guides.append(((0.62, 0.72, 1.0, 0.72), [(am.x, am.y, am.z), (bm.x, bm.y, bm.z)]))
        elif self.axis_lock_axis in ("X", "Y", "Z"):
            u = self._axis_unit_vector(self.axis_lock_axis, self.axis_lock_space)
            a, b = p_c - u * 1.1, p_c + u * 1.1
            guides.append((col_map[self.axis_lock_axis], [(a.x, a.y, a.z), (b.x, b.y, b.z)]))
        elif self.axis_lock_axis in ("YZ", "XZ", "XY"):
            for ax_c in self.axis_lock_axis:
                u = self._axis_unit_vector(ax_c, self.axis_lock_space)
                a, b = p_c - u * 0.85, p_c + u * 0.85
                guides.append((col_map[ax_c], [(a.x, a.y, a.z), (b.x, b.y, b.z)]))
        return guides

    def _push_overlay(
        self,
        context,
        drag_targets_vis: Optional[List[Tuple[str, Tuple[float, float, float], Vector]]] = None,
        mouse_2d: Optional[Tuple[float, float]] = None,
    ) -> None:
        scale = max(0.5, self.mapping.height_m / 1.65)
        handles = []
        skel_lines: List[Tuple[float, float, float]] = []
        primary_roles = {"hips", "chest", "head", "hand.L", "hand.R", "foot.L", "foot.R"}
        for i, role in enumerate(self.model.bone_names):
            rad = (0.036 if role in primary_roles else 0.024) * scale
            p_i = tuple(float(v) for v in self.w_pos[i])
            handles.append((role, p_i, rad))
            p_idx = int(self.model.parent_idx[i])
            if p_idx >= 0:
                skel_lines.append(tuple(float(v) for v in self.w_pos[p_idx]))
                skel_lines.append(p_i)

        foot_discs = []
        for side in self.anchors:
            mode = getattr(self.props, f"fbp_foot_mode_{side.lower()}", "FLAT")
            if mode != "NONE" and side in self.foot_ref_pts:
                h, b, _ = self.foot_ref_pts[side]
                pt = h if mode == "HEEL_PIVOT" else (b if mode == "TOE_ROLL" else 0.5 * (h + b))
                foot_discs.append(((float(pt[0]), float(pt[1]), self.floor_z + 0.002), 0.065 * scale))

        com_t = self._compute_com_target(self.rpos)
        com_proj = (com_t[0], com_t[1], self.floor_z + 0.003) if getattr(self.props, "fbp_com_balance", True) else None

        drag_lines: List[Tuple[float, float, float]] = []
        drag_target_pts: List[Tuple[float, float, float]] = []
        if self.dragging and drag_targets_vis and self.transform_mode not in ("ROT_VIEW", "ROT_TRACKBALL"):
            for r_vis, loc_off, t_vec in drag_targets_vis:
                if r_vis in self.model.bone_index:
                    ai = self.model.bone_index[r_vis]
                    p0_arr = self.w_pos[ai] + self.w_rot[ai] @ np.asarray(loc_off, dtype=np.float64)
                    p0 = (float(p0_arr[0]), float(p0_arr[1]), float(p0_arr[2]))
                    p1 = (float(t_vec.x), float(t_vec.y), float(t_vec.z))
                    drag_lines.append(p0)
                    drag_lines.append(p1)
                    drag_target_pts.append(p1)

        held_points = []
        held_lines = []
        for role, target in self._targets.positions.items():
            if role not in self.model.bone_index or (self.dragging and role in (self.active_role, self.mirror_active_role)):
                continue
            bi = self.model.bone_index[role]
            actual = self.w_pos[bi] + self.w_rot[bi] @ np.asarray(target.offset)
            held_points.append((target.point, 0.022 * scale))
            if float(np.linalg.norm(actual - target.point)) > 0.002:
                held_lines.extend((tuple(actual), target.point))

        lookat_lines = []
        for role, tp in self._targets.lookat.items():
            if role in self.model.bone_index:
                if self.dragging and role in (self.active_role, self.mirror_active_role):
                    continue
                p0 = self.w_pos[self.model.bone_index[role]]
                lookat_lines.append((float(p0[0]), float(p0[1]), float(p0[2])))
                lookat_lines.append((float(tp[0]), float(tp[1]), float(tp[2])))

        target_hl = self.active_role if self.dragging else (self.hover_role or self.selected_role)
        hl_is_selected = (not self.dragging) and (self.hover_role is None) and (self.selected_role is not None)
        mirror_hl = _mirror_role(target_hl) if self.mirror_x else None
        if mirror_hl and (mirror_hl not in self.model.bone_index or mirror_hl in self.locked_roles):
            mirror_hl = None
        mirror_sel = _mirror_role(self.selected_role) if self.mirror_x else None
        if mirror_sel and (mirror_sel not in self.model.bone_index or mirror_sel in self.locked_roles):
            mirror_sel = None

        if self.dragging and self.active_role:
            hover_label = ROLE_LABELS_ZH.get(self.active_role, self.active_role)
            if self.mirror_x and self.mirror_active_role:
                hover_label += f" ↔ {ROLE_LABELS_ZH.get(self.mirror_active_role, self.mirror_active_role)}"
        elif self.hover_role:
            hover_label = ROLE_LABELS_ZH.get(self.hover_role, self.hover_role)
            if mirror_hl:
                hover_label += f" ↔ {ROLE_LABELS_ZH.get(mirror_hl, mirror_hl)}"
        elif self.selected_role:
            hover_label = f"已选:{ROLE_LABELS_ZH.get(self.selected_role, self.selected_role)}"
            if mirror_sel:
                hover_label += f" ↔ {ROLE_LABELS_ZH.get(mirror_sel, mirror_sel)}"
        elif getattr(self, "all_selected", False):
            hover_label = "已全选全身（Alt+G/R/S 复位默认）"
        else:
            hover_label = "点选或拖动身体部位"

        op_labels = {
            "POS": "移动(G)",
            "SLIDE": "沿骨滑动(GG)",
            "ROT_VIEW": "旋转(R)",
            "ROT_TRACKBALL": "轨迹球旋转(RR)",
            "LOOKAT": "视线注视(L)",
        }
        op_label_zh = op_labels.get(self.transform_mode, "移动(G)") if self.dragging else (
            "已选中，可按 G / GG / R / RR / L" if self.selected_role else "待命（点选或左键直接拖动）"
        )
        axis_label_zh = ""
        if self.dragging and getattr(self, "surface_snap_hit", None):
            axis_label_zh = f"触碰表面:{self.surface_snap_hit}"
        elif self.dragging and self.axis_lock_axis:
            sp_zh = "局部" if self.axis_lock_space == "LOCAL" else "世界"
            kind_zh = "平面" if len(self.axis_lock_axis) == 2 else "轴"
            axis_label_zh = f"锁{sp_zh}{self.axis_lock_axis}{kind_zh}"

        cursor_tag_2d = None
        rot_dial_2d = None
        _, win_reg, rv3d, _, _, _ = self._find_view3d_window(context)
        if win_reg is not None and rv3d is not None:
            if target_hl and target_hl in self.model.bone_index:
                p_hl = Vector(self.w_pos[self.model.bone_index[target_hl]])
                c2d = view3d_utils.location_3d_to_region_2d(win_reg, rv3d, p_hl)
                if c2d is not None:
                    cursor_tag_2d = (float(c2d.x), float(c2d.y))
            if self.dragging and self.transform_mode in ("ROT_VIEW", "ROT_TRACKBALL") and self.rot_pivot_2d is not None:
                m2 = mouse_2d or self._last_mouse_canvas
                rot_dial_2d = [(float(self.rot_pivot_2d.x), float(self.rot_pivot_2d.y)), (float(m2[0]), float(m2[1]))]

        show_hl = (self.ui_mode == "PUPPET" and not self.dragging)
        overlay_gpu.set_overlay_state({
            "mode": self.ui_mode,
            "mirror_x": self.mirror_x,
            "dragging": self.dragging,
            "kb_active": self.dragging and self.transform_trigger == "KEYBOARD",
            "op_label_zh": op_label_zh,
            "axis_label_zh": axis_label_zh,
            "hover_role": self.hover_role,
            "selected_role": self.selected_role,
            "mirror_selected_role": mirror_sel,
            "mirror_hover_role": mirror_hl if (not self.dragging and self.hover_role) else None,
            "hl_is_selected": hl_is_selected,
            "active_role": self.active_role,
            "mirror_active_role": self.mirror_active_role if (self.dragging and self.mirror_x) else None,
            "prior_strength": (
                float(getattr(self.props, "fbp_prior_strength", 0.0))
                if getattr(self.props, "fbp_link_scope", "SMART") != "LOCAL" and npr.prior_status()["available"]
                else 0.0
            ),
            "hover_label": hover_label,
            "cursor_tag_2d": cursor_tag_2d,
            "rot_dial_2d": rot_dial_2d,
            "axis_guides": self._build_axis_guides(),
            "hover_tris": self.picker.triangles_for_role(target_hl) if show_hl else None,
            "mirror_hover_tris": self.picker.triangles_for_role(mirror_hl) if (show_hl and mirror_hl) else None,
            "handles": handles,
            "skeleton_lines": skel_lines,
            "frozen_roles": set(self._targets.fixed),
            "locked_roles": set(self.locked_roles),
            "held_points": held_points,
            "held_lines": held_lines,
            "drag_lines": drag_lines,
            "drag_targets": drag_target_pts,
            "lookat_lines": lookat_lines,
            "foot_discs": foot_discs,
            "com_proj": com_proj,
            "show_capsules": bool(getattr(self.props, "fbp_show_capsules", False)),
            "capsules": sc.world_capsules_for_overlay(self.capsules, self.w_pos, self.w_quat),
            "last_ms": self.last_ms,
        })

    def modal(self, context, event):
        if self.rig is None or self.rig.name not in bpy.data.objects:
            self._finish_session(context)
            return {"FINISHED"}
        frame_changed = self._sync_frame(context)
        if _REQUEST_STOP:
            if self.dragging:
                self._cancel_transform(context, redraw=False)
            self._finish_session(context)
            return {"FINISHED"}
        if frame_changed:
            self._push_overlay(context)

        # Frame-rate coalesced drag tick
        if event.type == "TIMER":
            if self.dragging and self._pending_mouse is not None:
                _area, win_reg, rv3d, _, _, _ = self._find_view3d_window(context)
                if win_reg is not None and rv3d is not None:
                    pm_t = self._pending_mouse
                    self._pending_mouse = None
                    plx, ply, pshift = pm_t[0], pm_t[1], pm_t[2]
                    pctrl = pm_t[3] if len(pm_t) >= 4 else False
                    self._solve_drag_at_mouse(context, win_reg, rv3d, plx, ply, pshift, pctrl)
            return {"PASS_THROUGH"}

        ui_changed = self._sync_live_props()

        # Always pass viewport navigation through to Blender
        if event.type in {"MIDDLEMOUSE", "WHEELUPMOUSE", "WHEELDOWNMOUSE", "TRACKPADPAN", "TRACKPADZOOM"}:
            return {"PASS_THROUGH"}

        _area, win_reg, rv3d, in_canvas, lx, ly = self._find_view3d_window(context, event)
        if in_canvas or self.dragging:
            self._last_mouse_canvas = (lx, ly)

        # In-session Ctrl+Z undo (when not mid-transform)
        if event.type == "Z" and event.value == "PRESS" and event.ctrl and not event.shift and not self.dragging:
            self._undo_stroke()
            self._push_overlay(context)
            return {"RUNNING_MODAL"}

        # ESC / Right-click: cancel active transform OR exit session when idle
        if event.type in {"ESC", "RIGHTMOUSE"} and event.value == "PRESS":
            if self.dragging:
                self._cancel_transform(context)
                return {"RUNNING_MODAL"}
            if event.type == "RIGHTMOUSE" and not in_canvas:
                return {"PASS_THROUGH"}
            self._finish_session(context)
            return {"FINISHED"}

        # Enter / Space confirms active keyboard transform (G / GG / R / RR / L)
        if self.dragging and self.transform_trigger == "KEYBOARD" and event.value == "PRESS":
            if event.type in {"RET", "NUMPAD_ENTER", "SPACE"}:
                self._confirm_transform(context, win_reg, rv3d)
                return {"RUNNING_MODAL"}

        # Pass ALL events through when idle and cursor is over sidebar / header / toolbar / outside canvas
        if not self.dragging and not in_canvas:
            if self.hover_role is not None or ui_changed:
                self.hover_role = None
                self._push_overlay(context)
            return {"PASS_THROUGH"}

        if ui_changed and not self.dragging:
            self._push_overlay(context)

        # Keyboard shortcuts inside 3D canvas (or during active transform)
        if event.value == "PRESS":
            if event.type == "Z" and event.shift and not event.ctrl and not event.alt and not self.dragging:
                role = self.selected_role or self.hover_role
                release_roles = set(self._targets.positions) | set(self._targets.lookat)
                if not self.all_selected:
                    mirror = _mirror_role(role) if self.mirror_x else None
                    release_roles.intersection_update((role, mirror))
                if release_roles:
                    self._remember_undo(self._capture_undo())
                    for released in release_roles:
                        self._targets.positions.pop(released, None)
                        self._targets.lookat.pop(released, None)
                    self._persist_targets()
                    self._push_overlay(context)
                    self.report({"INFO"}, "已解除选中的位置和视线约束")
                return {"RUNNING_MODAL"}

            # A / Alt+A: Select All / Deselect All (so A + Alt+G / Alt+R / Alt+S works natively inside session!)
            if event.type == "A" and not self.dragging:
                if event.alt:
                    self._select_role(None)
                    self.all_selected = False
                    self._push_overlay(context)
                else:
                    self.all_selected = True
                    self.selected_role = None
                    try:
                        for pb in self.rig.pose.bones:
                            pb.select = (pb.name in self.all_bones) or (not pb.bone.hide and any(c.is_visible for c in pb.bone.collections))
                    except Exception:
                        pass
                    self._push_overlay(context)
                    self.report({"INFO"}, "已全选全身部位（可按 Alt+G / Alt+R / Alt+S 还原默认姿态）")
                return {"RUNNING_MODAL"}

            # Alt+S: Reset scale cleanly
            if event.type == "S" and event.alt and not self.dragging:
                self._reset_selected_transform(context, "SCALE")
                return {"RUNNING_MODAL"}

            # G -> Start Move; GG -> Slide along bone axis; GGG -> back to Move!
            if event.type == "G":
                if event.alt and not self.dragging:
                    self._reset_selected_transform(context, "LOC")
                    return {"RUNNING_MODAL"}
                if win_reg is not None and rv3d is not None:
                    if self.dragging:
                        next_m = "SLIDE" if self.transform_mode == "POS" else "POS"
                        self._switch_transform_mode_in_flight(context, win_reg, rv3d, next_m, lx, ly)
                    else:
                        tgt = self.selected_role or self.hover_role
                        if tgt:
                            self._begin_transform(context, win_reg, rv3d, tgt, "POS", "KEYBOARD", lx, ly)
                        else:
                            self.report({"INFO"}, "请先点击或悬停在一个身体部位上再按 G 移动")
                return {"RUNNING_MODAL"}

            # R -> Start Screen-Plane Rotate; RR -> Trackball Rotate; RRR -> back to Screen-Plane!
            if event.type == "R":
                if event.alt and not self.dragging:
                    self._reset_selected_transform(context, "ROT")
                    return {"RUNNING_MODAL"}
                if win_reg is not None and rv3d is not None:
                    if self.dragging:
                        next_m = "ROT_TRACKBALL" if self.transform_mode == "ROT_VIEW" else "ROT_VIEW"
                        self._switch_transform_mode_in_flight(context, win_reg, rv3d, next_m, lx, ly)
                    else:
                        tgt = self.selected_role or self.hover_role
                        if tgt:
                            self._begin_transform(context, win_reg, rv3d, tgt, "ROT_VIEW", "KEYBOARD", lx, ly)
                        else:
                            self.report({"INFO"}, "请先点击或悬停在一个身体部位上再按 R 旋转")
                return {"RUNNING_MODAL"}

            # L -> Start Look-At aim transform
            if event.type == "L":
                if win_reg is not None and rv3d is not None:
                    if self.dragging:
                        self._switch_transform_mode_in_flight(context, win_reg, rv3d, "LOOKAT", lx, ly)
                    else:
                        tgt = self.selected_role or self.hover_role
                        if tgt:
                            self._begin_transform(context, win_reg, rv3d, tgt, "LOOKAT", "KEYBOARD", lx, ly)
                        else:
                            self.report({"INFO"}, "请先点击或悬停在一个身体部位上再按 L 调整视线")
                return {"RUNNING_MODAL"}

            # Alt+X -> Toggle Blender native Pose Mode X-Mirror (rig.pose.use_mirror_x)
            if event.type == "X" and event.alt and not self.dragging:
                if self.rig.pose is not None:
                    self.rig.pose.use_mirror_x = not self.rig.pose.use_mirror_x
                    self.mirror_x = bool(self.rig.pose.use_mirror_x)
                    self._push_overlay(context)
                    _tag_redraw_all_view3d_regions()
                    self.report({"INFO"}, f"X轴对称摆姿：{'已开启' if self.mirror_x else '已关闭'}")
                return {"RUNNING_MODAL"}

            # X / Y / Z (respects Blender's Global vs Local Transform Orientation!) & Shift+X/Y/Z (Plane lock)
            if event.type in {"X", "Y", "Z"} and self.dragging:
                prev_plane_mode = len(self.axis_lock_axis) == 2
                pref_sp = self._preferred_transform_space(context)
                self._cycle_axis_lock(event.type, bool(event.shift), preferred_space=pref_sp)
                new_plane_mode = len(self.axis_lock_axis) == 2
                if win_reg is not None and rv3d is not None:
                    if prev_plane_mode != new_plane_mode or new_plane_mode:
                        h_now = self._ray_plane_hit(win_reg, rv3d, lx, ly)
                        if h_now is not None:
                            self.drag_prev_hit = h_now.copy()
                    self._solve_drag_at_mouse(context, win_reg, rv3d, lx, ly, False)
                else:
                    self._push_overlay(context)
                return {"RUNNING_MODAL"}

            if event.type == "M" and not self.dragging:
                self.ui_mode = "HANDLES" if self.ui_mode == "PUPPET" else "PUPPET"
                self.props.fbp_interaction_mode = self.ui_mode
                if self.ui_mode == "PUPPET" and self._picker_dirty:
                    self.picker.refresh()
                    self._picker_dirty = False
                self._push_overlay(context)
                return {"RUNNING_MODAL"}

            if event.type == "F" and not self.dragging:
                tgt = self.selected_role or self.hover_role
                if tgt:
                    self._remember_undo(self._capture_undo())
                    targets = [tgt]
                    m_tgt = _mirror_role(tgt) if self.mirror_x else None
                    if m_tgt and m_tgt in self.model.bone_index:
                        targets.append(m_tgt)
                    if event.shift:
                        turn_on = tgt not in self.locked_roles
                        for r_t in targets:
                            if turn_on:
                                self.locked_roles.add(r_t)
                            else:
                                self.locked_roles.discard(r_t)
                    else:
                        turn_on = tgt not in self._targets.fixed
                        for r_t in targets:
                            if turn_on:
                                self._targets.fixed[r_t] = tuple(self.w_pos[self.model.bone_index[r_t]])
                            else:
                                self._targets.fixed.pop(r_t, None)
                        self._persist_targets()
                    self._push_overlay(context)
                return {"RUNNING_MODAL"}

            if event.type == "C" and not self.dragging:
                if self._targets.positions or self._targets.lookat or self._targets.fixed:
                    self._remember_undo(self._capture_undo())
                    self._targets = _FrameTargets({}, {}, {})
                    self._persist_targets()
                    self._push_overlay(context)
                    self.report({"INFO"}, "已清空本帧的位置、冻结和视线约束")
                return {"RUNNING_MODAL"}

            if event.type in {"RET", "NUMPAD_ENTER"} and event.shift and not self.dragging:
                self._start_fresh()
                self._push_overlay(context)
                return {"RUNNING_MODAL"}

            if event.type == "K" and not self.dragging:
                self._commit_keys(context)
                return {"RUNNING_MODAL"}

        if win_reg is None or rv3d is None:
            return {"PASS_THROUGH"}

        # Left-mouse press: confirm active keyboard transform OR select/start mouse drag
        if event.type == "LEFTMOUSE" and event.value == "PRESS":
            if self.dragging and self.transform_trigger == "KEYBOARD":
                self._confirm_transform(context, win_reg, rv3d)
                return {"RUNNING_MODAL"}
            role, hit_pt = self._pick_at_canvas(win_reg, rv3d, lx, ly)
            self.hover_role = role
            if role and role not in self.locked_roles and role in self.model.bone_index:
                self._begin_transform(context, win_reg, rv3d, role, "POS", "MOUSE", lx, ly, hit_pt=hit_pt)
                return {"RUNNING_MODAL"}
            # Clicked empty viewport canvas -> clear selection
            if self.selected_role is not None:
                self._select_role(None)
                self._push_overlay(context)
            return {"PASS_THROUGH"}

        # Left-mouse release: confirms direct MOUSE drag (if < 3px click, stays cleanly selected for G/R/L!)
        if event.type == "LEFTMOUSE" and event.value == "RELEASE" and self.dragging and self.transform_trigger == "MOUSE":
            self._confirm_transform(context, win_reg, rv3d)
            return {"RUNNING_MODAL"}

        # Mouse move: 60Hz coalesced transform solve OR hover highlight
        if event.type == "MOUSEMOVE":
            if self.dragging and self.active_role:
                if self.transform_trigger == "MOUSE" and not self._stroke_moved:
                    if math.hypot(lx - self.drag_start_mouse[0], ly - self.drag_start_mouse[1]) < 3.0:
                        return {"RUNNING_MODAL"}
                    self._stroke_moved = True
                now = time.perf_counter()
                if now - self._last_solve_t >= 0.015:
                    self._pending_mouse = None
                    self._solve_drag_at_mouse(context, win_reg, rv3d, lx, ly, bool(event.shift), bool(event.ctrl))
                else:
                    self._pending_mouse = (lx, ly, bool(event.shift), bool(event.ctrl))
                return {"RUNNING_MODAL"}
            else:
                role, _ = self._pick_at_canvas(win_reg, rv3d, lx, ly)
                if role != self.hover_role:
                    self.hover_role = role
                    self._push_overlay(context)
                return {"PASS_THROUGH"}

        return {"PASS_THROUGH"}

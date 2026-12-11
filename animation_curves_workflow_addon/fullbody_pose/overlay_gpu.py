# SPDX-License-Identifier: GPL-3.0-or-later
"""Zero-outliner-object Blender 5.3 GPU overlay for Puppet Mode & Handles Mode.

Renders:
  - Cached GPU batches for Puppet Mode hover highlight (primary + X-mirrored twin)
  - Camera-facing filled translucent joint discs + crisp rings (hover, selected, active,
    X-mirrored twin, frozen/pinned, locked)
  - Colored 3D axis guide lines for X/Y/Z, XX/YY/ZZ local locks, and GG bone-slide axis
  - 2D radial rotation tether line during Blender-style R / RR keyboard rotation
  - Foot contact floor discs, CoM projection cross, optional self-collision capsule wireframe,
    floating joint tag, and bottom-left status HUD strip
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import bpy
import numpy as np

_VIEW_HANDLE = None
_PIXEL_HANDLE = None
_ACTIVE_STATE: Optional[Dict[str, Any]] = None
_STATE_REV: int = 0

_HL_CACHE_KEY: Tuple[int, int] = (-1, -1)
_HL_BATCH = None
_MIRROR_HL_BATCH = None
_STATIC_CACHE_REV: int = -1
_STATIC_BATCHES: Dict[str, Any] = {}
_BILLBOARD_CACHE_KEY: Tuple[Any, ...] = ()
_BILLBOARD_BATCHES: Dict[str, Any] = {}


def set_overlay_state(state: Optional[Dict[str, Any]]) -> None:
    global _ACTIVE_STATE, _STATE_REV
    _ACTIVE_STATE = state
    _STATE_REV += 1
    if state is not None:
        ensure_handlers()
    else:
        remove_handlers()
        _clear_batch_caches()
    _tag_redraw_view3d()


def _clear_batch_caches() -> None:
    global _HL_CACHE_KEY, _HL_BATCH, _MIRROR_HL_BATCH, _STATIC_CACHE_REV, _STATIC_BATCHES
    global _BILLBOARD_CACHE_KEY, _BILLBOARD_BATCHES
    _HL_CACHE_KEY = (-1, -1)
    _HL_BATCH = None
    _MIRROR_HL_BATCH = None
    _STATIC_CACHE_REV = -1
    _STATIC_BATCHES.clear()
    _BILLBOARD_CACHE_KEY = ()
    _BILLBOARD_BATCHES.clear()


def _tag_redraw_view3d() -> None:
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for win in wm.windows:
        if win.screen is None:
            continue
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def ensure_handlers() -> None:
    global _VIEW_HANDLE, _PIXEL_HANDLE
    if _VIEW_HANDLE is None:
        _VIEW_HANDLE = bpy.types.SpaceView3D.draw_handler_add(_draw_3d, (), "WINDOW", "POST_VIEW")
    if _PIXEL_HANDLE is None:
        _PIXEL_HANDLE = bpy.types.SpaceView3D.draw_handler_add(_draw_2d_hud, (), "WINDOW", "POST_PIXEL")


def remove_handlers() -> None:
    global _VIEW_HANDLE, _PIXEL_HANDLE
    if _VIEW_HANDLE is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_VIEW_HANDLE, "WINDOW")
        except Exception:
            pass
        _VIEW_HANDLE = None
    if _PIXEL_HANDLE is not None:
        try:
            bpy.types.SpaceView3D.draw_handler_remove(_PIXEL_HANDLE, "WINDOW")
        except Exception:
            pass
        _PIXEL_HANDLE = None


def _circle_lines(
    center: Sequence[float], u: np.ndarray, v: np.ndarray, radius: float, segs: int = 18
) -> List[Tuple[float, float, float]]:
    c = np.asarray(center, dtype=np.float64)
    pts = [
        tuple(float(k) for k in (c + (math.cos(2.0 * math.pi * i / segs) * u + math.sin(2.0 * math.pi * i / segs) * v) * radius))
        for i in range(segs)
    ]
    out: List[Tuple[float, float, float]] = []
    for i in range(segs):
        out.append(pts[i])
        out.append(pts[(i + 1) % segs])
    return out


def _disc_tris(
    center: Sequence[float], u: np.ndarray, v: np.ndarray, radius: float, segs: int = 16
) -> List[Tuple[float, float, float]]:
    c = np.asarray(center, dtype=np.float64)
    ct = (float(c[0]), float(c[1]), float(c[2]))
    pts = [
        tuple(float(k) for k in (c + (math.cos(2.0 * math.pi * i / segs) * u + math.sin(2.0 * math.pi * i / segs) * v) * radius))
        for i in range(segs)
    ]
    out: List[Tuple[float, float, float]] = []
    for i in range(segs):
        out.append(ct)
        out.append(pts[i])
        out.append(pts[(i + 1) % segs])
    return out


def _capsule_wire(a: Sequence[float], b: Sequence[float], radius: float) -> List[Tuple[float, float, float]]:
    va = np.asarray(a, dtype=np.float64)
    vb = np.asarray(b, dtype=np.float64)
    ab = vb - va
    n = float(np.linalg.norm(ab))
    if n < 1e-5:
        ex, ey = np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0])
        return _circle_lines(a, ex, ey, radius, 12)
    z = ab / n
    ref = np.array([1.0, 0.0, 0.0]) if abs(z[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
    u = np.cross(z, ref)
    u /= max(float(np.linalg.norm(u)), 1e-8)
    v = np.cross(z, u)
    lines = _circle_lines(va, u, v, radius, 12) + _circle_lines(vb, u, v, radius, 12)
    for d in (u, -u, v, -v):
        pa = va + d * radius
        pb = vb + d * radius
        lines.append((float(pa[0]), float(pa[1]), float(pa[2])))
        lines.append((float(pb[0]), float(pb[1]), float(pb[2])))
    return lines


def _build_batch(shader, prim: str, verts):
    if verts is None or len(verts) == 0:
        return None
    from gpu_extras.batch import batch_for_shader
    return batch_for_shader(shader, prim, {"pos": verts})


def _draw_batch(shader, batch, color: Tuple[float, float, float, float], width: Optional[float] = None) -> None:
    if batch is None:
        return
    import gpu
    if width is not None:
        gpu.state.line_width_set(width)
    shader.bind()
    shader.uniform_float("color", color)
    batch.draw(shader)


def _view_basis_axes() -> Tuple[np.ndarray, np.ndarray, Tuple[int, ...]]:
    rv3d = getattr(bpy.context, "region_data", None)
    if rv3d is not None:
        from mathutils import Vector
        vr = rv3d.view_rotation
        u = np.asarray(vr @ Vector((1.0, 0.0, 0.0)), dtype=np.float64)
        v = np.asarray(vr @ Vector((0.0, 1.0, 0.0)), dtype=np.float64)
        sig = (
            int(round(u[0] * 100)), int(round(u[1] * 100)), int(round(u[2] * 100)),
            int(round(v[0] * 100)), int(round(v[1] * 100)), int(round(v[2] * 100)),
        )
        return u, v, sig
    return np.array([1.0, 0.0, 0.0]), np.array([0.0, 0.0, 1.0]), (100, 0, 0, 0, 0, 100)


def _draw_3d() -> None:
    global _HL_CACHE_KEY, _HL_BATCH, _MIRROR_HL_BATCH, _STATIC_CACHE_REV, _STATIC_BATCHES
    global _BILLBOARD_CACHE_KEY, _BILLBOARD_BATCHES
    st = _ACTIVE_STATE
    if not st:
        return
    import gpu

    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("LESS_EQUAL")

    try:
        # 1. Cached Puppet Mode semi-transparent region highlight (only when NOT mid-transform)
        if st.get("mode") == "PUPPET" and not st.get("dragging"):
            hl_tris = st.get("hover_tris")
            m_hl_tris = st.get("mirror_hover_tris")
            hl_key = (id(hl_tris), id(m_hl_tris))
            if hl_key != _HL_CACHE_KEY:
                _HL_BATCH = _build_batch(shader, "TRIS", hl_tris)
                _MIRROR_HL_BATCH = _build_batch(shader, "TRIS", m_hl_tris)
                _HL_CACHE_KEY = hl_key
            if _HL_BATCH is not None or _MIRROR_HL_BATCH is not None:
                gpu.state.depth_mask_set(False)
                col_hl = (1.0, 0.72, 0.18, 0.28) if st.get("hl_is_selected") else (0.24, 0.76, 1.0, 0.24)
                _draw_batch(shader, _HL_BATCH, col_hl)
                _draw_batch(shader, _MIRROR_HL_BATCH, (0.64, 0.54, 1.0, 0.20))
                gpu.state.depth_mask_set(True)

        # 2. Static world-space geometry cached per state revision
        if _STATIC_CACHE_REV != _STATE_REV:
            _STATIC_BATCHES.clear()
            if st.get("mode") == "HANDLES":
                _STATIC_BATCHES["skel"] = _build_batch(shader, "LINES", st.get("skeleton_lines"))
            _STATIC_BATCHES["drag_lines"] = _build_batch(shader, "LINES", st.get("drag_lines"))
            _STATIC_BATCHES["held_lines"] = _build_batch(shader, "LINES", st.get("held_lines"))
            _STATIC_BATCHES["lookat"] = _build_batch(shader, "LINES", st.get("lookat_lines"))

            # Colored 3D axis guide lines (list of (color_rgba, [(x,y,z), (x,y,z)]))
            guide_batches = []
            for col_g, pts_g in st.get("axis_guides", []):
                b_g = _build_batch(shader, "LINES", pts_g)
                if b_g is not None:
                    guide_batches.append((col_g, b_g))
            _STATIC_BATCHES["axis_guides"] = guide_batches

            ex = np.array([1.0, 0.0, 0.0])
            ey = np.array([0.0, 1.0, 0.0])
            disc_verts: List[Tuple[float, float, float]] = []
            for pt, rad in st.get("foot_discs", []):
                disc_verts.extend(_circle_lines(pt, ex, ey, rad, 20))
            _STATIC_BATCHES["foot_discs"] = _build_batch(shader, "LINES", disc_verts)

            com_proj = st.get("com_proj")
            if com_proj is not None:
                cx, cy, cz = com_proj
                s = 0.055
                com_lines = [
                    (cx - s, cy, cz), (cx + s, cy, cz),
                    (cx, cy - s, cz), (cx, cy + s, cz),
                ] + _circle_lines(com_proj, ex, ey, s * 0.7, 14)
                _STATIC_BATCHES["com"] = _build_batch(shader, "LINES", com_lines)

            if st.get("show_capsules"):
                cap_lines: List[Tuple[float, float, float]] = []
                for a, b, r in st.get("capsules", []):
                    cap_lines.extend(_capsule_wire(a, b, r))
                _STATIC_BATCHES["caps"] = _build_batch(shader, "LINES", cap_lines)
            _STATIC_CACHE_REV = _STATE_REV

        # 3. Camera-facing billboard joint handles
        gpu.state.depth_test_set("NONE")
        cam_u, cam_v, cam_sig = _view_basis_axes()
        bb_key = (_STATE_REV, cam_sig)
        if bb_key != _BILLBOARD_CACHE_KEY:
            _BILLBOARD_BATCHES.clear()
            handles = st.get("handles", [])
            hover_role = st.get("hover_role")
            selected_role = st.get("selected_role")
            mirror_selected = st.get("mirror_selected_role")
            mirror_hover = st.get("mirror_hover_role")
            active_role = st.get("active_role")
            mirror_active = st.get("mirror_active_role")
            frozen_roles = st.get("frozen_roles", set())
            locked_roles = st.get("locked_roles", set())
            show_all = (st.get("mode") == "HANDLES")

            normal_t: List[Tuple[float, float, float]] = []
            normal_l: List[Tuple[float, float, float]] = []
            sel_t: List[Tuple[float, float, float]] = []
            sel_l: List[Tuple[float, float, float]] = []
            active_t: List[Tuple[float, float, float]] = []
            active_l: List[Tuple[float, float, float]] = []
            mirror_t: List[Tuple[float, float, float]] = []
            mirror_l: List[Tuple[float, float, float]] = []
            frozen_t: List[Tuple[float, float, float]] = []
            frozen_l: List[Tuple[float, float, float]] = []
            locked_l: List[Tuple[float, float, float]] = []

            for role, pos, rad in handles:
                if role in locked_roles:
                    locked_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 0.85, 14))
                elif role == active_role:
                    active_t.extend(_disc_tris(pos, cam_u, cam_v, rad * 1.15, 18))
                    active_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 1.38, 18))
                elif role == mirror_active:
                    mirror_t.extend(_disc_tris(pos, cam_u, cam_v, rad * 1.05, 16))
                    mirror_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 1.30, 18))
                elif role == selected_role:
                    sel_t.extend(_disc_tris(pos, cam_u, cam_v, rad * 1.12, 18))
                    sel_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 1.38, 20))
                elif role == mirror_selected:
                    mirror_t.extend(_disc_tris(pos, cam_u, cam_v, rad * 0.98, 16))
                    mirror_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 1.24, 18))
                elif role in frozen_roles:
                    frozen_t.extend(_disc_tris(pos, cam_u, cam_v, rad * 0.95, 16))
                    frozen_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 1.18, 16))
                elif role == hover_role:
                    active_t.extend(_disc_tris(pos, cam_u, cam_v, rad * 1.00, 16))
                    active_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 1.25, 18))
                elif role == mirror_hover:
                    mirror_t.extend(_disc_tris(pos, cam_u, cam_v, rad * 0.90, 14))
                    mirror_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 1.15, 16))
                elif show_all:
                    normal_t.extend(_disc_tris(pos, cam_u, cam_v, rad * 0.78, 14))
                    normal_l.extend(_circle_lines(pos, cam_u, cam_v, rad * 0.88, 14))

            drag_dots: List[Tuple[float, float, float]] = []
            for pt in st.get("drag_targets", []):
                drag_dots.extend(_disc_tris(pt, cam_u, cam_v, 0.018, 12))
            held_dots = []
            held_rings = []
            for point, radius in st.get("held_points", []):
                held_dots.extend(_disc_tris(point, cam_u, cam_v, radius * 0.52, 14))
                held_rings.extend(_circle_lines(point, cam_u, cam_v, radius, 16))

            _BILLBOARD_BATCHES["nt"] = _build_batch(shader, "TRIS", normal_t)
            _BILLBOARD_BATCHES["nl"] = _build_batch(shader, "LINES", normal_l)
            _BILLBOARD_BATCHES["ft"] = _build_batch(shader, "TRIS", frozen_t)
            _BILLBOARD_BATCHES["fl"] = _build_batch(shader, "LINES", frozen_l)
            _BILLBOARD_BATCHES["ll"] = _build_batch(shader, "LINES", locked_l)
            _BILLBOARD_BATCHES["st"] = _build_batch(shader, "TRIS", sel_t)
            _BILLBOARD_BATCHES["sl"] = _build_batch(shader, "LINES", sel_l)
            _BILLBOARD_BATCHES["mt"] = _build_batch(shader, "TRIS", mirror_t)
            _BILLBOARD_BATCHES["ml"] = _build_batch(shader, "LINES", mirror_l)
            _BILLBOARD_BATCHES["at"] = _build_batch(shader, "TRIS", active_t)
            _BILLBOARD_BATCHES["al"] = _build_batch(shader, "LINES", active_l)
            _BILLBOARD_BATCHES["dd"] = _build_batch(shader, "TRIS", drag_dots)
            _BILLBOARD_BATCHES["held_dots"] = _build_batch(shader, "TRIS", held_dots)
            _BILLBOARD_BATCHES["held_rings"] = _build_batch(shader, "LINES", held_rings)
            _BILLBOARD_CACHE_KEY = bb_key

        _draw_batch(shader, _STATIC_BATCHES.get("skel"), (0.45, 0.78, 1.0, 0.42), width=1.6)
        for col_g, b_g in _STATIC_BATCHES.get("axis_guides", ()):
            _draw_batch(shader, b_g, col_g, width=2.0)
        _draw_batch(shader, _BILLBOARD_BATCHES.get("nt"), (0.20, 0.62, 0.96, 0.42))
        _draw_batch(shader, _BILLBOARD_BATCHES.get("nl"), (0.65, 0.90, 1.0, 0.90), width=1.8)
        _draw_batch(shader, _BILLBOARD_BATCHES.get("ft"), (0.96, 0.28, 0.24, 0.48))
        _draw_batch(shader, _BILLBOARD_BATCHES.get("fl"), (1.0, 0.45, 0.35, 0.98), width=2.4)
        _draw_batch(shader, _BILLBOARD_BATCHES.get("ll"), (0.55, 0.55, 0.60, 0.65), width=1.5)
        _draw_batch(shader, _BILLBOARD_BATCHES.get("mt"), (0.62, 0.50, 1.0, 0.46))
        _draw_batch(shader, _BILLBOARD_BATCHES.get("ml"), (0.82, 0.74, 1.0, 0.98), width=2.4)
        _draw_batch(shader, _BILLBOARD_BATCHES.get("st"), (1.0, 0.72, 0.16, 0.54))
        _draw_batch(shader, _BILLBOARD_BATCHES.get("sl"), (1.0, 0.88, 0.36, 1.0), width=2.8)
        _draw_batch(shader, _BILLBOARD_BATCHES.get("at"), (0.15, 0.96, 0.62, 0.54))
        _draw_batch(shader, _BILLBOARD_BATCHES.get("al"), (0.45, 1.0, 0.78, 1.0), width=2.6)
        _draw_batch(shader, _STATIC_BATCHES.get("drag_lines"), (0.25, 1.0, 0.65, 0.95), width=2.4)
        _draw_batch(shader, _BILLBOARD_BATCHES.get("dd"), (1.0, 0.92, 0.25, 0.95))
        _draw_batch(shader, _STATIC_BATCHES.get("held_lines"), (0.34, 0.65, 1.0, 0.75), width=1.5)
        _draw_batch(shader, _BILLBOARD_BATCHES.get("held_dots"), (0.18, 0.52, 1.0, 1.0))
        _draw_batch(shader, _BILLBOARD_BATCHES.get("held_rings"), (0.48, 0.80, 1.0, 1.0), width=2.4)
        _draw_batch(shader, _STATIC_BATCHES.get("lookat"), (0.98, 0.62, 0.15, 0.90), width=2.0)
        _draw_batch(shader, _STATIC_BATCHES.get("foot_discs"), (0.20, 0.92, 0.52, 0.88), width=2.2)
        _draw_batch(shader, _STATIC_BATCHES.get("com"), (1.0, 0.88, 0.20, 0.95), width=2.2)

        if st.get("show_capsules") and _STATIC_BATCHES.get("caps") is not None:
            gpu.state.depth_test_set("LESS_EQUAL")
            _draw_batch(shader, _STATIC_BATCHES.get("caps"), (0.72, 0.48, 1.0, 0.38), width=1.2)
    finally:
        gpu.state.depth_test_set("NONE")
        gpu.state.blend_set("NONE")
        gpu.state.line_width_set(1.0)


def _draw_2d_hud() -> None:
    st = _ACTIVE_STATE
    if not st:
        return
    try:
        import blf
        import gpu
        from gpu_extras.batch import batch_for_shader
    except Exception:
        return

    region = getattr(bpy.context, "region", None)
    reg_w = region.width if region is not None else 960

    mode_zh = "人偶模式" if st.get("mode") == "PUPPET" else "控制柄模式"
    op_zh = st.get("op_label_zh") or "待命（点选或左键直接拖动）"
    axis_zh = st.get("axis_label_zh", "")
    axis_txt = f" | {axis_zh}" if axis_zh else ""
    sym_txt = " | X轴对称:开" if st.get("mirror_x") else ""
    prior_s = float(st.get("prior_strength", 0.0) or 0.0)
    prior_txt = f" | 位置先验 {int(round(prior_s * 100))}%" if prior_s > 1e-3 else ""
    hover_label = st.get("hover_label", "点选或拖动身体部位")
    fps_txt = f"{st.get('last_ms', 0.0):.1f}ms"
    line1 = f"全身联动摆姿 · {mode_zh} · {op_zh}{axis_txt}{sym_txt}{prior_txt}  [{hover_label}]  ({fps_txt})"
    if st.get("dragging") and st.get("kb_active"):
        line2 = "移动鼠标变换 | 再按G沿骨滑动 / 再按R轨迹球 | X/Y/Z世界轴 XX/YY/ZZ局部轴 Shift+轴锁面 | 左键/回车确认 | 右键/Esc取消"
    else:
        line2 = "左键拖动 · G 移动 · R 旋转 · L 视线 · Shift+Z 解除蓝点 · F 冻结 · C 清约束 · Ctrl+Z 撤销 · Esc 退出"

    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    gpu.state.blend_set("ALPHA")

    # 2D Blender-style radial tether line during R / RR rotation
    rot_line = st.get("rot_dial_2d")
    if rot_line is not None:
        gpu.state.line_width_set(1.5)
        rbatch = batch_for_shader(shader, "LINES", {"pos": rot_line})
        shader.bind()
        shader.uniform_float("color", (0.95, 0.95, 0.98, 0.72))
        rbatch.draw(shader)
        gpu.state.line_width_set(1.0)

    x0, y0 = 18, 18
    w = min(max(580, reg_w - 36), 920)
    h = 48
    verts = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0), (x0 + w, y0 + h), (x0, y0 + h)]
    batch = batch_for_shader(shader, "TRIS", {"pos": verts})
    shader.bind()
    shader.uniform_float("color", (0.07, 0.09, 0.12, 0.82))
    batch.draw(shader)

    tag_2d = st.get("cursor_tag_2d")
    if tag_2d is not None and hover_label:
        tx, ty = float(tag_2d[0]) + 14.0, float(tag_2d[1]) + 12.0
        tw, th = max(84.0, len(hover_label) * 14.0 + 18.0), 22.0
        tverts = [(tx, ty), (tx + tw, ty), (tx + tw, ty + th), (tx, ty), (tx + tw, ty + th), (tx, ty + th)]
        tbatch = batch_for_shader(shader, "TRIS", {"pos": tverts})
        shader.bind()
        if st.get("dragging"):
            tcol = (0.05, 0.16, 0.12, 0.88)
        elif st.get("hl_is_selected"):
            tcol = (0.20, 0.14, 0.04, 0.88)
        else:
            tcol = (0.08, 0.12, 0.18, 0.82)
        shader.uniform_float("color", tcol)
        tbatch.draw(shader)
    gpu.state.blend_set("NONE")

    font_id = 0
    blf.size(font_id, 13)
    blf.color(font_id, 0.94, 0.97, 1.0, 1.0)
    blf.position(font_id, x0 + 12, y0 + 27, 0)
    blf.draw(font_id, line1)
    blf.size(font_id, 11)
    blf.color(font_id, 0.74, 0.82, 0.90, 0.95)
    blf.position(font_id, x0 + 12, y0 + 9, 0)
    blf.draw(font_id, line2)

    if tag_2d is not None and hover_label:
        blf.size(font_id, 12)
        if st.get("dragging"):
            blf.color(font_id, 0.45, 1.0, 0.78, 1.0)
        elif st.get("hl_is_selected"):
            blf.color(font_id, 1.0, 0.86, 0.35, 1.0)
        else:
            blf.color(font_id, 0.90, 0.96, 1.0, 1.0)
        blf.position(font_id, float(tag_2d[0]) + 22.0, float(tag_2d[1]) + 17.0, 0)
        blf.draw(font_id, hover_label)

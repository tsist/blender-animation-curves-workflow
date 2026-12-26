"""Read-only lightweight C94 balance sidebar helper (S08).

No mandatory display dependencies, zero synchronous full-range recomputation in
draw/depsgraph callbacks, explicit stale indicator on target animation/pose/surface
edits (never on camera/light moves), strict rig isolation, and cached
previous/next issue-frame navigation.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import bpy
from bpy.app.handlers import persistent

_REGISTERED_CLASSES = []
_snapshot = {}
_cache = {}  # {scene_ptr, rig_name, frames, sorted_frames, issue_frames, source_path}
_tracked = {'objs': set(), 'actions': set(), 'rig_data': None, 'pose_sig': None, 'rig_name': ''}


def _pose_signature(rig):
    if rig is None or rig.type != 'ARMATURE' or rig.pose is None:
        return None
    mw = tuple(round(float(x), 6) for row in rig.matrix_world for x in row)
    bones = []
    for pb in rig.pose.bones:
        loc = pb.location
        if pb.rotation_mode == 'QUATERNION':
            rq = pb.rotation_quaternion
            rot = (round(float(rq.w), 5), round(float(rq.x), 5), round(float(rq.y), 5), round(float(rq.z), 5))
        else:
            re_ = pb.rotation_euler
            rot = (round(float(re_.x), 5), round(float(re_.y), 5), round(float(re_.z), 5))
        bones.append((pb.name, round(float(loc.x), 5), round(float(loc.y), 5), round(float(loc.z), 5), rot))
    return (mw, tuple(bones))
_handle = None
_style = SimpleNamespace(
    enabled=True, project=True, polygon=True, labels=True, trend=True,
    card=True, map=False, compare=False, size=1.0,
)
_feet = {"L": "左脚", "R": "右脚", "LR": "双脚"}


def _active_rig_name(context) -> str:
    obj = getattr(context, 'active_object', None)
    return obj.name if (obj is not None and obj.type == 'ARMATURE') else ''


def _key(context):
    scene = context.scene
    rig_name = _active_rig_name(context)
    return (scene.as_pointer(), context.view_layer.as_pointer(), rig_name,
            scene.frame_current_final, scene.unit_settings.scale_length,
            scene.use_gravity, tuple(scene.gravity))


def _scene_signature(scene):
    return (scene.render.fps, scene.render.fps_base, scene.unit_settings.scale_length,
            scene.use_gravity, tuple(scene.gravity), scene.render.frame_map_old, scene.render.frame_map_new)


def _extra_signature(scene):
    out = []
    for name in _tracked.get('extra', ()):
        obj = scene.objects.get(name)
        out.append((name, tuple(round(float(x), 6) for row in obj.matrix_world for x in row)
                    if obj else None, (obj.hide_viewport, obj.hide_get()) if obj else None))
    return out


def _source_changed(scene):
    if not _tracked.get('rig_name'):
        return False
    from .balance.action_eval import playback
    rig = scene.objects.get(_tracked['rig_name'])
    return (not rig or _scene_signature(scene) != _tracked.get('scene_sig')
            or playback(rig, curves=False) != _tracked.get('playback'))


def _update_tracked(context, rig_name: str, extra_objs=()):
    objs = {rig_name} if rig_name else set()
    objs.update(x for x in extra_objs if isinstance(x, str) and x)
    actions = set()
    rig_data = None
    rig = context.scene.objects.get(rig_name) if rig_name else None
    if rig is not None and rig.type == 'ARMATURE':
        rig_data = rig.data.name if rig.data else None
        for obj in context.scene.objects:
            if obj.type == 'MESH' and any(m.type == 'ARMATURE' and m.object == rig for m in obj.modifiers):
                objs.add(obj.name)
        ad = rig.animation_data
        if ad is not None:
            if ad.action is not None:
                actions.add(ad.action.name)
            for tr in ad.nla_tracks:
                for st in tr.strips:
                    if st.action is not None:
                        actions.add(st.action.name)
    from .balance.action_eval import playback
    _tracked['extra'] = sorted(set(x for x in extra_objs if x))
    for name in _tracked['extra']:
        obj = context.scene.objects.get(name)
        if obj and obj.animation_data and obj.animation_data.action:
            actions.add(obj.animation_data.action.name)
    _tracked['extra_sig'] = _extra_signature(context.scene)
    _tracked['scene_sig'] = _scene_signature(context.scene)
    _tracked['playback'] = playback(rig, curves=False) if rig else None
    _tracked['objs'] = objs
    _tracked['actions'] = actions
    _tracked['rig_data'] = rig_data
    _tracked['rig_name'] = rig_name
    _tracked['pose_sig'] = _pose_signature(rig)


def _redraw(context):
    wm = getattr(context, 'window_manager', None)
    if wm is None:
        return
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


def _extract_issue_frames(rows):
    issues = []
    for r in rows:
        m = (r.get('support') or {}).get('margin_m')
        if (r.get('sliding') or r.get('ambiguous')
                or (r.get('min_gap_m') is not None and r['min_gap_m'] < -0.002)
                or (m is not None and m < 0.0)
                or r.get('state') in ('airborne', 'multiplane')):
            issues.append(float(r['frame']))
    return sorted(set(issues))


@persistent
def _forget(*args):
    _snapshot.clear()
    _cache.clear()
    _tracked['objs'] = set()
    _tracked['actions'] = set()
    _tracked['rig_data'] = None
    _tracked['rig_name'] = ''
    _tracked['pose_sig'] = None


@persistent
def _mark_stale(scene, depsgraph):
    """Mark existing reading stale only when the tracked rig/mesh/action/surface actually changes."""
    if (not _snapshot and not _cache) or _snapshot.get('stale') or _cache.get('stale'):
        return
    if scene.original.as_pointer() != (_cache.get('scene_ptr') or _snapshot['key'][0]):
        return
    objs = _tracked['objs']
    actions = _tracked['actions']
    rig_data = _tracked['rig_data']
    saw_action = False
    saw_obj = False
    for u in depsgraph.updates:
        uid = getattr(u, 'id', None)
        if uid is None:
            continue
        if isinstance(uid, bpy.types.Mesh) and u.is_updated_geometry:
            if any(obj and obj.type == 'MESH' and obj.data.name == uid.name
                   for obj in (scene.objects.get(name) for name in _tracked.get('extra', ()))):
                saw_action = True
                break
        if isinstance(uid, bpy.types.Action) and uid.name in actions:
            saw_action = True
            break
        if isinstance(uid, bpy.types.Armature) and rig_data and uid.name == rig_data:
            if u.is_updated_geometry or u.is_updated_transform:
                saw_obj = True
        elif isinstance(uid, bpy.types.Object) and uid.name in objs:
            if u.is_updated_geometry or u.is_updated_transform:
                saw_obj = True
    changed = saw_action or _source_changed(scene)
    if not changed and saw_obj:
        # Guard against spurious depsgraph notifications when unrelated objects (camera/light) are added.
        rig = scene.objects.get(_tracked.get('rig_name') or '')
        cur_sig = _pose_signature(rig)
        changed = cur_sig != _tracked.get('pose_sig') or _extra_signature(scene) != _tracked.get('extra_sig')
    if changed:
        if _snapshot:
            _snapshot['stale'] = True
        if _cache:
            _cache['stale'] = True


@persistent
def _sync_frame(scene, *args):
    """When stepping timeline with a loaded analysis cache, swap cached row in O(1)."""
    if not _cache or scene.as_pointer() != _cache.get('scene_ptr'):
        return
    context = getattr(bpy, 'context', None)
    if context is None or getattr(context, 'scene', None) is None:
        return
    active_name = _active_rig_name(context)
    if not active_name or active_name != _cache.get('rig_name'):
        return
    if _source_changed(scene):
        _cache['stale'] = True
    f = round(float(scene.frame_current_final), 5)
    row = _cache['frames'].get(f)
    _tracked['pose_sig'] = _pose_signature(scene.objects.get(active_name))
    _tracked['extra_sig'] = _extra_signature(scene)
    if row is None:
        _snapshot.clear()
    else:
        _snapshot.update(
            key=_key(context),
            row=row,
            choice=_snapshot.get('choice'),
            stale=_cache.get('stale', False),
            from_cache=True,
        )


def _draw():
    if not _snapshot or _snapshot.get('draw_error'):
        return
    context = bpy.context
    if hasattr(context.window_manager, 'acw_balance_display'):
        return
    cur = _key(context)
    if cur[:3] != _snapshot['key'][:3]:
        return
    stale = bool(_snapshot.get('stale')) or (cur[3:] != _snapshot['key'][3:])
    try:
        from .balance import buoy_draw
        buoy_draw.draw(_snapshot['row'], _style, None, stale, cached=True)
    except Exception as exc:
        _snapshot['draw_error'] = str(exc)
        if context.area:
            context.area.tag_redraw()


class ACW_OT_balance_measure(bpy.types.Operator):
    bl_idname = 'acw.balance_measure'
    bl_label = '检测当前帧'
    bl_description = '读取当前角色姿态与声明支撑面。单帧指定支撑脚后，按实际接触区域计算余量'
    support: bpy.props.EnumProperty(
        name='承重足', default='AUTO',
        items=[('AUTO', '未指定', '不从单帧接近地面推断承重')] +
              [(side, label, '仅当已知该脚承重时使用') for side, label in _feet.items()],
    )

    def execute(self, context):
        global _handle
        _forget()
        try:
            from .balance import measure_current
            choice = None if self.support == 'AUTO' else self.support
            key = _key(context)
            rig_name = key[2] or None
            row = measure_current(context, support=choice, rig_name=rig_name)
            if key != _key(context) or row['frame'] != key[3]:
                raise ValueError('姿势或时间已变，请重新检测')
            _update_tracked(context, key[2])
            if not bpy.app.background and not hasattr(context.window_manager, 'acw_balance_display'):
                from .balance import buoy_draw
                buoy_draw.reset_font()
                if _handle is None:
                    _handle = bpy.types.SpaceView3D.draw_handler_add(_draw, (), 'WINDOW', 'POST_PIXEL')
            _snapshot.update(key=key, row=row, choice=choice, stale=False, from_cache=False)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        finally:
            _redraw(context)
        return {'FINISHED'}


class ACW_OT_balance_load_analysis(bpy.types.Operator):
    bl_idname = 'acw.balance_load_analysis'
    bl_label = '载入检测缓存'
    bl_description = '只读加载已生成的 analysis.json，用于无重算浏览与前后疑点跳转'
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.json', options={'HIDDEN'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        global _handle
        _forget()
        p = Path(self.filepath)
        if not p.is_file():
            self.report({'ERROR'}, f'找不到检测文件：{p}')
            return {'CANCELLED'}
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            rows = data.get('frames') or []
            if not rows:
                raise ValueError('检测文件不包含任何帧数据')
            by_f = {round(float(r['frame']), 5): r for r in rows}
            if len(by_f) != len(rows):
                raise ValueError('存在重复采样时刻，请重新检测')
            issues = _extract_issue_frames(rows)
            rig_name = _active_rig_name(context)
            src = data.get('source') or {}
            from .balance.action_eval import require_matching, require_matching_frame
            rig = context.view_layer.objects.get(rig_name)
            require_matching(context, rig, src)
            frame = round(float(context.scene.frame_current_final), 5)
            require_matching_frame(context, rig, src, by_f.get(frame), data.get('settings') or {})
            extra = [s.get('id') for s in (data.get('settings') or {}).get('terrain', ()) if isinstance(s, dict)]
            extra.extend(s for s in src.get('surfaces', ()) if isinstance(s, str))
            extra.extend(item.get('object') for item in src.get('props', ()) if isinstance(item, dict))
            if src.get('seat'):
                extra.append(src['seat'].get('object'))
            if src.get('mesh'):
                extra.append(src['mesh'])
            _cache.clear()
            _cache.update(
                scene_ptr=context.scene.as_pointer(),
                rig_name=rig_name,
                frames=by_f,
                sorted_frames=sorted(by_f),
                issue_frames=issues,
                source_path=str(p),
            )
            _update_tracked(context, rig_name, extra_objs=extra)
            if not bpy.app.background and not hasattr(context.window_manager, 'acw_balance_display'):
                from .balance import buoy_draw
                buoy_draw.reset_font()
                if _handle is None:
                    _handle = bpy.types.SpaceView3D.draw_handler_add(_draw, (), 'WINDOW', 'POST_PIXEL')
            _sync_frame(context.scene)
        except Exception as exc:
            _forget()
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        finally:
            _redraw(context)
        return {'FINISHED'}


class ACW_OT_balance_jump_issue(bpy.types.Operator):
    bl_idname = 'acw.balance_jump_issue'
    bl_label = '跳转疑点帧'
    bl_description = '按已载入的检测缓存跳转到上一个或下一个疑点帧（不触发重算）'
    direction: bpy.props.EnumProperty(
        items=[('PREV', '上一疑点', '跳转到上一疑点帧'), ('NEXT', '下一疑点', '跳转到下一疑点帧')],
        default='NEXT',
    )

    def execute(self, context):
        issues = _cache.get('issue_frames') or []
        active_name = _active_rig_name(context)
        if (not issues or context.scene.as_pointer() != _cache.get('scene_ptr')
                or active_name != _cache.get('rig_name')
                or _cache.get('stale') or _source_changed(context.scene)):
            self.report({'WARNING'}, '当前角色没有可跳转的疑点缓存，请先载入 analysis.json')
            return {'CANCELLED'}
        cur = float(context.scene.frame_current_final)
        if self.direction == 'NEXT':
            nxt = next((f for f in issues if f > cur + 1e-4), issues[0])
        else:
            nxt = next((f for f in reversed(issues) if f < cur - 1e-4), issues[-1])
        whole = int(nxt)
        context.scene.frame_set(whole, subframe=nxt - whole)
        _redraw(context)
        return {'FINISHED'}


class ACW_OT_balance_clear(bpy.types.Operator):
    bl_idname = 'acw.balance_clear'
    bl_label = '清除当前读数与浮标'
    bl_description = '关闭单帧检测结果与缓存，保留所有动作与原有支撑标记'

    def execute(self, context):
        _forget()
        _redraw(context)
        return {'FINISHED'}


class ACW_PT_balance_current(bpy.types.Panel):
    bl_label = '重心与支撑'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'A·动画'
    bl_order = 2

    def draw(self, context):
        layout = self.layout
        rig_label = _active_rig_name(context) or '未选中骨架'
        layout.label(text=f'角色：{rig_label}')
        layout.operator('acw.balance_measure', icon='PIVOT_MEDIAN').support = 'AUTO'
        layout.operator('acw.balance_load_analysis', icon='FILE_FOLDER')
        layout.label(text='已知承重足时，可指定后检测')
        buttons = layout.row(align=True)
        for side, label in _feet.items():
            buttons.operator('acw.balance_measure', text=label).support = side

        cur = _key(context)
        if (_cache and context.scene.as_pointer() == _cache.get('scene_ptr')
                and cur[2] == _cache.get('rig_name')):
            nav = layout.row(align=True)
            nav.enabled = not _cache.get('stale')
            if not _snapshot:
                layout.label(text='当前时刻未采样' if nav.enabled else '读数已过期，请重新检测', icon='INFO')
            nav.operator('acw.balance_jump_issue', text='上一疑点', icon='TRIA_LEFT').direction = 'PREV'
            nav.operator('acw.balance_jump_issue', text='下一疑点', icon='TRIA_RIGHT').direction = 'NEXT'
            layout.label(text=f'缓存疑点：{len(_cache.get("issue_frames") or ())} 帧')

        if not _snapshot:
            return
        if cur[:3] != _snapshot['key'][:3]:
            return
        stale = bool(_snapshot.get('stale')) or (cur[3:] != _snapshot['key'][3:])
        row, choice = _snapshot['row'], _snapshot['choice']
        box = layout.box()
        if stale:
            box.label(text='姿态或动画已改，读数已过期', icon='ERROR')
            layout.operator('acw.balance_clear', icon='X')
            return
        box.label(text='F %g　世界坐标（cm）' % row['frame'])
        box.label(text='质心　%.1f　%.1f　%.1f' % tuple(x * 100 for x in row['com_world']))
        projection = row.get('projected_com')
        if projection is not None:
            box.label(text='投影　%.1f　%.1f　%.1f' % tuple(x * 100 for x in projection))
        if choice:
            box.label(text='指定承重　' + _feet[choice])
        if row.get('hands'):
            hmap = {'L': '左掌', 'R': '右掌', 'LR': '双掌'}
            box.label(text='手掌接触　' + hmap.get(row['hands'], row['hands']))
        if row.get('knees'):
            kmap = {'L': '左膝', 'R': '右膝', 'LR': '双膝'}
            box.label(text='膝部接触　' + kmap.get(row['knees'], row['knees']))
        if row.get('seat'):
            box.label(text='坐面接触　已确认')
        state = row.get('state')
        margin = (row.get('support') or {}).get('margin_m')
        if state == 'airborne':
            box.label(text='腾空状态（无地面支撑余量）', icon='INFO')
        elif state == 'multiplane':
            box.label(text='跨平面支撑（请看静力估算）', icon='INFO')
        elif choice and row.get('feet') != choice:
            box.label(text='指定脚未全部接触地面', icon='ERROR')
        elif row.get('ambiguous') or row.get('sliding'):
            box.label(text='接触异常，请核对相邻帧', icon='ERROR')
        elif margin is None:
            box.label(text='支撑区域待确认，余量未知')
        else:
            box.label(text='支撑余量　%+.1f cm' % (100 * margin),
                      icon='ERROR' if margin < 0 else 'CHECKMARK')
        if row.get('xmargin_m') is not None:
            box.label(text='外推余量　%+.1f cm' % (100 * row['xmargin_m']))
        trend = row.get('landing_trend') or {}
        if trend.get('status') == 'estimated' and trend.get('margin_m') is not None:
            box.label(text='落脚预测　F%g　%+.1f cm' % (trend['landing_frame'], 100 * trend['margin_m']))
        if _snapshot.get('draw_error'):
            box.label(text='浮标绘制失败', icon='ERROR')
            box.label(text=_snapshot['draw_error'])
        layout.operator('acw.balance_clear', icon='X')


_handlers = (
    (bpy.app.handlers.load_pre, _forget),
    (bpy.app.handlers.undo_pre, _forget),
    (bpy.app.handlers.redo_pre, _forget),
    (bpy.app.handlers.frame_change_post, _sync_frame),
    (bpy.app.handlers.depsgraph_update_post, _mark_stale),
)


def register():
    if _REGISTERED_CLASSES:
        raise RuntimeError('重心与支撑已注册')
    try:
        for cls in (ACW_OT_balance_measure, ACW_OT_balance_load_analysis,
                    ACW_OT_balance_jump_issue, ACW_OT_balance_clear, ACW_PT_balance_current):
            bpy.utils.register_class(cls)
            _REGISTERED_CLASSES.append(cls)
        for handlers, callback in _handlers:
            handlers.append(callback)
    except Exception:
        unregister()
        raise


def unregister():
    global _handle
    _forget()
    for handlers, callback in _handlers:
        if callback in handlers:
            handlers.remove(callback)
    if _handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_handle, 'WINDOW')
        _handle = None
    while _REGISTERED_CLASSES:
        bpy.utils.unregister_class(_REGISTERED_CLASSES[-1])
        _REGISTERED_CLASSES.pop()

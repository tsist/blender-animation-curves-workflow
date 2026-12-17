"""Native controls for previewing and reusing easing on explicit animation segments."""

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from time import monotonic

import bpy
import bpy.utils.previews
from bpy.app.handlers import persistent
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty,
                       IntProperty, PointerProperty, StringProperty)
from bpy_extras.io_utils import ExportHelper, ImportHelper

from . import easing_curves, easing_presets
from .contract import WorkflowError


_TAB = 'A·动画'
_MODES = (
    ('path', '沿原路径变速', '联动通道在原来的位置与姿势之间改变速度'),
    ('handles', '只调贝塞尔手柄', '保留关键帧位置和值，调整选段向内的手柄'),
    ('add', '添加蓄力与回弹', '在已有姿势之间补键'),
    ('rebuild', '重建这一段', '允许重建未受保护的内部关键帧'),
    ('dense', '密集动作调速', '重排保护点之间的采样，适用于动捕或已烘焙的动作'),
    ('stamp', '按拍点保形补键', '在目标曲线原有形状上添加拍点'),
    ('retime', '把转折移到拍点', '将指定的目标转折帧移到已复制的拍点'),
)
_PRESET_ITEMS = tuple((key, label, '') for key, label in easing_presets.BUILTINS.items())
_EFFECT_PRESETS = {'anticipate', 'overshoot', 'anticipate_overshoot', 'spring', 'bounce'}
_REPEATING_PRESETS = {'spring', 'bounce'}
_UI_ERRORS = (OSError, ValueError, RuntimeError, TypeError, ReferenceError, WorkflowError)
_PREVIEW_DELAY = 0.12
_VALIDATE_DELAY = 0.35
_STAGE_NAMES = {'preview': '正在预览', 'previewed': '正在预览',
                'pending': '正在预览', 'source': '原动作', 'compare': '正在对照',
                'candidate': '预览动作', 'validated': '完成检查', 'ready': '可确认',
                'committed': '已确认', 'cancelled': '已取消', 'conflict': '有手调冲突',
                'baked': '已烘焙', 'captured': '已复制', 'failed': '需要检查',
                'idle': '', 'empty': ''}


@dataclass
class _Session:
    receipt: dict = field(default_factory=dict)
    reviewed_selection: list = field(default_factory=list)
    captured_shape: dict | None = None
    reopen_object: str = ''
    modified: bool = False
    pending: bool = False
    validate_at: float = 0.0
    refresh_at: float = 0.0
    context: tuple | None = None
    active: bool = False
    comparing_source: bool = False
    failed: bool = False


_SESSIONS = {}
_ICONS = None
_REGISTERED_CLASSES = []
_SCENE_PROPERTY = 'acw_easing'
_LIBRARY_CACHE = (None, None)
_ICON_LIMIT = 32
_PRESET_PAGE_SIZE = 12
_SYNCING = False


def _state(scene):
    return _SESSIONS.setdefault(scene.as_pointer(), _Session())


def _settings(scene):
    return getattr(scene, _SCENE_PROPERTY)


def _playhead(scene):
    return float(scene.frame_current) + float(scene.frame_subframe)


def _redraw():
    for window in getattr(bpy.context.window_manager, 'windows', ()):
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'GRAPH_EDITOR'}:
                area.tag_redraw()


def _remember_context(context, session):
    if context.window and context.area:
        session.context = (context.window, context.area)


def _schedule_preview(settings, context):
    if _SYNCING or context is None or not isinstance(settings.id_data, bpy.types.Scene):
        return
    scene = settings.id_data
    session = _SESSIONS.get(scene.as_pointer())
    if not session or not session.active:
        return
    session.modified = True
    if not _settings(scene).live:
        session.pending = False
        session.validate_at = 0.0
        return
    _remember_context(context, session)
    if session.context is None:
        return
    # Continuous slider events must not postpone every redraw until release.
    if not session.pending:
        session.refresh_at = monotonic() + _PREVIEW_DELAY
    session.pending = True
    session.validate_at = 0.0
    if not bpy.app.timers.is_registered(_preview_timer):
        bpy.app.timers.register(_preview_timer, first_interval=_PREVIEW_DELAY)


class ACW_PG_easing_lock(bpy.types.PropertyGroup):
    frame: FloatProperty(name='保护帧', precision=3, update=_schedule_preview)


class ACW_PG_easing_contact(bpy.types.PropertyGroup):
    actor: PointerProperty(type=bpy.types.Object, name='角色')
    prop: PointerProperty(type=bpy.types.Object, name='道具')
    bone: StringProperty(name='手部骨骼')
    start: FloatProperty(name='接触开始', precision=3, update=_schedule_preview)
    end: FloatProperty(name='接触结束', precision=3, update=_schedule_preview)


class ACW_PG_easing_turn(bpy.types.PropertyGroup):
    point: IntProperty(name='预设中的点', min=1, max=4096, update=_schedule_preview)
    frame: FloatProperty(name='对应帧', precision=3, update=_schedule_preview)


def _set_preset_mode(settings, context):
    if not _SYNCING and settings.preset in _EFFECT_PRESETS and settings.mode in {'path', 'handles'}:
        settings.mode = 'add'
    _schedule_preview(settings, context)


class ACW_PG_easing_settings(bpy.types.PropertyGroup):
    preset: EnumProperty(name='预设', items=_PRESET_ITEMS, default='ease_in_out', update=_set_preset_mode)
    preset_source: EnumProperty(name='预设来源', items=(
        ('BUILTIN', '内置', ''), ('LIBRARY', '自用', ''), ('CAPTURED', '已复制', '')),
        default='BUILTIN', update=_schedule_preview)
    user_preset: StringProperty(name='自用预设', update=_schedule_preview)
    category_filter: StringProperty(name='筛选分类')
    library_page: IntProperty(name='页码', default=1, min=1, soft_max=100)
    mode: EnumProperty(name='应用方式', items=_MODES, default='path', update=_schedule_preview)
    live: BoolProperty(name='拖动时预览', default=True)
    reverse: BoolProperty(name='反向', update=_schedule_preview)
    strength: FloatProperty(name='强度', default=1.0, min=0.0, max=1.0, subtype='FACTOR', update=_schedule_preview)
    override_effect: BoolProperty(name='自定幅度与时长', update=_schedule_preview)
    amplitude: FloatProperty(name='幅度比例', default=0.12, min=0.0, soft_max=1.0, update=_schedule_preview)
    duration: FloatProperty(name='效果时长占比', default=0.35, min=0.0, max=1.0, subtype='FACTOR', update=_schedule_preview)
    count: IntProperty(name='回弹次数', default=3, min=0, max=32, soft_max=8, update=_schedule_preview)
    override_handles: BoolProperty(name='自定起步与收尾', update=_schedule_preview)
    ease_start: FloatProperty(name='起步比例', default=0.42, min=0.0, max=1.0, subtype='FACTOR', update=_schedule_preview)
    ease_end: FloatProperty(name='收尾比例', default=0.42, min=0.0, max=1.0, subtype='FACTOR', update=_schedule_preview)
    allow_overshoot: BoolProperty(name='允许越过原动作范围', update=_schedule_preview)
    explicit_range: BoolProperty(name='指定帧范围', update=_schedule_preview)
    frame_start: FloatProperty(name='起始帧', default=1.0, precision=3, update=_schedule_preview)
    frame_end: FloatProperty(name='结束帧', default=24.0, precision=3, update=_schedule_preview)
    timing: CollectionProperty(type=ACW_PG_easing_lock)
    locks: CollectionProperty(type=ACW_PG_easing_lock)
    contacts: CollectionProperty(type=ACW_PG_easing_contact)
    turns: CollectionProperty(type=ACW_PG_easing_turn)
    show_options: BoolProperty(name='曲线参数')
    show_advanced: BoolProperty(name='转折、保护与烘焙')
    show_library: BoolProperty(name='曲线与拍点复用')


def _library_path():
    directory = bpy.utils.user_resource('SCRIPTS', path='presets/acw_easing', create=False)
    if not directory:
        raise OSError('找不到 Blender 用户预设目录')
    return Path(directory) / 'curves.json'


def _library(path=None):
    global _LIBRARY_CACHE
    path = path or _library_path()
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {'version': 1, 'presets': {}}
    stamp = (path, stat.st_mtime_ns, stat.st_size)
    if _LIBRARY_CACHE[0] != stamp:
        _LIBRARY_CACHE = (stamp, easing_presets.library_load(path))
    return _LIBRARY_CACHE[1]


def _save_library(library):
    global _LIBRARY_CACHE
    path = _library_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    easing_presets.library_save(path, library)
    _LIBRARY_CACHE = (None, None)


def _options(settings):
    options = {'strength': settings.strength, 'reverse': settings.reverse}
    if settings.override_effect and settings.preset_source == 'BUILTIN':
        options.update(amplitude=settings.amplitude, duration=settings.duration, count=settings.count)
    if settings.override_handles and settings.preset_source == 'BUILTIN':
        options.update(start=settings.ease_start, end=settings.ease_end)
    return options


def _preset(settings, session):
    if settings.preset_source == 'BUILTIN':
        return settings.preset
    if settings.preset_source == 'CAPTURED':
        if session.captured_shape is not None:
            return session.captured_shape
        raise ValueError('请先从原生曲线复制一个缓动片段')
    item = _library()['presets'].get(settings.user_preset)
    if item is None:
        raise ValueError('请选择一个自用预设')
    return item['shape']


def _preview_shape(settings, session):
    return easing_presets.profile(_preset(settings, session), _options(settings))


def _selected_range(settings):
    if not settings.explicit_range:
        return {}
    if settings.frame_end <= settings.frame_start:
        raise ValueError('结束帧应晚于起始帧')
    return {'start': settings.frame_start, 'end': settings.frame_end}


def _easing_request(scene, command):
    settings, session = _settings(scene), _state(scene)
    request = {'op': 'easing', 'command': command}
    if command in {'capture', 'capture_timing'}:
        return {**request, **_selected_range(settings)}
    if command != 'preview':
        return request
    contacts = []
    for contact in settings.contacts:
        if not contact.actor or not contact.prop or not contact.bone:
            raise ValueError('接触保护需要角色、手部骨骼和道具')
        contacts.append({'object': contact.actor.name, 'bone': contact.bone, 'prop': contact.prop.name,
                         'start': contact.start, 'end': contact.end})
    timing = [point.frame for point in settings.timing]
    if settings.mode in {'stamp', 'retime'} and not timing:
        raise ValueError('请先复制拍点')
    uses_shape = settings.mode not in {'stamp', 'retime'}
    mapping = sorted([turn.point - 1, turn.frame] for turn in settings.turns) if settings.mode == 'add' else []
    return {**request, **_selected_range(settings), 'mode': settings.mode,
            'preset': _preset(settings, session) if uses_shape else 'linear',
            'options': _options(settings) if uses_shape else {},
            'allow_overshoot': settings.allow_overshoot,
            'locks': [point.frame for point in settings.locks], 'contacts': contacts,
            'mapping': mapping, 'timing': timing}


def _replace_frames(items, frames):
    items.clear()
    for frame in frames:
        items.add().frame = frame


def _restore_settings(scene, request):
    global _SYNCING
    settings, session = _settings(scene), _state(scene)
    _SYNCING = True
    try:
        preset = request.get('preset', 'ease_in_out')
        if isinstance(preset, str) and preset in easing_presets.BUILTINS:
            settings.preset = preset
            settings.preset_source = 'BUILTIN'
        elif isinstance(preset, dict):
            session.captured_shape = preset
            settings.preset_source = 'CAPTURED'
        mode = request.get('mode')
        if mode in {item[0] for item in _MODES}:
            settings.mode = mode
        settings.allow_overshoot = request.get('allow_overshoot', False)
        settings.explicit_range = 'start' in request and 'end' in request
        if settings.explicit_range:
            settings.frame_start = request['start']
            settings.frame_end = request['end']
        options = request.get('options') or {}
        settings.strength = options.get('strength', 1.0)
        settings.reverse = options.get('reverse', False)
        settings.override_effect = any(key in options for key in ('amplitude', 'duration', 'count'))
        settings.override_handles = any(key in options for key in ('start', 'end'))
        for key, attr in (('amplitude', 'amplitude'), ('duration', 'duration'), ('count', 'count'),
                          ('start', 'ease_start'), ('end', 'ease_end')):
            if key in options:
                setattr(settings, attr, options[key])
        _replace_frames(settings.locks, request.get('locks', []))
        _replace_frames(settings.timing, request.get('timing', []))
        settings.turns.clear()
        for index, frame in request.get('mapping', []):
            turn = settings.turns.add()
            turn.point = index + 1
            turn.frame = frame
        settings.contacts.clear()
        for item in request.get('contacts', []):
            contact = settings.contacts.add()
            contact.actor = bpy.data.objects.get(item['object'])
            contact.prop = bpy.data.objects.get(item['prop'])
            contact.bone = item['bone']
            contact.start = item['start']
            contact.end = item['end']
    finally:
        _SYNCING = False


def _response(scene, command, result):
    global _SYNCING
    session = _state(scene)
    status = result.get('status', '')
    if command in {'validate', 'compare'}:
        result = {**{key: session.receipt[key] for key in ('counts', 'warnings')
                     if key in session.receipt}, **result}
    session.receipt = result
    session.failed = status in {'conflict', 'blocked', 'failed', 'error'}
    if command == 'preview' and not session.failed:
        session.active = True
        session.comparing_source = False
        session.modified = False
    elif command in {'cancel', 'commit', 'bake'} and not session.failed:
        session.active = False
        session.comparing_source = False
        session.modified = False
    elif command == 'compare' and not session.failed:
        session.comparing_source = not session.comparing_source
    if isinstance(result.get('active'), bool):
        session.active = result['active']
    if isinstance(result.get('showing_source'), bool):
        session.comparing_source = result['showing_source']
    if command == 'reopen' and not session.failed and isinstance(result.get('request'), dict):
        _restore_settings(scene, result['request'])
        session.modified = False
    if command == 'capture' and isinstance(result.get('shape'), dict):
        _SYNCING = True
        try:
            session.captured_shape = result['shape']
            settings = _settings(scene)
            settings.preset_source = 'CAPTURED'
            settings.reverse = False
            settings.strength = 1.0
        finally:
            _SYNCING = False
    if command == 'capture_timing' and isinstance(result.get('timing'), list):
        _replace_frames(_settings(scene).timing, result['timing'])
    _redraw()


def _failure(scene, error):
    session = _state(scene)
    session.failed = True
    code = getattr(error, 'code', '')
    labels = {'INVALID_REQUEST': '输入无效', 'CONFLICT': '有变更冲突',
              'NOT_FOUND': '找不到目标', 'UNSUPPORTED': '当前曲线不支持此操作'}
    message = str(error).strip() or '缓动操作失败，请检查选段'
    if code in labels:
        message = f'{labels[code]}。{message}'
    session.receipt = {'status': 'conflict' if code == 'CONFLICT' else 'failed', 'message': message}
    _redraw()


def _run(context, command, **fields):
    from . import easing

    scene = context.scene
    session = _state(scene)
    _remember_context(context, session)
    try:
        result = easing.apply(context, {**_easing_request(scene, command), **fields})
    except _UI_ERRORS:
        if command in {'preview', 'reopen', 'compare', 'commit', 'cancel'}:
            status = easing.apply(context, {'op': 'easing', 'command': 'status'})
            session.active = status.get('active', False)
            session.comparing_source = status.get('showing_source', False)
        raise
    _response(scene, command, result)
    return result


def _preview_timer():
    now = monotonic()
    next_due = []
    for session in tuple(_SESSIONS.values()):
        if not session.pending and not session.validate_at:
            continue
        due = session.refresh_at if session.pending else session.validate_at
        if now < due:
            next_due.append(due)
            continue
        window, area = session.context
        action = 'preview' if session.pending else 'validate'
        session.pending = False
        session.validate_at = 0.0
        try:
            if (not any(window == item for item in bpy.context.window_manager.windows)
                    or not any(area == item for item in window.screen.areas)):
                continue
            scene = window.scene
            if _SESSIONS.get(scene.as_pointer()) is not session:
                continue
        except ReferenceError:
            continue
        try:
            with bpy.context.temp_override(window=window, area=area):
                _run(bpy.context, action)
            if action == 'preview' and not session.failed:
                session.validate_at = monotonic() + _VALIDATE_DELAY
                next_due.append(session.validate_at)
        except _UI_ERRORS as error:
            _failure(scene, error)
    return max(0.01, min(next_due) - monotonic()) if next_due else None


@persistent
def _invalidate_sessions(_data):
    _SESSIONS.clear()
    if bpy.app.timers.is_registered(_preview_timer):
        bpy.app.timers.unregister(_preview_timer)


class ACW_OT_easing_command(bpy.types.Operator):
    bl_idname = 'acw.easing_command'
    bl_label = '缓动与节奏'
    command: EnumProperty(items=tuple((value, value, '') for value in (
        'preview', 'compare', 'cancel', 'validate', 'capture', 'capture_timing',
        'reopen', 'status', 'selection')), options={'SKIP_SAVE'})
    basis: EnumProperty(items=(('ask', '检测手调冲突', ''), ('source', '沿用原动作', ''),
                               ('current', '从当前动作继续', '')), default='ask', options={'SKIP_SAVE'})
    object_name: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        session = _state(context.scene)
        try:
            if self.command == 'selection':
                from . import easing
                session.reviewed_selection = list(easing.selected_channels(
                    context, explicit_range=_settings(context.scene).explicit_range))
                self.report({'INFO'}, f'读到 {len(session.reviewed_selection)} 条动画通道')
                return {'FINISHED'}
            if self.command in {'cancel', 'reopen', 'compare', 'preview'}:
                session.pending, session.validate_at = False, 0.0
            arguments = {}
            if self.command == 'reopen':
                arguments['basis'] = self.basis
                session.reopen_object = self.object_name
                if self.object_name:
                    arguments['object'] = self.object_name
            result = _run(context, self.command, **arguments)
            if self.command == 'preview' and not session.failed:
                _run(context, 'validate')
            if session.failed:
                self.report({'WARNING'}, result.get('message') or '请检查缓动选段')
            return {'FINISHED'}
        except _UI_ERRORS as error:
            _failure(context.scene, error)
            self.report({'ERROR'}, _state(context.scene).receipt['message'])
            return {'CANCELLED'}


class ACW_OT_easing_commit(bpy.types.Operator):
    bl_idname = 'acw.easing_commit'
    bl_label = '确认缓动'
    bl_description = '检查选段与保护点，将预览保留为可编辑的原生动作'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        session = _state(context.scene)
        try:
            if session.modified and not session.pending:
                self.report({'WARNING'}, '请先更新预览，再确认新的参数')
                return {'CANCELLED'}
            if session.pending:
                session.pending = False
                _run(context, 'preview')
                if session.failed:
                    return {'CANCELLED'}
            session.validate_at = 0.0
            _run(context, 'validate')
            if session.failed:
                return {'CANCELLED'}
            result = _run(context, 'commit')
            if session.failed:
                return {'CANCELLED'}
            self.report({'INFO'}, result.get('message') or '已保留预览动作')
            return {'FINISHED'}
        except _UI_ERRORS as error:
            _failure(context.scene, error)
            self.report({'ERROR'}, session.receipt['message'])
            return {'CANCELLED'}


def _point_at_frame(collection, frame):
    return any(math.isclose(item.frame, frame, abs_tol=0.00001, rel_tol=0.0) for item in collection)


class ACW_OT_easing_list(bpy.types.Operator):
    bl_idname = 'acw.easing_list'
    bl_label = '编辑保护点或转折'
    command: EnumProperty(items=tuple((value, value, '') for value in (
        'lock', 'remove_lock', 'map', 'map_at_playhead', 'remove_map', 'remove_contact',
        'preview_range', 'range_start', 'range_end')), options={'SKIP_SAVE'})
    index: IntProperty(default=0, min=0, options={'SKIP_SAVE'})
    point: IntProperty(name='预设控制点序号', default=2, min=1, max=4096, options={'SKIP_SAVE'})
    frame: FloatProperty(name='对应帧', precision=3, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        if self.command != 'map':
            return self.execute(context)
        self.frame = _playhead(context.scene)
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        scene = context.scene
        settings, session = _settings(scene), _state(scene)
        frame = _playhead(scene)
        if self.command == 'lock':
            if not _point_at_frame(settings.locks, frame):
                settings.locks.add().frame = frame
        elif self.command.startswith('remove_'):
            items = {'remove_lock': settings.locks, 'remove_map': settings.turns,
                     'remove_contact': settings.contacts}[self.command]
            if self.index >= len(items):
                return {'CANCELLED'}
            items.remove(self.index)
        elif self.command == 'map':
            try:
                points = _preview_shape(settings, session)['points']
            except _UI_ERRORS as error:
                self.report({'ERROR'}, str(error))
                return {'CANCELLED'}
            if self.point > len(points):
                self.report({'ERROR'}, f'当前形状只有 {len(points)} 个控制点')
                return {'CANCELLED'}
            turn = next((item for item in settings.turns if item.point == self.point), None)
            if turn is None:
                turn = settings.turns.add()
                turn.point = self.point
            turn.frame = self.frame
        elif self.command == 'map_at_playhead':
            if self.index >= len(settings.turns):
                return {'CANCELLED'}
            settings.turns[self.index].frame = frame
        elif self.command == 'preview_range':
            settings.frame_start, settings.frame_end = _scene_range(scene)
            settings.explicit_range = True
        elif self.command == 'range_start':
            settings.frame_start = frame
        elif self.command == 'range_end':
            settings.frame_end = frame
        _schedule_preview(settings, context)
        return {'FINISHED'}


class ACW_OT_easing_contact(bpy.types.Operator):
    bl_idname = 'acw.easing_contact'
    bl_label = '补标手与道具的接触'
    actor: StringProperty(name='角色')
    prop: StringProperty(name='道具')
    bone: StringProperty(name='手部骨骼')
    start: FloatProperty(name='接触开始', precision=3)
    end: FloatProperty(name='接触结束', precision=3)

    def invoke(self, context, _event):
        active = context.active_object
        if active and active.type == 'ARMATURE':
            self.actor = active.name
        elif active:
            self.prop = active.name
        pose_bone = getattr(context, 'active_pose_bone', None)
        if pose_bone:
            self.bone = pose_bone.name
        self.start = _playhead(context.scene)
        self.end = self.start + 1.0
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop_search(self, 'actor', context.scene, 'objects')
        actor = context.scene.objects.get(self.actor)
        if actor and actor.pose:
            self.layout.prop_search(self, 'bone', actor.pose, 'bones')
        self.layout.prop_search(self, 'prop', context.scene, 'objects')
        row = self.layout.row(align=True)
        row.prop(self, 'start')
        row.prop(self, 'end')

    def execute(self, context):
        actor = context.scene.objects.get(self.actor)
        prop = context.scene.objects.get(self.prop)
        if not actor or not actor.pose or not actor.pose.bones.get(self.bone) or not prop:
            self.report({'ERROR'}, '请选择角色、手部骨骼和道具')
            return {'CANCELLED'}
        if actor == prop or self.end <= self.start:
            self.report({'ERROR'}, '接触结束应晚于开始，道具应与角色分开')
            return {'CANCELLED'}
        settings = _settings(context.scene)
        contact = settings.contacts.add()
        contact.actor = actor
        contact.prop = prop
        contact.bone = self.bone
        contact.start = self.start
        contact.end = self.end
        _schedule_preview(settings, context)
        return {'FINISHED'}


def _scene_range(scene):
    if scene.use_preview_range:
        return float(scene.frame_preview_start), float(scene.frame_preview_end)
    return float(scene.frame_start), float(scene.frame_end)


class ACW_OT_strip_ease(bpy.types.Operator):
    bl_idname = 'acw.strip_ease'
    bl_label = '指定条带选段缓动'
    bl_description = '在工作副本中按场景帧编辑一个槽的一次循环，沿用面板的保护帧'
    bl_options = {'REGISTER','UNDO'}
    track: StringProperty(name='轨道')
    strip: StringProperty(name='条带')
    path: StringProperty(name='数据路径',default='location')
    index: IntProperty(name='分量索引',min=0)
    cycle: IntProperty(name='第几次循环',min=1,default=1)
    start: FloatProperty(name='场景起帧',precision=4)
    end: FloatProperty(name='场景止帧',precision=4)
    preset: EnumProperty(name='预设',items=_PRESET_ITEMS[:5],default='ease_in_out')
    target: StringProperty(options={'HIDDEN'})
    source: StringProperty(options={'HIDDEN'})
    slot: StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls,context):
        ad=getattr(context.active_object,'animation_data',None)
        return bool(ad and ad.nla_tracks and not ad.use_tweak_mode)

    def invoke(self,context,event):
        item=context.active_object
        settings=_settings(context.scene)
        matches=[(t,s) for t in item.animation_data.nla_tracks for s in t.strips
                 if s.select and s.type=='CLIP' and s.action_slot]
        if len(matches)!=1:
            self.report({'ERROR'},'请在非线性动画编辑器中只选择一条动作条带')
            return {'CANCELLED'}
        track,s=matches[0]
        self.target,self.track,self.strip=item.name,track.name,s.name
        self.source,self.slot=s.action.name,s.action_slot.identifier
        self.start,self.end=((settings.frame_start,settings.frame_end) if settings.explicit_range
                             else (s.frame_start,s.frame_start+(s.frame_end-s.frame_start)/max(s.repeat,1)))
        if settings.preset in dict(list(easing_presets.BUILTINS.items())[:5]):
            self.preset=settings.preset
        return context.window_manager.invoke_props_dialog(self,width=390)

    def draw(self,context):
        ui=self.layout
        ui.label(text=f'{self.target}  /  {self.track}  /  {self.strip}')
        ui.label(text=f'{self.source}  /  {self.slot}')
        for k in ('path','index','cycle','start','end','preset'):
            ui.prop(self,k)
        ui.label(text='确认后写入独立动作，请使用工作副本')

    def execute(self,context):
        from .workbench import apply
        try:
            if not context.active_object or context.active_object.name!=self.target:
                raise ValueError('活动物体已变化')
            if _SESSIONS.get(context.scene.as_pointer(),_Session()).active:
                raise ValueError('请先完成或取消选段预览')
            request=dict(command='ease',object=self.target,track=self.track,strip=self.strip,
                         action=self.source,slot=self.slot,cycle=self.cycle,start=self.start,end=self.end,
                         channels=[dict(path=self.path,index=self.index)],preset=self.preset,
                         locks=[p.frame for p in _settings(context.scene).locks if self.start<=p.frame<=self.end])
            report=apply(context,request)
            self.report({'INFO'},'已生成 '+report['action'])
            return {'FINISHED'}
        except _UI_ERRORS as exc:
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}


class ACW_OT_easing_bake(bpy.types.Operator):
    bl_idname = 'acw.easing_bake'
    bl_label = '烘焙复杂动画副本'
    bl_description = '将可视求值转为独立副本，烘焙完成后再调速'
    bl_options = {'REGISTER', 'UNDO'}
    target: StringProperty(name='烘焙物体')
    start: FloatProperty(name='起始帧', precision=3)
    end: FloatProperty(name='结束帧', precision=3)
    selected_bones: BoolProperty(name='仅烘焙已选骨骼')

    def invoke(self, context, _event):
        self.target = context.active_object.name if context.active_object else ''
        settings = _settings(context.scene)
        self.start, self.end = ((settings.frame_start, settings.frame_end)
                                if settings.explicit_range else _scene_range(context.scene))
        self.selected_bones = bool(getattr(context, 'selected_pose_bones', None))
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop_search(self, 'target', context.scene, 'objects')
        row = self.layout.row(align=True)
        row.prop(self, 'start')
        row.prop(self, 'end')
        target = context.scene.objects.get(self.target)
        if target and target.type == 'ARMATURE':
            self.layout.prop(self, 'selected_bones')

    def execute(self, context):
        target = context.scene.objects.get(self.target)
        if not target or self.end <= self.start:
            self.report({'ERROR'}, '请选择物体，并指定有效的起止帧')
            return {'CANCELLED'}
        fields = {'object': target.name, 'start': self.start, 'end': self.end}
        if self.selected_bones:
            names = [bone.name for bone in getattr(context, 'selected_pose_bones', ()) or ()
                     if bone.id_data == target]
            if not names:
                self.report({'ERROR'}, '请在欲烘焙的角色上选中骨骼')
                return {'CANCELLED'}
            fields['bones'] = names
        try:
            result = _run(context, 'bake', **fields)
            if _state(context.scene).failed:
                self.report({'WARNING'}, result.get('message') or '烘焙未通过检查')
                return {'CANCELLED'}
            self.report({'INFO'}, result.get('message') or '已创建烘焙副本')
            return {'FINISHED'}
        except _UI_ERRORS as error:
            _failure(context.scene, error)
            self.report({'ERROR'}, _state(context.scene).receipt['message'])
            return {'CANCELLED'}


class ACW_OT_easing_read_contacts(bpy.types.Operator):
    bl_idname = 'acw.easing_read_contacts'
    bl_label = '读取道具已有握持区间'
    bl_description = '将活动道具上的握持区间加入本次缓动的接触保护'

    @classmethod
    def poll(cls, context):
        setup = getattr(context.active_object, 'acw_prop_contact', None)
        return bool(setup and setup.rig and setup.contacts)

    def execute(self, context):
        from . import easing_contacts

        prop = context.active_object
        try:
            contacts = easing_contacts.discover(context, [prop.name])
        except _UI_ERRORS as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        settings = _settings(context.scene)
        seen = {(item.actor, item.bone, item.prop, item.start, item.end) for item in settings.contacts}
        added = 0
        for row in contacts:
            key = (context.scene.objects.get(row['object']), row['bone'],
                   context.scene.objects.get(row['prop']), row['start'], row['end'])
            if key in seen:
                continue
            item = settings.contacts.add()
            item.actor, item.bone, item.prop, item.start, item.end = key
            seen.add(key)
            added += 1
        _schedule_preview(settings, context)
        self.report({'INFO'}, f'已补入 {added} 个握持区间')
        return {'FINISHED'}


class ACW_OT_easing_pick_preset(bpy.types.Operator):
    bl_idname = 'acw.easing_pick_preset'
    bl_label = '选用自用缓动预设'
    preset_name: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        settings = _settings(context.scene)
        settings.user_preset = self.preset_name
        settings.preset_source = 'LIBRARY'
        settings.strength = 1.0
        settings.reverse = False
        return {'FINISHED'}


class ACW_OT_easing_save_preset(bpy.types.Operator):
    bl_idname = 'acw.easing_save_preset'
    bl_label = '保存当前缓动为预设'
    preset_name: StringProperty(name='预设名', maxlen=64)
    category: StringProperty(name='分类', default='常用', maxlen=48)
    replace: BoolProperty(name='允许替换同名预设')

    def invoke(self, context, _event):
        settings = _settings(context.scene)
        if settings.preset_source == 'LIBRARY':
            self.preset_name = settings.user_preset
        elif settings.preset_source == 'BUILTIN':
            self.preset_name = easing_presets.BUILTINS[settings.preset]
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        settings = _settings(context.scene)
        name = self.preset_name.strip()
        category = self.category.strip()
        try:
            if not name or not category:
                raise ValueError('请填写预设名和分类')
            shape = _preview_shape(settings, _state(context.scene))
            item = {'version': 1, 'presets': {name: {'category': category, 'shape': shape}}}
            _save_library(easing_presets.library_merge(_library(), item, self.replace))
            self.report({'INFO'}, f'已保存「{name}」')
            return {'FINISHED'}
        except _UI_ERRORS as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class ACW_OT_easing_import_presets(bpy.types.Operator, ImportHelper):
    bl_idname = 'acw.easing_import_presets'
    bl_label = '导入缓动预设'
    filename_ext = '.json'
    filter_glob: StringProperty(default='*.json', options={'HIDDEN'})
    replace: BoolProperty(name='允许替换同名预设')

    def draw(self, _context):
        self.layout.prop(self, 'replace')

    def execute(self, _context):
        try:
            path = Path(bpy.path.abspath(self.filepath)).resolve(strict=True)
            incoming = easing_presets.library_load(path)
            combined = easing_presets.library_merge(_library(), incoming, self.replace)
            _save_library(combined)
            self.report({'INFO'}, f'已读取 {len(incoming["presets"])} 个预设')
            return {'FINISHED'}
        except _UI_ERRORS as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class ACW_OT_easing_export_presets(bpy.types.Operator, ExportHelper):
    bl_idname = 'acw.easing_export_presets'
    bl_label = '导出缓动预设'
    filename_ext = '.json'
    filter_glob: StringProperty(default='*.json', options={'HIDDEN'})
    category: StringProperty(name='仅导出此分类', description='留空时导出所有分类')
    overwrite: BoolProperty(name='允许覆盖目标文件')

    def draw(self, _context):
        self.layout.prop(self, 'category')
        self.layout.prop(self, 'overwrite')

    def execute(self, _context):
        try:
            path = Path(bpy.path.abspath(self.filepath)).resolve()
            if path.exists() and not self.overwrite:
                raise ValueError('目标文件已存在，请换名称或明确允许覆盖')
            records = _library()['presets']
            category = self.category.strip()
            entries = {name: item for name, item in records.items() if not category or item['category'] == category}
            if not entries:
                raise ValueError('没有找到可导出的预设')
            easing_presets.library_save(path, {'version': 1, 'presets': entries})
            self.report({'INFO'}, f'已导出 {len(entries)} 个预设')
            return {'FINISHED'}
        except _UI_ERRORS as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


def _curve_icon(shape):
    if _ICONS is None:
        return 0
    signature = json.dumps(shape, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if signature in _ICONS:
        return _ICONS[signature].icon_id
    if len(_ICONS) >= _ICON_LIMIT:
        del _ICONS[next(iter(_ICONS))]
    width, height, margin = 80, 50, 5
    color_background = (0.058, 0.075, 0.091, 1.0)
    color_grid = (0.19, 0.23, 0.26, 1.0)
    color_curve = (0.43, 0.85, 1.0, 1.0)
    points = [(index / 96, easing_presets.sample(shape, index / 96)) for index in range(97)]
    values = [y for _, y in points]
    low, high = min(0.0, min(values)), max(1.0, max(values))
    pixels = list(color_background) * (width * height)

    def put(x, y, color):
        if 0 <= x < width and 0 <= y < height:
            offset = (y * width + x) * 4
            pixels[offset:offset + 4] = color

    def coords(u, v):
        return (round(margin + u * (width - 2 * margin - 1)),
                round(margin + (v - low) / (high - low) * (height - 2 * margin - 1)))

    # Dim reference levels show when the preset anticipates or overshoots.
    for u in (0.0, 0.25, 0.5, 0.75, 1.0):
        x, _ = coords(u, 0)
        for y in range(margin, height - margin):
            put(x, y, color_grid)
    for v in (0.0, 0.5, 1.0):
        _, y = coords(0, v)
        for x in range(margin, width - margin):
            put(x, y, color_grid)
    positions = [coords(u, v) for u, v in points]
    for (x0, y0), (x1, y1) in zip(positions, positions[1:]):
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        for step in range(steps + 1):
            x = round(x0 + (x1 - x0) * step / steps)
            y = round(y0 + (y1 - y0) * step / steps)
            put(x, y, color_curve)
            put(x, y + 1, color_curve)
    image = _ICONS.new(signature)
    image.image_size = (width, height)
    image.image_pixels_float = pixels
    return image.icon_id


def _command(layout, command, text, icon='NONE', **settings):
    operator = layout.operator(ACW_OT_easing_command.bl_idname, text=text, icon=icon)
    operator.command = command
    for field_name, value in settings.items():
        setattr(operator, field_name, value)


def _list_command(layout, command, text='', icon='NONE', index=0):
    operator = layout.operator(ACW_OT_easing_list.bl_idname, text=text, icon=icon)
    operator.command = command
    operator.index = index


def _fold(layout, settings, name, label):
    column = layout.column(align=True)
    showing = getattr(settings, name)
    column.prop(settings, name, text=label, emboss=False,
                icon='TRIA_DOWN' if showing else 'TRIA_RIGHT')
    return column.box() if showing else None


def _wrap(layout, message):
    for line in str(message).splitlines():
        buffer, width = '', 0
        for char in line:
            size = 2 if ord(char) > 255 else 1
            if width + size > 31 and buffer:
                layout.label(text=buffer.strip())
                buffer, width = '', 0
            buffer += char
            width += size
        if buffer.strip():
            layout.label(text=buffer.strip())


def _draw_receipt(layout, session):
    result = session.receipt
    status = result.get('status', '')
    if not result and not session.modified and not session.pending:
        return
    box = layout.box()
    if session.pending or session.validate_at:
        box.label(text='正在更新预览' if session.pending else '等待接触与路径复核', icon='TIME')
    elif session.modified:
        box.label(text='参数已改，请更新预览', icon='INFO')
    elif status in _STAGE_NAMES and _STAGE_NAMES[status]:
        box.label(text=_STAGE_NAMES[status], icon='ERROR' if session.failed else 'INFO')
    if result.get('showing_source'):
        box.label(text='视口正在显示原动作')
    if result.get('validated') and not (session.modified or session.pending or session.validate_at):
        box.label(text='保护点和路径检查通过', icon='CHECKMARK')
    if result.get('message'):
        _wrap(box, result['message'])
    world = result.get('world_path_check') or {}
    if world.get('groups'):
        _wrap(box, f"世界轨迹共核对 {world['samples']} 次，最大位置差 {world['max_position_error_mm']:.3f} 毫米，"
                   f"朝向差 {world['max_rotation_error_deg']:.3f} 度")
    for hold in (result.get('contact_check') or {}).get('contacts', []):
        _wrap(box, f"{hold['object']} · {hold['start']:g}–{hold['end']:g} 帧，"
                   f"握持滑动 {hold['after_slip']['position_mm']:.3f} 毫米，"
                   f"相对原动作最大偏差 {hold['added_drift']['position_mm']:.3f} 毫米")
    counts = result.get('counts') or {}
    if counts:
        if 'channels' in counts:
            box.label(text=f'{counts["channels"]} 条通道')
        entries = [(key, label) for key, label in (('kept', '保留'), ('added', '新增'), ('replaced', '替换')) if key in counts]
        if entries:
            box.label(text='　'.join(f'{label} {counts[key]}' for key, label in entries))
    warnings = result.get('warnings') or ()
    for warning in warnings:
        _wrap(box, warning)
    if status == 'conflict':
        _command(box, 'reopen', '从当前手调继续', 'FILE_REFRESH', basis='current',
                 object_name=session.reopen_object)
        _command(box, 'reopen', '改用保存的原动作', 'BACK', basis='source',
                 object_name=session.reopen_object)


def _draw_library(layout, settings, session):
    row = layout.row(align=True)
    row.enabled = not session.active
    _command(row, 'capture', '复制曲线', 'COPYDOWN')
    _command(row, 'capture_timing', '复制拍点', 'REC')
    if session.captured_shape:
        layout.label(text=f'已复制 {len(session.captured_shape["points"])} 个控制点')
    if settings.timing:
        beats = [f'{item.frame:g}' for item in settings.timing]
        layout.label(text=f'{len(beats)} 个拍点 · ' + ' / '.join(beats[:4]) + ('…' if len(beats) > 4 else ''))
    layout.operator(ACW_OT_easing_save_preset.bl_idname, text='按分类保存预设', icon='ADD')
    row = layout.row(align=True)
    row.operator(ACW_OT_easing_import_presets.bl_idname, text='导入', icon='IMPORT')
    row.operator(ACW_OT_easing_export_presets.bl_idname, text='导出', icon='EXPORT')
    _draw_saved_presets(layout, settings)


def _draw_saved_presets(layout, settings):
    try:
        records = _library()['presets']
    except _UI_ERRORS as error:
        _wrap(layout, error)
        return
    if not records:
        layout.label(text='还没有自用预设')
        return
    layout.prop(settings, 'category_filter', text='', icon='VIEWZOOM')
    query = settings.category_filter.strip().casefold()
    entries = sorted((record['category'], name) for name, record in records.items()
                     if not query or query in record['category'].casefold() or query in name.casefold())
    if not entries:
        layout.label(text='没有匹配的预设')
        return
    page_count = (len(entries) + _PRESET_PAGE_SIZE - 1) // _PRESET_PAGE_SIZE
    page = min(settings.library_page, page_count)
    if page_count > 1:
        row = layout.row(align=True)
        row.prop(settings, 'library_page')
        row.label(text=f'第 {page} / {page_count} 页')
    offset = (page - 1) * _PRESET_PAGE_SIZE
    previous, box = None, None
    for category, name in entries[offset:offset + _PRESET_PAGE_SIZE]:
        if previous != category:
            box = layout.box()
            box.label(text=category)
            previous = category
        icon = _curve_icon(records[name]['shape'])
        command = box.operator(ACW_OT_easing_pick_preset.bl_idname, text=name, icon_value=icon,
                               depress=settings.preset_source == 'LIBRARY' and settings.user_preset == name)
        command.preset_name = name


def _draw_advanced(layout, context, settings, session, shape):
    row = layout.row(align=True)
    _command(row, 'selection', '读取选段', 'RESTRICT_SELECT_OFF')
    _list_command(row, 'preview_range', '取播放范围', 'PREVIEW_RANGE')
    if session.reviewed_selection:
        for item in session.reviewed_selection[:6]:
            frames = item.get('frames') or []
            scope = f' · {len(frames)} 个键' if frames else ''
            _wrap(layout, f'{item.get("object", "")} · {item.get("path", "")} [{item.get("index", 0)}]{scope}')
            if settings.mode == 'add' and frames:
                _wrap(layout, '已有姿势帧 ' + '、'.join(f'{t:g}' for t in frames[:16]) +
                      ('…' if len(frames) > 16 else ''))
        if len(session.reviewed_selection) > 6:
            layout.label(text=f'其余 {len(session.reviewed_selection) - 6} 条通道')

    layout.separator()
    layout.label(text='保护姿势与接触')
    _list_command(layout, 'lock', '锁定当前帧', 'LOCKED')
    for index, item in enumerate(settings.locks):
        row = layout.row(align=True)
        row.prop(item, 'frame')
        _list_command(row, 'remove_lock', icon='X', index=index)
    layout.operator(ACW_OT_easing_contact.bl_idname, text='补标接触区间', icon='ADD')
    if ACW_OT_easing_read_contacts.poll(context):
        layout.operator(ACW_OT_easing_read_contacts.bl_idname, icon='IMPORT')
    for index, item in enumerate(settings.contacts):
        box = layout.box()
        row = box.row(align=True)
        row.label(text=f'{item.actor.name if item.actor else "角色已移除"} · {item.bone}')
        _list_command(row, 'remove_contact', icon='X', index=index)
        box.label(text=item.prop.name if item.prop else '道具已移除')
        row = box.row(align=True)
        row.prop(item, 'start')
        row.prop(item, 'end')

    if settings.mode == 'add' and shape and len(shape['points']) > 2:
        layout.separator()
        layout.label(text='手动指定转折对应帧')
        for index, point in enumerate(shape['points'][:8], 1):
            u, v = point['co']
            layout.label(text=f'{index} · 时间 {u:.0%} · 幅度 {v:.0%}')
        if len(shape['points']) > 8:
            layout.label(text=f'共 {len(shape["points"])} 个控制点')
        _list_command(layout, 'map', '指定控制点与帧', 'ADD')
        for index, turn in enumerate(settings.turns):
            row = layout.row(align=True)
            row.label(text=f'点 {turn.point}')
            row.prop(turn, 'frame', text='')
            _list_command(row, 'map_at_playhead', icon='TIME', index=index)
            _list_command(row, 'remove_map', icon='X', index=index)
    if settings.mode == 'dense':
        _wrap(layout, '先锁定必保姿势和接触区间，再预览剩余采样的重排结果。')

    layout.separator()
    row = layout.row()
    row.enabled = not session.active
    row.operator(ACW_OT_easing_bake.bl_idname, icon='ACTION')
    if not session.active and ACW_OT_strip_ease.poll(context):
        layout.operator(ACW_OT_strip_ease.bl_idname,icon='NLA')


def _draw_shape(layout, settings, session):
    layout.row(align=True).prop(settings, 'preset_source', expand=True)
    if settings.preset_source == 'BUILTIN':
        layout.prop(settings, 'preset', text='')
    elif settings.preset_source == 'LIBRARY':
        layout.label(text=settings.user_preset or '请选择自用预设')
        if not settings.show_library:
            _draw_saved_presets(layout, settings)

    shape = None
    try:
        shape = _preview_shape(settings, session)
        layout.template_icon(icon_value=_curve_icon(shape), scale=4.2)
    except _UI_ERRORS as error:
        _wrap(layout, error)
    row = layout.row(align=True)
    row.prop(settings, 'reverse', toggle=True)
    row.prop(settings, 'strength', slider=True)

    overshoots = bool(shape and shape.get('value_mode') != 'return' and
                      any(not 0.0 <= v <= 1.0 for _, v in easing_curves.turns(shape)))
    if overshoots:
        layout.prop(settings, 'allow_overshoot')
        if settings.allow_overshoot:
            _wrap(layout, '越过原范围可能提前接触，请查看预览提示。')
        else:
            _wrap(layout, '当前预设会越过原动作范围。')

    options = _fold(layout, settings, 'show_options', '曲线参数')
    if options is not None:
        options.prop(settings, 'live')
        if settings.preset_source == 'BUILTIN':
            if settings.preset in _EFFECT_PRESETS:
                options.prop(settings, 'override_effect')
                if settings.override_effect:
                    options.prop(settings, 'amplitude')
                    options.prop(settings, 'duration', slider=True)
                    if settings.preset in _REPEATING_PRESETS:
                        options.prop(settings, 'count')
            else:
                options.prop(settings, 'override_handles')
                if settings.override_handles:
                    options.prop(settings, 'ease_start', slider=True)
                    options.prop(settings, 'ease_end', slider=True)
        if not overshoots:
            options.prop(settings, 'allow_overshoot')
    return shape


class _EasingPanel:
    bl_label = '缓动与节奏'
    bl_region_type = 'UI'
    bl_category = _TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return bool(context.scene and not context.scene.library and
                    getattr(context.space_data, 'mode', None) != 'DRIVERS')

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        settings, session = _settings(scene), _SESSIONS.get(scene.as_pointer()) or _Session()
        layout.use_property_split = False

        range_row = layout.row(align=True)
        range_row.prop(settings, 'explicit_range', toggle=True)
        if settings.explicit_range:
            row = layout.row(align=True)
            row.prop(settings, 'frame_start')
            _list_command(row, 'range_start', icon='TIME')
            row = layout.row(align=True)
            row.prop(settings, 'frame_end')
            _list_command(row, 'range_end', icon='TIME')
        elif not session.active:
            layout.label(text='在曲线编辑器中选择关键帧')

        layout.prop(settings, 'mode')
        shape = None
        if settings.mode not in {'stamp', 'retime'}:
            shape = _draw_shape(layout, settings, session)
        elif settings.timing:
            layout.label(text=f'已有 {len(settings.timing)} 个拍点')
        else:
            _command(layout, 'capture_timing', '先复制拍点', 'COPYDOWN')

        row = layout.row(align=True)
        _command(row, 'preview', '更新预览' if session.active else '预览选段', 'PLAY')
        if session.active:
            _command(row, 'compare', '看预览' if session.comparing_source else '看原动作', 'ARROW_LEFTRIGHT')
            row = layout.row(align=True)
            commit = row.row(align=True)
            commit.enabled = not (session.failed or session.modified or session.validate_at)
            commit.operator(ACW_OT_easing_commit.bl_idname, icon='CHECKMARK')
            _command(row, 'cancel', '取消', 'CANCEL')
        _draw_receipt(layout, session)
        if not session.active and session.receipt.get('status') != 'conflict':
            _command(layout, 'reopen', '读取上次方案', 'FILE_REFRESH')
            obj = context.active_object
            animation = obj.animation_data if obj else None
            action = animation.action if animation else None
            if action and action.get('acw_easing_v1'):
                _command(layout, 'reopen', '读取所选物体的方案', 'ACTION', object_name=obj.name)

        library = _fold(layout, settings, 'show_library', '曲线与拍点复用')
        if library is not None:
            _draw_library(library, settings, session)
        advanced = _fold(layout, settings, 'show_advanced', '转折、保护与烘焙')
        if advanced is not None:
            _draw_advanced(advanced, context, settings, session, shape)


class ACW_PT_easing_graph(_EasingPanel, bpy.types.Panel):
    bl_idname = 'ACW_PT_easing_graph'
    bl_space_type = 'GRAPH_EDITOR'


class ACW_PT_easing_viewport(_EasingPanel, bpy.types.Panel):
    bl_idname = 'ACW_PT_easing_viewport'
    bl_space_type = 'VIEW_3D'


_CLASSES = (
    ACW_PG_easing_lock, ACW_PG_easing_contact, ACW_PG_easing_turn, ACW_PG_easing_settings,
    ACW_OT_easing_command, ACW_OT_easing_commit, ACW_OT_easing_list, ACW_OT_easing_contact,
    ACW_OT_easing_read_contacts, ACW_OT_strip_ease, ACW_OT_easing_bake, ACW_OT_easing_pick_preset,
    ACW_OT_easing_save_preset, ACW_OT_easing_import_presets, ACW_OT_easing_export_presets,
    ACW_PT_easing_graph, ACW_PT_easing_viewport,
)
_HANDLERS = (bpy.app.handlers.load_pre, bpy.app.handlers.save_pre,
             bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre)


def register():
    global _ICONS
    if _REGISTERED_CLASSES or hasattr(bpy.types.Scene, _SCENE_PROPERTY):
        raise RuntimeError('缓动界面已注册')
    try:
        for cls in _CLASSES:
            bpy.utils.register_class(cls)
            _REGISTERED_CLASSES.append(cls)
        setattr(bpy.types.Scene, _SCENE_PROPERTY, PointerProperty(type=ACW_PG_easing_settings))
        _ICONS = bpy.utils.previews.new()
        for handlers in _HANDLERS:
            handlers.append(_invalidate_sessions)
    except Exception:
        unregister()
        raise


def unregister():
    global _ICONS
    _invalidate_sessions(None)
    for handlers in _HANDLERS:
        if _invalidate_sessions in handlers:
            handlers.remove(_invalidate_sessions)
    if _ICONS is not None:
        bpy.utils.previews.remove(_ICONS)
        _ICONS = None
    if hasattr(bpy.types.Scene, _SCENE_PROPERTY):
        delattr(bpy.types.Scene, _SCENE_PROPERTY)
    while _REGISTERED_CLASSES:
        bpy.utils.unregister_class(_REGISTERED_CLASSES[-1])
        _REGISTERED_CLASSES.pop()

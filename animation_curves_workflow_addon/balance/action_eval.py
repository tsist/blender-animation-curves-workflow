"""Bind measurements to the actual evaluated Action/Slot or NLA stack."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

import bpy

from .. import native
from . import writeback


def _slot(holder):
    slot = getattr(holder, 'action_slot', None)
    return slot.identifier if slot else None


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                      separators=(',', ':')).encode('utf-8')).hexdigest()


def playback(rig, *, curves=True):
    """Use named strips and real slot data. No dependency on area selection."""
    ad = rig.animation_data
    state = dict(rig=rig.name, action=None, slot=None, tracks=[])
    if not ad:
        return state

    def describe(holder):
        act = holder.action
        slot = _slot(holder)
        fields = {'action': act.name if act else None, 'slot': slot}
        if curves and act:
            fields['fingerprint'] = writeback.action_curve_fingerprint(act, slot)
        return fields

    if ad.action:
        state.update(describe(ad))
        state.update(blend=ad.action_blend_type, influence=round(ad.action_influence, 6),
                     extrapolation=ad.action_extrapolation)
    if ad.use_nla:
        solo = any(tr.is_solo for tr in ad.nla_tracks)
        for tr in ad.nla_tracks:
            if tr.mute or (solo and not tr.is_solo):
                continue
            strips = []
            for st in tr.strips:
                if st.mute:
                    continue
                item = describe(st)
                item.update(name=st.name, blend=st.blend_type, extrapolation=st.extrapolation,
                            animated_time=st.use_animated_time, reverse=st.use_reverse,
                            animated_influence=st.use_animated_influence)
                for key in ('frame_start', 'frame_end', 'action_frame_start', 'action_frame_end',
                            'scale', 'repeat', 'blend_in', 'blend_out'):
                    item[key] = round(float(getattr(st, key)), 6)
                if not st.use_animated_influence:
                    item['influence'] = round(st.influence, 6)
                strips.append(item)
            if strips:
                state['tracks'].append({'track': tr.name, 'strips': strips})
    return state


def identity(context, rig, *, standalone=False):
    scene = context.scene
    state = playback(rig)
    return dict(mode='action' if standalone else 'stack', action=state['action'], slot=state['slot'],
                scene=scene.name, layer=context.view_layer.name, fps=scene.render.fps,
                fps_base=float(scene.render.fps_base), scale=float(scene.unit_settings.scale_length),
                gravity=list(scene.gravity), gravity_enabled=scene.use_gravity, playback_sha256=_digest(state))


def find_action(name, slot, expected=None):
    action = bpy.data.actions.get(name) if name else None
    chosen = next((x for x in action.slots if x.identifier == slot), None) if action else None
    if not action or not chosen:
        native.fail('NOT_FOUND', '创作动作或槽已缺失', {'action': name, 'slot': slot})
    if expected and writeback.action_curve_fingerprint(action, slot) != expected:
        native.fail('CONFLICT', '创作动作已被编辑，请重新检测')
    return action, chosen


def activate(rig, action, slot):
    """Use only in a private observer or inside isolated_action()."""
    ad = rig.animation_data or rig.animation_data_create()
    if ad.use_tweak_mode or any(t.is_solo for t in ad.nla_tracks):
        native.fail('CONFLICT', '请先结束 NLA 单独编辑或独奏')
    for tr in ad.nla_tracks:
        tr.mute = True
    ad.action = action
    ad.action_slot = slot
    ad.action_blend_type = 'REPLACE'
    ad.action_influence = 1.0
    ad.action_extrapolation = 'HOLD'


@contextmanager
def isolated_action(context, rig, action, slot):
    """Measure a standalone clip without changing what the user is playing."""
    scene = context.scene
    old_time = scene.frame_current, scene.frame_subframe
    created = rig.animation_data is None
    ad = rig.animation_data or rig.animation_data_create()
    old = (ad.action, ad.action_slot, ad.action_blend_type, ad.action_influence, ad.action_extrapolation)
    mutes = [(track, track.mute) for track in ad.nla_tracks]
    try:
        activate(rig, action, slot)
        yield
    finally:
        ad.action = old[0]
        if old[0] is not None:
            ad.action_slot = old[1]
        ad.action_blend_type, ad.action_influence, ad.action_extrapolation = old[2:]
        for track, muted in mutes:
            track.mute = muted
        if created:
            rig.animation_data_clear()
        scene.frame_set(old_time[0], subframe=old_time[1])


def require_matching(context, rig, source, *, file_verified=False):
    if not rig or rig.type != 'ARMATURE' or rig.name != source.get('object'):
        raise ValueError('角色不匹配，请选择检测时使用的角色')
    if not file_verified:
        saved = Path(bpy.data.filepath)
        if not source.get('sha256') or not saved.is_file():
            raise ValueError('缺少可验证的工程来源，请先对当前动作重新检测')
        with saved.open('rb') as f:
            checksum = hashlib.file_digest(f, 'sha256').hexdigest()
        if checksum != source['sha256']:
            raise ValueError('检测记录属于其他工程版本，请重新检测')
    expected = source.get('evaluation')
    if expected:
        current = identity(context, rig, standalone=expected.get('mode') == 'action')
        if current != expected:
            if expected.get('mode') == 'action':
                raise ValueError(f"请先单独启用 {expected['action']} 的 {expected['slot']} 槽并静音其他层，或重新检测")
            raise ValueError('动作、槽、分层或场景时钟已经变化，请重新检测')
    elif bpy.data.is_dirty:
        raise ValueError('旧版检测缺少动作标识，当前工程有未保存的更改，请重新检测')


def require_matching_frame(context, rig, source, row, settings):
    """One pose on explicit load only. A saved file hash cannot see unkeyed edits."""
    from math import dist
    from mathutils import Vector
    from .c94 import ANATOMY
    from .core.mass import segment_com
    from .batch import _surface_fingerprints, _inspect_surfaces

    if not source.get('evaluation'):
        return  # Legacy jobs already require a clean file in require_matching().
    scale = context.scene.unit_settings.scale_length
    dg = context.evaluated_depsgraph_get()
    surfaces = source.get('surfaces') or []
    expected = source.get('surface_fingerprints')
    if expected is not None and _surface_fingerprints(context, surfaces) != expected:
        raise ValueError('支撑面已修改，请重新检测')
    if surfaces and expected is None:
        # Older v1 analyses include measured planes, seats or floor height.
        seat = source.get('seat')
        if seat:
            from . import seat_surface
            seat_surface.verify_seat(context.scene, dg, seat)
        else:
            planes = _inspect_surfaces(context, dg, surfaces, scale)
            saved = settings.get('measured_surfaces')
            if saved:
                by_id = {x['id']: x for x in planes['planes']}
                for item in saved:
                    actual = by_id.get(item['id'])
                    if not actual or any(dist(item[k], actual[k]) > .001 for k in ('normal', 'origin', 'bounds') if k in item):
                        raise ValueError('支撑面已移动，请重新检测')
            elif abs(planes['ground_z_m'] - source['ground_z_m']) > .001:
                raise ValueError('地面高度已改变，请重新检测')
    if not row:
        if bpy.data.is_dirty:
            raise ValueError('当前时刻没有采样，请切回已采样帧再载入')
        return
    ev = rig.evaluated_get(dg)
    points = {}
    for role, name in ANATOMY.items():
        bone = ev.pose.bones[name]
        points[role] = {k: list(scale * (ev.matrix_world @ getattr(bone, k))) for k in ('head', 'tail')}
    measured = row['mass']
    current = segment_com(points, profile=measured['profile'], overrides=settings.get('segment_overrides'))
    for role, sample in current['segments'].items():
        if dist(sample['com_world'], measured['segments'][role]['com_world']) > .001:
            raise ValueError('当前姿势与检测记录不符，请重新检测')
    props = {x['object']: x for x in source.get('props', [])}
    for load in measured.get('loads', []):
        name = load['object']
        obj = context.view_layer.objects.get(name)
        if not obj or name not in props:
            raise ValueError('持物对象已改变，请重新检测')
        world = obj.evaluated_get(dg).matrix_world
        pos = scale * world.translation + world.to_3x3() @ Vector(props[name]['center_local_m'])
        if dist(pos, load['com_world']) > .001:
            raise ValueError('持物位置已改变，请重新检测')


def prepare_observer(context, rig, source):
    """A private viewport opens its own disposable copy, never the artist's session."""
    evaluation = source.get('evaluation') or {}
    if evaluation.get('mode') == 'action':
        activate(rig, *find_action(evaluation['action'], evaluation['slot']))
    require_matching(context, rig, source, file_verified=True)

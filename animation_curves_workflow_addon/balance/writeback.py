"""Safe NLA correction layer and Action writeback for animation.balance.v1.

Pure bpy + numpy + stdlib + internal production_layers helpers (no scipy dependency).
Never overwrites manual edits on top of a prior managed layer, never stacks
duplicate balance revisions in the same frame range, supports real full-NLA
stack baking, contact-aware key simplification with post-check fallback, and
always verifies mute-off / restore-on / outside-window stability before
reporting committed.
"""
from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from typing import Any

import bpy
import numpy as np

from .. import native, production_layers
from ..production_slot import _slot_bags

BALANCE_META = '_acw_balance_v1'
TOL_MM = 0.01  # 0.01 mm for same-process mute/restore/outside checks
BAKE_PARITY_TOL_MM = 0.2
SIMPLIFY_TOL_MM = 0.5


def allowed_control_names(rig) -> set[str]:
    """Return the C94 animation controls, never inferred from arbitrary Action paths.

    C94 has non-deforming relay bones too (notably 脚趾.L/R). Do not use
    collection visibility as permission: an animator may expose the internals.
    """
    from .c94 import CORE, pose

    mapping = pose._detect_c94(rig)
    if not mapping:
        native.fail('UNSUPPORTED', 'Balance writeback requires a mapped C94 rig')
    candidates = set(CORE.values()) | set(mapping.role_to_bone.values())
    for spec in mapping.ik_specs.values():
        candidates.update((spec.target_bone, spec.pole_bone, getattr(spec, 'twist_bone', None)))
    # The verified pose-seed hair roots and grip controls.
    candidates.update(f'后发-{n:02}' for n in (1, 9, 16, 23, 29, 36, 42, 49, 56, 62, 69, 77))
    candidates.update(('左侧发-01', '右侧发-01'))
    for side in 'LR':
        candidates.update(f'掌骨{i}.{side}' for i in (1, 2, 5))
        for finger in ('大拇指', '食指', '中指', '无名指', '小拇指'):
            candidates.add(f'{finger}IK.{side}')
            candidates.update(f'{finger}{i}.{side}' for i in range(1, 3 if finger == '大拇指' else 4))
    allowed = set()
    for name in candidates:
        pb = rig.pose.bones.get(name) if name else None
        if pb is None or pb.bone.use_deform:
            continue
        if any(any(mark in col.name for mark in ('形变', '变形', '接续', '传递', '机制', '物理骨骼'))
               for col in pb.bone.collections):
            continue
        allowed.add(name)
    return allowed


def _check_control_paths(rig, paths) -> set[str]:
    allowed = allowed_control_names(rig)
    targets = set()
    for path in set(paths):
        prefix, _, prop = path.rpartition('.')
        if (not prefix.startswith('pose.bones["') or not prefix.endswith('"]')
                or prop not in ('location', 'scale', 'rotation_euler', 'rotation_quaternion')):
            native.fail('INVALID_REQUEST', 'Balance requires native pose transforms', {'path': path})
        name = prefix[12:-2]
        if name not in allowed or rig.pose.bones[name].path_from_id(prop) != path:
            native.fail('CONFLICT', 'Balance writes only mapped C94 controls', {'path': path})
        targets.add(name)
    return targets


def _canonical_hash(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def load_meta(obj) -> dict[str, Any]:
    raw = obj.get(BALANCE_META)
    if raw is None:
        return {'schema': 'balance.writeback_meta.v1', 'revisions': []}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        native.fail('CONFLICT', 'Corrupted balance writeback metadata', {'error': str(exc)})
    if not isinstance(data, dict) or not isinstance(data.get('revisions'), list):
        native.fail('CONFLICT', 'Invalid balance writeback metadata layout')
    return data


def _save_meta(obj, meta: dict[str, Any]) -> None:
    obj[BALANCE_META] = json.dumps(meta, sort_keys=True, ensure_ascii=False)


def action_curve_fingerprint(action, slot_identifier: str | None = None) -> str:
    """Hash all curves & keyframe coordinates/values of an action slot."""
    if action is None:
        return _canonical_hash({'empty': True})
    rows = []
    bags = _slot_bags(action)
    target_ids = [slot_identifier] if (slot_identifier and slot_identifier in bags) else sorted(bags)
    for sid in target_ids:
        _, bag = bags[sid]
        if bag is None:
            continue
        for fc in sorted(bag.fcurves, key=lambda c: (c.data_path, c.array_index)):
            keys = [
                [round(float(k.co.x), 6), round(float(k.co.y), 6), k.interpolation]
                for k in fc.keyframe_points
            ]
            rows.append({'slot': sid, 'path': fc.data_path, 'index': int(fc.array_index),
                         'mute': bool(fc.mute), 'keys': keys})
    return _canonical_hash(rows)


def check_shared_action_safety(obj, base_name: str | None) -> None:
    """Refuse to mutate an Action or Slot shared by another object in bpy.data."""
    if not base_name:
        return
    action = bpy.data.actions.get(base_name)
    if action is None:
        return
    users = []
    for other in bpy.data.objects:
        if other == obj or other.animation_data is None:
            continue
        ad = other.animation_data
        if ad.action == action:
            users.append(other.name)
            continue
        for tr in ad.nla_tracks:
            for st in tr.strips:
                if st.action == action:
                    users.append(other.name)
                    break
    if users:
        native.fail('CONFLICT', 'Target base Action is shared by other objects',
                    {'action': base_name, 'shared_with': sorted(set(users))})


def resolve_base_descriptor(obj, base_spec: dict[str, Any] | None) -> dict[str, Any]:
    """Locate the effective base Action & Slot even after NLA promotion."""
    anim = obj.animation_data
    if base_spec is None:
        return {'action': None, 'slot': None, 'track': None, 'strip': None, 'kind': 'none'}
    req_action = base_spec['action']
    req_slot = base_spec['slot']
    req_track = base_spec.get('track')
    req_strip = base_spec.get('strip')

    if anim is None:
        native.fail('NOT_FOUND', 'Target object has no animation_data', {'object': obj.name})
    if anim.use_tweak_mode:
        native.fail('CONFLICT', 'Target rig is currently in NLA tweak mode')
    if any(tr.is_solo for tr in anim.nla_tracks):
        native.fail('CONFLICT', 'Solo NLA track active; refusing implicit composition')

    # Only a currently contributing, unambiguous base is eligible. In
    # particular a muted old revision can never supply an active base.
    if base_spec.get('cycle', 0) != 0:
        native.fail('CONFLICT', 'Cyclic NLA input requires a separate bake')
    active = anim.action and anim.action.name == req_action
    matches = [(tr, st) for tr in anim.nla_tracks if anim.use_nla and not tr.mute
               and (not req_track or tr.name == req_track) for st in tr.strips
               if not st.mute and st.action and st.action.name == req_action
               and (not req_strip or st.name == req_strip)
               and st.action_slot and st.action_slot.identifier == req_slot]
    if len(matches) + int(bool(not req_track and active and anim.action_slot and
                               anim.action_slot.identifier == req_slot)) > 1:
        native.fail('CONFLICT', 'Ambiguous NLA base. Specify an active track and strip')
    if not req_track and active and not matches:
        if anim.action_influence <= 0:
            native.fail('CONFLICT', 'The selected active Action is disabled')
        slot = anim.action_slot
        if slot is None or slot.identifier != req_slot:
            native.fail('CONFLICT', 'Active Action Slot differs from requested base',
                        {'expected': req_slot, 'observed': slot.identifier if slot else None})
        return {
            'action': anim.action.name, 'slot': slot.identifier,
            'track': None, 'strip': None, 'kind': 'active_action',
            'fingerprint': action_curve_fingerprint(anim.action, slot.identifier),
        }

    if matches:
        tr, st = matches[0]
        if st.repeat != 1 or st.use_animated_time or st.use_reverse:
            native.fail('CONFLICT', 'Cyclic/reversed/retimed NLA base strip requires explicit bake first',
                        {'track': tr.name, 'strip': st.name, 'repeat': float(st.repeat)})
        return {
            'action': st.action.name, 'slot': st.action_slot.identifier,
            'track': tr.name, 'strip': st.name, 'kind': 'nla_strip',
            'fingerprint': action_curve_fingerprint(st.action, st.action_slot.identifier),
        }
    if any(st.action and st.action.name == req_action for tr in anim.nla_tracks for st in tr.strips):
        native.fail('CONFLICT', 'No active strip matches the requested track, strip and slot')
    native.fail('NOT_FOUND', 'Requested base Action/Slot not found on target object',
                {'object': obj.name, 'base': base_spec})


def check_stale_revision(obj, prior_receipt: dict[str, Any] | None, *, role: str = 'reuse') -> dict[str, Any] | None:
    """Verify prior managed layer still matches its recorded curve fingerprint (no unrecorded manual edit)."""
    meta = load_meta(obj)
    revs = meta['revisions']
    prior_edit = ((prior_receipt or {}).get('report') or {}).get('result', {}).get('edit') or {}
    prior_layer = prior_edit.get('layer')

    if not revs:
        if prior_receipt is not None and prior_layer:
            native.fail(
                'CONFLICT',
                'Balance writeback metadata (_acw_balance_v1) is missing despite prior managed layer',
                {'expected_layer': prior_layer, 'role': role},
            )
        return None

    last = revs[-1]
    layer_name = last.get('layer')
    if layer_name and obj.animation_data is None:
        native.fail('CONFLICT', 'The recorded correction stack no longer exists')
    if layer_name and obj.animation_data:
        tr = obj.animation_data.nla_tracks.get(layer_name)
        if tr is None or len(tr.strips) != 1 or tr.strips[0].action is None:
            native.fail('CONFLICT', 'Prior managed balance layer was removed or altered', {'layer': layer_name})
        st = tr.strips[0]
        if prior_layer and (tr.mute or st.mute or not obj.animation_data.use_nla):
            native.fail('CONFLICT', 'Prior balance revision is disabled', {'layer': layer_name})
        if st.action.name != last.get('action'):
            native.fail('CONFLICT', 'Prior managed balance layer Action was replaced manually',
                        {'layer': layer_name, 'expected': last.get('action'), 'observed': st.action.name})
        cur_fp = action_curve_fingerprint(st.action, st.action_slot.identifier if st.action_slot else None)
        if cur_fp != last.get('layer_fingerprint'):
            native.fail('CONFLICT', 'Prior managed balance layer was manually edited; inspect before revising',
                        {'layer': layer_name, 'expected_sha': last.get('layer_fingerprint'), 'observed_sha': cur_fp})

    if prior_receipt is not None and prior_layer:
        # Match requested layer against recorded metadata; allow inspecting older revision only if unchanged.
        if layer_name and prior_layer != layer_name:
            if role == 'verify_job':
                match = next((r for r in revs if r.get('layer') == prior_layer), None)
                if match is None:
                    native.fail('CONFLICT', 'Requested prior job layer not found in metadata',
                                {'requested': prior_layer, 'latest': layer_name})
                tr_m = obj.animation_data.nla_tracks.get(prior_layer) if obj.animation_data else None
                if (tr_m is None or tr_m.mute or len(tr_m.strips) != 1 or tr_m.strips[0].mute
                        or tr_m.strips[0].action is None):
                    native.fail('CONFLICT', 'Verified prior managed layer was removed', {'layer': prior_layer})
                st_m = tr_m.strips[0]
                fp_m = action_curve_fingerprint(st_m.action, st_m.action_slot.identifier if st_m.action_slot else None)
                if fp_m != match.get('layer_fingerprint'):
                    native.fail('CONFLICT', 'Verified prior managed layer was manually edited',
                                {'layer': prior_layer})
            else:
                native.fail('CONFLICT', 'Requested prior job layer does not match latest revision on target rig',
                            {'requested': prior_layer, 'latest': layer_name})
    return last


def snapshot_bone_world(context, rig, frames: list[float], bone_names: list[str], *,
                        include_basis: bool = False, torso_axes=None) -> dict[float, dict]:
    scene = context.scene
    saved = (scene.frame_current, scene.frame_subframe)
    out = {}
    try:
        for f in frames:
            fl = math.floor(f)
            scene.frame_set(fl, subframe=f - fl)
            dg = context.evaluated_depsgraph_get()
            ev = rig.evaluated_get(dg)
            W = ev.matrix_world
            row = {}
            for name in bone_names:
                pb = ev.pose.bones.get(name)
                if pb is not None:
                    p = W @ pb.head
                    row[name] = (float(p.x), float(p.y), float(p.z))
                    if include_basis:
                        # A joint can rotate while its head stays still. Probe
                        # its three axes at a 10 cm lever and local transform.
                        scale = float(scene.unit_settings.scale_length)
                        row[name] = tuple(p * scale)
                        mat = W @ pb.matrix
                        basis = pb.matrix_basis
                        if torso_axes is not None and name == '躯干':
                            # Angular pose is already in pb.matrix. Only the
                            # parent/rest transform acts on the location delta.
                            axes = (mat @ basis.inverted_safe() if pb.bone.use_local_location
                                    else W @ pb.parent.matrix if pb.parent else W)
                            torso_axes[f] = np.asarray(axes.to_3x3(), dtype=float) * scale
                        for i in range(3):
                            row[(name, i)] = tuple(mat.col[i].xyz * .1)
                            row[(name, 'local', i)] = tuple(basis.col[i].xyz * .1)
                        row[(name, 'local')] = tuple(basis.translation * scale)
            out[f] = row
    finally:
        scene.frame_set(saved[0], subframe=saved[1])
    return out


def max_world_diff_mm(a: dict, b: dict, frames: list[float] | None = None) -> float:
    worst = 0.0
    keys = frames if frames is not None else sorted(set(a) & set(b))
    for f in keys:
        ra, rb = a.get(f, {}), b.get(f, {})
        for bone in set(ra) & set(rb):
            pa, pb = ra[bone], rb[bone]
            d = math.sqrt((pa[0] - pb[0]) ** 2 + (pa[1] - pb[1]) ** 2 + (pa[2] - pb[2]) ** 2) * 1000.0
            if d > worst:
                worst = d
    return worst


def _full_frame_grid(lo: float, hi: float) -> list[float]:
    if lo == hi:
        return [float(lo)]
    pts = [float(lo)]
    k = math.floor(lo) + 1
    while k < hi:
        pts.append(float(k))
        k += 1
    if pts[-1] < float(hi):
        pts.append(float(hi))
    return pts


def _rdp_keep(xs: np.ndarray, ys: np.ndarray, tol: float, locked_idx: set[int]) -> list[int]:
    """Pure-NumPy Ramer-Douglas-Peucker index selection respecting locked indices."""
    n = len(xs)
    if n <= 2:
        return list(range(n))
    mandatory = sorted({0, n - 1, *(i for i in locked_idx if 0 <= i < n)})
    keep = set(mandatory)
    for seg_a, seg_b in zip(mandatory, mandatory[1:]):
        stack = [(seg_a, seg_b)]
        while stack:
            a, b = stack.pop()
            if b <= a + 1:
                continue
            dx = xs[b] - xs[a]
            dy = ys[b] - ys[a]
            if abs(dx) < 1e-12:
                errs = np.abs(ys[a + 1:b] - ys[a])
            else:
                t = (xs[a + 1:b] - xs[a]) / dx
                interp = ys[a] + t * dy
                errs = np.abs(ys[a + 1:b] - interp)
            rel = int(np.argmax(errs))
            if float(errs[rel]) > tol:
                mid = a + 1 + rel
                keep.add(mid)
                stack.append((a, mid))
                stack.append((mid, b))
    return sorted(keep)


def simplify_channels(
    channels: list[dict[str, Any]],
    lock_frames: set[float],
    *,
    tol_pos: float = 0.0004,
    tol_rot: float = 0.0015,
) -> list[dict[str, Any]]:
    """Contact-aware RDP simplification that preserves endpoints, protected, and transition frames.

    Groups quaternion / axis-angle components together so all four channels keep
    identical keyframe timestamps (required by production_layers.apply).
    """
    quat_groups: dict[str, dict[int, dict[str, Any]]] = {}
    others: list[dict[str, Any]] = []
    for ch in channels:
        if 'rotation_quaternion' in ch['path'] or 'rotation_axis_angle' in ch['path']:
            quat_groups.setdefault(ch['path'], {})[int(ch['index'])] = ch
        else:
            others.append(ch)

    out = []
    for ch in others:
        keys = ch.get('keys') or []
        if len(keys) <= 2 or ch.get('interpolation', 'LINEAR') != 'LINEAR':
            out.append(ch)
            continue
        xs = np.array([float(k['frame']) for k in keys], dtype=float)
        ys = np.array([float(k['value']) for k in keys], dtype=float)
        locked = {i for i, x in enumerate(xs) if any(abs(x - lf) < 1e-5 for lf in lock_frames)}
        tol = tol_rot if ('rotation' in ch['path']) else tol_pos
        kept = _rdp_keep(xs, ys, tol, locked)
        out.append({**ch, 'keys': [keys[i] for i in kept]})

    for path, comp_map in quat_groups.items():
        if set(comp_map) != {0, 1, 2, 3}:
            out.extend(comp_map.values())
            continue
        ref_keys = comp_map[0].get('keys') or []
        n = len(ref_keys)
        if (n <= 2 or any(comp_map[i].get('interpolation', 'LINEAR') != 'LINEAR' for i in range(4))
                or any(len(comp_map[i].get('keys') or []) != n for i in range(4))):
            out.extend(comp_map[i] for i in range(4))
            continue
        xs = np.array([float(k['frame']) for k in ref_keys], dtype=float)
        locked = {i for i, x in enumerate(xs) if any(abs(x - lf) < 1e-5 for lf in lock_frames)}
        keep_union = set()
        for i in range(4):
            ys = np.array([float(k['value']) for k in comp_map[i]['keys']], dtype=float)
            keep_union.update(_rdp_keep(xs, ys, tol_rot, locked))
        kept = sorted(keep_union)
        for i in range(4):
            ks = comp_map[i]['keys']
            out.append({**comp_map[i], 'keys': [ks[j] for j in kept]})
    return out


def _channel_key_count(channels: list[dict[str, Any]]) -> int:
    return sum(len(ch.get('keys') or ()) for ch in channels)


def _unique_action_name(desired_name: str) -> str:
    name = desired_name
    i = 1
    while bpy.data.actions.get(name) is not None:
        name = f'{desired_name}.{i:03d}'
        i += 1
    return name


def _create_bake_copy(
    rig,
    source_action,
    desired_name: str,
    *,
    context=None,
    start: float | None = None,
    end: float | None = None,
    bone_names: list[str] | None = None,
    protected_frames=(),
) -> str:
    """Create a standalone unattached baked Action copy.

    When context/start/end are provided, evaluates the full active NLA stack on
    every frame in [start, end] for all allowed C94 native control bones (or
    bone_names) and verifies pose parity against the live stack before returning.
    """
    name = _unique_action_name(desired_name)
    allowed = allowed_control_names(rig)
    if context is None or start is None or end is None:
        _check_control_paths(rig, (fc.data_path for _, bag in _slot_bags(source_action).values()
                                   if bag is not None for fc in bag.fcurves))
        copied = source_action.copy()
        copied.name = name
        copied.use_fake_user = True
        return copied.name

    scene = context.scene
    protected = {float(f) for f in protected_frames if start <= f <= end}
    frames = sorted(set(_full_frame_grid(float(start), float(end))) | protected)
    if not bone_names:
        bone_names = sorted(allowed)
    elif not set(bone_names) <= allowed:
        native.fail('CONFLICT', 'Baking requires native C94 controls',
                    {'unsupported': sorted(set(bone_names) - allowed)})

    # Explicit neutral axes in the source remain meaningful on another
    # pose. Do not silently drop one component from a rotation group.
    ad = rig.animation_data
    sources = [ad] if ad and ad.action else []
    if ad and ad.use_nla:
        sources.extend(st for tr in ad.nla_tracks if not tr.mute
                       for st in tr.strips if not st.mute and st.action)
    keyed = set()
    for source in sources:
        bag = _strip_channelbag(source)
        if bag is not None:
            keyed.update((fc.data_path, fc.array_index) for fc in bag.fcurves if not fc.mute)
    saved_frame = (scene.frame_current, scene.frame_subframe)
    channels: dict[tuple[str, int], list[tuple[float, float]]] = {}
    prev_quat: dict[str, np.ndarray] = {}
    try:
        for f in frames:
            fl = math.floor(f)
            scene.frame_set(fl, subframe=f - fl)
            dg = context.evaluated_depsgraph_get()
            ev = rig.evaluated_get(dg)
            for bn in bone_names:
                pb = ev.pose.bones.get(bn)
                if pb is None:
                    continue
                loc = pb.location
                for idx in range(3):
                    channels.setdefault((f'pose.bones["{bn}"].location', idx), []).append((f, float(loc[idx])))
                if pb.rotation_mode == 'QUATERNION':
                    q = np.array(pb.rotation_quaternion, dtype=float)
                    nrm = float(np.linalg.norm(q))
                    if nrm > 1e-8:
                        q /= nrm
                    else:
                        q = np.array([1.0, 0.0, 0.0, 0.0])
                    if bn in prev_quat and float(np.dot(prev_quat[bn], q)) < 0.0:
                        q = -q
                    prev_quat[bn] = q
                    for idx in range(4):
                        channels.setdefault((f'pose.bones["{bn}"].rotation_quaternion', idx), []).append((f, float(q[idx])))
                else:
                    eu = pb.rotation_euler
                    for idx in range(3):
                        channels.setdefault((f'pose.bones["{bn}"].rotation_euler', idx), []).append((f, float(eu[idx])))
                sc = pb.scale
                for idx in range(3):
                    channels.setdefault((f'pose.bones["{bn}"].scale', idx), []).append((f, float(sc[idx])))
    finally:
        scene.frame_set(saved_frame[0], subframe=saved_frame[1])

    keep = keyed.intersection(channels)
    for (dp, idx), pts in channels.items():
        neutral = 1.0 if (dp.endswith('.scale') or (dp.endswith('.rotation_quaternion') and idx == 0)) else 0.0
        if any(abs(v - neutral) >= 1e-6 for _, v in pts):
            keep.add((dp, idx))
    for dp, idx in list(keep):
        if dp.endswith('.rotation_quaternion'):
            keep.update((dp, i) for i in range(4))

    baked = bpy.data.actions.new(name)
    slot = baked.slots.new('OBJECT', rig.name)
    strip = baked.layers.new('Baked').strips.new(type='KEYFRAME')
    bag = strip.channelbag(slot, ensure=True)
    baked.use_fake_user = True
    for (dp, idx), pts in sorted(channels.items()):
        if (dp, idx) not in keep:
            continue
        fc = bag.fcurves.new(dp, index=idx)
        for fr, val in pts:
            kp = fc.keyframe_points.insert(fr, val, options={'FAST'})
            kp.interpolation = 'LINEAR'
        fc.update()

    # In-memory parity check against live NLA stack (then restore 100%).
    from . import action_eval
    from .c94 import ANATOMY
    probe_bones = sorted(set(bone_names) | set(ANATOMY.values()))
    try:
        live_snap = snapshot_bone_world(context, rig, frames, probe_bones, include_basis=True)
        with action_eval.isolated_action(context, rig, baked, slot):
            baked_snap = snapshot_bone_world(context, rig, frames, probe_bones, include_basis=True)
        err_mm = max_world_diff_mm(live_snap, baked_snap)
        baked['acw_bake_parity_mm'] = float(err_mm)
        if err_mm > BAKE_PARITY_TOL_MM:
            native.fail('VALIDATION_FAILED', 'Baked NLA stack diverged from live stack',
                        {'parity_mm': err_mm, 'tolerance_mm': BAKE_PARITY_TOL_MM})
    except Exception:
        bpy.data.actions.remove(baked)
        raise
    return baked.name


def _quat_norm(q: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(q))
    if n > 1e-12:
        return q / n
    return np.array([1.0, 0.0, 0.0, 0.0], dtype=float)


def _quat_mul(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.array([
        a[0] * b[0] - a[1] * b[1] - a[2] * b[2] - a[3] * b[3],
        a[0] * b[1] + a[1] * b[0] + a[2] * b[3] - a[3] * b[2],
        a[0] * b[2] - a[1] * b[3] + a[2] * b[0] + a[3] * b[1],
        a[0] * b[3] + a[1] * b[2] - a[2] * b[1] + a[3] * b[0],
    ], dtype=float)


def _quat_slerp(a: np.ndarray, b: np.ndarray, t: float) -> np.ndarray:
    qa = _quat_norm(np.asarray(a, dtype=float))
    qb = _quat_norm(np.asarray(b, dtype=float))
    if t <= 0.0:
        return qa
    if t >= 1.0:
        return qb
    dot = float(np.dot(qa, qb))
    if dot < 0.0:
        qb = -qb
        dot = -dot
    if dot > 0.9995:
        return _quat_norm(qa + t * (qb - qa))
    dot = min(1.0, max(-1.0, dot))
    theta = math.acos(dot)
    sin_t = math.sin(theta)
    if sin_t < 1e-8:
        return _quat_norm(qa + t * (qb - qa))
    return _quat_norm((math.sin((1.0 - t) * theta) / sin_t) * qa + (math.sin(t * theta) / sin_t) * qb)


def active_overlapping_revisions(
    rig,
    meta: dict[str, Any],
    start: float,
    end: float,
    prior_revision: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return unmuted managed revisions overlapping [start, end], ordered bottom-to-top."""
    anim = getattr(rig, 'animation_data', None)
    if anim is None:
        return []
    track_order = {tr.name: idx for idx, tr in enumerate(anim.nla_tracks)}
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    rows = list(meta.get('revisions') or ())
    if prior_revision is not None:
        rows.append(prior_revision)
    for rev in rows:
        p_name = rev.get('layer')
        p_start, p_end = rev.get('start'), rev.get('end')
        if not p_name or p_start is None or p_end is None or p_name in seen:
            continue
        ps, pe = float(p_start), float(p_end)
        if end <= ps or start >= pe:
            continue
        tr = anim.nla_tracks.get(p_name)
        if tr is not None and tr.mute:
            continue
        if tr is None or len(tr.strips) != 1 or tr.strips[0].action is None:
            native.fail('CONFLICT', 'Referenced balance layer no longer exists', {'layer': p_name})
        st = tr.strips[0]
        if (tr.lock or st.mute or st.action_slot is None or st.action_slot.identifier != rev.get('slot')
                or st.action.name != rev.get('action') or st.blend_type != rev.get('blend_type')
                or st.extrapolation != 'NOTHING' or st.use_animated_time or st.use_reverse
                or st.repeat != 1 or st.scale != 1 or st.blend_in or st.blend_out or st.modifiers
                or any(abs(x - y) > 1e-5 for x, y in (
                    (st.frame_start, ps), (st.frame_end, pe),
                    (st.action_frame_start, ps), (st.action_frame_end, pe)))
                or action_curve_fingerprint(st.action, st.action_slot.identifier) != rev.get('layer_fingerprint')):
            native.fail('CONFLICT', 'Overlapping layer was edited or retimed', {'layer': p_name})
        # A manually weighted strip is not equivalent to its raw Action.
        if st.use_animated_influence:
            weight = next((fc for fc in st.fcurves if fc.data_path == 'influence'), None)
            if (weight is None or weight.modifiers or weight.mute or len(weight.keyframe_points) != 1
                    or abs(weight.keyframe_points[0].co.y - 1.0) > 1e-6):
                native.fail('CONFLICT', 'Overlapping layer influence changed', {'layer': p_name})
        seen.add(p_name)
        candidates.append({
            'layer': p_name,
            'start': ps,
            'end': pe,
            'blend_type': str(getattr(st, 'blend_type', 'COMBINE')),
            'influence': 1.0,
            'track_index': track_order.get(p_name, 0),
            'track': tr,
            'strip': st,
        })
    candidates.sort(key=lambda r: r['track_index'])
    return candidates


def _dedup_frames(raw_frames: list[float], lo: float, hi: float, eps: float = 1e-5) -> list[float]:
    filtered = sorted(float(f) for f in raw_frames if lo - eps <= float(f) <= hi + eps)
    out: list[float] = []
    for f in filtered:
        f_clamped = max(lo, min(hi, f))
        if not out or abs(f_clamped - out[-1]) > eps:
            out.append(f_clamped)
    if not out:
        return [lo, hi]
    if abs(out[0] - lo) > eps:
        out.insert(0, lo)
    else:
        out[0] = lo
    if abs(out[-1] - hi) > eps:
        out.append(hi)
    else:
        out[-1] = hi
    return out


def _strip_channelbag(strip):
    action = strip.action
    if action is None:
        return None
    bags = _slot_bags(action)
    if not bags:
        return None
    slot = strip.action_slot
    if slot is not None and slot.identifier in bags:
        return bags[slot.identifier][1]
    return next(iter(bags.values()))[1]


def _replacement_position(rig, revisions, paths):
    """Keep a splice at the original stack level, including short upper strips.

    Combining revisions separated by another edit of the same channels can
    invert a non-commuting transform. Do not approximate such a stack.
    """
    if not revisions:
        return None, set()
    tracks = list(rig.animation_data.nla_tracks)
    bottom, top = revisions[0]['track_index'], revisions[-1]['track_index']
    folded = {r['layer'] for r in revisions}
    lo, hi = min(r['start'] for r in revisions), max(r['end'] for r in revisions)
    guards = set()
    for index in range(bottom + 1, len(tracks)):
        tr = tracks[index]
        if tr.name in folded or tr.mute:
            continue
        for st in tr.strips:
            if st.mute or (st.frame_end < lo and st.extrapolation == 'NOTHING') or (
                    st.frame_start > hi and st.extrapolation != 'HOLD'):
                continue
            bag = _strip_channelbag(st)
            if bag is not None and not any(fc.data_path in paths for fc in bag.fcurves):
                continue
            if index < top:
                native.fail('CONFLICT', 'A separate edit lies between the balance layers on the same controls',
                            {'layer': tr.name})
            # Test the edges and middle of external short corrections as well
            # as the regular outside-window probes, even on a subframe.
            guards.update(float(f) for f in (st.frame_start, (st.frame_start + st.frame_end) / 2, st.frame_end)
                          if lo <= f <= hi)
    return (tracks[top + 1].name if top + 1 < len(tracks) else None), guards


def _sample_outside_frames(
    scene_start: float,
    write_lo: float,
    write_hi: float,
    union_lo: float,
    union_hi: float,
) -> list[float]:
    pts: list[float] = [write_hi + .5]
    if write_lo - .5 >= scene_start:
        pts.append(write_lo - .5)
    if write_lo - 1.0 >= scene_start and write_lo - 1.0 < write_lo:
        pts.append(write_lo - 1.0)
    pts.append(write_hi + 1.0)
    if union_lo < write_lo:
        pts.append(union_lo)
        left_hi = write_lo - 1.0
        if left_hi > union_lo:
            n = min(6, max(1, int(round(left_hi - union_lo))))
            for i in range(n):
                t = (i + 1) / (n + 1)
                pts.append(round(union_lo + t * (left_hi - union_lo), 0))
        pts.append(write_lo)
    if union_hi > write_hi:
        pts.append(union_hi)
        right_lo = write_hi + 1.0
        if union_hi > right_lo:
            n = min(6, max(1, int(round(union_hi - right_lo))))
            for i in range(n):
                t = (i + 1) / (n + 1)
                pts.append(round(right_lo + t * (union_hi - right_lo), 0))
        pts.append(write_hi)
    return sorted(set(float(x) for x in pts))


def _retain_stance(grid, channels, previous, rows, axes, locks, lo, hi):
    """Smooth the torso splice with unilateral bounds from the *visible* stance.

    A clean-base solve tapers to zero at a lock. Substituting an existing
    large offset there then merely fading it to zero may push a planted
    stance over the opposite edge. Constrain the outward component only.
    This is a conservative unit torso-to-CoM gain estimate. Actual support
    is measured from the resulting animation, not inferred from this model.
    """
    if not rows or not axes or not previous:
        return
    by_time = {float(r['frame']): r.get('support') or {} for r in rows}
    components = sorted(previous)
    indices = [i for i, t in enumerate(grid) if lo <= t <= hi]
    if len(indices) < 3:
        return
    curves = [next(ch['keys'] for ch in channels if ch['path'] == 'pose.bones["躯干"].location'
                   and ch['index'] == axis) for axis in components]
    wanted = np.array([[keys[i]['value'] for keys in curves] for i in indices])
    prior = np.array([[previous[axis][i] for axis in components] for i in indices])
    planes = []
    free = np.zeros(len(indices), dtype=bool)
    for j, i in enumerate(indices):
        t = grid[i]
        s = by_time.get(t, {})
        if t in locks or t not in axes or s.get('kind') != 'polygon':
            continue
        hull = np.asarray(s['hull_world'], dtype=float)
        normal = np.asarray(s['normal'], dtype=float)
        edge = np.roll(hull, -1, axis=0) - hull
        inward = np.cross(normal, edge)
        inward /= np.maximum(1e-12, np.linalg.norm(inward, axis=1, keepdims=True))
        dist = ((s['projected_com'] - hull) * inward).sum(axis=1)
        # Gravity projection onto the support plane.
        gravity = np.asarray(s['projected_com']) - np.asarray(s['com_world'])
        denom = gravity @ normal
        if abs(denom) < 1e-8:
            continue
        J = axes[t][:, components]
        A = inward @ (J - np.outer(gravity, normal @ J) / denom)
        # A previously unstable stance can improve freely, but the splice
        # should not demand a larger outward shift than its existing deficit.
        slack = dist - min(.002, float(dist.min()))
        planes.append((j, A, slack, np.maximum(1e-12, np.sum(A * A, axis=1))))
        free[j] = True
    if not planes:
        return
    # Projected gradient on position error + velocity + acceleration.
    # Fixed knots include old boundary poses, fractional locks and flight.
    sol = wanted.copy()
    for _ in range(80):
        grad = sol - wanted
        v = np.diff(sol, axis=0)
        a = np.diff(v, axis=0)
        grad[1:] += .8 * v
        grad[:-1] -= .8 * v
        grad[2:] += 1.6 * a
        grad[1:-1] -= 3.2 * a
        grad[:-2] += 1.6 * a
        sol[free] -= grad[free] / 30.
        for j, A, slack, norm2 in planes:
            residual = A @ (sol[j] - prior[j]) + slack
            k = int(residual.argmin())
            if residual[k] < 0:
                sol[j] -= A[k] * (residual[k] / norm2[k])
    for j, i in enumerate(indices):
        for k, keys in enumerate(curves):
            keys[i]['value'] = float(sol[j, k])


def _retain_location_keys(channels, overlapping, write_lo, write_hi):
    """Keep each original location curve outside a local revision.

    The shared sampling grid also holds other axes' knots and verification
    probes. Those are useful for checks, but are not keys on this axis.
    Only the validated, single linear COMBINE strip is an exact splice.
    Preserve the full sampled fallback for different blends or stacked strips.
    """
    if len(overlapping) != 1:
        return channels
    old = overlapping[0]
    if (old['blend_type'] != 'COMBINE' or old['influence'] != 1.0
            or old['start'] > write_lo or old['end'] < write_hi
            or (old['start'] == write_lo and old['end'] == write_hi)):
        return channels
    bag = _strip_channelbag(old['strip'])
    sources = {(fc.data_path, fc.array_index): fc for fc in bag.fcurves
               if fc.data_path.endswith('.location')}
    result = []
    for ch in channels:
        result.append(ch)
        fc = sources.get((ch['path'], ch['index']))
        if fc is None or ch.get('interpolation') != 'LINEAR':
            continue
        keys = ch['keys']
        times = {k['frame'] for k in keys}
        original = [(float(pt.co.x), float(pt.co.y)) for pt in fc.keyframe_points]
        if (not original or original[0][0] != old['start'] or original[-1][0] != old['end']
                or not {write_lo, write_hi}.issubset(times)):
            continue
        # _merge_outside_preserved_channels validated every interpolation,
        # modifier and time mapping before the strip was muted. Restore exact
        # values from the input Action and keep the two new splice endpoints.
        outer = {f: v for f, v in original if f < write_lo or f > write_hi}
        if not outer.keys() <= times:
            continue
        trimmed = []
        for key in keys:
            frame = key['frame']
            if frame in outer:
                trimmed.append(dict(frame=frame, value=outer[frame]))
            elif write_lo <= frame <= write_hi:
                trimmed.append(key)
        if len(trimmed) < len(keys):
            result[-1] = {**ch, 'keys': trimmed}
    return result


def _merge_outside_preserved_channels(
    overlapping: list[dict[str, Any]],
    new_channels: list[dict[str, Any]],
    write_lo: float,
    write_hi: float,
    union_lo: float,
    union_hi: float,
    protected_frames: set[float] | None = None,
    *,
    replace_anchors: dict[float, dict[str, tuple[float, ...]]] | None = None,
    prior_support=None,
    torso_axes=None,
    palm_spans=(),
) -> list[dict[str, Any]]:
    """Splice a clean-base solve into prior layer curves at protected poses.

    A protection point is an anchor of the INPUT stack. For COMBINE we need
    the previous delta there, not the solver's neutral value. Ease from that
    anchor over neighbouring samples rather than copying old adjacent spikes.
    """
    prot = {float(x) for x in (protected_frames or ())}
    ov_fcurves: list[tuple[dict[str, Any], dict[tuple[str, int], Any]]] = []
    old_scalar_ids: set[tuple[str, int]] = set()
    old_quat_paths: set[str] = set()
    old_key_frames: list[float] = []

    for ov in overlapping:
        bag = _strip_channelbag(ov['strip'])
        if bag is None:
            native.fail('CONFLICT', 'Managed layer is missing its channelbag')
        fmap: dict[tuple[str, int], Any] = {}
        for fc in bag.fcurves:
            if (fc.mute or fc.lock or fc.modifiers or fc.sampled_points
                    or any(k.interpolation != 'LINEAR' for k in fc.keyframe_points)):
                native.fail('CONFLICT', 'Cannot safely splice edited or nonlinear layer curves',
                            {'path': fc.data_path})
            key = (fc.data_path, int(fc.array_index))
            fmap[key] = fc
            if 'rotation_quaternion' in fc.data_path:
                old_quat_paths.add(fc.data_path)
            else:
                old_scalar_ids.add(key)
            for kp in fc.keyframe_points:
                fx = float(kp.co.x)
                old_key_frames.append(fx)
        ov_fcurves.append((ov, fmap))

    new_scalar_map: dict[tuple[str, int], dict[str, Any]] = {}
    new_quat_map: dict[str, dict[int, dict[str, Any]]] = {}
    new_key_frames: list[float] = []
    for ch in new_channels:
        for k in ch.get('keys') or ():
            new_key_frames.append(float(k['frame']))
        if 'rotation_quaternion' in ch['path']:
            new_quat_map.setdefault(ch['path'], {})[int(ch['index'])] = ch
        else:
            new_scalar_map[(ch['path'], int(ch['index']))] = ch

    raw_grid = [
        *_full_frame_grid(union_lo, union_hi),
        *old_key_frames,
        *new_key_frames,
        *(float(f) for _, span in palm_spans for f in span),
        union_lo, union_hi, write_lo, write_hi,
        *prot,
    ]
    grid = _dedup_frames(raw_grid, union_lo, union_hi)
    anchors = sorted({f for f in prot if write_lo <= f <= write_hi} |
                     ({write_lo} if union_lo < write_lo else set()) |
                     ({write_hi} if union_hi > write_hi else set()))

    def _weights(f, anchors=anchors):
        if f <= write_lo and union_lo < write_lo or f >= write_hi and union_hi > write_hi:
            return [(f, 1.0)]
        i = bisect_right(anchors, f)
        # At most six frames on either side. If two protected keys are
        # close, smoothstep complements interpolate directly between them.
        width = min(6.0, anchors[i] - anchors[i - 1]) if 0 < i < len(anchors) else 6.0
        pairs = []
        for anchor in anchors[max(i - 1, 0):i + 1]:
            t = abs(f - anchor) / width
            if t < 1.0:
                pairs.append((anchor, 1.0 - t * t * (3.0 - 2.0 * t)))
        return pairs

    weights = {f: _weights(f) for f in grid}
    palm_weights = {}
    for side in 'LR':
        spans = [span for hand, span in palm_spans if hand == side]
        if spans:
            held = {f for f in grid if any(lo <= f <= hi for lo, hi in spans)}
            local = sorted(set(anchors) | held)
            for name in ('手掌IK-目标', '大臂IK-极点'):
                palm_weights[f'pose.bones["{name}.{side}"]'] = {f: _weights(f, local) for f in grid}
    def weights_for(dp, f):
        return palm_weights.get(dp.rsplit('.', 1)[0], weights)[f]

    out_channels: list[dict[str, Any]] = []

    # Scalar channels (location / rotation_euler / scale)
    previous_torso = {}
    all_scalar = sorted(old_scalar_ids | set(new_scalar_map))
    for dp, idx in all_scalar:
        nch = new_scalar_map.get((dp, idx))
        if nch is not None and nch.get('keys'):
            nxs = np.array([float(k['frame']) for k in nch['keys']], dtype=float)
            nys = np.array([float(k['value']) for k in nch['keys']], dtype=float)
        else:
            nxs = np.array([], dtype=float)
            nys = np.array([], dtype=float)
        def previous_scalar(f):
            if replace_anchors and f in replace_anchors:
                return replace_anchors[f][dp][idx]
            old_v = 1.0 if dp.endswith('.scale') else 0.0
            for ov, fmap in ov_fcurves:
                if not (ov['start'] - 1e-5 <= f <= ov['end'] + 1e-5):
                    continue
                fc = fmap.get((dp, idx))
                if fc is None:
                    continue
                lv = float(fc.evaluate(f))
                infl = ov['influence']
                if ov['blend_type'] == 'REPLACE':
                    old_v = (1.0 - infl) * old_v + infl * lv
                elif dp.endswith('.scale'):
                    old_v *= lv ** infl
                else:
                    old_v += infl * lv
            return old_v

        if prior_support and dp == 'pose.bones["躯干"].location' and nch is not None:
            previous_torso[idx] = [previous_scalar(f) for f in grid]
        keys_out = []
        for f in grid:
            if not len(nxs):
                val = previous_scalar(f)
            else:
                pairs = weights_for(dp, f)
                new_weight = max(0.0, 1.0 - sum(w for _, w in pairs))
                val = new_weight * float(np.interp(f, nxs, nys))
                val += sum(w * previous_scalar(anchor) for anchor, w in pairs)
            keys_out.append({'frame': float(f), 'value': float(val)})
        out_channels.append({'path': dp, 'index': idx, 'interpolation': 'LINEAR', 'keys': keys_out})

    _retain_stance(grid, out_channels, previous_torso, prior_support, torso_axes,
                   set(anchors), write_lo, write_hi)

    # Quaternion groups (4 synchronized channels with continuous sign)
    all_quats = sorted(old_quat_paths | set(new_quat_map))
    for dp in all_quats:
        nc = new_quat_map.get(dp) or {}
        has_new = set(nc) == {0, 1, 2, 3} and bool(nc[0].get('keys'))
        if has_new:
            nxs = [float(k['frame']) for k in nc[0]['keys']]
            nqs = [
                _quat_norm(np.array([float(nc[i]['keys'][j]['value']) for i in range(4)], dtype=float))
                for j in range(len(nxs))
            ]
        else:
            nxs, nqs = [], []

        def _eval_new_q(f: float) -> np.ndarray:
            if not nxs:
                return np.array([1.0, 0.0, 0.0, 0.0], dtype=float)
            if f <= nxs[0]:
                return nqs[0]
            if f >= nxs[-1]:
                return nqs[-1]
            for j in range(len(nxs) - 1):
                if nxs[j] <= f <= nxs[j + 1]:
                    span = nxs[j + 1] - nxs[j]
                    t = 0.0 if span < 1e-12 else (f - nxs[j]) / span
                    return _quat_slerp(nqs[j], nqs[j + 1], t)
            return nqs[-1]

        def previous_quaternion(f):
            if replace_anchors and f in replace_anchors:
                return np.asarray(replace_anchors[f][dp], dtype=float)
            old_q = np.array([1.0, 0.0, 0.0, 0.0], dtype=float)
            first = True
            for ov, fmap in ov_fcurves:
                if not (ov['start'] - 1e-5 <= f <= ov['end'] + 1e-5):
                    continue
                if not any((dp, i) in fmap for i in range(4)):
                    continue
                vals = [
                    float(fmap[(dp, i)].evaluate(f)) if (dp, i) in fmap else (1.0 if i == 0 else 0.0)
                    for i in range(4)
                ]
                lq = _quat_norm(np.array(vals, dtype=float))
                infl = ov['influence']
                if first and infl == 1.0:
                    # Preserve raw LINEAR component interpolation across
                    # inserted subframe keys outside the write window.
                    old_q = np.asarray(vals, dtype=float)
                elif ov['blend_type'] == 'REPLACE':
                    old_q = _quat_slerp(old_q, lq, infl)
                else:
                    old_q = _quat_norm(_quat_mul(old_q, _quat_slerp(np.array([1.0, 0.0, 0.0, 0.0]), lq, infl)))
                first = False
            return old_q

        prev_q: np.ndarray | None = None
        comp_keys: dict[int, list[dict[str, Any]]] = {i: [] for i in range(4)}
        for f in grid:
            pairs = weights_for(dp, f)
            if not has_new or (pairs and pairs[0][1] == 1.0):
                q_out = previous_quaternion(f)
            else:
                q_out = _eval_new_q(f)
                if pairs:
                    anchor_q = previous_quaternion(pairs[0][0])
                    total = sum(w for _, w in pairs)
                    if len(pairs) == 2:
                        anchor_q = _quat_slerp(anchor_q, previous_quaternion(pairs[1][0]), pairs[1][1] / total)
                    q_out = _quat_slerp(q_out, anchor_q, min(1.0, total))
            if prev_q is not None and float(np.dot(prev_q, q_out)) < 0.0:
                q_out = -q_out
            prev_q = q_out
            for i in range(4):
                comp_keys[i].append({'frame': float(f), 'value': float(q_out[i])})
        for i in range(4):
            out_channels.append({'path': dp, 'index': i, 'interpolation': 'LINEAR', 'keys': comp_keys[i]})
    return out_channels


def apply_refinement_layer(
    context,
    rig,
    *,
    start: float,
    end: float,
    channels: list[dict[str, Any]],
    blend_type: str = 'COMBINE',
    display_name: str,
    prior_revision: dict[str, Any] | None = None,
    cache_meta: dict[str, Any] | None = None,
    protected_frames: list[float] | None = None,
    contact_lock_frames: list[float] | None = None,
    palm_spans=(),
    prior_support: list[dict[str, Any]] | None = None,
    bone_probe: list[str] | None = None,
    allow_bake_copy: bool = False,
    write_span: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Create a fresh correction layer (never passing layer_name) preserving outside prior layers."""
    if not channels:
        return {'status': 'unchanged', 'layer': None, 'action': None, 'verification': {'mute_restore': 'skipped'}}
    if blend_type not in ('COMBINE', 'REPLACE'):
        native.fail('INVALID_REQUEST', f'Unsupported balance layer blend_type: {blend_type}')

    write_lo, write_hi = (float(write_span[0]), float(write_span[1])) if write_span is not None else (float(start), float(end))
    if write_lo >= write_hi:
        native.fail('INVALID_REQUEST', 'Correction layer requires start < end')

    meta = load_meta(rig)
    overlapping = active_overlapping_revisions(rig, meta, write_lo, write_hi, prior_revision)
    overlapping_mutes = [(ov['layer'], False) for ov in overlapping]
    superseded_layers = [ov['layer'] for ov in overlapping]
    muted_prior = superseded_layers[-1] if superseded_layers else None

    union_lo = min([write_lo, *(ov['start'] for ov in overlapping)])
    union_hi = max([write_hi, *(ov['end'] for ov in overlapping)])

    paths = {ch['path'] for ch in channels}
    addresses = {(ch['path'], ch['index']) for ch in channels}
    old_knots = set()
    for ov in overlapping:
        if ov['blend_type'] != blend_type:
            native.fail('CONFLICT', 'Cannot reinterpret an absolute layer as a relative correction')
        bag = _strip_channelbag(ov['strip'])
        if bag is None:
            native.fail('CONFLICT', 'Missing correction channelbag', {'layer': ov['layer']})
        if blend_type == 'REPLACE' and (len(overlapping) != 1 or ov['start'] > write_lo
                or ov['end'] < write_hi or {(fc.data_path, fc.array_index) for fc in bag.fcurves} != addresses):
            native.fail('CONFLICT', 'Absolute layer splice needs matching transform channels and coverage')
        for fc in bag.fcurves:
            paths.add(fc.data_path)
            old_knots.update(float(pt.co.x) for pt in fc.keyframe_points)
    targets = _check_control_paths(rig, paths)
    insert_before, upper_guards = _replacement_position(rig, overlapping, paths)
    # Probe both the changed control basis and the evaluated character.
    # Deformation bones here are read-only landmarks.
    from .c94 import ANATOMY
    probe_bones = sorted(targets | set(bone_probe or ()) | {
        name for name in ANATOMY.values() if rig.pose.bones.get(name)
    })
    prot_set = {float(f) for f in (protected_frames or ())}
    scene_start = float(context.scene.frame_start)
    outside_frames = _sample_outside_frames(scene_start, write_lo, write_hi, union_lo, union_hi)
    outside_frames = sorted(set(outside_frames) | {f for f in upper_guards if f < write_lo or f > write_hi})
    inside_frames = sorted({
        *_full_frame_grid(write_lo, write_hi),
        *(f for f in prot_set if write_lo <= f <= write_hi),
    })
    check_frames = sorted(set(inside_frames) | set(outside_frames) | prot_set)

    def snapshot(axes=None):
        return snapshot_bone_world(context, rig, check_frames, probe_bones, include_basis=True,
                                   torso_axes=axes)

    # Capture the *visible* input pose before changing ANY mutes. This is
    # also the sole reference for rollback, not the solver's clean base.
    torso_axes = {} if overlapping and prior_support and blend_type == 'COMBINE' else None
    prior_active_pose = snapshot(torso_axes)
    dense_channels = channels
    absolute = {}
    if blend_type == 'REPLACE' and prot_set:
        scene = context.scene
        saved = scene.frame_current, scene.frame_subframe
        try:
            for f in prot_set:
                if write_lo <= f <= write_hi:
                    scene.frame_set(math.floor(f), subframe=f % 1)
                    ev = rig.evaluated_get(context.evaluated_depsgraph_get())
                    absolute[f] = {path: tuple(ev.path_resolve(path)) for path in paths}
        finally:
            scene.frame_set(saved[0], subframe=saved[1])
    anchors = {f for f in prot_set if write_lo <= f <= write_hi}
    if not overlapping and blend_type == 'COMBINE':
        # The planner already eases into neutral keys at integer locks.
        # Only taper missing locks (e.g. subframes or a flight override).
        missing = set()
        for ch in channels:
            identity = 1.0 if (ch['path'].endswith('.scale') or
                               (ch['path'].endswith('.rotation_quaternion') and ch['index'] == 0)) else 0.0
            zeroes = {float(k['frame']) for k in ch['keys'] if k['value'] == identity}
            missing.update(anchors - zeroes)
        anchors = missing
    if overlapping or anchors:
        dense_channels = _merge_outside_preserved_channels(
            overlapping, channels, write_lo, write_hi, union_lo, union_hi,
            protected_frames=anchors, replace_anchors=absolute,
            prior_support=prior_support, torso_axes=torso_axes, palm_spans=palm_spans,
        )

    def set_prior_mutes(mute):
        for name, original in overlapping_mutes:
            production_layers.configure(rig, name, mute=True if mute else original)

    class Unchanged(Exception):
        pass

    try:
        set_prior_mutes(True)

        # Contact-aware key simplification with pure-NumPy pre-write error check (zero temp NLA churn).
        lock_set = {
            union_lo, union_hi, write_lo, write_hi,
            *(f for f in old_knots if f <= write_lo or f >= write_hi),
            *(float(x) for x in outside_frames),
            *(float(x) for x in (protected_frames or ())),
            *(float(x) for x in (contact_lock_frames or ())),
            *(k['frame'] for ch in dense_channels if palm_spans and '手掌IK-目标' in ch['path']
              for k in ch['keys'] if any(lo <= k['frame'] <= hi for _, (lo, hi) in palm_spans)),
        }
        simp_channels = simplify_channels(dense_channels, lock_set, tol_pos=0.00035, tol_rot=0.0006)
        simp_channels = _retain_location_keys(simp_channels, overlapping, write_lo, write_hi)
        used_channels = dense_channels
        simplified_ok = False
        if _channel_key_count(simp_channels) < _channel_key_count(dense_channels):
            max_pos_err = 0.0
            max_rot_err = 0.0
            for dch, sch in zip(
                sorted(dense_channels, key=lambda c: (c['path'], c['index'])),
                sorted(simp_channels, key=lambda c: (c['path'], c['index'])),
            ):
                dk = dch.get('keys') or []
                sk = sch.get('keys') or []
                if len(dk) == len(sk) or not sk:
                    continue
                sxs = np.array([float(k['frame']) for k in sk], dtype=float)
                sys_ = np.array([float(k['value']) for k in sk], dtype=float)
                dxs = np.array([float(k['frame']) for k in dk], dtype=float)
                dys = np.array([float(k['value']) for k in dk], dtype=float)
                err = float(np.max(np.abs(np.interp(dxs, sxs, sys_) - dys)))
                if 'rotation' in dch['path']:
                    max_rot_err = max(max_rot_err, err)
                else:
                    max_pos_err = max(max_pos_err, err)
            if max_pos_err * 1000.0 <= SIMPLIFY_TOL_MM and math.degrees(max_rot_err) <= 0.06:
                used_channels = simp_channels
                simplified_ok = True

        class RetryDense(Exception):
            pass

        old_layers = set(production_layers._state(rig)['layers'])
        bake_name = None
        checked = {}

        def _verify():
            nonlocal bake_name
            # production_layers.apply executes this before commit. Raising
            # rolls back new strips, references, Action and NLA inventory.
            created = set(production_layers._state(rig)['layers']) - old_layers
            if len(created) != 1:
                native.fail('CONFLICT', 'Expected one newly managed balance track')
            ln = next(iter(created))
            if insert_before is not None:
                tracks = rig.animation_data.nla_tracks
                if tracks.find(ln) + 1 != tracks.find(insert_before):
                    native.fail('CONFLICT', 'Could not preserve NLA stack order')
            on_p = snapshot()
            production_layers.configure(rig, ln, mute=True)
            set_prior_mutes(False)
            off_p = snapshot()
            set_prior_mutes(True)
            production_layers.configure(rig, ln, mute=False)
            res_p = snapshot()
            errors = {
                'off_vs_old_mm': max_world_diff_mm(prior_active_pose, off_p),
                'restored_vs_on_mm': max_world_diff_mm(on_p, res_p),
                'outside_mm': max_world_diff_mm(prior_active_pose, on_p, outside_frames),
                'protected_mm': max_world_diff_mm(prior_active_pose, on_p, sorted(prot_set)),
            }
            if max(errors.values()) > TOL_MM:
                if simplified_ok:
                    raise RetryDense()
                native.fail('VALIDATION_FAILED', 'Balance layer failed mute, restore, outside or pose protection',
                            errors)
            change = max_world_diff_mm(prior_active_pose, on_p, inside_frames)
            if change <= TOL_MM:
                raise Unchanged()
            checked.update(errors, change_mm=change)
            if allow_bake_copy:
                action = rig.animation_data.nla_tracks[ln].strips[0].action
                bake_name = _create_bake_copy(
                    rig, action, f'{display_name}.Baked',
                    context=context, start=union_lo, end=union_hi,
                    protected_frames=prot_set,
                )

        def write_verified():
            return production_layers.apply(
                rig, start=union_lo, end=union_hi, channels=used_channels,
                layer_name=None, blend_type=blend_type, _verify=_verify, _before=insert_before,
            )['layer']

        try:
            layer_name = write_verified()
        except RetryDense:
            used_channels = dense_channels
            simplified_ok = False
            layer_name = write_verified()
    except Exception as exc:
        set_prior_mutes(False)
        if isinstance(exc, Unchanged):
            return {'status': 'unchanged', 'layer': None, 'action': None,
                    'verification': {'mute_restore': 'passed', 'outside_window': 'passed',
                                     'protected_frames': 'passed'}}
        raise

    # Record managed revision metadata for stale-edit detection & local revisions.
    anim = rig.animation_data
    tr = anim.nla_tracks[layer_name]
    st = tr.strips[0]
    layer_fp = action_curve_fingerprint(st.action, st.action_slot.identifier if st.action_slot else None)
    rev_id = len(meta['revisions']) + 1
    entry = {
        'revision': rev_id,
        'display_name': display_name,
        'layer': layer_name,
        'action': st.action.name,
        'slot': st.action_slot.identifier if st.action_slot else None,
        'blend_type': blend_type,
        'start': float(union_lo),
        'end': float(union_hi),
        'write_span': [float(write_lo), float(write_hi)],
        'layer_fingerprint': layer_fp,
        'superseded_layer': muted_prior,
        'superseded_layers': superseded_layers,
        'cache_key': (cache_meta or {}).get('cache_key'),
    }
    meta['revisions'].append(entry)
    _save_meta(rig, meta)

    bake_parity_mm = None
    if bake_name:
        b_act = bpy.data.actions.get(bake_name)
        if b_act is not None and 'acw_bake_parity_mm' in b_act:
            bake_parity_mm = float(b_act['acw_bake_parity_mm'])

    return {
        'status': 'committed',
        'layer': layer_name,
        'action': st.action.name,
        'slot': entry['slot'],
        'blend_type': blend_type,
        'revision': rev_id,
        'superseded_layer': muted_prior,
        'superseded_layers': superseded_layers,
        'bake_copy': bake_name,
        'bake_parity_mm': bake_parity_mm,
        'span': [float(union_lo), float(union_hi)],
        'write_span': [float(write_lo), float(write_hi)],
        'key_counts': {
            'dense': _channel_key_count(dense_channels),
            'written': _channel_key_count(used_channels),
            'simplified': simplified_ok,
        },
        'max_errors': checked,
        'verification': {
            'mute_restore': 'passed',
            'outside_window': 'passed',
            'protected_frames': 'passed',
            'full_frame_checked': len(inside_frames),
            'outside_frame_checked': len(outside_frames),
            'independent_reopen': 'pending_external',
        },
    }


def create_composed_action(
    rig,
    *,
    name: str,
    start: float,
    end: float,
    channels: list[dict[str, Any]],
    bake_copy: bool = False,
) -> dict[str, Any]:
    """Create a fresh standalone Action + Slot for compose without modifying target.base."""
    _check_control_paths(rig, (ch['path'] for ch in channels))
    unique = _unique_action_name(name)
    action = bpy.data.actions.new(unique)
    slot = action.slots.new('OBJECT', rig.name)
    strip = action.layers.new('Animation').strips.new(type='KEYFRAME')
    bag = strip.channelbag(slot, ensure=True)
    action.use_fake_user = True

    for ch in channels:
        fc = bag.fcurves.new(ch['path'], index=ch['index'])
        interp_mode = ch.get('interpolation', 'LINEAR')
        for k in ch['keys']:
            pt = fc.keyframe_points.insert(float(k['frame']), float(k['value']), options={'FAST'})
            pt.interpolation = interp_mode
        fc.update()

    bake_name = _create_bake_copy(rig, action, f'{unique}.Baked') if bake_copy else None
    fp = action_curve_fingerprint(action, slot.identifier)
    return {
        'status': 'committed',
        'action': action.name,
        'slot': slot.identifier,
        'start': float(start),
        'end': float(end),
        'channel_count': len(channels),
        'fingerprint': fp,
        'bake_copy': bake_name,
        'attached_to_rig': False,
        'verification': {
            'base_preserved': 'passed',
            'independent_reopen': 'pending_external',
        },
    }

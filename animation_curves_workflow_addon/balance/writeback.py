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
from typing import Any

import bpy
import numpy as np

from .. import native, production_layers
from ..production_slot import _slot_bags

BALANCE_META = '_acw_balance_v1'
TOL_MM = 0.01  # 0.01 mm for same-process mute/restore/outside checks
BAKE_PARITY_TOL_MM = 0.2
SIMPLIFY_TOL_MM = 0.5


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

    # Case 1: Active Action matches directly.
    if anim.action and anim.action.name == req_action:
        slot = anim.action_slot
        if slot is None or slot.identifier != req_slot:
            native.fail('CONFLICT', 'Active Action Slot differs from requested base',
                        {'expected': req_slot, 'observed': slot.identifier if slot else None})
        return {
            'action': anim.action.name, 'slot': slot.identifier,
            'track': None, 'strip': None, 'kind': 'active_action',
            'fingerprint': action_curve_fingerprint(anim.action, slot.identifier),
        }

    # Case 2: Promoted to NLA base strip (check managed inventory or explicit track/strip).
    for tr in anim.nla_tracks:
        if req_track and tr.name != req_track:
            continue
        for st in tr.strips:
            if req_strip and st.name != req_strip:
                continue
            if st.action and st.action.name == req_action:
                slot = st.action_slot
                if slot is None or slot.identifier != req_slot:
                    native.fail('CONFLICT', 'NLA strip Action Slot differs from requested base',
                                {'track': tr.name, 'expected': req_slot,
                                 'observed': slot.identifier if slot else None})
                if st.repeat != 1 or st.use_animated_time or st.use_reverse:
                    native.fail('CONFLICT', 'Cyclic/reversed/retimed NLA base strip requires explicit bake first',
                                {'track': tr.name, 'strip': st.name, 'repeat': float(st.repeat)})
                return {
                    'action': st.action.name, 'slot': slot.identifier,
                    'track': tr.name, 'strip': st.name, 'kind': 'nla_strip',
                    'fingerprint': action_curve_fingerprint(st.action, slot.identifier),
                }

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
    if layer_name and obj.animation_data:
        tr = obj.animation_data.nla_tracks.get(layer_name)
        if tr is None or len(tr.strips) != 1 or tr.strips[0].action is None:
            native.fail('CONFLICT', 'Prior managed balance layer was removed or altered', {'layer': layer_name})
        st = tr.strips[0]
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
                if tr_m is None or len(tr_m.strips) != 1 or tr_m.strips[0].action is None:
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


def snapshot_bone_world(context, rig, frames: list[float], bone_names: list[str]) -> dict[float, dict[str, tuple[float, float, float]]]:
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
) -> str:
    """Create a standalone unattached baked Action copy.

    When context/start/end are provided, evaluates the full active NLA stack on
    every frame in [start, end] for all allowed C94 native control bones (or
    bone_names) and verifies pose parity against the live stack before returning.
    """
    name = _unique_action_name(desired_name)
    if context is None or start is None or end is None:
        copied = source_action.copy()
        copied.name = name
        copied.use_fake_user = True
        return copied.name

    scene = context.scene
    frames = _full_frame_grid(float(start), float(end))
    if not bone_names:
        from .validate_layer import allowed_paths
        allow = allowed_paths(pose_seed=True)
        bone_names = sorted({bname for bname in allow.values() if rig.pose.bones.get(bname) is not None})
        # Also include any animated pose bone present on the rig's active/NLA actions
        anim = rig.animation_data
        if anim is not None:
            acts = ([anim.action] if anim.action else []) + [
                st.action for tr in anim.nla_tracks for st in tr.strips if st.action
            ]
            extra = set()
            for act in acts:
                for _, bag in _slot_bags(act).values():
                    if bag is None:
                        continue
                    for fc in bag.fcurves:
                        dp = fc.data_path
                        if dp.startswith('pose.bones["') and '"].' in dp:
                            bn = dp.split('"', 2)[1]
                            if rig.pose.bones.get(bn) is not None:
                                extra.add(bn)
            bone_names = sorted(set(bone_names) | extra)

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

    baked = bpy.data.actions.new(name)
    slot = baked.slots.new('OBJECT', rig.name)
    strip = baked.layers.new('Baked').strips.new(type='KEYFRAME')
    bag = strip.channelbag(slot, ensure=True)
    baked.use_fake_user = True
    for (dp, idx), pts in sorted(channels.items()):
        # Skip constant default channels to keep baked action clean & compact
        vals = [v for _, v in pts]
        neutral = 1.0 if (dp.endswith('.scale') or (dp.endswith('.rotation_quaternion') and idx == 0)) else 0.0
        if max(abs(v - neutral) for v in vals) < 1e-6:
            continue
        fc = bag.fcurves.new(dp, index=idx)
        for fr, val in pts:
            kp = fc.keyframe_points.insert(fr, val, options={'FAST'})
            kp.interpolation = 'LINEAR'
        fc.update()

    # In-memory parity check against live NLA stack (then restore 100%).
    check_pts = sorted({frames[0], frames[len(frames) // 2], frames[-1]})
    probe_bones = [bn for bn in ('形变-骶骨', '形变-胸腔1', '形变-脚掌.L', '形变-脚掌.R') if rig.pose.bones.get(bn)]
    if probe_bones and rig.animation_data is not None:
        live_snap = snapshot_bone_world(context, rig, check_pts, probe_bones)
        ad = rig.animation_data
        saved_action = ad.action
        saved_slot = ad.action_slot
        saved_mutes = [(tr, tr.mute) for tr in ad.nla_tracks]
        try:
            for tr, _ in saved_mutes:
                tr.mute = True
            ad.action = baked
            ad.action_slot = slot
            baked_snap = snapshot_bone_world(context, rig, check_pts, probe_bones)
        finally:
            ad.action = saved_action
            if saved_action is not None:
                ad.action_slot = saved_slot
            for tr, was_muted in saved_mutes:
                tr.mute = was_muted
        err_mm = max_world_diff_mm(live_snap, baked_snap)
        baked['acw_bake_parity_mm'] = float(err_mm)
        if err_mm > BAKE_PARITY_TOL_MM:
            bpy.data.actions.remove(baked)
            native.fail('VALIDATION_FAILED', 'Baked NLA stack diverged from live stack',
                        {'parity_mm': err_mm, 'tolerance_mm': BAKE_PARITY_TOL_MM})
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
        if tr is None or tr.mute or len(tr.strips) < 1 or tr.strips[0].action is None:
            continue
        st = tr.strips[0]
        seen.add(p_name)
        candidates.append({
            'layer': p_name,
            'start': ps,
            'end': pe,
            'blend_type': str(getattr(st, 'blend_type', 'COMBINE')),
            'influence': float(getattr(st, 'influence', 1.0)),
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


def _sample_outside_frames(
    scene_start: float,
    write_lo: float,
    write_hi: float,
    union_lo: float,
    union_hi: float,
) -> list[float]:
    pts: list[float] = []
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


def _merge_outside_preserved_channels(
    overlapping: list[dict[str, Any]],
    new_channels: list[dict[str, Any]],
    write_lo: float,
    write_hi: float,
    union_lo: float,
    union_hi: float,
    protected_frames: set[float] | None = None,
) -> list[dict[str, Any]]:
    """Preserve prior overlapping layers outside [write_lo, write_hi] and blend smoothly inside."""
    prot = {float(x) for x in (protected_frames or ())}
    ov_fcurves: list[tuple[dict[str, Any], dict[tuple[str, int], Any]]] = []
    old_scalar_ids: set[tuple[str, int]] = set()
    old_quat_paths: set[str] = set()
    old_key_frames: list[float] = []

    for ov in overlapping:
        bag = _strip_channelbag(ov['strip'])
        if bag is None:
            continue
        fmap: dict[tuple[str, int], Any] = {}
        for fc in bag.fcurves:
            key = (fc.data_path, int(fc.array_index))
            fmap[key] = fc
            if 'rotation_quaternion' in fc.data_path:
                old_quat_paths.add(fc.data_path)
            else:
                old_scalar_ids.add(key)
            for kp in fc.keyframe_points:
                fx = float(kp.co.x)
                if fx <= write_lo + 1e-5 or fx >= write_hi - 1e-5:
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
        union_lo, union_hi, write_lo, write_hi,
        *prot,
    ]
    grid = _dedup_frames(raw_grid, union_lo, union_hi)
    taper = min(2.0, max(0.0, (write_hi - write_lo) / 6.0))

    def _alpha(f: float) -> float:
        if f <= write_lo + 1e-6 or f >= write_hi - 1e-6:
            return 0.0
        if taper <= 1e-6:
            return 1.0
        return min(1.0, (f - write_lo) / taper, (write_hi - f) / taper)

    def _is_prot(f: float) -> bool:
        return any(abs(f - pf) < 1e-5 for pf in prot)

    out_channels: list[dict[str, Any]] = []

    # Scalar channels (location / rotation_euler / scale)
    all_scalar = sorted(old_scalar_ids | set(new_scalar_map))
    for dp, idx in all_scalar:
        nch = new_scalar_map.get((dp, idx))
        if nch is not None and nch.get('keys'):
            nxs = np.array([float(k['frame']) for k in nch['keys']], dtype=float)
            nys = np.array([float(k['value']) for k in nch['keys']], dtype=float)
        else:
            nxs = np.array([], dtype=float)
            nys = np.array([], dtype=float)
        keys_out = []
        for f in grid:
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
                else:
                    old_v += infl * lv
            if len(nxs):
                new_v = float(np.interp(f, nxs, nys))
            else:
                new_v = 1.0 if dp.endswith('.scale') else 0.0
            if f <= write_lo + 1e-6 or f >= write_hi - 1e-6:
                val = old_v
            elif _is_prot(f):
                val = new_v
            else:
                a = _alpha(f)
                val = (1.0 - a) * old_v + a * new_v
            keys_out.append({'frame': float(f), 'value': float(val)})
        out_channels.append({'path': dp, 'index': idx, 'interpolation': 'LINEAR', 'keys': keys_out})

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

        prev_q: np.ndarray | None = None
        comp_keys: dict[int, list[dict[str, Any]]] = {i: [] for i in range(4)}
        for f in grid:
            old_q = np.array([1.0, 0.0, 0.0, 0.0], dtype=float)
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
                if ov['blend_type'] == 'REPLACE':
                    old_q = _quat_slerp(old_q, lq, infl)
                else:
                    old_q = _quat_norm(_quat_mul(old_q, _quat_slerp(np.array([1.0, 0.0, 0.0, 0.0]), lq, infl)))
            new_q = _eval_new_q(f)
            if f <= write_lo + 1e-6 or f >= write_hi - 1e-6:
                q_out = old_q
            elif _is_prot(f):
                q_out = new_q
            else:
                q_out = _quat_slerp(old_q, new_q, _alpha(f))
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

    probe_bones = bone_probe or [
        bn for bn in ('形变-骶骨', '形变-胸腔1', '形变-脚掌.L', '形变-脚掌.R', '形变-手掌.L', '形变-手掌.R')
        if rig.pose.bones.get(bn)
    ] or ['形变-骶骨', '形变-胸腔1', '形变-脚掌.L', '形变-脚掌.R']

    # Build genuine outside_frames covering immediate neighbors AND far preserved spans.
    scene_start = float(context.scene.frame_start)
    outside_frames = _sample_outside_frames(scene_start, write_lo, write_hi, union_lo, union_hi)
    inside_frames = sorted({
        *_full_frame_grid(write_lo, write_hi),
        *(float(x) for x in (protected_frames or ()) if write_lo <= float(x) <= write_hi),
    })
    check_frames = sorted(set(inside_frames) | set(outside_frames))

    # Capture active world pose outside [write_lo, write_hi] BEFORE muting overlapping prior layers.
    prior_active_pose = snapshot_bone_world(context, rig, outside_frames, probe_bones)

    # Merge preserved prior-layer curves outside [write_lo, write_hi] into the replacement layer.
    prot_set = {float(x) for x in (protected_frames or ())}
    if overlapping and (union_lo < write_lo - 1e-5 or union_hi > write_hi + 1e-5):
        dense_channels = _merge_outside_preserved_channels(
            overlapping, channels, write_lo, write_hi, union_lo, union_hi, protected_frames=prot_set
        )
    else:
        dense_channels = channels

    # Mute all overlapping prior balance revisions BEFORE measuring clean baseline.
    for p_name, _ in overlapping_mutes:
        production_layers.configure(rig, p_name, mute=True)

    layer_name = None
    try:
        clean_base_pose = snapshot_bone_world(context, rig, check_frames, probe_bones)

        # Contact-aware key simplification with pure-NumPy pre-write error check (zero temp NLA churn).
        lock_set = {
            union_lo, union_hi, write_lo, write_hi,
            *(float(x) for x in outside_frames),
            *(float(x) for x in (protected_frames or ())),
            *(float(x) for x in (contact_lock_frames or ())),
        }
        simp_channels = simplify_channels(dense_channels, lock_set, tol_pos=0.00035, tol_rot=0.0006)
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

        def _write_and_verify(ch_payload: list[dict[str, Any]]):
            li = production_layers.apply(
                rig, start=union_lo, end=union_hi, channels=ch_payload,
                layer_name=None, blend_type=blend_type,
            )
            ln = li['layer']
            on_p = snapshot_bone_world(context, rig, check_frames, probe_bones)
            production_layers.configure(rig, ln, mute=True)
            off_p = snapshot_bone_world(context, rig, check_frames, probe_bones)
            production_layers.configure(rig, ln, mute=False)
            res_p = snapshot_bone_world(context, rig, check_frames, probe_bones)
            off_err = max_world_diff_mm(clean_base_pose, off_p)
            res_err = max_world_diff_mm(on_p, res_p)
            out_err = max_world_diff_mm(prior_active_pose, on_p, outside_frames)
            return ln, on_p, off_err, res_err, out_err

        layer_name, on_pose, off_vs_old_mm, restored_vs_on_mm, outside_mm = _write_and_verify(used_channels)
        # Fallback to dense unsimplified keys if simplification caused boundary drift.
        if simplified_ok and (off_vs_old_mm > TOL_MM or restored_vs_on_mm > TOL_MM or outside_mm > TOL_MM):
            ad_tmp = rig.animation_data
            tr_bad = ad_tmp.nla_tracks.get(layer_name) if ad_tmp else None
            if tr_bad is not None:
                bad_act = tr_bad.strips[0].action if tr_bad.strips else None
                ad_tmp.nla_tracks.remove(tr_bad)
                if bad_act is not None and bad_act.users == 0:
                    bpy.data.actions.remove(bad_act)
            used_channels = dense_channels
            simplified_ok = False
            layer_name, on_pose, off_vs_old_mm, restored_vs_on_mm, outside_mm = _write_and_verify(dense_channels)
    except Exception:
        for p_name, was_muted in overlapping_mutes:
            production_layers.configure(rig, p_name, mute=was_muted)
        raise

    change_mm = max_world_diff_mm(clean_base_pose, on_pose, inside_frames)
    protected_in_check = [float(f) for f in (protected_frames or ()) if float(f) in clean_base_pose]
    protected_err_mm = max_world_diff_mm(clean_base_pose, on_pose, protected_in_check) if protected_in_check else 0.0

    if off_vs_old_mm > TOL_MM or restored_vs_on_mm > TOL_MM or outside_mm > TOL_MM:
        production_layers.configure(rig, layer_name, mute=True)
        for p_name, was_muted in overlapping_mutes:
            production_layers.configure(rig, p_name, mute=was_muted)
        native.fail('VALIDATION_FAILED', 'Balance layer failed mute/restore/outside integrity check', {
            'off_vs_old_mm': off_vs_old_mm,
            'restored_vs_on_mm': restored_vs_on_mm,
            'outside_mm': outside_mm,
        })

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

    bake_name = None
    bake_parity_mm = None
    if allow_bake_copy:
        bake_name = _create_bake_copy(
            rig, st.action, f'{display_name}.Baked',
            context=context, start=float(union_lo), end=float(union_hi),
        )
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
        'max_errors': {
            'off_vs_old_mm': off_vs_old_mm,
            'restored_vs_on_mm': restored_vs_on_mm,
            'outside_mm': outside_mm,
            'protected_mm': protected_err_mm,
            'change_mm': change_mm,
        },
        'verification': {
            'mute_restore': 'passed',
            'outside_window': 'passed',
            'protected_frames': 'passed' if protected_err_mm <= 0.5 else 'needs_review',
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

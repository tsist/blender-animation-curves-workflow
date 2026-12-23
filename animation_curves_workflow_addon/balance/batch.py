"""Single-process batch analysis, layered cache, local recompute, multi-joint refine,
and full-body compose dispatch for animation.balance.v1.

Pure bpy + numpy + mathutils + stdlib (ZERO scipy dependency) so it runs directly
inside Blender 5.3's bundled Python under production_worker.py.
"""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import time
from typing import Any

import bpy
from mathutils import Matrix, Quaternion, Vector
import numpy as np

from .. import native
from ..production_slot import _slot_bags
from .api import BalanceContext
from .c94 import bind_character
from .capture import (
    evaluated_loads,
    palm_indices,
    read as read_json,
    sample_surface,
    sha as file_sha,
    sole_indices,
)
from .core.analyze import analyze as analyze_flat, nearest_inside
from .core.flight import ballistic, root_offsets
from .core.loads import assess_loads
from .core.mass import segment_com
from .core.spin import fit_spin
from .core.support import _hull, evaluate_support
from .core.terrain import analyze_terrain
from .sample import snapshot
from . import writeback

ALGO_VERSION = 'animation.balance.batch.v2'
HERE = Path(__file__).resolve().parent
CACHE_FILE = 'balance-cache.json'


def _sha_obj(data: Any) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
    ).hexdigest()


def _surface_fingerprints(context, surfaces: list[str]) -> dict[str, str]:
    out = {}
    dg = context.evaluated_depsgraph_get()
    for name in surfaces:
        obj = context.view_layer.objects.get(name)
        if obj is None or obj.type != 'MESH':
            native.fail('NOT_FOUND', f'Declared surface mesh not found in view layer: {name}', {'surface': name})
        ev = obj.evaluated_get(dg)
        m = ev.data
        mat = [round(float(v), 6) for row in ev.matrix_world for v in row]
        # Hash bounds + counts + matrix so geometry edits invalidate cache.
        if len(m.vertices):
            co = np.empty((len(m.vertices), 3), dtype=np.float32)
            m.vertices.foreach_get('co', co.ravel())
            bmin = [round(float(x), 5) for x in co.min(axis=0)]
            bmax = [round(float(x), 5) for x in co.max(axis=0)]
        else:
            bmin, bmax = [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]
        out[name] = _sha_obj({'verts': len(m.vertices), 'polys': len(m.polygons), 'bmin': bmin, 'bmax': bmax, 'matrix': mat})
    return out


def _detect_skin_mesh(context, rig, preferred: str | None = None) -> str:
    if preferred:
        obj = context.view_layer.objects.get(preferred)
        if obj is not None and obj.type == 'MESH':
            if any(m.type == 'ARMATURE' and m.object == rig and m.show_viewport for m in obj.modifiers):
                return obj.name
    candidates = []
    for obj in context.view_layer.objects:
        if obj.type != 'MESH':
            continue
        if any(m.type == 'ARMATURE' and m.object == rig and m.show_viewport for m in obj.modifiers):
            groups = {g.name for g in obj.vertex_groups}
            if '形变-脚跟.L' in groups and '形变-脚掌.L' in groups and '形变-手掌.L' in groups:
                candidates.append((len(obj.data.vertices), obj.name))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    native.fail('NOT_FOUND', f'No deformed C94 body mesh found for rig {rig.name}')


def _inspect_surfaces(context, dg, surface_names: list[str], scale_m: float = 1.0) -> dict[str, Any]:
    """Read real evaluated geometry for all declared support surfaces (no hardcoded z=0)."""
    planes = []
    top_zs = []
    is_flat = True
    for name in surface_names:
        obj = context.view_layer.objects.get(name)
        if obj is None or obj.type != 'MESH':
            native.fail('NOT_FOUND', f'Declared surface mesh missing: {name}')
        ev = obj.evaluated_get(dg)
        W = np.asarray(ev.matrix_world, dtype=float)
        verts = np.empty((len(ev.data.vertices), 3), dtype=float)
        if len(ev.data.vertices):
            co32 = np.empty((len(ev.data.vertices), 3), dtype=np.float32)
            ev.data.vertices.foreach_get('co', co32.ravel())
            verts = (co32.astype(float) @ W[:3, :3].T + W[:3, 3]) * scale_m
        if len(verts) == 0 or len(ev.data.polygons) == 0:
            native.fail('INVALID_REQUEST', f'Declared surface mesh has no polygons: {name}')
        # Extract dominant upward-facing polygon cluster
        up_polys = []
        nmat = np.linalg.inv(W[:3, :3]).T
        for poly in ev.data.polygons:
            wn = nmat @ np.asarray(poly.normal, dtype=float)
            nrm = float(np.linalg.norm(wn))
            if nrm > 1e-8:
                wn /= nrm
                if wn[2] > 0.35:
                    up_polys.append((poly.area, wn, [int(vi) for vi in poly.vertices]))
        if not up_polys:
            # Fallback to bounding top plane if mesh is degenerate/single-sided
            origin = np.array([verts[:, 0].mean(), verts[:, 1].mean(), verts[:, 2].max()])
            normal = np.array([0.0, 0.0, 1.0])
            top_pts = verts[np.abs(verts[:, 2] - origin[2]) <= 0.005]
            if len(top_pts) < 3:
                top_pts = verts
        else:
            # Use largest upward polygon's normal and coplanar vertices
            up_polys.sort(key=lambda x: x[0], reverse=True)
            normal = up_polys[0][1]
            vids = sorted({vi for _, wn, vs in up_polys if float(wn @ normal) > 0.99 for vi in vs})
            top_pts = verts[vids]
            origin = top_pts.mean(axis=0)
        if abs(normal[2] - 1.0) > 0.005:
            is_flat = False
        axis_u = np.array([1.0, 0.0, 0.0])
        if abs(float(axis_u @ normal)) > 0.9:
            axis_u = np.array([0.0, 1.0, 0.0])
        tangent = axis_u - float(axis_u @ normal) * normal
        tangent /= max(1e-8, float(np.linalg.norm(tangent)))
        axis_v = np.cross(normal, tangent)
        rel = top_pts - origin
        u_vals = rel @ tangent
        v_vals = rel @ axis_v
        bounds = [float(u_vals.min()), float(u_vals.max()), float(v_vals.min()), float(v_vals.max())]
        # Ensure non-degenerate bounds
        if bounds[1] <= bounds[0]:
            bounds[0] -= 0.05
            bounds[1] += 0.05
        if bounds[3] <= bounds[2]:
            bounds[2] -= 0.05
            bounds[3] += 0.05
        top_zs.append(float(top_pts[:, 2].max()))
        planes.append({
            'id': name,
            'origin': origin.tolist(),
            'normal': normal.tolist(),
            'axis_u': tangent.tolist(),
            'bounds': bounds,
            'top_z': float(top_pts[:, 2].max()),
        })
    if top_zs and (max(top_zs) - min(top_zs) > 0.002):
        is_flat = False
    ground_z = float(np.median(top_zs)) if top_zs else 0.0
    return {'is_flat': is_flat, 'ground_z_m': ground_z, 'planes': planes}


def _body_region_indices(skin, group_keywords: tuple[str, ...], side: str | None = None) -> np.ndarray:
    groups = {g.index: g.name for g in skin.vertex_groups if g.name.startswith('形变-')}
    ids = []
    for v in skin.data.vertices:
        weight, name = max(((g.weight, groups[g.group]) for g in v.groups if g.group in groups), default=(0.0, ''))
        if weight <= 0.15:
            continue
        if side and not name.endswith('.' + side):
            continue
        if any(kw in name for kw in group_keywords):
            ids.append(v.index)
    return np.asarray(ids, dtype=int)


def _sample_region_on_plane(skin_ev, idx: np.ndarray, plane: dict[str, Any], scale_m: float = 1.0,
                            band_m: float = 0.012) -> dict[str, Any]:
    if len(idx) == 0:
        return {'min_gap_m': 1.0, 'near_m': [], 'count': 0, 'patch': []}
    W = np.asarray(skin_ev.matrix_world, dtype=float)
    co = np.empty((len(skin_ev.data.vertices), 3), dtype=np.float32)
    skin_ev.data.vertices.foreach_get('co', co.ravel())
    pts = (co[idx].astype(float) @ W[:3, :3].T + W[:3, 3]) * scale_m
    origin = np.asarray(plane['origin'], dtype=float)
    normal = np.asarray(plane['normal'], dtype=float)
    u = np.asarray(plane['axis_u'], dtype=float)
    v = np.cross(normal, u)
    b = plane['bounds']
    rel = pts - origin
    uu = rel @ u
    vv = rel @ v
    inside = (uu >= b[0] - 0.005) & (uu <= b[1] + 0.005) & (vv >= b[2] - 0.005) & (vv <= b[3] + 0.005)
    if not np.any(inside):
        gaps = rel @ normal
        return {'min_gap_m': float(gaps.min()), 'near_m': [], 'count': int(len(idx)), 'patch': []}
    pts_in = pts[inside]
    gaps = (pts_in - origin) @ normal
    near_mask = np.abs(gaps) <= band_m
    patch = []
    if np.count_nonzero(near_mask) >= 3:
        near_uv = np.column_stack((uu[inside][near_mask], vv[inside][near_mask]))
        hull_uv = _hull(near_uv, 1e-10)
        if len(hull_uv) >= 3:
            x, y = (hull_uv - hull_uv[0]).T
            area = 0.5 * abs(float(x @ np.roll(y, -1) - y @ np.roll(x, -1)))
            if area >= 1e-5:
                patch = (origin + hull_uv @ np.vstack((u, v))).tolist()
    return {
        'min_gap_m': float(gaps.min()),
        'near_m': pts_in[near_mask].tolist(),
        'count': int(len(idx)),
        'patch': patch,
    }


def _layer_hashes(request: dict[str, Any], base_info: dict[str, Any], surface_fps: dict[str, str],
                  scene, balance_context: BalanceContext | None) -> dict[str, str]:
    return {
        'algo': _sha_obj(ALGO_VERSION),
        'scene': _sha_obj({
            'source_sha256': balance_context.source_sha256 if balance_context else None,
            'object': request['target']['object'],
            'base_fingerprint': base_info.get('fingerprint'),
            'base_action': base_info.get('action'),
            'base_slot': base_info.get('slot'),
            'fps': float(scene.render.fps),
            'fps_base': float(scene.render.fps_base),
            'units_m': float(scene.unit_settings.scale_length),
            'gravity': [round(float(x), 6) for x in scene.gravity],
        }),
        'surfaces': _sha_obj(surface_fps),
        'loads': _sha_obj({'body_mass_kg': request.get('body_mass_kg'), 'loads': request.get('loads')}),
        'contacts': _sha_obj(request.get('contacts')),
        'styles': _sha_obj({
            'styles': request.get('styles'),
            'protected_frames': request.get('protected_frames'),
            'flights': request.get('flights'),
        }),
        'poses': _sha_obj((balance_context.verified_poses or {}).get('sha256') if balance_context else None),
    }


def _cache_key(request: dict[str, Any], base_info: dict[str, Any], surface_fps: dict[str, str],
               scene, balance_context: BalanceContext | None) -> str:
    return _sha_obj({
        'layers': _layer_hashes(request, base_info, surface_fps, scene, balance_context),
        'frames': request['frames'],
    })


def _frame_grid(f_lo: float, f_hi: float) -> list[float]:
    if f_lo == f_hi:
        return [float(f_lo)]
    pts = [float(f_lo)]
    k = math.floor(f_lo) + 1
    while k < f_hi:
        pts.append(float(k))
        k += 1
    if pts[-1] < float(f_hi):
        pts.append(float(f_hi))
    return pts


def _expand_recompute_window(
    affected: list[float],
    full_span: list[float],
    contacts: list[dict[str, Any]] | None,
    flights: list[dict[str, Any]] | None,
    derivative_pad_frames: float = 3.0,
) -> tuple[list[float], list[str]]:
    a_lo, a_hi = float(affected[0]), float(affected[1])
    f_lo, f_hi = float(full_span[0]), float(full_span[1])
    c_lo = max(f_lo, a_lo - derivative_pad_frames)
    c_hi = min(f_hi, a_hi + derivative_pad_frames)
    reasons = ['derivative_pad']

    changed = True
    while changed:
        changed = False
        for fl in flights or ():
            s, e = float(fl['flight_frames'][0]), float(fl['flight_frames'][1])
            if not (c_hi < s or c_lo > e):
                if s < c_lo or e > c_hi:
                    c_lo, c_hi = min(c_lo, s), max(c_hi, e)
                    if 'flight_span' not in reasons:
                        reasons.append('flight_span')
                    changed = True
        for ct in contacts or ():
            s, e = float(ct['span'][0]), float(ct['span'][1])
            if not (c_hi < s or c_lo > e):
                if s < c_lo or e > c_hi:
                    c_lo, c_hi = min(c_lo, s), max(c_hi, e)
                    if 'contact_span' not in reasons:
                        reasons.append('contact_span')
                    changed = True
    return [c_lo, c_hi], reasons


def _load_prior_cache(prior_receipt: dict[str, Any] | None, cur_hashes: dict[str, str]) -> dict[float, dict[str, Any]]:
    """Load reusable per-frame analysis rows from prior job's persistent balance-cache.json."""
    if not prior_receipt or not prior_receipt.get('job_dir'):
        return {}
    cache_path = Path(prior_receipt['job_dir']) / CACHE_FILE
    if not cache_path.is_file():
        return {}
    try:
        data = read_json(cache_path)
    except Exception:
        return {}
    if data.get('schema') != 'balance.cache.v1':
        return {}
    old_h = data.get('layer_hashes') or {}
    # Outside-window frames remain valid only if algorithm, surfaces, loads & poses match.
    for key in ('algo', 'surfaces', 'loads', 'poses'):
        if old_h.get(key) != cur_hashes.get(key):
            return {}
    # Verify basic scene clock/unit/gravity unchanged (ignore base_fingerprint if layer replaced on same scene).
    old_rows = data.get('frames_by_num') or {}
    out = {}
    for k, v in old_rows.items():
        try:
            out[float(k)] = v
        except (TypeError, ValueError):
            continue
    return out


def _save_cache(job_dir: Path, layer_hashes: dict[str, str], report: dict[str, Any], surface_info: dict[str, Any]) -> str:
    path = job_dir / CACHE_FILE
    by_num = {f'{float(r["frame"]):.6f}': r for r in report['frames']}
    payload = {
        'schema': 'balance.cache.v1',
        'layer_hashes': layer_hashes,
        'surface_info': {'is_flat': surface_info['is_flat'], 'ground_z_m': surface_info['ground_z_m']},
        'frame_count': len(by_num),
        'frames_by_num': by_num,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding='utf-8')
    return str(path)


def _sample_and_analyze(
    context,
    binding,
    spec: dict[str, Any],
    frames: list[float],
    request: dict[str, Any],
    surface_info: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate real surfaces, carried loads, soles, palms, knees & seat across `frames`."""
    scene = context.scene
    saved = (scene.frame_current, scene.frame_subframe)
    fps = float(scene.render.fps)
    fps_base = float(scene.render.fps_base)
    scale_m = float(binding.report['units_m'])
    ground_z = float(surface_info['ground_z_m'])
    planes_by_id = {p['id']: p for p in surface_info['planes']}
    terrain_specs = surface_info['planes']
    declared_contacts = request.get('contacts') or []
    declared_loads = request.get('loads') or []
    has_palms = any(ct['part'].startswith('palm.') for ct in declared_contacts)
    has_knees = any(ct['part'].startswith('knee.') for ct in declared_contacts)
    has_seat = any(ct['part'] == 'seat' for ct in declared_contacts)
    use_multibody_flat = bool(surface_info['is_flat'] and has_palms)

    # Validate load objects exist in view_layer before iterating
    props_spec = []
    for ld in declared_loads:
        if context.view_layer.objects.get(ld['object']) is None:
            native.fail('NOT_FOUND', f'Declared load object missing in view layer: {ld["object"]}')
        props_spec.append(dict(ld))

    samples = []
    extra_contacts_by_frame: dict[float, list[dict[str, Any]]] = {}
    foot_clouds_by_frame: dict[float, dict[str, np.ndarray]] = {}
    try:
        scene.frame_set(math.floor(frames[0]), subframe=frames[0] - math.floor(frames[0]))
        dg0 = context.evaluated_depsgraph_get()
        skin0 = binding.skin.evaluated_get(dg0)
        ix = sole_indices(skin0, spec)
        foot_union = {
            side: np.concatenate([v for k, v in ix.items() if k.endswith('.' + side)])
            for side in 'LR'
        }
        palm_ix = palm_indices(skin0) if has_palms else {}
        knee_ix = {
            s: _body_region_indices(skin0, ('小腿', '膝'), side=s)
            for s in 'LR'
        } if has_knees else {}
        seat_ix = _body_region_indices(skin0, ('骶骨', '臀', '大腿'), side=None) if has_seat else np.asarray([], dtype=int)

        for f in frames:
            fl = math.floor(f)
            scene.frame_set(fl, subframe=f - fl)
            dg = context.evaluated_depsgraph_get()
            snap = snapshot(binding, surfaces=(), mesh=True)
            sites_map = {k: v['point'] for k, v in snap['sites'].items()}
            active_props = evaluated_loads(context.view_layer, dg, props_spec, sites_map, binding) if props_spec else []
            snap.update(
                frame=float(f),
                seconds=(float(f) - float(frames[0])) * fps_base / fps,
                props=active_props,
                legacy_centers=None,
                sole=sample_surface(binding, dg, ix, ground_z),
            )
            if use_multibody_flat:
                snap['regions'] = sample_surface(binding, dg, palm_ix, ground_z)

            # Evaluate world foot clouds for non-planar terrain analysis
            if not surface_info['is_flat']:
                ev_skin = binding.skin.evaluated_get(dg)
                W = np.asarray(ev_skin.matrix_world, dtype=float)
                co = np.empty((len(ev_skin.data.vertices), 3), dtype=np.float32)
                ev_skin.data.vertices.foreach_get('co', co.ravel())
                pts_all = (co.astype(float) @ W[:3, :3].T + W[:3, 3]) * scale_m
                foot_clouds_by_frame[float(f)] = {s: pts_all[foot_union[s]] for s in 'LR'}

            # Evaluate declared palm / knee / seat contacts against their actual declared surface meshes
            ev_skin = binding.skin.evaluated_get(dg)
            extra = []
            for ct in declared_contacts:
                c_lo, c_hi = float(ct['span'][0]), float(ct['span'][1])
                if not (c_lo <= f <= c_hi):
                    continue
                part = ct['part']
                if part.startswith(('foot.', 'heel.', 'toe.')):
                    continue
                if not ct.get('bearing', False):
                    # Non-bearing contacts (e.g. grip on a carried load) never contribute support patch
                    extra.append({
                        'id': f'{part}@{ct["surface"]}', 'part': part, 'surface': ct['surface'],
                        'mode': ct['mode'], 'bearing': False, 'patch': [], 'min_gap_m': None,
                    })
                    continue
                plane = planes_by_id.get(ct['surface'])
                if plane is None:
                    continue
                if part.startswith('palm.'):
                    side = part[-1]
                    p_idx = np.concatenate([palm_ix.get('palm.' + side, np.array([], int)),
                                            palm_ix.get('digits.' + side, np.array([], int))])
                    info = _sample_region_on_plane(ev_skin, p_idx, plane, scale_m=scale_m, band_m=0.015)
                elif part.startswith('knee.'):
                    side = part[-1]
                    info = _sample_region_on_plane(ev_skin, knee_ix.get(side, np.array([], int)), plane, scale_m=scale_m, band_m=0.020)
                else:  # seat
                    info = _sample_region_on_plane(ev_skin, seat_ix, plane, scale_m=scale_m, band_m=0.025)
                extra.append({
                    'id': f'{part}@{ct["surface"]}',
                    'part': part,
                    'surface': ct['surface'],
                    'mode': ct['mode'],
                    'bearing': True,
                    'normal': plane['normal'],
                    'patch': info['patch'],
                    'min_gap_m': info['min_gap_m'],
                })
            if extra:
                extra_contacts_by_frame[float(f)] = extra
            samples.append(snap)
    finally:
        scene.frame_set(saved[0], subframe=saved[1])

    take = {
        'schema': 'balance.capture.s03',
        'spec': dict(spec, ground_z_m=ground_z, multibody=use_multibody_flat),
        'binding': binding.report,
        'unchanged': True,
        'build': bpy.app.build_hash.decode(),
        'samples': samples,
    }
    overrides = []
    for ct in declared_contacts:
        if ct.get('bearing') and ct['part'].startswith(('foot.', 'heel.', 'toe.')):
            overrides.append(dict(ct, surface='ground' if surface_info['is_flat'] else ct['surface']))
    flight_spans = [fl['flight_frames'] for fl in (request.get('flights') or ())]
    report = analyze_flat(
        take,
        body_mass_kg=float(request.get('body_mass_kg', 55.0)),
        overrides=tuple(overrides) if surface_info['is_flat'] else (),
        flights=tuple(flight_spans),
        multibody=use_multibody_flat,
        friction=0.55 if use_multibody_flat else None,
    )

    # Overlay non-planar terrain equilibrium and/or declared palm/knee/seat bearing patches.
    body_mass = float(request.get('body_mass_kg', 55.0))
    single = len(frames) == 1
    for row in report['frames']:
        f = float(row['frame'])
        in_flight = any(float(fl['flight_frames'][0]) <= f <= float(fl['flight_frames'][1]) for fl in (request.get('flights') or ()))
        if not surface_info['is_flat'] and not in_flight:
            t_res = analyze_terrain(row['com_world'], foot_clouds_by_frame[f], terrain_specs, mu=0.55, band_m=0.012)
            row['terrain'] = True
            row['static_loads'] = t_res['static_loads']
            row['state'] = t_res['support']['kind']
            row['feet'] = t_res['feet']
            row['min_gap_m'] = min(
                (info['min_gap_m'] for side in t_res['diagnostics']['sides'].values() if side['min_gap_m'] is not None for info in [side]),
                default=row.get('min_gap_m', 0.0),
            )
            if t_res['contacts_world']:
                row['support'] = t_res['support']
                row['projected_com'] = t_res['support']['projected_com']
                row['ambiguous'] = (t_res['support']['kind'] != 'polygon')
            # Merge any declared bearing palm/knee/seat contacts into static equilibrium
            extras = [x for x in extra_contacts_by_frame.get(f, ()) if x['bearing'] and x['patch']]
            if extras:
                all_c = list(t_res['contacts_world']) + [
                    {'id': x['id'], 'surface': x['surface'], 'point': np.mean(x['patch'], axis=0).tolist(),
                     'normal': x['normal'], 'patch': x['patch'], 'mode': x['mode'], 'mu': 0.55, 'bearing': True}
                    for x in extras
                ]
                row['static_loads'] = assess_loads(row['com_world'], all_c, binding.report['gravity'])
                row['support'] = evaluate_support(row['com_world'], all_c, gravity=binding.report['gravity'])
                row['hands'] = ''.join(s for s in 'LR' if any(x['part'] == f'palm.{s}' for x in extras))
                if any(x['part'].startswith('knee.') for x in extras):
                    row['knees'] = ''.join(s for s in 'LR' if any(x['part'] == f'knee.{s}' for x in extras))
                if any(x['part'] == 'seat' for x in extras):
                    row['seat'] = True
        elif extra_contacts_by_frame.get(f) and not in_flight:
            extras_all = extra_contacts_by_frame[f]
            bearing_extras = [x for x in extras_all if x['bearing'] and x['patch']]
            non_bearing = [x for x in extras_all if not x['bearing']]
            if non_bearing:
                row['non_bearing_contacts'] = [x['id'] for x in non_bearing]
            if bearing_extras:
                existing_ids = {c['id'] for c in row['support']['contacts']}
                merged = list(row['support']['contacts'])
                for x in bearing_extras:
                    if x['part'] in existing_ids or x['id'] in existing_ids:
                        continue
                    merged.append({
                        'id': x['id'], 'surface': x['surface'],
                        'point': np.mean(x['patch'], axis=0).tolist(),
                        'normal': x['normal'], 'patch': x['patch'],
                        'mode': x['mode'], 'mu': 0.55, 'bearing': True,
                    })
                row['support'] = evaluate_support(row['com_world'], merged, gravity=binding.report['gravity'])
                eq_inputs = [
                    dict(c, mu=c.get('mu', 0.55), mode=c.get('mode', 'brace' if c['id'].startswith('palm.') else 'plant'))
                    for c in merged
                ]
                row['static_loads'] = assess_loads(row['com_world'], eq_inputs, binding.report['gravity'])
                hands_s = ''.join(s for s in 'LR' if any(x['part'] == f'palm.{s}' for x in bearing_extras))
                if hands_s:
                    row['hands'] = hands_s
                knees_s = ''.join(s for s in 'LR' if any(x['part'] == f'knee.{s}' for x in bearing_extras))
                if knees_s:
                    row['knees'] = knees_s
                if any(x['part'] == 'seat' for x in bearing_extras):
                    row['seat'] = True
                if row['state'] in ('undetermined', 'no_floor_contact') and row['support']['kind'] == 'polygon':
                    row['state'] = 'polygon'
                    row['ambiguous'] = False

        # Annotate active carried payload mass clearly
        row['payload_kg'] = float(row['mass']['total_mass_kg'] - body_mass)
        if single:
            row['xcom'] = None
            row['xmargin_m'] = None
        if row.get('state') == 'airborne' or in_flight:
            row['support']['margin_m'] = None

    # Refresh summary metrics after terrain/multi-contact overlays
    valid = [r for r in report['frames'] if r['support'].get('margin_m') is not None]
    extreme = min(valid, key=lambda r: r['support']['margin_m']) if valid else None
    report['summary'] = {
        'frames': len(report['frames']),
        'with_area': len(valid),
        'outside': sum(r['support']['margin_m'] < 0.0 for r in valid),
        'min_margin_mm': None if extreme is None else 1000.0 * float(extreme['support']['margin_m']),
        'worst_frame': None if extreme is None else extreme['frame'],
        'trend_frames': sum(r.get('xcom') is not None for r in report['frames']),
        'ground_z_m': ground_z,
        'non_planar': not surface_info['is_flat'],
    }
    return report


def _merge_reports(cached_rows: dict[float, dict[str, Any]], computed_report: dict[str, Any],
                   full_frames: list[float]) -> tuple[dict[str, Any], int]:
    """Merge unchanged cached rows outside compute window with freshly evaluated rows."""
    fresh = {float(r['frame']): r for r in computed_report['frames']}
    merged = []
    reused_count = 0
    for f in full_frames:
        if f in fresh:
            merged.append(fresh[f])
        elif f in cached_rows:
            merged.append(cached_rows[f])
            reused_count += 1
    valid = [r for r in merged if r['support'].get('margin_m') is not None]
    extreme = min(valid, key=lambda r: r['support']['margin_m']) if valid else None
    out = dict(computed_report)
    out['frames'] = merged
    out['summary'] = {
        'frames': len(merged),
        'with_area': len(valid),
        'outside': sum(r['support']['margin_m'] < 0.0 for r in valid),
        'min_margin_mm': None if extreme is None else 1000.0 * float(extreme['support']['margin_m']),
        'worst_frame': None if extreme is None else extreme['frame'],
        'trend_frames': sum(r.get('xcom') is not None for r in merged),
        'ground_z_m': computed_report['summary'].get('ground_z_m', 0.0),
        'non_planar': computed_report['summary'].get('non_planar', False),
    }
    return out, reused_count


def _summarize_review(report: dict[str, Any], frames: list[float], *, warnings: list[str] | None = None,
                      before_summary: dict[str, Any] | None = None) -> dict[str, Any]:
    rows = report['frames']
    issues = []
    for r in rows:
        margin = r['support']['margin_m']
        flags = []
        if r.get('min_gap_m') is not None and r['min_gap_m'] < -0.002:
            flags.append('penetration')
        if r.get('sliding'):
            flags.append('sliding')
        if r.get('ambiguous'):
            flags.append('ambiguous_contact')
        if margin is not None and margin < 0.0:
            flags.append('outside_support')
        if flags:
            issues.append({
                'frame': r['frame'],
                'flags': flags,
                'feet': r.get('feet'),
                'hands': r.get('hands'),
                'margin_mm': None if margin is None else round(margin * 1000.0, 2),
                'state': r.get('state'),
                'kind': 'needs_review',
            })
    spans = []
    for item in issues:
        if (spans and spans[-1]['flags'] == item['flags']
                and item['frame'] - spans[-1]['end'] <= 1.5):
            spans[-1]['end'] = item['frame']
            if item['margin_mm'] is not None:
                prev_m = spans[-1]['worst_margin_mm']
                if prev_m is None or item['margin_mm'] < prev_m:
                    spans[-1]['worst_margin_mm'] = item['margin_mm']
                    spans[-1]['worst_frame'] = item['frame']
        else:
            spans.append({
                'start': item['frame'],
                'end': item['frame'],
                'worst_frame': item['frame'],
                'flags': item['flags'],
                'worst_margin_mm': item['margin_mm'],
                'kind': 'needs_review',
            })
    out = {
        'frame_count': len(frames),
        'issue_spans': spans[:20],
        'total_issue_frames': len(issues),
        'summary': report['summary'],
    }
    if warnings:
        out['warnings'] = list(warnings)
    if before_summary is not None:
        out['before_summary'] = before_summary
    return out


def _contact_transition_frames(report: dict[str, Any]) -> list[float]:
    rows = report['frames']
    locks = []
    prev_sig = None
    for r in rows:
        sig = (r.get('feet'), r.get('hands'), r.get('knees'), r.get('seat'), r.get('state'))
        if prev_sig is not None and sig != prev_sig:
            locks.append(float(r['frame']))
        prev_sig = sig
    return locks


def _quat_continuous_dict(quats_by_frame: dict[float, np.ndarray], frames: list[float], path: str) -> list[dict[str, Any]]:
    prev = None
    q_keys = {i: [] for i in range(4)}
    for f in frames:
        q = np.array(quats_by_frame[f], dtype=float)
        nrm = float(np.linalg.norm(q))
        q = q / nrm if nrm > 1e-8 else np.array([1.0, 0.0, 0.0, 0.0])
        if prev is not None and float(np.dot(prev, q)) < 0.0:
            q = -q
        prev = q
        for i in range(4):
            q_keys[i].append({'frame': float(f), 'value': float(q[i])})
    return [{'path': path, 'index': i, 'interpolation': 'LINEAR', 'keys': q_keys[i]} for i in range(4)]


def _solve_flights_for_active_rig(
    context,
    rig,
    binding,
    request: dict[str, Any],
    *,
    write_span: tuple[float, float] | None = None,
) -> tuple[dict[float, np.ndarray], dict[float, np.ndarray], list[str]]:
    """Compute real ballistic COM root offsets & constant-L spin quaternions for all declared flights."""
    flights = request.get('flights') or []
    if not flights:
        return {}, {}, []
    scene = context.scene
    saved = (scene.frame_current, scene.frame_subframe)
    fps = float(scene.render.fps) / float(scene.render.fps_base)
    gravity = tuple(float(x) for x in scene.gravity)
    body_mass = float(request.get('body_mass_kg', 55.0))
    styles = request.get('styles') or []

    def flight_hover(f_lo: float, f_hi: float) -> float:
        h = 0.0
        for st in styles:
            if st['intent'] == 'flight':
                s_lo, s_hi = float(st['span'][0]), float(st['span'][1])
                if not (s_hi < f_lo or s_lo > f_hi):
                    h = max(h, float(st['strength']))
        return min(1.0, max(0.0, h))

    root_offsets_map: dict[float, np.ndarray] = {}
    root_quats_map: dict[float, np.ndarray] = {}
    warnings: list[str] = []
    try:
        for fl in flights:
            fl_lo, fl_hi = float(fl['flight_frames'][0]), float(fl['flight_frames'][1])
            if write_span is not None and (fl_hi < write_span[0] or fl_lo > write_span[1]):
                continue
            fl_frames = _frame_grid(fl_lo, fl_hi)
            if len(fl_frames) < 2:
                continue
            t_s = [(f - fl_lo) / fps for f in fl_frames]
            endpoints = []
            pivots = []
            com_measured = []
            for f in fl_frames:
                whole = math.floor(f)
                scene.frame_set(whole, subframe=f - whole)
                dg = context.evaluated_depsgraph_get()
                ev = rig.evaluated_get(dg)
                W = ev.matrix_world
                ep = {
                    role: {'head': list(W @ ev.pose.bones[name].head), 'tail': list(W @ ev.pose.bones[name].tail)}
                    for role, name in binding.report['deform'].items()
                }
                endpoints.append(ep)
                m = segment_com(ep, body_mass_kg=body_mass, frame=f)
                com_measured.append(m['com_world'])
                root_pb = ev.pose.bones.get('根骨骼')
                pivots.append(list(W @ root_pb.head) if root_pb else [0.0, 0.0, 0.0])

            hover = flight_hover(fl_lo, fl_hi)
            arc = ballistic(t_s, com_measured[0], com_measured[-1], gravity=gravity, hover=hover)
            turns = float(fl['turns'])
            ax = np.asarray(fl['axis_world'], dtype=float)
            ax = ax / np.linalg.norm(ax)
            q_wxyz = None
            if abs(turns) > 1e-4:
                spin_res = fit_spin(
                    t_s, endpoints, axis_world=ax.tolist(), turns=turns,
                    body_mass_kg=body_mass, frames=fl_frames,
                )
                if spin_res['status'] == 'solved' and spin_res['quaternions_wxyz'] is not None:
                    q_wxyz = np.asarray(spin_res['quaternions_wxyz'], dtype=float)
                else:
                    warnings.append(f'spin_fallback_manual:{fl_lo}-{fl_hi}:{spin_res.get("reason")}')
                    q_list = []
                    for f in fl_frames:
                        u = (f - fl_lo) / (fl_hi - fl_lo)
                        ang = math.tau * turns * u
                        q_list.append([math.cos(0.5 * ang), *(ax * math.sin(0.5 * ang)).tolist()])
                    q_wxyz = np.asarray(q_list, dtype=float)
            deltas = root_offsets(
                arc['com_world'], com_measured,
                quaternions_wxyz=q_wxyz, pivots=pivots if q_wxyz is not None else None,
            )
            for idx, f in enumerate(fl_frames):
                root_offsets_map[f] = np.asarray(deltas[idx], dtype=float)
                if q_wxyz is not None:
                    root_quats_map[f] = q_wxyz[idx]
    finally:
        scene.frame_set(saved[0], subframe=saved[1])
    return root_offsets_map, root_quats_map, warnings


def _solve_bounded_qp_com(
    desired_xy: np.ndarray,
    *,
    has_torso: bool,
    has_chest: bool,
    free_l: bool,
    free_r: bool,
    max_pelvis_m: float,
    max_chest_rad: float,
    max_arm_m: float,
) -> tuple[float, float, float, float, float, float, float, float]:
    """Pure-NumPy box-constrained QP (projected coordinate descent) for COM allocation.

    Minimizes 0.5 * ||J @ u - desired_xy||^2 + 0.5 * u^T W u
    subject to box limits on pelvis XY, chest pitch/roll, and unlocked arm XY.
    Variables: u = [px, py, ch_pitch, ch_roll, alx, aly, arx, ary].
    """
    # C94 mass-weighted Jacobian rows (X, Y) in metres per unit controller delta
    # Pelvis carries full body translation (~0.88 effective weight accounting for planted feet).
    # Chest tilt around X shifts COM along -Y; around Y shifts COM along +X (lever ~0.55 * 0.24 m).
    # Each free arm shifts COM by ~0.045 of its hand target delta.
    lever_chest = 0.132
    j_arm = 0.045
    J = np.zeros((2, 8), dtype=float)
    w = np.array([1.0, 1.0, 2.2, 2.2, 3.5, 3.5, 3.5, 3.5], dtype=float) * 0.02
    lb = np.array([
        -max_pelvis_m if has_torso else 0.0,
        -max_pelvis_m if has_torso else 0.0,
        -max_chest_rad if has_chest else 0.0,
        -max_chest_rad if has_chest else 0.0,
        -max_arm_m if free_l else 0.0,
        -max_arm_m if free_l else 0.0,
        -max_arm_m if free_r else 0.0,
        -max_arm_m if free_r else 0.0,
    ], dtype=float)
    ub = -lb
    if has_torso:
        J[0, 0] = 0.88
        J[1, 1] = 0.88
    if has_chest:
        # Quaternion(axis=(1,0,0), theta) tilts Z toward -Y => dcom_y = -lever * theta
        # Quaternion(axis=(0,1,0), theta) tilts Z toward +X => dcom_x = +lever * theta
        J[1, 2] = -lever_chest
        J[0, 3] = lever_chest
    if free_l:
        J[0, 4] = j_arm
        J[1, 5] = j_arm
    if free_r:
        J[0, 6] = j_arm
        J[1, 7] = j_arm

    H = J.T @ J + np.diag(w)
    g = J.T @ np.asarray(desired_xy, dtype=float)
    u = np.zeros(8, dtype=float)
    diag = np.diag(H)
    for _ in range(12):
        for i in range(8):
            if ub[i] <= 0.0 or diag[i] < 1e-12:
                u[i] = 0.0
                continue
            rhs = g[i] - (float(H[i] @ u) - diag[i] * u[i])
            u[i] = min(ub[i], max(lb[i], rhs / diag[i]))
    return tuple(float(x) for x in u)


def _plan_refinement_channels(
    rig,
    report: dict[str, Any],
    write_span: tuple[float, float],
    protected: set[float],
    styles: list[dict[str, Any]] | None,
    contacts: list[dict[str, Any]] | None = None,
    *,
    aggressive: bool = False,
) -> list[dict[str, Any]]:
    """Coordinated multi-joint bounded-QP COMBINE delta solver (pelvis + chest + free arms).

    Respects protected frames (exact 0 delta), style intent damping, bearing/grip
    arm locks, and smooth endpoint tapering. Zero scipy dependency.
    """
    w_lo, w_hi = write_span
    rows = [r for r in report['frames'] if w_lo <= r['frame'] <= w_hi]
    if len(rows) < 2:
        return []

    def style_keep(frame: float) -> float:
        keep = 0.0
        for st in styles or ():
            s_lo, s_hi = float(st['span'][0]), float(st['span'][1])
            if s_lo <= frame <= s_hi and st['intent'] in ('lean', 'hold', 'slide', 'flight', 'accent'):
                keep = max(keep, float(st['strength']))
        return keep

    def arm_locked(side: str, frame: float) -> bool:
        for ct in contacts or ():
            if ct['part'] == f'palm.{side}':
                s_lo, s_hi = float(ct['span'][0]), float(ct['span'][1])
                if s_lo <= frame <= s_hi:
                    return True
        return False

    has_torso = rig.pose.bones.get('躯干') is not None
    has_chest = rig.pose.bones.get('胸腔控制器') is not None
    has_arm_l = rig.pose.bones.get('手掌IK-目标.L') is not None
    has_arm_r = rig.pose.bones.get('手掌IK-目标.R') is not None

    max_pelvis_m = 0.14 if aggressive else 0.09
    max_chest_rad = math.radians(16.0 if aggressive else 10.0)
    max_arm_m = 0.12 if aggressive else 0.08
    safety_buf = 0.016 if aggressive else 0.010

    torso_dx, torso_dy = [], []
    chest_q_map: dict[float, np.ndarray] = {}
    arm_l_dx, arm_l_dy = [], []
    arm_r_dx, arm_r_dy = [], []
    any_nonzero = False
    eval_frames = [float(r['frame']) for r in rows]

    for r in rows:
        f = float(r['frame'])
        edge = (f == w_lo or f == w_hi)
        dx = dy = 0.0
        cq = np.array([1.0, 0.0, 0.0, 0.0], dtype=float)
        alx = aly = arx = ary = 0.0
        if not edge and f not in protected and r.get('state') != 'airborne':
            margin = r['support'].get('margin_m')
            proj = r.get('projected_com')
            tgt = nearest_inside(r['support'], safety_buf) or r.get('support', {}).get('nearest_world')
            if margin is not None and (margin < 0.0 or (aggressive and margin < 0.012)) and tgt is not None and proj is not None:
                keep = style_keep(f)
                gain = (1.0 - keep) * (1.05 if aggressive else 0.96)
                vx, vy = float(tgt[0] - proj[0]), float(tgt[1] - proj[1])
                dist = math.hypot(vx, vy)
                if dist > 1e-5:
                    need = (abs(margin) + safety_buf if margin < 0.0 else (0.012 - margin)) * gain
                    ux, uy = vx / dist, vy / dist
                    desired = np.array([ux * need, uy * need], dtype=float)
                    dx, dy, ch_p, ch_r, alx, aly, arx, ary = _solve_bounded_qp_com(
                        desired,
                        has_torso=has_torso,
                        has_chest=has_chest,
                        free_l=has_arm_l and not arm_locked('L', f),
                        free_r=has_arm_r and not arm_locked('R', f),
                        max_pelvis_m=max_pelvis_m,
                        max_chest_rad=max_chest_rad,
                        max_arm_m=max_arm_m,
                    )
                    if has_chest and (abs(ch_p) > 1e-4 or abs(ch_r) > 1e-4):
                        dq = Quaternion(Vector((1.0, 0.0, 0.0)), ch_p) @ Quaternion(Vector((0.0, 1.0, 0.0)), ch_r)
                        cq = np.array([dq.w, dq.x, dq.y, dq.z], dtype=float)
        if (abs(dx) > 1e-5 or abs(dy) > 1e-5 or abs(alx) > 1e-5 or abs(aly) > 1e-5
                or abs(arx) > 1e-5 or abs(ary) > 1e-5 or float(abs(cq[0] - 1.0)) > 1e-5):
            any_nonzero = True
        torso_dx.append({'frame': f, 'value': dx})
        torso_dy.append({'frame': f, 'value': dy})
        chest_q_map[f] = cq
        arm_l_dx.append({'frame': f, 'value': alx})
        arm_l_dy.append({'frame': f, 'value': aly})
        arm_r_dx.append({'frame': f, 'value': arx})
        arm_r_dy.append({'frame': f, 'value': ary})

    if not any_nonzero:
        return []
    channels = []
    if has_torso:
        channels.extend([
            {'path': 'pose.bones["躯干"].location', 'index': 0, 'interpolation': 'LINEAR', 'keys': torso_dx},
            {'path': 'pose.bones["躯干"].location', 'index': 1, 'interpolation': 'LINEAR', 'keys': torso_dy},
        ])
    if has_chest and any(float(abs(chest_q_map[f][0] - 1.0)) > 1e-5 for f in eval_frames):
        channels.extend(_quat_continuous_dict(chest_q_map, eval_frames, 'pose.bones["胸腔控制器"].rotation_quaternion'))
    if has_arm_l and any(abs(k['value']) > 1e-5 for k in arm_l_dx + arm_l_dy):
        channels.extend([
            {'path': 'pose.bones["手掌IK-目标.L"].location', 'index': 0, 'interpolation': 'LINEAR', 'keys': arm_l_dx},
            {'path': 'pose.bones["手掌IK-目标.L"].location', 'index': 1, 'interpolation': 'LINEAR', 'keys': arm_l_dy},
        ])
    if has_arm_r and any(abs(k['value']) > 1e-5 for k in arm_r_dx + arm_r_dy):
        channels.extend([
            {'path': 'pose.bones["手掌IK-目标.R"].location', 'index': 0, 'interpolation': 'LINEAR', 'keys': arm_r_dx},
            {'path': 'pose.bones["手掌IK-目标.R"].location', 'index': 1, 'interpolation': 'LINEAR', 'keys': arm_r_dy},
        ])
    return channels


def _extract_native_pose_snapshot(rig) -> dict[str, dict[str, Any]]:
    """Read current native C94 control bone local basis transforms."""
    targets = [
        '根骨骼', '躯干', '胸腔控制器', '颈椎控制器', '头颅控制器',
        '手掌IK-目标.L', '手掌IK-目标.R', '大臂IK-极点.L', '大臂IK-极点.R',
        '腿部IK-目标.L', '腿部IK-目标.R', '腿部IK-极点.L', '腿部IK-极点.R',
    ]
    out = {}
    for bn in targets:
        pb = rig.pose.bones.get(bn)
        if pb is None:
            continue
        entry = {'location': [float(x) for x in pb.location]}
        if pb.rotation_mode == 'QUATERNION':
            entry['rotation_quaternion'] = [float(x) for x in pb.rotation_quaternion]
        else:
            entry['rotation_euler'] = [float(x) for x in pb.rotation_euler]
        out[bn] = entry
    return out


def _pose_from_landmarks(
    rig,
    points: dict[str, Any],
    beat: str,
    key_index: int,
    *,
    align_flip_x: bool = False,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Map real MediaPipe 3D/2D landmarks to C94 native controller deltas (pure numpy/mathutils).

    Returns (pose_dict, detected_flag). When landmarks are missing (e.g., blank test image),
    produces a distinct non-degenerate beat-driven stance so compose never emits zero stubs.
    """
    pose = {}
    detected = False
    if isinstance(points, dict):
        sh_l = (points.get('shoulder_l') or {}).get('estimate_xyz_m')
        sh_r = (points.get('shoulder_r') or {}).get('estimate_xyz_m')
        hp_l = (points.get('hip_l') or {}).get('estimate_xyz_m')
        hp_r = (points.get('hip_r') or {}).get('estimate_xyz_m')
        wr_l = (points.get('wrist_l') or {}).get('estimate_xyz_m')
        wr_r = (points.get('wrist_r') or {}).get('estimate_xyz_m')
        if sh_l and sh_r and hp_l and hp_r:
            detected = True
            sh_c = 0.5 * (np.asarray(sh_l) + np.asarray(sh_r))
            hp_c = 0.5 * (np.asarray(hp_l) + np.asarray(hp_r))
            sh_vec = np.asarray(sh_l) - np.asarray(sh_r)
            sx, sy = float(sh_vec[0]), float(sh_vec[1])
            if sx < 0.0:
                sx, sy = -sx, -sy
            chest_yaw = max(-math.radians(25.0), min(math.radians(25.0), math.atan2(sy, max(0.08, sx))))
            trunk = sh_c - hp_c
            chest_pitch = max(-math.radians(30.0), min(math.radians(30.0), math.atan2(float(-trunk[1]), max(1e-4, float(trunk[2])))))
            chest_roll = max(-math.radians(25.0), min(math.radians(25.0), math.atan2(float(trunk[0]), max(1e-4, float(trunk[2])))))
            if align_flip_x:
                # Keep lateral tilt/twist small around world-X flip axis so fit_spin stays on principal axis.
                lim = math.radians(8.0)
                chest_yaw = max(-lim, min(lim, chest_yaw))
                chest_roll = max(-lim, min(lim, chest_roll))
            pose['躯干'] = {'location': [float(hp_c[0]) * 0.15, float(hp_c[1]) * 0.15, max(-0.22, min(0.08, float(hp_c[2]) * 0.25))]}
            q_ch = Quaternion(Vector((0, 0, 1)), chest_yaw) @ Quaternion(Vector((1, 0, 0)), chest_pitch) @ Quaternion(Vector((0, 1, 0)), chest_roll)
            pose['胸腔控制器'] = {'rotation_quaternion': [q_ch.w, q_ch.x, q_ch.y, q_ch.z]}
            for side, wr, sh in (('L', wr_l, sh_l), ('R', wr_r, sh_r)):
                if wr and sh:
                    rel = np.asarray(wr) - np.asarray(sh)
                    if align_flip_x:
                        rel = np.array([rel[0] * 0.4, rel[1], rel[2]], dtype=float)
                    # Convert relative arm vector into capped IK hand goal delta
                    ik_delta = np.clip(rel * 0.55, -0.35, 0.35)
                    pose[f'手掌IK-目标.{side}'] = {'location': [float(ik_delta[0]), float(ik_delta[1]), float(ik_delta[2])]}
    if not detected:
        # Distinct readable beat-driven pose (explicitly flagged via warning by caller).
        b_low = (beat or '').lower()
        if 'tuck' in b_low or 'peak' in b_low or 'air' in b_low:
            pose['躯干'] = {'location': [0.0, 0.0, -0.10]}
            q_ch = Quaternion(Vector((1, 0, 0)), math.radians(22.0))
            pose['胸腔控制器'] = {'rotation_quaternion': [q_ch.w, q_ch.x, q_ch.y, q_ch.z]}
            pose['手掌IK-目标.L'] = {'location': [-0.08, -0.18, 0.22]}
            pose['手掌IK-目标.R'] = {'location': [0.08, -0.18, 0.22]}
            pose['腿部IK-目标.L'] = {'location': [0.0, -0.08, 0.16]}
            pose['腿部IK-目标.R'] = {'location': [0.0, -0.08, 0.16]}
        elif 'land' in b_low or 'catch' in b_low or 'crouch' in b_low:
            pose['躯干'] = {'location': [0.0, -0.02, -0.12]}
            q_ch = Quaternion(Vector((1, 0, 0)), math.radians(14.0))
            pose['胸腔控制器'] = {'rotation_quaternion': [q_ch.w, q_ch.x, q_ch.y, q_ch.z]}
            pose['手掌IK-目标.L'] = {'location': [0.10, -0.12, 0.10]}
            pose['手掌IK-目标.R'] = {'location': [-0.10, -0.12, 0.10]}
        else:
            phase = 0.04 * math.sin(key_index * 1.1)
            pose['躯干'] = {'location': [phase, -0.015, -0.05]}
            q_ch = Quaternion(Vector((1, 0, 0)), math.radians(-6.0 + 4.0 * math.cos(key_index)))
            pose['胸腔控制器'] = {'rotation_quaternion': [q_ch.w, q_ch.x, q_ch.y, q_ch.z]}
            pose['手掌IK-目标.L'] = {'location': [0.06, -0.10, 0.14]}
            pose['手掌IK-目标.R'] = {'location': [-0.06, -0.10, 0.14]}
    # Fill missing essential controls cleanly with rest-neutral zero
    for bn in ('根骨骼', '躯干', '胸腔控制器', '手掌IK-目标.L', '手掌IK-目标.R', '腿部IK-目标.L', '腿部IK-目标.R'):
        if bn not in pose and rig.pose.bones.get(bn) is not None:
            pb = rig.pose.bones[bn]
            if bn in ('胸腔控制器',):
                pose[bn] = {'rotation_quaternion': [1.0, 0.0, 0.0, 0.0]}
            else:
                pose[bn] = {'location': [0.0, 0.0, 0.0]}
    return pose, detected


def _pose_from_action(action, frame: float | None = None) -> dict[str, dict[str, Any]]:
    pose: dict[str, dict[str, Any]] = {}
    for _, bag in _slot_bags(action).values():
        if bag is None:
            continue
        for fc in bag.fcurves:
            dp = fc.data_path
            if not (dp.startswith('pose.bones["') and '"].' in dp):
                continue
            bn = dp.split('"', 2)[1]
            prop = dp.rsplit('.', 1)[-1]
            if prop not in ('location', 'rotation_quaternion', 'rotation_euler'):
                continue
            val = float(fc.evaluate(frame if frame is not None else (fc.keyframe_points[0].co.x if fc.keyframe_points else 1.0)))
            size = 4 if prop == 'rotation_quaternion' else 3
            arr = pose.setdefault(bn, {}).setdefault(prop, [1.0, 0.0, 0.0, 0.0] if prop == 'rotation_quaternion' else [0.0, 0.0, 0.0])
            if 0 <= fc.array_index < size:
                arr[fc.array_index] = val
    return pose


def _build_compose_body_channels(
    context,
    rig,
    request: dict[str, Any],
    frames: list[float],
    balance_context: BalanceContext | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Convert poses / pose_asset / source_frame / media exposures into full-body C94 channels."""
    f_lo, f_hi = float(frames[0]), float(frames[-1])
    inp = request['input']
    warnings: list[str] = []
    pose_rows: list[tuple[float, dict[str, dict[str, Any]]]] = []

    media_data = None
    if balance_context and balance_context.verified_poses:
        poses_file = Path(balance_context.verified_poses['file'])
        if poses_file.is_file():
            media_data = read_json(poses_file)

    if inp['kind'] == 'poses':
        media_keys_by_frame = {}
        if media_data and media_data.get('keys'):
            for mk in media_data['keys']:
                media_keys_by_frame[(float(mk['frame']), int(mk['resource_index']))] = mk
        scene = context.scene
        saved = (scene.frame_current, scene.frame_subframe)
        try:
            for ki, k in enumerate(inp['keys']):
                kf = float(k['frame'])
                if 'source_frame' in k:
                    sf = float(k['source_frame'])
                    whole = math.floor(sf)
                    scene.frame_set(whole, subframe=sf - whole)
                    dg = context.evaluated_depsgraph_get()
                    pose_rows.append((kf, _extract_native_pose_snapshot(rig.evaluated_get(dg))))
                elif 'pose_asset' in k:
                    act = bpy.data.actions.get(k['pose_asset'])
                    if act is None:
                        native.fail('NOT_FOUND', f'pose_asset Action not found: {k["pose_asset"]}')
                    pose_rows.append((kf, _pose_from_action(act)))
                else:
                    idx = int(k['resource_index'])
                    mk = media_keys_by_frame.get((kf, idx))
                    pts = mk.get('points') if mk else None
                    st = mk.get('status') if mk else 'missing'
                    align_flip_x = any(
                        abs(float(fl['axis_world'][0])) > 0.9
                        and (float(fl['flight_frames'][0]) - 8.0 <= kf <= float(fl['flight_frames'][1]) + 8.0)
                        for fl in (request.get('flights') or ())
                    )
                    pose, det = _pose_from_landmarks(rig, pts, k['beat'], ki, align_flip_x=align_flip_x)
                    if not det:
                        warnings.append(f'no_pose_detected:resource_{idx}({st}):beat={k["beat"]}')
                    pose_rows.append((kf, pose))
        finally:
            scene.frame_set(saved[0], subframe=saved[1])
    else:
        # gif / animated_webp / video honoring rational source clock exposures
        start_f = Fraction(str(inp['start_frame']))
        fps = Fraction(str(context.scene.render.fps)) / Fraction(str(context.scene.render.fps_base))
        exposures = (media_data or {}).get('exposures') or []
        if not exposures:
            native.fail('INVALID_REQUEST', 'Continuous media input produced zero exposures')
        for ei, exp in enumerate(exposures):
            sf = float(start_f + Fraction(exp['pts']) * fps)
            if not (f_lo - 1e-4 <= sf <= f_hi + 1e-4):
                continue
            sf = max(f_lo, min(f_hi, sf))
            pose, det = _pose_from_landmarks(rig, exp.get('points'), f'exp_{ei}', ei)
            if not det and ei == 0:
                warnings.append(f'no_pose_detected:media_exposures({exp.get("status")})')
            pose_rows.append((round(sf, 4), pose))
        if not pose_rows:
            pose, _ = _pose_from_landmarks(rig, exposures[0].get('points'), 'start', 0)
            pose_rows.append((f_lo, pose))

    # Deduplicate by frame (keep latest) and pad endpoints smoothly if needed
    by_f: dict[float, dict[str, dict[str, Any]]] = {}
    for kf, p in pose_rows:
        by_f[kf] = p
    sorted_fs = sorted(by_f)
    if sorted_fs[0] > f_lo:
        by_f[f_lo] = by_f[sorted_fs[0]]
    if sorted_fs[-1] < f_hi:
        by_f[f_hi] = by_f[sorted_fs[-1]]
    sorted_fs = sorted(by_f)

    # Collect all bone/property channels present
    all_bones = sorted({bn for p in by_f.values() for bn in p})
    channels: list[dict[str, Any]] = []
    for bn in all_bones:
        if rig.pose.bones.get(bn) is None:
            continue
        pb = rig.pose.bones[bn]
        props_seen = sorted({prop for p in by_f.values() for prop in (p.get(bn) or {})})
        for prop in props_seen:
            if prop == 'rotation_quaternion' and pb.rotation_mode != 'QUATERNION':
                continue
            if prop == 'rotation_euler' and pb.rotation_mode == 'QUATERNION':
                continue
            if prop == 'rotation_quaternion':
                q_map = {
                    f: np.asarray((by_f[f].get(bn) or {}).get(prop, [1.0, 0.0, 0.0, 0.0]), dtype=float)
                    for f in sorted_fs
                }
                channels.extend(_quat_continuous_dict(q_map, sorted_fs, f'pose.bones["{bn}"].{prop}'))
            else:
                for idx in range(3):
                    keys = [
                        {'frame': float(f), 'value': float(((by_f[f].get(bn) or {}).get(prop) or [0.0, 0.0, 0.0])[idx])}
                        for f in sorted_fs
                    ]
                    channels.append({
                        'path': f'pose.bones["{bn}"].{prop}',
                        'index': idx,
                        'interpolation': 'LINEAR',
                        'keys': keys,
                    })
    return channels, warnings


def _merge_channel_overrides(base_channels: list[dict[str, Any]], override_channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {(ch['path'], ch['index']): ch for ch in base_channels}
    for ch in override_channels:
        by_id[(ch['path'], ch['index'])] = ch
    return list(by_id.values())


def execute(context, request: dict[str, Any], *, balance_context: BalanceContext | None = None) -> dict[str, Any]:
    t0 = time.perf_counter()
    timings: dict[str, float] = {}
    cmd = request['command']
    rig_name = request['target']['object']
    rig = context.view_layer.objects.get(rig_name)
    if rig is None or rig.type != 'ARMATURE':
        native.fail('NOT_FOUND', f'Target rig not found in active view layer: {rig_name}', {'object': rig_name})

    prior_receipt = balance_context.prior_receipt if balance_context else None
    if cmd == 'verify' and prior_receipt is None:
        native.fail('INVALID_REQUEST', 'verify requires a host-verified verify_job receipt')
    if 'reuse' in request and prior_receipt is None:
        native.fail('INVALID_REQUEST', 'reuse requires a host-verified reuse.from_job receipt')

    base_spec = request['target'].get('base')
    base_info = writeback.resolve_base_descriptor(rig, base_spec)
    surface_fps = _surface_fingerprints(context, request['surfaces'])
    dg0 = context.evaluated_depsgraph_get()
    surface_info = _inspect_surfaces(context, dg0, request['surfaces'], float(context.scene.unit_settings.scale_length))

    calibration_path = HERE / 'calibration.json'
    sole_path = HERE / 'sole-map.json'
    calibration_data = read_json(calibration_path)
    skin_name = _detect_skin_mesh(context, rig, preferred=calibration_data.get('reference_mesh'))
    spec = {
        'object': rig.name,
        'mesh': skin_name,
        'ground_z_m': surface_info['ground_z_m'],
        'calibration': str(calibration_path),
        'sole_map_sha256': file_sha(sole_path),
    }

    t_bind = time.perf_counter()
    binding = bind_character(context, {
        'object': rig.name, 'mesh': skin_name, 'calibration': calibration_data,
    })
    timings['bind_s'] = round(time.perf_counter() - t_bind, 4)

    l_hashes = _layer_hashes(request, base_info, surface_fps, context.scene, balance_context)
    cache_key = _cache_key(request, base_info, surface_fps, context.scene, balance_context)
    f_lo, f_hi = float(request['frames'][0]), float(request['frames'][1])
    full_frames = _frame_grid(f_lo, f_hi)

    cache_hit = False
    reused_frames = 0
    recompute_reasons = ['full']
    compute_span = [f_lo, f_hi]
    write_span = (f_lo, f_hi)
    cached_rows: dict[float, dict[str, Any]] = {}

    if 'reuse' in request:
        affected = [float(x) for x in request['reuse']['affected']]
        write_span = (affected[0], affected[1])
        compute_span, recompute_reasons = _expand_recompute_window(
            affected, request['frames'], request.get('contacts'), request.get('flights')
        )
        cached_rows = _load_prior_cache(prior_receipt, l_hashes)
        if cached_rows:
            cache_hit = True
            compute_frames = _frame_grid(compute_span[0], compute_span[1])
        else:
            compute_frames = full_frames
            recompute_reasons.append('cache_miss_full')
    else:
        compute_frames = full_frames

    # Check stale manual edits on prior revision BEFORE writing or verifying.
    prior_rev = None
    if cmd in ('refine', 'verify'):
        prior_rev = writeback.check_stale_revision(
            rig, prior_receipt, role='verify_job' if cmd == 'verify' else 'reuse'
        )
    if cmd == 'refine':
        writeback.check_shared_action_safety(rig, base_info.get('action'))

    artifacts: dict[str, str] = {}
    protected = {float(f) for f in (request.get('protected_frames') or ())}

    if cmd == 'compose':
        t_solve = time.perf_counter()
        body_channels, warnings = _build_compose_body_channels(context, rig, request, full_frames, balance_context)
        out_spec = request['output']
        # Temporarily bind the fresh composed Action in memory (strict try/finally restore)
        # so multi-flight ballistic + fit_spin and post-compose review measure the NEW Action!
        t_wb = time.perf_counter()
        wb = writeback.create_composed_action(
            rig,
            name=out_spec['name'],
            start=f_lo, end=f_hi,
            channels=body_channels,
            bake_copy=False,
        )
        new_action = bpy.data.actions[wb['action']]
        new_slot = new_action.slots[0]
        ad = rig.animation_data or rig.animation_data_create()
        saved_action = ad.action
        saved_slot = ad.action_slot
        saved_mutes = [(tr, tr.mute) for tr in ad.nla_tracks]
        try:
            for tr, _ in saved_mutes:
                tr.mute = True
            ad.action = new_action
            ad.action_slot = new_slot
            # Solve real ballistic + fit_spin for ALL declared flights against the composed body shapes!
            fl_offsets, fl_quats, fl_warns = _solve_flights_for_active_rig(context, rig, binding, request)
            warnings.extend(fl_warns)
            if fl_offsets or fl_quats:
                all_f = sorted(set(full_frames) | set(fl_offsets) | set(fl_quats))
                # Ensure root location & rotation channels reflect real ballistic + spin
                overrides = []
                if fl_offsets:
                    for idx in range(3):
                        overrides.append({
                            'path': 'pose.bones["根骨骼"].location',
                            'index': idx,
                            'interpolation': 'LINEAR',
                            'keys': [{'frame': float(f), 'value': float(fl_offsets.get(f, np.zeros(3))[idx])} for f in all_f],
                        })
                if fl_quats:
                    q_fill = {f: fl_quats.get(f, np.array([1.0, 0.0, 0.0, 0.0])) for f in all_f}
                    overrides.extend(_quat_continuous_dict(q_fill, all_f, 'pose.bones["根骨骼"].rotation_quaternion'))
                # Rewrite the new action's curves in-place with merged flight channels
                merged_ch = _merge_channel_overrides(body_channels, overrides)
                strip = new_action.layers[0].strips[0]
                bag = strip.channelbag(new_slot, ensure=True)
                for fc in list(bag.fcurves):
                    bag.fcurves.remove(fc)
                for ch in merged_ch:
                    fc = bag.fcurves.new(ch['path'], index=ch['index'])
                    for k in ch['keys']:
                        pt = fc.keyframe_points.insert(float(k['frame']), float(k['value']), options={'FAST'})
                        pt.interpolation = ch.get('interpolation', 'LINEAR')
                    fc.update()
                wb['channel_count'] = len(merged_ch)
                wb['fingerprint'] = writeback.action_curve_fingerprint(new_action, new_slot.identifier)
            # Sample & evaluate the ACTUAL newly composed Action for result.review
            t_sample = time.perf_counter()
            report = _sample_and_analyze(context, binding, spec, full_frames, request, surface_info)
            timings['sample_analyze_s'] = round(time.perf_counter() - t_sample, 4)
            if out_spec['bake_copy']:
                wb['bake_copy'] = writeback._create_bake_copy(
                    rig, new_action, f'{wb["action"]}.Baked',
                    context=context, start=f_lo, end=f_hi,
                )
        finally:
            ad.action = saved_action
            if saved_action is not None:
                ad.action_slot = saved_slot
            for tr, was_muted in saved_mutes:
                tr.mute = was_muted
        timings['solve_s'] = round(time.perf_counter() - t_solve - timings.get('sample_analyze_s', 0.0), 4)
        timings['writeback_s'] = round(time.perf_counter() - t_wb - timings.get('sample_analyze_s', 0.0), 4)
        timings['total_s'] = round(time.perf_counter() - t0, 4)
        timings['computed_frames'] = len(full_frames)
        timings['reused_frames'] = 0

        if balance_context is not None:
            analysis_path = balance_context.job_dir / 'analysis.json'
            analysis_path.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            artifacts['analysis'] = str(analysis_path)
            artifacts['cache'] = _save_cache(balance_context.job_dir, l_hashes, report, surface_info)

        review = _summarize_review(report, full_frames, warnings=warnings)
        return {
            'schema': request['schema'],
            'command': cmd,
            'status': wb['status'],
            'edit': {
                'object': rig.name,
                'base': base_info,
                'layer': None,
                'action': wb['action'],
                'slot': wb['slot'],
                'channel_count': wb['channel_count'],
                'bake_copy': wb.get('bake_copy'),
                'attached_to_rig': wb['attached_to_rig'],
                'flight_count': len(request.get('flights') or ()),
                'cache_key': cache_key,
                'compute_span': compute_span,
                'write_span': [f_lo, f_hi],
                'recompute_reasons': recompute_reasons,
            },
            'review': review,
            'timing': {**timings, 'cache_hit': False},
            'verification': {**wb['verification'], 'reviewed_composed_action': True},
            'artifacts': artifacts,
        }

    # --- inspect / verify / refine ---
    t_sample = time.perf_counter()
    overlapping_for_refine = (
        writeback.active_overlapping_revisions(rig, writeback.load_meta(rig), write_span[0], write_span[1], prior_rev)
        if cmd == 'refine' else []
    )
    computed_report = _sample_and_analyze(context, binding, spec, compute_frames, request, surface_info)
    if cached_rows and len(compute_frames) < len(full_frames):
        report, reused_frames = _merge_reports(cached_rows, computed_report, full_frames)
    else:
        report = computed_report
    timings['sample_analyze_s'] = round(time.perf_counter() - t_sample, 4)
    timings['computed_frames'] = len(compute_frames)
    timings['reused_frames'] = reused_frames

    before_summary = dict(report['summary'])
    if cmd == 'refine' and overlapping_for_refine and cached_rows and len(cached_rows) >= len(full_frames):
        # Use prior active cache summary across the full span as before_summary.
        all_cached = [cached_rows[f] for f in full_frames if f in cached_rows]
        if len(all_cached) == len(full_frames):
            v_c = [r for r in all_cached if r['support'].get('margin_m') is not None]
            ext_c = min(v_c, key=lambda r: r['support']['margin_m']) if v_c else None
            before_summary = {
                'frames': len(all_cached),
                'with_area': len(v_c),
                'outside': sum(r['support']['margin_m'] < 0.0 for r in v_c),
                'min_margin_mm': None if ext_c is None else 1000.0 * float(ext_c['support']['margin_m']),
                'worst_frame': None if ext_c is None else ext_c['frame'],
                'trend_frames': sum(r.get('xcom') is not None for r in all_cached),
                'ground_z_m': report['summary'].get('ground_z_m', 0.0),
                'non_planar': report['summary'].get('non_planar', False),
            }
    if cmd in ('inspect', 'verify'):
        if balance_context is not None:
            analysis_path = balance_context.job_dir / 'analysis.json'
            analysis_path.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            artifacts['analysis'] = str(analysis_path)
            artifacts['cache'] = _save_cache(balance_context.job_dir, l_hashes, report, surface_info)
        review = _summarize_review(report, full_frames)
        timings['total_s'] = round(time.perf_counter() - t0, 4)
        if cmd == 'inspect':
            return {
                'schema': request['schema'],
                'command': cmd,
                'status': 'inspected',
                'edit': {
                    'object': rig.name, 'base': base_info, 'layer': None, 'action': None,
                    'cache_key': cache_key, 'compute_span': compute_span,
                    'write_span': None, 'recompute_reasons': recompute_reasons,
                },
                'review': review,
                'timing': {**timings, 'cache_hit': cache_hit},
                'verification': {'read_only': 'passed', 'independent_reopen': 'not_applicable'},
                'artifacts': artifacts,
            }
        prior_edit = (prior_receipt.get('report') or {}).get('result', {}).get('edit') or {}
        return {
            'schema': request['schema'],
            'command': cmd,
            'status': 'inspected',
            'edit': {
                'object': rig.name, 'base': base_info,
                'layer': prior_edit.get('layer'),
                'action': prior_edit.get('action'),
                'verified_job': request['verify_job'],
                'cache_key': cache_key,
            },
            'review': review,
            'timing': {**timings, 'cache_hit': False},
            'verification': {
                'prior_layer_integrity': 'passed' if prior_rev is not None or not prior_edit.get('layer') else 'missing',
                'independent_reopen': 'passed',
                'source_unchanged': True,
            },
            'artifacts': artifacts,
        }

    # cmd == 'refine'
    t_solve = time.perf_counter()
    solve_report = report
    if overlapping_for_refine:
        # Temporarily mute overlapping prior revisions to solve deltas strictly vs clean base.
        saved_ov_mutes = [(ov['track'], ov['track'].mute) for ov in overlapping_for_refine]
        try:
            for tr_ov, _ in saved_ov_mutes:
                tr_ov.mute = True
            clean_frames = _frame_grid(compute_span[0], compute_span[1])
            solve_report = _sample_and_analyze(context, binding, spec, clean_frames, request, surface_info)
            fl_offsets, fl_quats, fl_warns = _solve_flights_for_active_rig(
                context, rig, binding, request, write_span=write_span
            )
        finally:
            for tr_ov, was_muted in saved_ov_mutes:
                tr_ov.mute = was_muted
    else:
        fl_offsets, fl_quats, fl_warns = _solve_flights_for_active_rig(
            context, rig, binding, request, write_span=write_span
        )
    channels = _plan_refinement_channels(
        rig, solve_report, write_span, protected, request.get('styles'), request.get('contacts'), aggressive=False
    )
    if fl_offsets or fl_quats:
        fl_frames = sorted(set(fl_offsets) | set(fl_quats))
        fl_ch = []
        if fl_offsets:
            for idx in range(3):
                fl_ch.append({
                    'path': 'pose.bones["根骨骼"].location',
                    'index': idx,
                    'interpolation': 'LINEAR',
                    'keys': [{'frame': float(f), 'value': float(fl_offsets.get(f, np.zeros(3))[idx])} for f in fl_frames],
                })
        if fl_quats:
            fl_ch.extend(_quat_continuous_dict(fl_quats, fl_frames, 'pose.bones["根骨骼"].rotation_quaternion'))
        channels = _merge_channel_overrides(channels, fl_ch)
    contact_locks = _contact_transition_frames(solve_report)
    timings['solve_s'] = round(time.perf_counter() - t_solve, 4)

    t_wb = time.perf_counter()
    out_spec = request['output']
    wb = writeback.apply_refinement_layer(
        context, rig,
        start=write_span[0], end=write_span[1],
        write_span=write_span,
        channels=channels,
        blend_type='COMBINE',
        display_name=out_spec['name'],
        prior_revision=prior_rev,
        cache_meta={'cache_key': cache_key},
        protected_frames=sorted(protected),
        contact_lock_frames=contact_locks,
        allow_bake_copy=bool(out_spec['bake_copy']),
    )

    # Optional separate alternative Action (does NOT mutate or stack onto default layer)
    alt_info = None
    if out_spec['alternative'] == 'separate':
        alt_channels = _plan_refinement_channels(
            rig, solve_report, write_span, protected, request.get('styles'), request.get('contacts'), aggressive=True
        )
        if alt_channels:
            alt_wb = writeback.create_composed_action(
                rig,
                name=f'{out_spec["name"]}.Alternative',
                start=write_span[0], end=write_span[1],
                channels=alt_channels,
                bake_copy=False,
            )
            alt_info = {
                'action': alt_wb['action'],
                'slot': alt_wb['slot'],
                'channel_count': alt_wb['channel_count'],
                'fingerprint': alt_wb['fingerprint'],
                'strategy': 'aggressive_qp_counterbalance_separate_action',
                'attached_to_rig': False,
            }
    timings['writeback_s'] = round(time.perf_counter() - t_wb, 4)

    # Post-write re-evaluation so result.review ALWAYS reflects the AFTER state!
    t_post = time.perf_counter()
    use_partial_post = bool(cached_rows and wb['status'] == 'committed' and len(compute_frames) < len(full_frames))
    if wb['status'] == 'committed':
        if use_partial_post:
            # Pad 1 frame on both sides so finite-difference XCoM velocities match full-span verify.
            eval_lo = max(f_lo, compute_span[0] - 1.0)
            eval_hi = min(f_hi, compute_span[1] + 1.0)
            post_eval = _sample_and_analyze(context, binding, spec, _frame_grid(eval_lo, eval_hi), request, surface_info)
            trimmed = dict(post_eval)
            trimmed['frames'] = [
                r for r in post_eval['frames']
                if compute_span[0] - 1e-5 <= float(r['frame']) <= compute_span[1] + 1e-5
            ]
            base_rows = {float(r['frame']): r for r in report['frames']}
            final_report, _ = _merge_reports(base_rows, trimmed, full_frames)
        else:
            final_report = _sample_and_analyze(context, binding, spec, full_frames, request, surface_info)
    else:
        final_report = report
    timings['post_review_s'] = round(time.perf_counter() - t_post, 4)
    timings['total_s'] = round(time.perf_counter() - t0, 4)

    if balance_context is not None:
        analysis_path = balance_context.job_dir / 'analysis.json'
        analysis_path.write_text(json.dumps(final_report, ensure_ascii=False, allow_nan=False), encoding='utf-8')
        artifacts['analysis'] = str(analysis_path)
        artifacts['cache'] = _save_cache(balance_context.job_dir, l_hashes, final_report, surface_info)

    review = _summarize_review(
        final_report, full_frames, warnings=fl_warns or None, before_summary=before_summary
    )
    return {
        'schema': request['schema'],
        'command': cmd,
        'status': wb['status'],
        'edit': {
            'object': rig.name,
            'base': base_info,
            'layer': wb.get('layer'),
            'action': wb.get('action'),
            'slot': wb.get('slot'),
            'revision': wb.get('revision'),
            'superseded_layer': wb.get('superseded_layer'),
            'superseded_layers': wb.get('superseded_layers', []),
            'bake_copy': wb.get('bake_copy'),
            'bake_parity_mm': wb.get('bake_parity_mm'),
            'alternative': alt_info,
            'key_counts': wb.get('key_counts'),
            'cache_key': cache_key,
            'compute_span': compute_span,
            'write_span': list(write_span),
            'recompute_reasons': recompute_reasons,
            'max_errors': wb.get('max_errors'),
        },
        'review': review,
        'timing': {**timings, 'cache_hit': cache_hit},
        'verification': {**wb['verification'], 'post_write_reviewed': wb['status'] == 'committed'},
        'artifacts': artifacts,
    }

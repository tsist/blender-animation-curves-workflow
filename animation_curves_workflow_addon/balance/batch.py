"""Single-process batch analysis, layered cache, local recompute, multi-joint refine,
and full-body compose dispatch for animation.balance.v1.

Pure bpy + numpy + mathutils + stdlib (ZERO scipy dependency) so it runs directly
inside Blender 5.3's bundled Python under production_worker.py.
"""
from __future__ import annotations

from contextlib import contextmanager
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
from .core.analyze import analyze as analyze_flat, nearest_inside, footprint, window_reports
from .core.flight import ballistic, root_offsets
from .core.loads import assess_loads
from .core.mass import segment_com
from .core.spin import fit_spin
from .core.support import _hull, evaluate_support
from .core.terrain import analyze_terrain
from .sample import snapshot
from . import writeback, action_eval
from .held_load import sample_grips, grip_summary
from .surface_motion import finish_contacts

ALGO_VERSION = 'animation.balance.batch.v3.2'
HERE = Path(__file__).resolve().parent
CACHE_FILE = 'balance-cache.json'


def _sha_obj(data: Any) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
    ).hexdigest()


def _surface_fingerprints(context, surfaces: list[str], *, legacy=False) -> dict[str, str]:
    out = {}
    dg = context.evaluated_depsgraph_get()
    for name in surfaces:
        if name == 'ground' and context.scene.objects.get(name) is None:
            out[name] = _sha_obj({'kind': 'analytical', 'z_m': 0})
            continue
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
        if legacy:
            out[name] = _sha_obj({'verts': len(m.vertices), 'polys': len(m.polygons),
                                  'bmin': bmin, 'bmax': bmax, 'matrix': mat})
            continue
        loops = np.empty(len(m.loops), dtype=np.int32)
        m.loops.foreach_get('vertex_index', loops)
        out[name] = _sha_obj({'verts': len(m.vertices), 'polys': len(m.polygons),
                             'bmin': bmin, 'bmax': bmax, 'matrix': mat,
                             'positions': hashlib.sha256(co.tobytes()).hexdigest() if len(m.vertices) else None,
                             'loops': hashlib.sha256(loops.tobytes()).hexdigest()})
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
        if name == 'ground' and context.scene.objects.get(name) is None:
            # Explicit S03 / S04 world reference. No floor object is created.
            planes.append(dict(id=name, origin=[0., 0., 0.], normal=[0., 0., 1.], axis_u=[1., 0., 0.],
                               bounds=[-1.e9, 1.e9, -1.e9, 1.e9], top_z=0., analytical=True))
            top_zs.append(0.)
            continue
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
        if np.linalg.norm(normal[:2]) > 1e-5:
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
    if len(planes) > 1 or (top_zs and (max(top_zs) - min(top_zs) > 0.002)):
        is_flat = False
    ground_z = float(np.median(top_zs)) if top_zs else 0.0
    return {'is_flat': is_flat, 'ground_z_m': ground_z, 'planes': planes}


def _seat_and_floor(info, request):
    seats = {c['surface'] for c in request.get('contacts', ()) if c['part'].split('.')[0] == 'seat'}
    if not seats:
        return info
    seats_above = [s for s in info['planes'] if s['id'] in seats]
    floors = [s for s in info['planes'] if s['id'] not in seats]
    if (len(seats_above) != 1 or len(floors) != 1 or
            any(np.linalg.norm(s['normal'][:2]) > 1.e-5 for s in info['planes'])):
        return info
    chair, ground = seats_above[0], floors[0]
    if chair['top_z'] <= ground['top_z']:
        native.fail('INVALID_REQUEST', '坐面须高于地面并单独声明')
    x, y = chair['origin'][:2]
    left, right, front, back = chair['bounds']
    seat = dict(object=chair['id'], bounds_m=[x+left, x+right, y+front, y+back], z_m=chair['top_z'])
    return dict(info, seat=seat, ground_z_m=ground['top_z'], is_flat=True)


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
            # The host already authenticated the last *output* as the current input.
            # Its original input file differs on every committed edit.
            'scene': scene.name, 'clock_map': [scene.render.frame_map_old, scene.render.frame_map_new],
            'gravity_enabled': scene.use_gravity, 'rig': request['target'].get('rig'),
            'calibration': file_sha(HERE / 'calibration.json'), 'sole': file_sha(HERE / 'sole-map.json'),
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
        'flights': _sha_obj(request.get('flights')),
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


def _can_reuse_samples(surface_info, request):
    # Movable hands, other support planes, grips and carried objects need live meshes.
    return (surface_info['is_flat'] and not request.get('loads') and not request.get('flights')
            and all(c['part'].startswith(('foot.', 'heel.', 'toe.')) for c in request.get('contacts', ())))


def _self_contained(context):
    # A matching .blend does not bind a linked target's transform or mesh.
    # Reuse only with a trusted, empty inventory on BOTH sides of the handoff.
    if context is None or context.external_paths != () or context.resources:
        return False
    if context.prior_receipt:
        report = context.prior_receipt.get('report') or {}
        if report.get('source_external_paths') != [] or report.get('declared_resources') != []:
            return False
    return True


def _load_prior_cache(prior_receipt, cur_hashes, current_eval, *, clean=None):
    """Only authenticated, observable measurements can be reused. Never splice derived rows."""
    if not prior_receipt or not prior_receipt.get('job_dir'):
        return {}
    path = Path(prior_receipt['job_dir']) / CACHE_FILE
    receipt = prior_receipt.get('report') or {}
    try:
        if not receipt.get('cache_sha256') or file_sha(path) != receipt['cache_sha256']:
            return {}
        data = read_json(path)
        if data.get('schema') != 'balance.observations.v2' or data.get('evaluation') != current_eval:
            return {}
        hashes = data['layer_hashes']
        if any(hashes.get(key) != digest for key, digest in cur_hashes.items() if key != 'styles'):
            return {}
        samples = {float(row['frame']): row for row in data['samples']}
        if clean is not None and isinstance(data.get('base'), dict):
            clean.update(data['base'])
        return samples
    except (KeyError, TypeError, ValueError, OSError):
        return {}


def _save_cache(job_dir, layer_hashes, report, pool, *, clean=None):
    path = job_dir / CACHE_FILE
    payload = dict(schema='balance.observations.v2', layer_hashes=layer_hashes,
                   evaluation=report['evaluation'], samples=[pool[f] for f in sorted(pool)])
    if clean:
        payload['base'] = clean
    path.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')), encoding='utf-8')
    return str(path)


def _pack_base(evaluation, samples, bases):
    # A second input stream for the solver, separate from the visible
    # revision. Never treat a delta-corrected observation as the bare rig.
    if not samples or not bases:
        return {}
    return dict(evaluation=evaluation, samples=[
        dict(sample=samples[f], axes={k: [list(row) for row in m] for k,m in bases[f].items()})
        for f in sorted(samples.keys() & bases.keys())])


def _unpack_base(clean, evaluation, frames):
    if clean.get('evaluation') != evaluation:
        return {}, {}
    selected = set(frames)
    samples, bases = {}, {}
    try:
        for item in clean['samples']:
            row = item['sample']
            f = float(row['frame'])
            if f in selected:
                samples[f] = row
                bases[f] = {k: Matrix(m) for k,m in item['axes'].items()}
    except (KeyError, TypeError, ValueError):
        return {}, {}
    return samples, bases


def _observation(sample, ground):
    """Retain only the effective contact hull and anatomical samples, never the skin."""
    endpoints = {key: dict(head=v['head'], tail=v['tail']) for key, v in sample['endpoints'].items()}
    sites = {key: dict(point=v['point'], normal=v['normal']) for key, v in sample['sites'].items()}
    sole = {key: dict(min_gap_m=v['min_gap_m'], near_m=footprint(sample, key, .003, ground))
            for key, v in sample['sole'].items()}
    return dict(frame=sample['frame'], endpoints=endpoints, sites=sites, sole=sole, props=[], legacy_centers=None)


@contextmanager
def _controls_only(context, binding, production):
    """Skip only the terminal display subdivision during private rig-only passes.

    No support, skin, load or margin is measured here. Leave the artist's
    session and any rig with an external geometry dependency untouched.
    """
    skin, rig = binding.skin, binding.rig
    end = skin.modifiers[-1] if skin.modifiers else None
    allowed = (production is not None and bpy.app.background and end and end.type == 'SUBSURF'
               and end.show_viewport and not skin.library and not skin.override_library
               and not rig.constraints and not rig.parent
               and not any(getattr(c, 'target', None) not in (None, rig)
                           for pb in rig.pose.bones for c in pb.constraints))
    if not allowed:
        yield
        return
    skin_ad = skin.animation_data
    if skin_ad and (skin_ad.action or skin_ad.nla_tracks or
                    any(fc.data_path == end.path_from_id('show_viewport') for fc in skin_ad.drivers)):
        yield
        return
    # A driven input from evaluated geometry makes the whole stack necessary.
    for owner in (rig, rig.data):
        ad = owner.animation_data
        if ad and any(getattr(t, 'id', None) not in (None, rig, rig.data)
                      for fc in ad.drivers for var in fc.driver.variables for t in var.targets):
            yield
            return
    try:
        end.show_viewport = False
        context.view_layer.update()
        yield
    finally:
        end.show_viewport = True
        context.view_layer.update()
        from .c94 import topology
        ev = skin.evaluated_get(context.evaluated_depsgraph_get())
        if topology(ev.data) != binding.report['identity']['topology']:
            native.fail('VALIDATION_FAILED', '修正后蒙皮与标定拓扑不一致')


def _control_basis(rig_ev):
    """Reuse the same evaluated rig as the skin pass, including any turn of the base."""
    bases = {}
    for key, name in (('torso_loc', '躯干'), ('arm_l_loc', '手掌IK-目标.L'), ('arm_r_loc', '手掌IK-目标.R')):
        if rig_ev.pose.bones.get(name):
            bases[key] = _loc_world_basis_3x3(rig_ev, name)
    chest = rig_ev.pose.bones.get('胸腔控制器')
    if chest:
        bases['chest_rot'] = (rig_ev.matrix_world.to_3x3().normalized() @ chest.matrix.to_3x3()).normalized()
    return bases


def _sample_and_analyze(
    context,
    binding,
    spec: dict[str, Any],
    frames: list[float],
    request: dict[str, Any],
    surface_info: dict[str, Any],
    *, observation_pool=None, timeline=None, world_frames=None,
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
    has_seat = any(ct['part'].split('.')[0] == 'seat' for ct in declared_contacts)
    # A carried handle is not a source of support from the environment.
    # Explicit finite contact descriptors drive this adapter. The older
    # multibody detector has its own CLI for automatic palm discovery.
    extra_support = has_knees or has_seat or any(
        ct['part'].startswith('palm.') and ct.get('bearing') and ct['mode'] != 'grip'
        for ct in declared_contacts)

    seat = surface_info.get('seat')
    pads = (has_knees or seat is not None)
    measured_regions = surface_info['is_flat'] and extra_support and (not has_seat or seat is not None)
    if measured_regions:
        from . import seat_surface
        from .core.seat_support import analyze_seated
        if scale_m != 1.0 and seat:
            native.fail('INVALID_REQUEST', '坐面检测需要按米标定的 C94 工程')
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
        if frames:
            scene.frame_set(math.floor(frames[0]), subframe=frames[0] - math.floor(frames[0]))
        elif observation_pool is None or not timeline:
            native.fail('INVALID_REQUEST', 'Missing sampling times')
        dg0 = context.evaluated_depsgraph_get()
        skin0 = binding.skin.evaluated_get(dg0)
        ix = sole_indices(skin0, spec)
        foot_union = {
            side: np.concatenate([v for k, v in ix.items() if k.endswith('.' + side)])
            for side in 'LR'
        }
        palm_ix = palm_indices(skin0) if (has_palms or measured_regions) else {}
        if measured_regions and pads:
            pad_ix = seat_surface.regions(skin0)
            if not seat:
                pad_ix = {k: v for k, v in pad_ix.items() if k.startswith('knee.')}
            face_ix = seat_surface.seat_faces(skin0, pad_ix) if seat else None
        knee_ix = {
            s: _body_region_indices(skin0, ('小腿', '膝'), side=s)
            for s in 'LR'
        } if has_knees and not measured_regions else {}
        seat_ix = _body_region_indices(skin0, ('骶骨', '臀', '大腿'), side=None) if has_seat and not measured_regions else np.asarray([], dtype=int)

        for f in frames:
            fl = math.floor(f)
            scene.frame_set(fl, subframe=f - fl)
            dg = context.evaluated_depsgraph_get()
            snap = snapshot(binding, surfaces=(), mesh=True)
            if world_frames is not None:
                world_frames[float(f)] = _control_basis(binding.rig.evaluated_get(dg))
            sites_map = {k: v['point'] for k, v in snap['sites'].items()}
            active_props = evaluated_loads(context.view_layer, dg, props_spec, sites_map, binding) if props_spec else []
            snap.update(
                frame=float(f),
                seconds=(float(f) - float(request['frames'][0])) * fps_base / fps,
                props=active_props,
                legacy_centers=None,
                sole=sample_surface(binding, dg, ix, ground_z),
            )

            if measured_regions:
                snap['regions'] = sample_surface(binding, dg, palm_ix, ground_z)
                if pads:
                    if seat:
                        seat_surface.verify_seat(context.scene, dg, seat)
                    coords = seat_surface.coordinates(binding.skin.evaluated_get(dg)) * scale_m
                    snap['regions'].update(seat_surface.measure_regions(coords, pad_ix, seat, ground_z, face_ix))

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
            if declared_loads:
                snap['grips'] = sample_grips(context, dg, ev_skin, palm_ix, request, float(f), scale_m)
            extra = []
            for ct in declared_contacts:
                c_lo, c_hi = float(ct['span'][0]), float(ct['span'][1])
                if not (c_lo <= f <= c_hi) or (ct.get('open_start') and f == c_lo) or measured_regions:
                    continue
                part = ct['part']
                if part.startswith(('foot.', 'heel.', 'toe.', 'toe_pad.', 'forefoot.')):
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

    if observation_pool is not None:
        for sample in samples:
            observation_pool[sample['frame']] = _observation(sample, ground_z)
        # Rebuild temporal dependencies, including hysteresis, derivative windows,
        # previous/next contacts and review spans, on the unbroken shot clock.
        samples = [dict(observation_pool[f], seconds=(f - float(request['frames'][0])) * fps_base / fps)
                   for f in (timeline or frames)]
    take = {
        'schema': 'balance.capture.s03',
        'spec': dict(spec, ground_z_m=ground_z, multibody=measured_regions),
        'binding': binding.report,
        'unchanged': True,
        'build': bpy.app.build_hash.decode(),
        'samples': samples,
    }
    overrides = []
    for ct in declared_contacts:
        if ct['mode'] == 'grip':
            continue
        if measured_regions:
            is_seat = ct['part'].split('.')[0] == 'seat'
            if bool(seat and ct['surface'] == seat['object']) != is_seat:
                native.fail('INVALID_REQUEST', '坐面和地面承重声明不一致')
            for part in (('seat.L', 'seat.R') if ct['part'] == 'seat' else (ct['part'],)):
                overrides.append(dict(ct, part=part, surface='seat' if is_seat else 'ground'))
        elif surface_info['is_flat'] and ct['part'].startswith(('foot.', 'heel.', 'toe.', 'toe_pad.', 'forefoot.')):
            overrides.append(dict(ct, surface='ground'))
    # In the public action API the endpoints are last contact and first landing.
    # The numerical contact detector takes an inclusive span of airborne samples.
    flight_spans = []
    for flight in request.get('flights') or ():
        lo, hi = flight['flight_frames']
        interior = [t['frame'] for t in samples if lo < t['frame'] < hi]
        if interior:
            flight_spans.append([interior[0], interior[-1]])
    opts = dict(body_mass_kg=float(request.get('body_mass_kg', 55.0)), overrides=tuple(overrides),
                flights=tuple(flight_spans), multibody=measured_regions)
    if measured_regions:
        opts.update(friction=.55)
    if measured_regions and pads:
        opts.update(seat=seat, patch_m=.004)
        if seat:
            take['spec']['seat'] = seat
        report = analyze_seated(take, opts)
    else:
        report = analyze_flat(take, **opts)
    if measured_regions:
        for row, measured in zip(report['frames'], samples, strict=True):
            row['payload_kg'] = sum(x['mass_kg'] for x in row['mass']['loads'])
            if measured.get('grips'):
                row['grips'] = measured['grips']
        report['summary'].update(ground_z_m=ground_z, non_planar=bool(seat))
        return report

    # Overlay non-planar terrain equilibrium and/or declared palm/knee/seat bearing patches.
    body_mass = float(request.get('body_mass_kg', 55.0))
    single = len(samples) == 1
    terrain = not surface_info['is_flat']
    if terrain:
        report['flight_conflicts'] = []
        report['settings']['measured_surfaces'] = terrain_specs
    for row, measured in zip(report['frames'], samples, strict=True):
        if measured.get('grips'):
            row['grips'] = measured['grips']
        f = float(row['frame'])
        in_flight = any(float(fl['flight_frames'][0]) < f < float(fl['flight_frames'][1]) for fl in (request.get('flights') or ()))
        declared = extra_contacts_by_frame.get(f, ())
        extras = [x for x in declared if x['bearing'] and x['patch']]
        ignored = [x['id'] for x in declared if x['bearing'] and not x['patch']]
        if declared:
            row['non_bearing_contacts'] = [x['id'] for x in declared if not x['bearing']]
            row['unconfirmed_contacts'] = ignored
        if terrain:
            # Terrain replaces the flat assumption even when *no* foot touches.
            t_res = analyze_terrain(row['com_world'], foot_clouds_by_frame[f], terrain_specs, mu=0.55, band_m=0.012)
            diag = t_res['diagnostics']
            contacts = t_res['contacts_world']
            gaps = [s['min_gap_m'] for s in diag['sides'].values() if s['min_gap_m'] is not None]
            row.update(terrain=diag, static_loads=t_res['static_loads'], support=t_res['support'],
                       feet=t_res['feet'], min_gap_m=min(gaps, default=0.0),
                       contact=dict(active=[c['id'] for c in contacts], declared=[], warnings=list(diag['penetrating'])))
            if in_flight and (contacts or extras or diag['penetrating']):
                report['flight_conflicts'].append(f)
                row['contact']['warnings'].append('declared_flight_near_surface')
            elif in_flight:
                row['state'] = 'airborne'
        else:
            contacts = list(row['support']['contacts'])
            if in_flight and extras and f not in report['flight_conflicts']:
                report['flight_conflicts'].append(f)
                row['contact']['warnings'].append('declared_flight_near_surface')
        if extras:
            contacts = list(contacts)
            for x in extras:
                contacts.append(dict(id=x['id'], surface=x['surface'], side='', mode=x['mode'], bearing=True,
                                     normal=x['normal'], patch=x['patch'], mu=0.55,
                                     point=np.mean(x['patch'], axis=0).tolist()))
                row['contact']['active'].append(x['id'])
            row['support'] = evaluate_support(row['com_world'], contacts, gravity=binding.report['gravity'])
            row['static_loads'] = assess_loads(row['com_world'],
                [dict(c, mu=c.get('mu', .55), mode=c.get('mode', 'plant')) for c in contacts],
                binding.report['gravity'])
            row['hands'] = ''.join(s for s in 'LR' if any(x['part'] == f'palm.{s}' for x in extras))
            row['knees'] = ''.join(s for s in 'LR' if any(x['part'] == f'knee.{s}' for x in extras))
            row['seat'] = any(x['part'] == 'seat' for x in extras)
            row['min_gap_m'] = min(row['min_gap_m'], *(x['min_gap_m'] for x in extras))
        if terrain or extra_support:
            row['contacts_world'] = contacts
            row['projected_com'] = row['support']['projected_com']
            if contacts or terrain:
                row['state'] = row['support']['kind']
                if not contacts and row['state'] == 'airborne' and not in_flight:
                    row['state'] = 'no_floor_contact'
            row['ambiguous'] = bool(ignored or row['min_gap_m'] < -.002 or
                                    (not in_flight and row['state'] != 'polygon'))

        # Annotate active carried payload mass clearly
        row['payload_kg'] = float(row['mass']['total_mass_kg'] - body_mass)
        if single:
            row['xcom'] = None
            row['xmargin_m'] = None
        if row.get('state') == 'airborne' or (in_flight and f not in report['flight_conflicts']):
            row['support']['margin_m'] = None

    motion = {}
    if terrain or extra_support:
        motion = finish_contacts(report, samples, terrain=terrain, body_mass=body_mass)
        report['review'] = window_reports(report['frames'])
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
        'non_planar': not surface_info['is_flat'], **motion,
    }
    return report


def _summarize_review(report: dict[str, Any], frames: list[float], *, warnings: list[str] | None = None,
                      before_summary: dict[str, Any] | None = None) -> dict[str, Any]:
    rows = report['frames']
    issues = []
    for r in rows:
        margin = r['support']['margin_m']
        flags = []
        if any(g['status'] in ('detached','penetrating','unverified') for g in r.get('grips', ())):
            flags.append('grip_contact')
        if r['frame'] in report.get('flight_conflicts', ()):
            flags.append('flight_contact_conflict')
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
    grip = grip_summary(rows)
    if grip:
        out['grips'] = grip
        if grip.get('warnings'):
            out.setdefault('warnings', []).extend(grip['warnings'])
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
            if write_span is not None and (fl_hi <= write_span[0] or fl_lo >= write_span[1]):
                continue
            fl_frames = sorted(set(_frame_grid(fl_lo, fl_hi)) |
                               {float(k['frame']) for k in request.get('input', {}).get('keys', ())
                                if fl_lo <= k['frame'] <= fl_hi})
            root_bases = []
            if len(fl_frames) < 2:
                continue
            t_s = [(f - fl_lo) / fps for f in fl_frames]
            endpoints = []
            payloads = []
            pivots = []
            com_measured = []
            for f in fl_frames:
                whole = math.floor(f)
                scene.frame_set(whole, subframe=f - whole)
                dg = context.evaluated_depsgraph_get()
                ev = rig.evaluated_get(dg)
                W = ev.matrix_world
                ep = {
                    role: {'head': list(binding.report['units_m'] * (W @ ev.pose.bones[name].head)),
                           'tail': list(binding.report['units_m'] * (W @ ev.pose.bones[name].tail))}
                    for role, name in binding.report['deform'].items()
                }
                endpoints.append(ep)
                props = evaluated_loads(context.view_layer, dg, request.get('loads') or (), {}, binding)
                payloads.append(props)
                m = segment_com(ep, body_mass_kg=body_mass, frame=f, props=props)
                com_measured.append(m['com_world'])
                root_pb = ev.pose.bones.get('根骨骼')
                if not root_pb or root_pb.parent or root_pb.rotation_mode != 'QUATERNION':
                    native.fail('UNSUPPORTED', 'Flight requires the native quaternion travel control')
                pivots.append(list(binding.report['units_m'] * (W @ root_pb.head)))
                basis = W.to_3x3() @ root_pb.bone.matrix_local.to_3x3()
                if max(W.to_scale()) - min(W.to_scale()) > 1e-5 or basis.determinant() <= 0:
                    native.fail('UNSUPPORTED', 'Flight requires positive uniform scale')
                location_basis = basis if root_pb.bone.use_local_location else W.to_3x3()
                root_bases.append((location_basis.inverted(), basis.to_quaternion(),
                                   root_pb.rotation_quaternion.normalized()))

            hover = flight_hover(fl_lo, fl_hi)
            arc = ballistic(t_s, com_measured[0], com_measured[-1], gravity=gravity, hover=hover)
            turns = float(fl['turns'])
            ax = np.asarray(fl['axis_world'], dtype=float)
            ax = ax / np.linalg.norm(ax)
            q_wxyz = None
            if abs(turns) > 1e-4:
                spin_res = fit_spin(
                    t_s, endpoints, axis_world=ax.tolist(), turns=turns,
                    body_mass_kg=body_mass, frames=fl_frames, props=payloads,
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
                inv, orientation, start_q = root_bases[idx]
                root_offsets_map[f] = np.asarray(inv @ Vector(deltas[idx]), dtype=float) / binding.report['units_m']
                if q_wxyz is not None:
                    # World angular displacement in the root's rest basis.
                    # COMBINE post-multiplies the animated quaternion, whereas
                    # an absolute Action needs the original rotation as well.
                    delta = orientation.inverted() @ Quaternion(q_wxyz[idx]) @ orientation
                    if request['command'] == 'refine':
                        delta = start_q.inverted() @ delta @ start_q
                    root_quats_map[f] = np.array(delta.normalized())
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


def _loc_world_basis_3x3(rig_ev, bone_name: str):
    """Return 3x3 world rotation mapping bone-local location delta -> world delta."""
    pb = rig_ev.pose.bones[bone_name]
    W = rig_ev.matrix_world.to_3x3().normalized()
    if pb.bone.use_local_location:
        # Location is expressed in the rest/parent space. Including the
        # control's own turn rotates the requested shift a second time.
        return (W @ (pb.matrix @ pb.matrix_basis.inverted_safe()).to_3x3()).normalized()
    if pb.parent is not None and pb.parent.name in rig_ev.pose.bones:
        return (W @ rig_ev.pose.bones[pb.parent.name].matrix.to_3x3()).normalized()
    return W


def _still_pose_channels(binding, report, request, protected, write_span):
    """Settle the explicit two-key C94 still through the existing response probe.

    A real one-frame request is never widened or turned into an animation.
    """
    if not (request.get('contacts') and tuple(write_span) == (1., 2.) and len(report['frames']) == 2):
        return None
    if (protected or request.get('reuse') or request.get('styles') or request.get('loads') or
            request.get('flights') or any(c['part'] not in ('foot.L','foot.R') or not c['bearing']
                              or c['mode'] != 'plant' for c in request['contacts'])):
        return None
    if any(tuple(st['scene_range']) != (1., 2.) for tr in binding.report['ownership']['tracks']
           for st in tr['strips']):
        return None
    first,last = report['frames']
    for row in (first,last):
        if (row['state'] != 'polygon' or row.get('ambiguous') or row.get('sliding') or not row['feet']
                or set(row['contact']['active']) != set(row['contact']['declared'])):
            native.fail('CONFLICT', '原姿没有足够的实测承重接触，不能按站姿回正')
    if first['feet'] != last['feet'] or math.dist(first['com_world'],last['com_world']) > .001:
        return None
    if first['support']['margin_m'] >= .02:
        return []
    from .control_response import control_response, body_channels
    goal = nearest_inside(first['support'], .02045)
    if goal is None:
        goal = nearest_inside(first['support'], .008)
    if goal is None:
        native.fail('CONFLICT', '支撑面过窄，无法按原脚位获得安全余量')
    scene = binding.context.scene
    saved = (scene.frame_current,scene.frame_subframe)
    try:
        probes = control_response(binding, dict(frames=[1.,2.], mass_config={
            'body_mass_kg':request.get('body_mass_kg',55.), 'profile':report['settings']['profile']}))
        moves = [np.linalg.solve(p['jacobian'], np.subtract(goal[:2], p['center'][:2])) for p in probes]
        if max(map(np.linalg.norm, moves)) > .065:
            native.fail('CONFLICT','姿势超出原位修正范围，请重新选择承重点')
        return body_channels(probes, np.array(moves))
    finally:
        scene.frame_set(saved[0],subframe=saved[1])


def _plan_refinement_channels(
    rig,
    report: dict[str, Any],
    write_span: tuple[float, float],
    protected: set[float],
    styles: list[dict[str, Any]] | None,
    contacts: list[dict[str, Any]] | None = None,
    *,
    aggressive: bool = False,
    context=None,
    world_frames: dict[float, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Coordinated multi-joint bounded-QP COMBINE delta solver (pelvis + chest + free arms).

    Transforms world-space CoM corrections into each bone's actual evaluated local frame
    so turned characters (arbitrary yaw / 360-degree spins) always move toward the support
    polygon instead of sideways/backward. Zero scipy dependency.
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

    torso_vecs = []
    chest_q_map: dict[float, np.ndarray] = {}
    arm_l_vecs = []
    arm_r_vecs = []
    any_nonzero = False
    eval_frames = [float(r['frame']) for r in rows]

    # The whole shot clock is known here. Fit contact/velocity inequalities
    # together before allocating feasible native channels at each sample.
    if (len(rows) >= 5 and not any(r.get('hands') or r.get('knees') or r.get('seat') for r in rows)
            and any((r['support'].get('margin_m') or 0.) < 0. for r in rows)):
        from .core.transfer_path import transfer_path
        locks = [r['frame'] in protected or r['frame'] in write_span or r['state'] == 'airborne'
                 or r.get('cut') or r.get('break_before') for r in rows]
        gravity = float(np.linalg.norm(report['settings']['gravity']))
        path = transfer_path(rows, [style_keep(f) for f in eval_frames], locks,
                             gravity=gravity, aggressive=aggressive)
    else:
        path = None

    # Very short or explicitly braced intervals retain the local solver.

    raw_world = []
    for i,r in enumerate(rows):
        f = float(r['frame'])
        edge = (f == w_lo or f == w_hi)
        dx = dy = ch_p = ch_r = alx = aly = arx = ary = 0.0
        if path is not None:
            dx, dy, ch_p, ch_r, alx, aly, arx, ary = _solve_bounded_qp_com(
                path[i], has_torso=has_torso, has_chest=has_chest,
                free_l=has_arm_l and not arm_locked('L', f), free_r=has_arm_r and not arm_locked('R', f),
                max_pelvis_m=max_pelvis_m, max_chest_rad=max_chest_rad, max_arm_m=max_arm_m)
        elif not edge and f not in protected and r.get('state') != 'airborne':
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
        nz = (
            abs(dx) > 1e-5 or abs(dy) > 1e-5 or abs(ch_p) > 1e-4 or abs(ch_r) > 1e-4
            or abs(alx) > 1e-5 or abs(aly) > 1e-5 or abs(arx) > 1e-5 or abs(ary) > 1e-5
        )
        if nz:
            any_nonzero = True
        raw_world.append((f, nz, dx, dy, ch_p, ch_r, alx, aly, arx, ary))

    if not any_nonzero:
        return []

    if path is None:
        # --- Temporal continuity guard (prevents square-wave teleport pulses!) ---
        # 1) Bridge short non-locked zero gaps (<= 4f transient `sliding` frames) so torso/chest
        #    never snaps back to 0 and immediately rebounds inside a single frame.
        # 2) Zero-phase Gaussian smooth (sigma=2.5, radius=6).
        # 3) Smooth cosine taper into locked frames (edge / protected / airborne) -> EXACT 0.0.
        # 4) Bidirectional per-frame step-rate clamp (pelvis <= 10 mm/f, chest <= 1.2 deg/f, arms <= 12 mm/f).
        n_rows = len(raw_world)
        U = np.zeros((n_rows, 8), dtype=float)
        locked = np.zeros(n_rows, dtype=bool)
        for i, (f, _nz, dx, dy, ch_p, ch_r, alx, aly, arx, ary) in enumerate(raw_world):
            r = rows[i]
            edge = (f == w_lo or f == w_hi)
            if edge or f in protected or r.get('state') == 'airborne':
                locked[i] = True
            U[i] = (dx, dy, ch_p, ch_r, alx, aly, arx, ary)

        # 1) Bridge short non-locked zero gaps (<= 4 frames)
        nz_row = np.linalg.norm(U, axis=1) > 1e-6
        last_nz = None
        for i in range(n_rows):
            if locked[i]:
                last_nz = None
                continue
            if nz_row[i]:
                if last_nz is not None and 1 < (i - last_nz) <= 5:
                    gap = i - last_nz
                    for k in range(1, gap):
                        t = k / float(gap)
                        U[last_nz + k] = U[last_nz] * (1.0 - t) + U[i] * t
                last_nz = i

        # 2) Zero-phase Gaussian smooth (adaptive on micro-windows < 17 frames)
        sigma = 3.2
        eff_radius = min(8, max(0, (n_rows - 3) // 2)) if n_rows < 17 else 8
        kern = np.array([math.exp(-0.5 * (k / sigma) ** 2) for k in range(-eff_radius, eff_radius + 1)], dtype=float)
        U_sm = np.zeros_like(U)
        for i in range(n_rows):
            acc = np.zeros(8, dtype=float)
            wsum = 0.0
            for idx_k, k in enumerate(range(-eff_radius, eff_radius + 1)):
                j = max(0, min(n_rows - 1, i + k))
                kw = float(kern[idx_k])
                acc += U[j] * kw
                wsum += kw
            U_sm[i] = acc / max(wsum, 1e-12)

        # 3) Cosine ramp to exact 0.0 at every locked frame (adaptive on micro-windows < 17 frames)
        taper_frames = 8.0 if n_rows >= 17 else max(0.5, min(8.0, (n_rows - 1) * 0.25))
        locked_idx = np.where(locked)[0]
        if locked_idx.size > 0:
            for i in range(n_rows):
                if locked[i]:
                    U_sm[i] = 0.0
                else:
                    d_min = float(np.min(np.abs(locked_idx - i)))
                    x = min(1.0, d_min / taper_frames)
                    w_env = x * x * (3.0 - 2.0 * x)
                    U_sm[i] *= w_env

        # 4) Bidirectional per-frame step-rate clamp (bounds compound head/knee amplification too)
        step_scale = 1.0 if n_rows >= 17 else max(1.0, 12.0 / max(1, n_rows - 1))
        step_limits = np.array([
            0.005, 0.005,
            math.radians(0.65), math.radians(0.65),
            0.008, 0.008,
            0.008, 0.008,
        ], dtype=float) * step_scale
        # Forward + backward passes strictly bound |U[i] - U[i-1]| <= step_limits while respecting U[locked]==0
        for i in range(1, n_rows):
            if locked[i]:
                U_sm[i] = 0.0
                continue
            diff = U_sm[i] - U_sm[i - 1]
            U_sm[i] = U_sm[i - 1] + np.clip(diff, -step_limits, step_limits)
        for i in range(n_rows - 2, -1, -1):
            if locked[i]:
                U_sm[i] = 0.0
                continue
            diff = U_sm[i] - U_sm[i + 1]
            U_sm[i] = U_sm[i + 1] + np.clip(diff, -step_limits, step_limits)
        U_sm[locked] = 0.0

        # Rebuild smoothed raw_world with recalculated nonzero flags
        smoothed_world = []
        any_smoothed_nz = False
        for i, (f, _old_nz, *_rest) in enumerate(raw_world):
            dx, dy, ch_p, ch_r, alx, aly, arx, ary = (float(x) for x in U_sm[i])
            if arm_locked('L', f):
                alx = aly = 0.0
            if arm_locked('R', f):
                arx = ary = 0.0
            nz = (
                abs(dx) > 1e-5 or abs(dy) > 1e-5 or abs(ch_p) > 1e-4 or abs(ch_r) > 1e-4
                or abs(alx) > 1e-5 or abs(aly) > 1e-5 or abs(arx) > 1e-5 or abs(ary) > 1e-5
            )
            if nz:
                any_smoothed_nz = True
            smoothed_world.append((f, nz, dx, dy, ch_p, ch_r, alx, aly, arx, ary))
        if not any_smoothed_nz:
            return []
        raw_world = smoothed_world

    ctx = context or bpy.context
    scene = getattr(ctx, 'scene', None)
    saved_f = (scene.frame_current, scene.frame_subframe) if (scene is not None and world_frames is None) else None

    def _get_basis_dict(f: float) -> dict[str, Matrix]:
        if world_frames is not None and f in world_frames:
            return world_frames[f]
        if scene is None:
            return {}
        fl = math.floor(f)
        scene.frame_set(fl, subframe=f - fl)
        rig_ev = rig.evaluated_get(ctx.evaluated_depsgraph_get())
        return _control_basis(rig_ev)

    try:
        for f, nz, dx, dy, ch_p, ch_r, alx, aly, arx, ary in raw_world:
            t_loc = Vector((0.0, 0.0, 0.0))
            al_loc = Vector((0.0, 0.0, 0.0))
            ar_loc = Vector((0.0, 0.0, 0.0))
            cq = np.array([1.0, 0.0, 0.0, 0.0], dtype=float)
            if nz:
                bdict = _get_basis_dict(f)
                if has_torso and (abs(dx) > 1e-5 or abs(dy) > 1e-5):
                    rm = bdict.get('torso_loc', Matrix.Identity(3))
                    t_loc = rm.transposed() @ Vector((dx, dy, 0.0))
                if has_chest and (abs(ch_p) > 1e-4 or abs(ch_r) > 1e-4):
                    rm = bdict.get('chest_rot', Matrix.Identity(3))
                    ax_local = rm.transposed() @ Vector((ch_p, ch_r, 0.0))
                    ang = ax_local.length
                    if ang > 1e-6:
                        dq = Quaternion(ax_local / ang, ang)
                        cq = np.array([dq.w, dq.x, dq.y, dq.z], dtype=float)
                if has_arm_l and (abs(alx) > 1e-5 or abs(aly) > 1e-5):
                    rm = bdict.get('arm_l_loc', Matrix.Identity(3))
                    al_loc = rm.transposed() @ Vector((alx, aly, 0.0))
                if has_arm_r and (abs(arx) > 1e-5 or abs(ary) > 1e-5):
                    rm = bdict.get('arm_r_loc', Matrix.Identity(3))
                    ar_loc = rm.transposed() @ Vector((arx, ary, 0.0))
            torso_vecs.append((f, t_loc))
            chest_q_map[f] = cq
            arm_l_vecs.append((f, al_loc))
            arm_r_vecs.append((f, ar_loc))
    finally:
        if saved_f is not None and scene is not None:
            scene.frame_set(saved_f[0], subframe=saved_f[1])

    channels = []
    if has_torso:
        for ax in (0, 1, 2):
            if ax in (0, 1) or any(abs(v[ax]) > 1e-4 for _, v in torso_vecs):
                channels.append({
                    'path': 'pose.bones["躯干"].location',
                    'index': ax,
                    'interpolation': 'LINEAR',
                    'keys': [{'frame': f, 'value': float(v[ax])} for f, v in torso_vecs],
                })
    if has_chest and any(float(abs(chest_q_map[f][0] - 1.0)) > 1e-5 for f in eval_frames):
        channels.extend(_quat_continuous_dict(chest_q_map, eval_frames, 'pose.bones["胸腔控制器"].rotation_quaternion'))
    if has_arm_l and any(v.length > 1e-5 for _, v in arm_l_vecs):
        for ax in (0, 1, 2):
            if ax in (0, 1) or any(abs(v[ax]) > 1e-4 for _, v in arm_l_vecs):
                channels.append({
                    'path': 'pose.bones["手掌IK-目标.L"].location',
                    'index': ax,
                    'interpolation': 'LINEAR',
                    'keys': [{'frame': f, 'value': float(v[ax])} for f, v in arm_l_vecs],
                })
    if has_arm_r and any(v.length > 1e-5 for _, v in arm_r_vecs):
        for ax in (0, 1, 2):
            if ax in (0, 1) or any(abs(v[ax]) > 1e-4 for _, v in arm_r_vecs):
                channels.append({
                    'path': 'pose.bones["手掌IK-目标.R"].location',
                    'index': ax,
                    'interpolation': 'LINEAR',
                    'keys': [{'frame': f, 'value': float(v[ax])} for f, v in arm_r_vecs],
                })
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


def _pose_from_action(action, rig, frame: float | None = None) -> dict[str, dict[str, Any]]:
    pose: dict[str, dict[str, Any]] = {}
    bags = _slot_bags(action)
    expected_slot = 'OB' + rig.name
    if len(bags) != 1 and expected_slot not in bags:
        native.fail('CONFLICT', '多槽姿势资产没有当前角色对应的动作槽')
    selected = expected_slot if expected_slot in bags else next(iter(bags))
    controls = writeback.allowed_control_names(rig)
    for _, bag in [bags[selected]]:
        if bag is None:
            continue
        for fc in bag.fcurves:
            dp = fc.data_path
            if not (dp.startswith('pose.bones["') and '"].' in dp):
                continue
            bn = dp.split('"', 2)[1]
            if bn not in controls:
                native.fail('CONFLICT', '姿势资产含非原生控制通道，不能写入', {'bone': bn, 'slot': selected})
            prop = dp.rsplit('.', 1)[-1]
            if prop not in ('location', 'rotation_quaternion', 'rotation_euler'):
                continue
            val = float(fc.evaluate(frame if frame is not None else (fc.keyframe_points[0].co.x if fc.keyframe_points else 1.0)))
            size = 4 if prop == 'rotation_quaternion' else 3
            arr = pose.setdefault(bn, {}).setdefault(prop, [1.0, 0.0, 0.0, 0.0] if prop == 'rotation_quaternion' else [0.0, 0.0, 0.0])
            if 0 <= fc.array_index < size:
                arr[fc.array_index] = val
    if not pose:
        native.fail('CONFLICT', '姿势资产的目标槽没有可写入的控制器通道')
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
    if inp['kind'] != 'poses' or all('resource_index' in k for k in inp['keys']):
        from .compose_motion import media_channels
        return media_channels(context, rig, request, frames, balance_context)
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
                    pose_rows.append((kf, _pose_from_action(act, rig)))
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


def _attach_viewport_source(
    report: dict[str, Any],
    balance_context: BalanceContext,
    rig,
    skin_name: str,
    surface_info: dict[str, Any],
    full_frames: list[float],
    calibration_path: Path,
    sole_path: Path,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Ensure op=balance analysis.json can open directly in balance/view_balance.py."""
    enriched = dict(report)
    enriched['schema'] = 'animation.balance.v1'
    src = dict(enriched.get('source') or {})
    src.update(
        file=str(balance_context.source_file),
        sha256=str(balance_context.source_sha256),
        object=rig.name,
        mesh=skin_name,
        ground_z_m=float(surface_info.get('ground_z_m', 0.0)),
        frames=[float(f) for f in full_frames],
        props=list(request.get('loads') or ()),
        calibration=str(calibration_path),
        sole_map_sha256=file_sha(sole_path),
    )
    src.update(evaluation=report['evaluation'], surfaces=list(request['surfaces']),
               surface_fingerprints=surface_info['fingerprints'])
    enriched['source'] = src
    return enriched


def _merge_channel_overrides(base_channels: list[dict[str, Any]], override_channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {(ch['path'], ch['index']): ch for ch in base_channels}
    for ch in override_channels:
        by_id[(ch['path'], ch['index'])] = ch
    return list(by_id.values())


def execute(context, request: dict[str, Any], *, balance_context: BalanceContext | None = None) -> dict[str, Any]:
    """A verify job always measures the actual artifact, including detached Actions."""
    prior = (balance_context.prior_receipt if balance_context else None) or {}
    previous = prior.get('report') or {}
    result = previous.get('result') or {}
    edit = result.get('edit') or {}
    def check_prior_base(rig, base):
        resolved = writeback.resolve_base_descriptor(rig, base)
        before = edit.get('base') or {}
        if before.get('action'):
            for field in ('action', 'slot', 'track', 'strip', 'fingerprint'):
                if before.get(field) is not None and before[field] != resolved.get(field):
                    native.fail('CONFLICT', 'Source base does not match the original take', {'field': field})
        else:
            # A legacy detached creation need not declare a base. Accept its
            # saved stack convention only if exactly one source is playing.
            state = action_eval.playback(rig, curves=False)
            from .. import production_layers
            references = set(production_layers._state(rig)['references'])
            count = int(bool(state.get('action'))) + sum(
                len(tr['strips']) for tr in state['tracks'] if tr['track'] not in references)
            if count != 1 or resolved.get('track') in references:
                native.fail('CONFLICT', 'Please verify the standalone action and slot explicitly')
    if prior:
        if edit.get('object') != request['target']['object']:
            native.fail('CONFLICT', 'Requested character differs from the previous job')
        expected = (previous.get('candidate') or {}).get('expected_sha256') or previous.get('source_sha256')
        if not expected or expected != balance_context.source_sha256:
            native.fail('CONFLICT', 'Prior candidate fingerprint differs from the current file')
        if request['command'] == 'verify':
            # Inherit the original physics inputs (also for a verification of a verification).
            # Different input is a new inspection, not a proof of the previous result.
            request = dict(request)
            measured = previous.get('measurement') or edit.get('measurement') or {}
            if not {'frames', 'surfaces'} <= measured.keys():
                native.fail('CONFLICT', 'Missing original measurement settings. Use inspect on the candidate.')
            for key in ('frames', 'loads', 'surfaces', 'body_mass_kg', 'contacts', 'flights'):
                if key in request and request[key] != measured.get(key):
                    native.fail('CONFLICT', 'Verify settings differ from the original job', {'field': key})
                if key in measured:
                    request[key] = measured[key]
            from .api import validate_request
            validate_request(request)
            rig = context.view_layer.objects.get(edit.get('object'))
            if not rig or rig.type != 'ARMATURE':
                native.fail('NOT_FOUND', 'The previously measured character is not available')
            base = request['target']['base']
            option = edit.get('alternative') or {}
            chosen = base.get('action')
            independent = (chosen and chosen in (option.get('action'), edit.get('bake_copy')))
            if result.get('command') == 'compose' or edit.get('standalone') or independent:
                if independent:
                    name, slot = chosen, base.get('slot')
                    if chosen == option.get('action') and not option.get('standalone'):
                        native.fail('CONFLICT', '旧备选仅含相对增量，不能冒充独立动作')
                    fingerprint = option.get('fingerprint') if chosen == option.get('action') else None
                else:
                    name, slot = edit.get('action'), edit.get('slot')
                    fingerprint = edit.get('fingerprint')
                action, actual = action_eval.find_action(name, slot, fingerprint)
                if base.get('action') == name:
                    if base['slot'] != slot or 'track' in base:
                        native.fail('CONFLICT', 'Wrong slot or NLA strip for a standalone Action')
                else:
                    # Accept the historical convention of specifying the saved base.
                    check_prior_base(rig, base)
                target = dict(request['target'], base={'action': name, 'slot': slot})
                with action_eval.isolated_action(context, rig, action, actual):
                    verified = _execute(context, dict(request, target=target), balance_context, standalone=True)
                verified['edit'].update(action=name, layer=None, standalone=True, slot=slot, fingerprint=writeback.action_curve_fingerprint(action, slot))
                verified['verification']['standalone_action'] = 'passed'
                return verified
            check_prior_base(rig, base)
            if edit.get('layer'):
                ad = rig.animation_data
                tr = ad.nla_tracks.get(edit['layer']) if ad else None
                if not tr or not ad.use_nla or tr.mute or not tr.strips or tr.strips[0].mute:
                    native.fail('CONFLICT', 'The layer to verify is not active')
            if edit.get('evaluation') and edit['evaluation'] != action_eval.identity(context, rig):
                native.fail('CONFLICT', 'The saved layer stack is no longer active')
        elif result.get('command') == 'compose' or edit.get('standalone'):
            native.fail('CONFLICT', 'Activate the new Action and inspect before revising its layers')
        else:
            rig = context.view_layer.objects.get(edit.get('object'))
            if not rig or rig.type != 'ARMATURE':
                native.fail('NOT_FOUND', 'The previous rig cannot be resolved')
            check_prior_base(rig, request['target']['base'])
    return _execute(context, request, balance_context)


def _standalone_alternative(context, binding, wb, channels, request, span, protected):
    """Evaluate a second set of deltas against the same base, never against the primary.

    Only our new revision is muted, and both the scratch strip and its action
    are removed before returning. The delivered action can be played alone.
    """
    rig = binding.rig
    ad = rig.animation_data
    original = action_eval.identity(context, rig)
    saved = context.scene.frame_current, context.scene.frame_subframe
    ln = ad.nla_tracks.get(wb['layer'])
    slot_action = writeback.create_composed_action(rig, name='Balance.Trial.Delta', start=span[0],
                                                 end=span[1], channels=channels)
    delta = bpy.data.actions[slot_action['action']]
    temporary = None
    try:
        ln.mute = True
        temporary = ad.nla_tracks.new(prev=ln)
        track = temporary.strips.new('Balance Trial', math.floor(span[0]), delta)
        track.action_slot = delta.slots[0]
        track.extrapolation = 'NOTHING'
        track.blend_type = 'COMBINE'
        track.frame_start, track.frame_end = span
        name = writeback._create_bake_copy(
            rig, delta, f"{request['output']['name']}.Alternative",
            context=context, start=span[0], end=span[1], protected_frames=protected)
    finally:
        if temporary is not None:
            ad.nla_tracks.remove(temporary)
        ln.mute = False
        delta.use_fake_user = False
        if delta.users == 0:
            bpy.data.actions.remove(delta)
        context.scene.frame_set(saved[0], subframe=saved[1])
    if action_eval.identity(context, rig) != original:
        native.fail('VALIDATION_FAILED', '独立备选影响了当前修正层')
    action = bpy.data.actions[name]
    slot = action.slots[0]
    bag = action.layers[0].strips[0].channelbag(slot)
    return dict(action=name, slot=slot.identifier, channel_count=len(bag.fcurves), standalone=True,
                fingerprint=writeback.action_curve_fingerprint(action,slot.identifier),
                strategy='independent_counterbalance', attached_to_rig=False,
                parity_mm=float(action['acw_bake_parity_mm']))


def _execute(context, request, balance_context, *, standalone=False):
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
    legacy_surfaces = (prior_receipt or {}).get('legacy_surfaces_sha256')
    if cmd == 'verify' and legacy_surfaces and _sha_obj(surface_fps) != legacy_surfaces:
        if _sha_obj(_surface_fingerprints(context, request['surfaces'], legacy=True)) != legacy_surfaces:
            native.fail('CONFLICT', 'Support surfaces differ from the referenced take')
    dg0 = context.evaluated_depsgraph_get()
    surface_info = _inspect_surfaces(context, dg0, request['surfaces'], float(context.scene.unit_settings.scale_length))

    surface_info = _seat_and_floor(surface_info, request)
    surface_info["fingerprints"] = surface_fps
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
    sampling_points = set(_frame_grid(f_lo, f_hi))
    sampling_points.update(float(x) for x in request.get('protected_frames', ()))
    for load in request.get('loads', ()):
        sampling_points.update(map(float, load['carried']))
    for key in request.get('input', {}).get('keys', ()):
        sampling_points.add(float(key['frame']))
    sampling_points.update(float(x) for x in request.get('reuse', {}).get('affected', ()))
    for flight in request.get('flights', ()):
        sampling_points.update(map(float, flight['flight_frames']))
    if any(ct['part'].startswith(('knee.', 'seat')) for ct in request.get('contacts', ())):
        # Include the release between adjacent keys, never infer timing from the frame count.
        sampling_points.update(float(k)/2 for k in range(math.ceil(2*f_lo), math.floor(2*f_hi)+1))
    for ct in request.get('contacts', ()):
        sampling_points.update(map(float, ct['span']))
    if cmd == 'verify' and prior_receipt:
        sampling_points.update((prior_receipt.get('report') or {}).get('sampling_points') or ())
    full_frames = sorted(f for f in sampling_points if f_lo <= f <= f_hi)
    may_cache = (_can_reuse_samples(surface_info, request) and not standalone and cmd != 'compose'
                 and _self_contained(balance_context))
    pool = {} if may_cache else None

    cache_hit = False
    reused_frames = 0
    recompute_reasons = ['full']
    compute_span = [f_lo, f_hi]
    write_span = (f_lo, f_hi)
    compute_frames = full_frames
    cached_base = {}
    if 'reuse' in request:
        affected = [float(x) for x in request['reuse']['affected']]
        write_span = tuple(affected)
        compute_span, recompute_reasons = _expand_recompute_window(
            affected, request['frames'], request.get('contacts'), request.get('flights')
        )
        if may_cache:
            prior_samples = _load_prior_cache(prior_receipt, l_hashes, action_eval.identity(context, rig),
                                               clean=cached_base)
            pool.update({f: prior_samples[f] for f in full_frames if f in prior_samples})
        if pool:
            compute_frames = [f for f in full_frames if compute_span[0] <= f <= compute_span[1] or f not in pool]
            reused_frames = len(full_frames) - len(compute_frames)
            cache_hit = reused_frames > 0
        if not cache_hit:
            recompute_reasons.append('cache_miss_full' if may_cache else 'live_surface_or_load')

    for flight in request.get('flights', ()) if cmd in ('refine', 'compose') else ():
        lo, hi = flight['flight_frames']
        if hi <= write_span[0] or lo >= write_span[1]:
            continue
        if (lo < write_span[0] or hi > write_span[1]
                or any(lo < frame < hi for frame in request.get('protected_frames', ()))):
            native.fail('CONFLICT', '飞行段不可分割，请完整选择起跳与落地，或保留原飞行动作')

    # Check stale manual edits on prior revision BEFORE writing or verifying.
    prior_rev = None
    if cmd in ('refine', 'verify') and not standalone:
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
        with action_eval.isolated_action(context, rig, new_action, new_slot):
            # Solve real ballistic + fit_spin for ALL declared flights against the composed body shapes!
            with _controls_only(context, binding, balance_context if request.get('flights') and not request.get('loads') else None):
                fl_offsets, fl_quats, fl_warns = _solve_flights_for_active_rig(context, rig, binding, request)
            warnings.extend(fl_warns)
            if fl_offsets or fl_quats:
                all_f = sorted(set(full_frames) | set(fl_offsets) | set(fl_quats))
                # Preserve the starting root pose and every key outside
                # flight. The solver returns increments, not absolute curves.
                strip = new_action.layers[0].strips[0]
                bag = strip.channelbag(new_slot, ensure=True)
                root = rig.pose.bones['根骨骼']
                original = {(fc.data_path, fc.array_index): fc for fc in bag.fcurves}
                def base_value(prop, index, time):
                    path = root.path_from_id(prop)
                    fc = original.get((path, index))
                    return float(fc.evaluate(time)) if fc else float(getattr(root, prop)[index])
                overrides = []
                if fl_offsets:
                    for idx in range(3):
                        overrides.append({
                            'path': root.path_from_id('location'),
                            'index': idx, 'interpolation': 'LINEAR',
                            'keys': [{'frame': f, 'value': base_value('location', idx, f) +
                                      (float(fl_offsets[f][idx]) if f in fl_offsets else 0.)} for f in all_f],
                        })
                if fl_quats:
                    q_fill = {}
                    for f in all_f:
                        q = Quaternion([base_value('rotation_quaternion', i, f) for i in range(4)]).normalized()
                        if f in fl_quats:
                            q = Quaternion(fl_quats[f]) @ q
                        q_fill[f] = np.array(q)
                    overrides.extend(_quat_continuous_dict(q_fill, all_f, root.path_from_id('rotation_quaternion')))
                merged_ch = _merge_channel_overrides(body_channels, overrides)
                writeback._check_control_paths(rig, (ch['path'] for ch in merged_ch))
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
                with _controls_only(context, binding, balance_context):
                    wb['bake_copy'] = writeback._create_bake_copy(
                        rig, new_action, f'{wb["action"]}.Baked',
                        context=context, start=f_lo, end=f_hi,
                    )
            report['evaluation'] = action_eval.identity(context, rig, standalone=True)
        timings['solve_s'] = round(time.perf_counter() - t_solve - timings.get('sample_analyze_s', 0.0), 4)
        timings['writeback_s'] = round(time.perf_counter() - t_wb - timings.get('sample_analyze_s', 0.0), 4)
        timings['total_s'] = round(time.perf_counter() - t0, 4)
        timings['computed_frames'] = len(full_frames)
        timings['reused_frames'] = 0

        if balance_context is not None:
            analysis_path = balance_context.job_dir / 'analysis.json'
            analysis_doc = _attach_viewport_source(
                report, balance_context, rig, skin_name, surface_info, full_frames, calibration_path, sole_path, request
            )
            analysis_path.write_text(json.dumps(analysis_doc, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            artifacts['analysis'] = str(analysis_path)
            if pool:
                artifacts['cache'] = _save_cache(balance_context.job_dir, l_hashes, report, pool)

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
                'fingerprint': wb['fingerprint'], 'standalone': True,
                'evaluation': report['evaluation'],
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
    # The input candidate is immutable and its active curves, calibration,
    # conditions, cache bytes and source have all matched. A request for a
    # different style changes the solve, not yesterday's visible mesh.
    if pool and overlapping_for_refine:
        compute_frames = [f for f in full_frames if f not in pool]
        reused_frames = len(full_frames) - len(compute_frames)
        cache_hit = reused_frames > 0
        if cache_hit and 'cache_miss_full' in recompute_reasons:
            recompute_reasons.remove('cache_miss_full')
    world_frames = {} if cmd == 'refine' and not overlapping_for_refine else None
    report = _sample_and_analyze(context, binding, spec, compute_frames, request, surface_info,
                                 observation_pool=pool, timeline=full_frames, world_frames=world_frames)
    timings['sample_analyze_s'] = round(time.perf_counter() - t_sample, 4)
    timings['computed_frames'] = len(compute_frames)
    timings['reused_frames'] = reused_frames
    before_summary = dict(report['summary'])
    if cmd in ('inspect', 'verify'):
        report['evaluation'] = action_eval.identity(context, rig, standalone=standalone)
        fk_warnings = []
        sw = binding.report.get('switches') or {}
        if sw.get('leg.L', 1.0) < 0.5 or sw.get('leg.R', 1.0) < 0.5:
            fk_warnings.append(
                'C94 角色腿部处于 FK 模式（FK-IK < 0.5）。请先在独立动作上把腿部姿势匹配到原生 IK，检查脚位后再精修。'
            )
        if balance_context is not None:
            analysis_path = balance_context.job_dir / 'analysis.json'
            analysis_doc = _attach_viewport_source(
                report, balance_context, rig, skin_name, surface_info, full_frames, calibration_path, sole_path, request
            )
            analysis_path.write_text(json.dumps(analysis_doc, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            artifacts['analysis'] = str(analysis_path)
            if pool:
                artifacts['cache'] = _save_cache(balance_context.job_dir, l_hashes, report, pool)
        review = _summarize_review(report, full_frames, warnings=fk_warnings or None)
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
                'evaluation': report['evaluation'],
                'measurement': {k: request[k] for k in ('frames','loads','body_mass_kg','contacts','surfaces','flights') if k in request},
                'cache_key': cache_key,
            },
            'review': review,
            'timing': {**timings, 'cache_hit': False},
            'verification': {
                'prior_layer_integrity': ('not_applicable' if standalone or not prior_edit.get('layer')
                                          else 'passed' if prior_rev is not None else 'missing'),
                'independent_reopen': 'passed',
                'source_unchanged': True,
            },
            'artifacts': artifacts,
        }

    # cmd == 'refine'
    sw = binding.report.get('switches') or {}
    if sw.get('leg.L', 1.0) < 0.5 or sw.get('leg.R', 1.0) < 0.5:
        native.fail(
            'CONFLICT',
            'C94 角色腿部处于 FK 模式（FK-IK < 0.5），直接精修会导致脚部脱离地面。请在独立动作上匹配原生 IK 并检查脚位。',
            {'switches': sw},
        )
    t_solve = time.perf_counter()
    solve_report = report
    clean_payload = {}
    if may_cache and not overlapping_for_refine:
        clean_payload = _pack_base(action_eval.identity(context, rig), pool, world_frames)
    if overlapping_for_refine:
        # Temporarily mute overlapping prior revisions to solve deltas strictly vs clean base.
        saved_ov_mutes = [(ov['track'], ov['track'].mute) for ov in overlapping_for_refine]
        try:
            for tr_ov, _ in saved_ov_mutes:
                tr_ov.mute = True
            # Hysteresis needs the preceding contacts, not just three frames
            # on either side. Rebuild contact states and derivatives on the
            # whole shot. The solver still writes only inside write_span.
            clean_frames = full_frames
            timings['base_history_frames'] = len(clean_frames)
            if may_cache:
                clean_id = action_eval.identity(context, rig)
                clean_obs, world_frames = _unpack_base(cached_base, clean_id, full_frames)
                needed = [f for f in clean_frames if f not in clean_obs]
                timings.update(base_reused_frames=len(clean_frames)-len(needed), base_computed_frames=len(needed))
                solve_report = _sample_and_analyze(context, binding, spec, needed, request, surface_info,
                                                   observation_pool=clean_obs, timeline=clean_frames,
                                                   world_frames=world_frames)
                clean_payload = _pack_base(clean_id, clean_obs, world_frames)
            else:
                world_frames = {}
                solve_report = _sample_and_analyze(context, binding, spec, clean_frames, request, surface_info,
                                                   world_frames=world_frames)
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
    channels = _still_pose_channels(binding, solve_report, request, protected, write_span)
    static_pose = channels is not None
    if not static_pose:
        channels = _plan_refinement_channels(
            rig, solve_report, write_span, protected, request.get('styles'), request.get('contacts'),
            aggressive=False, context=context, world_frames=world_frames
        )
        if not channels and write_span[0] == write_span[1]:
            fl_warns.append('single_pose_read_only: use correct settle or an explicit two-key planted pose')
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
    with _controls_only(context, binding, balance_context):
        wb = writeback.apply_refinement_layer(
            context, rig,
            start=write_span[0], end=write_span[1],
            write_span=write_span,
            channels=channels,
            blend_type='COMBINE',
            display_name=out_spec['name'],
            prior_revision=prior_rev,
            prior_support=report['frames'] if overlapping_for_refine else None,
            cache_meta={'cache_key': cache_key},
            protected_frames=sorted(protected),
            contact_lock_frames=contact_locks,
            palm_spans=[(ct['part'][-1], ct['span']) for ct in request.get('contacts', ())
                        if ct['part'].startswith('palm.')],
            allow_bake_copy=bool(out_spec['bake_copy']),
        )
    # Optional separate alternative Action (does NOT mutate or stack onto default layer)
    alt_info = None
    if out_spec['alternative'] == 'separate':
        if (wb['status'] != 'committed' or overlapping_for_refine or static_pose or fl_offsets or fl_quats):
            fl_warns.append('alternative_unavailable: standalone variant requires a new ground take')
        else:
            alt_channels = _plan_refinement_channels(
                rig, solve_report, write_span, protected, request.get('styles'), request.get('contacts'),
                aggressive=True, context=context, world_frames=world_frames
            )
            if alt_channels:
                with _controls_only(context, binding, balance_context):
                    alt_info = _standalone_alternative(context, binding, wb, alt_channels,
                                                       request, write_span, protected)
            else:
                fl_warns.append('alternative_unavailable: no safe correction')
    timings['writeback_s'] = round(time.perf_counter() - t_wb, 4)

    # Post-write re-evaluation so result.review ALWAYS reflects the AFTER state!
    t_post = time.perf_counter()
    if wb['status'] == 'committed':
        # The writeback preserves the visible pose outside the affected window.
        # Resample the changed controls and guards. Always rerun full time analysis.
        after = ([f for f in full_frames if compute_span[0] <= f <= compute_span[1]]
                 if pool and 'reuse' in request else full_frames)
        final_report = _sample_and_analyze(context, binding, spec, after, request, surface_info,
                                           observation_pool=pool, timeline=full_frames)
        # A geometric grip present on input must not be lost in the revision.
        for prev, curr in zip(report['frames'], final_report['frames'], strict=True):
            def held(row):
                return {(g['object'],g['part']) for g in row.get('grips', ()) if g.get('status') == 'contact'}
            lost = held(prev) - held(curr)
            if lost:
                native.fail('VALIDATION_FAILED', 'Revision broke an existing grip',
                            {'frame': curr['frame'], 'grip': sorted(lost)})
        timings['post_computed_frames'] = len(after)
        timings['post_reused_frames'] = len(full_frames) - len(after)
    else:
        final_report = report
    final_report['evaluation'] = action_eval.identity(context, rig)
    timings['post_review_s'] = round(time.perf_counter() - t_post, 4)
    timings['total_s'] = round(time.perf_counter() - t0, 4)

    if balance_context is not None:
        analysis_path = balance_context.job_dir / 'analysis.json'
        analysis_doc = _attach_viewport_source(
            final_report, balance_context, rig, skin_name, surface_info, full_frames, calibration_path, sole_path, request
        )
        analysis_path.write_text(json.dumps(analysis_doc, ensure_ascii=False, allow_nan=False), encoding='utf-8')
        artifacts['analysis'] = str(analysis_path)
        if pool:
            artifacts['cache'] = _save_cache(balance_context.job_dir, l_hashes, final_report, pool,
                                             clean=clean_payload)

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
            'evaluation': final_report['evaluation'],
            'action': wb.get('action'),
            'slot': wb.get('slot'),
            'revision': wb.get('revision'),
            'strategy': 'measured_pose_response' if static_pose else 'coordinated_controls',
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

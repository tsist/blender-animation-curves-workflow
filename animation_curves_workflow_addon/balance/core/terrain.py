"""G4: evaluate sampled soles against bounded fixed surfaces in world metres.

The top-view hull is a geometric cue only. Force and moment equilibrium use
the original heights, normals and friction at the vertices of every patch.
This snapshot cannot establish intent, motion or a time of weight transfer.
"""
from collections.abc import Mapping
import math

import numpy as np

if __package__:
    from .loads import assess_loads
    from .support import _hull, _unit, _vec, evaluate_support
else:
    from loads import assess_loads
    from support import _hull, _unit, _vec, evaluate_support


def _surface(spec):
    if not isinstance(spec, Mapping) or not isinstance(spec.get('id'), str) or not spec['id'].strip():
        raise ValueError('expected a named terrain surface')
    origin = _vec(spec.get('origin'), 'origin')
    normal = _unit(spec.get('normal'), 'normal')
    if normal[2] <= 1.e-8:
        raise ValueError('terrain normal must face upward')
    u = _unit(spec.get('axis_u'), 'axis_u')
    tangent = u - (u @ normal) * normal
    if np.linalg.norm(tangent) < 1.e-8:
        raise ValueError('axis_u parallel to terrain normal')
    u = _unit(tangent, 'tangent')
    basis = np.stack((u, np.cross(normal, u)))
    bounds = np.asarray(spec.get('bounds'), dtype=float)
    if (bounds.shape != (4,) or not np.isfinite(bounds).all()
            or bounds[0] >= bounds[1] or bounds[2] >= bounds[3]):
        raise ValueError('expected finite [umin, umax, vmin, vmax]')
    return origin, normal, basis, bounds


def _sample(points, surface, band, penetration):
    origin, normal, basis, bounds = surface
    rel = points - origin
    uv = rel @ basis.T
    # Only measured points within the finite supporting face can contribute.
    inside = ((uv >= bounds[::2] - 1.e-10) & (uv <= bounds[1::2] + 1.e-10)).all(axis=1)
    gaps = rel[inside] @ normal
    nearest = float(gaps.min()) if len(gaps) else None
    near = uv[inside][abs(gaps) <= band]
    info = dict(state='outside' if nearest is None else 'off', min_gap_m=nearest,
                near_count=len(near), area_m2=0.)
    if nearest is not None and nearest < -penetration:
        info['state'] = 'penetrating'
    elif len(near):
        info['state'] = 'degenerate'
        hull = _hull(near, 1.e-10)
        if len(hull) >= 3:
            x, y = (hull - hull[0]).T
            area = .5 * abs(x @ np.roll(y, -1) - y @ np.roll(x, -1))
            info['area_m2'] = float(area)
            # Same finite-patch threshold as the knee and seat probes.
            if area >= 1.e-5:
                info['state'] = 'contact'
                return info, origin + hull @ basis
    return info, None


def contact_loads(com, contacts, gravity=(0.,0.,-9.81)):
    """Rule out planar tipping before the 3D force LP, including narrow contact hulls."""
    plane=evaluate_support(com,contacts,gravity=gravity,plane_tol_m=1.e-8,normal_tol_deg=1.e-6)
    margin=plane['margin_m']
    if plane['kind']=='polygon' and margin is not None and margin < -1.e-7:
        # With parallel normals and zero-height separation, contact shear
        # provides no restoring moment about an in-plane tipping edge.
        return dict(status='infeasible',reason='outside_coplanar_patch',normal_ranges_bw={},
                    model='static_coplanar',limitation='No tensile or external restoring moment.')
    return assess_loads(com,contacts,gravity)


def analyze_terrain(com_world, feet, surfaces, *, mu=.55, band_m=.005):
    """Assess a combined body + carried-load COM and evaluated sole point clouds.

    feet maps L/R to Nx3 world positions. Each surface has a unique id,
    origin, upward normal, axis_u and local bounds [umin,umax,vmin,vmax].
    The tangent is the projected, normalized axis_u and v = normal cross u.
    Supply only soles eligible to carry weight. Individual points outside
    the top faces, narrow edge grazes and missing soles cannot add area.
    This checks sampled points against top faces, not a solid-mesh collision.
    """
    com = _vec(com_world, 'com_world')
    if not isinstance(feet, Mapping) or set(feet) - {'L', 'R'}:
        raise ValueError('expected L/R sole clouds')
    for value in (mu, band_m):
        if (isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating))
                or not math.isfinite(value) or value < 0):
            raise ValueError('expected finite nonnegative friction and band')
    mu, band_m = float(mu), float(band_m)
    penetration = min(.002, band_m)
    planes = {}
    for spec in surfaces:
        frame = _surface(spec)
        if spec['id'] in planes:
            raise ValueError('duplicate terrain surface id')
        planes[spec['id']] = frame

    sides, contacts, invalid = {}, [], []
    for side in 'LR':
        points = np.asarray(feet.get(side, []), dtype=float)
        if points.shape == (0,):
            points = points.reshape(0, 3)
        if points.ndim != 2 or points.shape[1] != 3 or not np.isfinite(points).all():
            raise ValueError('expected finite Nx3 sole positions')
        hits = {}
        for name, plane in planes.items():
            key = f'foot.{side}@{name}'
            info, patch = _sample(points, plane, band_m, penetration)
            hits[name] = info
            if info['state'] == 'penetrating':
                invalid.append(key)
            if patch is not None:
                contacts.append(dict(id=key, surface=name, side=side, mu=mu,
                                     point=patch.mean(axis=0).tolist(), normal=plane[1].tolist(),
                                     patch=patch.tolist()))
        states = {entry['state'] for entry in hits.values()}
        state = next((v for v in ('penetrating', 'contact', 'degenerate', 'off') if v in states),
                     'outside' if len(points) else 'missing')
        gap = min((v['min_gap_m'] for v in hits.values() if v['min_gap_m'] is not None), default=None)
        sides[side] = dict(state=state, min_gap_m=gap, surfaces=hits)

    # An invalid placement cannot be rescued by the other sole.
    if invalid:
        contacts = []
    projected = [dict(id=c['id'], surface=c['surface'], normal=[0., 0., 1.],
                      point=[*c['point'][:2], 0.], patch=[[*p[:2], 0.] for p in c['patch']])
                 for c in contacts]
    # Zero is an arbitrary horizontal datum, potentially above the actual COM.
    support = evaluate_support([*com[:2], 0.], projected)
    support.update(com_world=com.tolist(), projection='ground_xy',
                   slope_deg=None, required_mu=None, slip_risk=None)
    physical = evaluate_support(com, contacts, plane_tol_m=1.e-8, normal_tol_deg=1.e-6,
                                friction_mu=mu)
    for field in ('slope_deg', 'required_mu', 'slip_risk'):
        support[field] = physical[field]
    loads = contact_loads(com, contacts)
    support['plane_margin_m']=physical['margin_m']
    support['plane_projection']=physical['projected_com']
    if invalid:
        support.update(kind='undetermined', reason='penetrating')
        loads['reason'] = 'penetrating'
    elif not contacts and any(v['state'] == 'degenerate' for v in sides.values()):
        support.update(kind='undetermined', reason='degenerate_support')
        loads['reason'] = 'degenerate_support'
    diagnostics = dict(sides=sides, penetrating=invalid, band_m=band_m, mu=mu,
                       penetration_tol_m=penetration, required_mu=physical['required_mu'],
                       slip_risk=physical['slip_risk'], physical_kind=physical['kind'])
    return dict(com_world=com.tolist(), contacts_world=contacts, support=support,
                feet=''.join(s for s in 'LR' if any(c['side'] == s for c in contacts)),
                static_loads=loads, diagnostics=diagnostics)

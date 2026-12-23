"""Static, planar support geometry, independent of the rig and its control targets.

Inputs in metres. The caller selects load-bearing contacts and supplies points
on the *supporting surface*, not raw near-surface mesh vertices. Its normals
point from the support towards the supported body. This module neither decides
which contacts carry load nor infers forces from a pose.
"""
from collections.abc import Mapping
import math

import numpy as np


def _vec(value, label):
    a = np.asarray(value, dtype=float)
    if a.shape != (3,) or not np.isfinite(a).all():
        raise ValueError(f'{label} must be a finite three-vector')
    return a


def _unit(value, label):
    a = _vec(value, label)
    length = math.hypot(*a)
    if length == 0 or not math.isfinite(length):
        raise ValueError(f'{label} must have nonzero finite length')
    return a / length


def _contact(item):
    if not isinstance(item, Mapping) or not {'point', 'normal'} <= item.keys():
        raise ValueError('each selected contact needs a surface point and normal')
    point = _vec(item['point'], 'point')
    normal = _unit(item['normal'], 'normal')
    raw = item.get('patch')
    patch = [] if raw is None else [_vec(p, 'patch vertex').tolist() for p in raw]
    contact = dict(point=point.tolist(), normal=normal.tolist(), patch=patch)
    for key in ('id', 'surface'):
        if key in item:
            value = item[key]
            contact[key] = value.item() if isinstance(value, np.generic) else value
    return contact


def _hull(points, eps):
    """Monotone chain, CCW, no repeated final vertex. Collapse noisy lines."""
    pts = sorted(set(map(tuple, points)))
    if len(pts) == 1:
        return np.array(pts)
    a = np.asarray(pts)
    p = a[np.argmax(np.linalg.norm(a-a[0], axis=1))]
    q = a[np.argmax(np.linalg.norm(a-p, axis=1))]
    u = q-p
    length = math.hypot(*u)
    if length <= eps:
        return p[None, :]
    if np.max(np.abs((a-p) @ [-u[1], u[0]])) <= eps*length:
        return np.array([p, q])

    def chain(seq):
        out = []
        for end in seq:
            while len(out) >= 2:
                x, y = out[-2]
                dx = out[-1][0]-x
                dy = out[-1][1]-y
                if dx*(end[1]-y) > dy*(end[0]-x):
                    break
                out.pop()
            out.append(end)
        return out[:-1]
    return np.array(chain(pts) + chain(reversed(pts)))


def _inradius(hull, inward, eps):
    """Largest inscribed disk via intersection of inward-offset half planes.

    A disk of radius r fits iff the polygon eroded by r is nonempty. This
    works for asymmetric patches where the centroid need not be the incenter.
    """
    planes = [(x, y, x*u+y*v) for (x, y), (u, v) in zip(inward.tolist(), hull.tolist())]
    poly = hull.tolist()

    def feasible(r):
        vertices = poly
        for nx, ny, b in planes:
            clipped = []
            x, y = vertices[-1]
            d = nx*x + ny*y - (b+r)
            for u, v in vertices:
                e = nx*u + ny*v - (b+r)
                if (d < 0) != (e < 0):
                    t = d/(d-e)
                    clipped.append((x+t*(u-x), y+t*(v-y)))
                if e >= 0:
                    clipped.append((u, v))
                x, y, d = u, v, e
            if not clipped:
                return False
            vertices = clipped
        return True

    lo, hi = 0., float(np.ptp(hull, axis=0).min())/2
    for _ in range(54):
        if hi-lo <= eps:
            break
        mid = (lo+hi)/2
        if feasible(mid):
            lo = mid
        else:
            hi = mid
    return lo


def evaluate_support(com_world, contacts, *, gravity=(0., 0., -9.81),
                     plane_tol_m=.002, normal_tol_deg=2., percent=False,
                     friction_mu=None):
    """Evaluate a selected set of support contacts in world metres.

    Each mapping has point, normal, optional patch (world vertices), id and
    surface (JSON labels). A nonempty patch defines the footprint instead of
    the representative point. Coplanarity depends on geometry, not surface IDs.
    Plane tolerance bounds the full range of plane offsets. Differing heights
    or normals retain the contacts for later multi-contact force analysis.

    A polygon has positive interior margin and negative exterior margin, using
    Euclidean distance to the closest *finite* edge. For point/line support
    only unsigned distance is defined. No margin is a stability probability.
    Optional friction is a static gravity-only check, not observed slip.
    """
    com = _vec(com_world, 'com_world')
    down = _unit(gravity, 'gravity')
    if not math.isfinite(plane_tol_m) or plane_tol_m < 0 or not 0 <= normal_tol_deg < 90:
        raise ValueError('expected nonnegative plane tolerance and normal tolerance in [0,90)')
    if friction_mu is not None and (not math.isfinite(friction_mu) or friction_mu < 0):
        raise ValueError('friction_mu must be finite and nonnegative')
    selected = [_contact(c) for c in contacts]
    result = dict(com_world=com.tolist(), contacts=selected, kind='airborne',
                  reason='no_selected_support', normal=None, projected_com=None,
                  hull_world=[], nearest_world=None, distance_m=None,
                  margin_m=None, margin_cm=None, inradius_m=None, margin_percent=None,
                  slope_deg=None, required_mu=None, slip_risk=None)
    if not selected:
        return result

    points = np.array([c['point'] for c in selected])
    normals = np.array([c['normal'] for c in selected])
    # Compare pairs, not just deviations from the mean (which can hide a step).
    limit = 2*math.sin(math.radians(normal_tol_deg)/2)
    if any(np.any(np.linalg.norm(normals[i+1:]-n, axis=1) > limit+1e-12)
           for i, n in enumerate(normals[:-1])):
        return dict(result, kind='multiplane', reason='different_normals')
    normal = _unit(normals.mean(axis=0), 'support normal')
    origin = points.mean(axis=0)
    vertices = np.array([v for c in selected for v in (c['patch'] or [c['point']])])
    offsets = (np.vstack((points, vertices))-origin) @ normal
    spread = float(np.ptp(offsets))
    result['plane_spread_m'] = spread
    if spread > plane_tol_m+1e-12:
        return dict(result, kind='multiplane', reason='different_heights')
    result['normal'] = normal.tolist()
    cos_angle = float(-normal @ down)
    if cos_angle <= 1.e-9:
        return dict(result, kind='unsupported', reason='gravity_parallel_or_back_facing')
    height = float((com-origin) @ normal)/cos_angle
    if height < -plane_tol_m:
        return dict(result, kind='unsupported', reason='support_above_com')
    slope = math.atan2(math.hypot(*np.cross(normal, down)), cos_angle)
    mu = math.tan(slope)
    projected = com + height*down
    result.update(projected_com=projected.tolist(), slope_deg=math.degrees(slope),
                  required_mu=mu, slip_risk=None if friction_mu is None else bool(mu > friction_mu+1e-12))
    # Orthonormal support frame, local origin for robust cross products.
    axis = np.eye(3)[np.argmin(abs(normal))]
    ex = _unit(np.cross(axis, normal), 'plane axis')
    basis = np.stack([ex, np.cross(normal, ex)])
    uv = (vertices-origin) @ basis.T
    p = (projected-origin) @ basis.T
    eps = max(1.e-11, float(np.max(np.abs(uv)))*1.e-12)
    hull = _hull(uv, eps)
    result['hull_world'] = (origin + hull @ basis).tolist()
    if len(hull) == 1:
        closest = hull[0]
    else:
        edge = np.roll(hull, -1, axis=0) - hull
        length = np.linalg.norm(edge, axis=1)
        tangent = edge/length[:, None]
        # Project onto segments, clamping beyond endpoints for exterior corners.
        t = np.clip(np.sum((p-hull)*tangent, axis=1), 0., length)
        near = hull + t[:, None]*tangent
        closest = near[np.argmin(np.linalg.norm(p-near, axis=1))]
    distance = math.hypot(*(p-closest))
    result.update(nearest_world=(origin + closest @ basis).tolist(), distance_m=distance)
    if len(hull) < 3:
        return dict(result, kind='point' if len(hull)==1 else 'line', reason='degenerate_support')

    inward = np.column_stack((-tangent[:, 1], tangent[:, 0]))
    inside = np.all(np.sum((p-hull)*inward, axis=1) >= 0.)
    margin = 0. if distance <= eps else (distance if inside else -distance)
    result.update(kind='polygon', reason=None, margin_m=margin, margin_cm=100*margin)
    if percent:
        radius = _inradius(hull, inward, eps/16)
        if radius > eps:
            result.update(inradius_m=radius, margin_percent=100*margin/radius)
    return result

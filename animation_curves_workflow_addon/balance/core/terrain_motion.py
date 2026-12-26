"""Kinematic cues from evaluated sole landmarks on fixed terrain, in SI units."""
import math
from statistics import median


_SITES = ('heel', 'forefoot', 'toe_pad')
_SLIDE_M = .01


def _sub(a, b):
    return tuple(x-y for x, y in zip(a, b))


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def _cross(a, b):
    x, y, z = a
    i, j, k = b
    return (y*k-z*j, z*i-x*k, x*j-y*i)


def _near_patch(point, patch, normal, band):
    """Test the actual finite convex contact polygon, in either winding."""
    if len(patch) < 3 or abs(_dot(_sub(point, patch[0]), normal)) > band:
        return False
    signs = set()
    for a, b in zip(patch, patch[1:] + patch[:1]):
        edge = _sub(b, a)
        area = _dot(_cross(edge, _sub(point, a)), normal)
        if abs(area) > 1.e-6*math.hypot(*edge):
            signs.add(area > 0.)
    return len(signs) == 1


def _landmarks(sites, side):
    pts = {}
    for name in _SITES:
        p = sites.get(name+'.'+side, {}).get('point')
        if p is not None and len(p) == 3 and all(math.isfinite(x) for x in p):
            pts[name] = tuple(p)
    return pts


def _drift(pts, contacts, anchors, band):
    """Only compare a landmark with its own first continuously valid sample."""
    now, offsets = {}, []
    for contact in contacts:
        n = contact['normal']
        for name, point in pts.items():
            if not _near_patch(point, contact['patch'], n, band):
                continue
            key = (contact['surface'], name)
            now[key] = anchors.get(key, point)
            if key in anchors:
                delta = _sub(point, anchors[key])
                offsets.append(math.hypot(*_cross(delta, n)))
    return now, max(offsets, default=None)


def sample_intervals(rows):
    times = [(r['frame'], r['seconds']) for r in rows]
    pairs = [_sub(b, a) for a, b in zip(times, times[1:])]
    ok = [(df, dt) for df, dt in pairs if 0 < df <= 1.000001 and 0 < dt <= .125]
    if not ok:
        return [None]*len(rows)
    step = median(df for df, dt in ok)
    period = median(dt/df for df, dt in ok)
    return [None] + [dt if (0 < df <= min(1.000001, step*1.5) and 0 < dt <= .125
                           and math.isclose(dt, df*period, rel_tol=.01, abs_tol=1.e-7)
                           and not row.get('cut')) else None
                     for (df, dt), row in zip(pairs, rows[1:])]


def annotate_motion(rows, band_m=.005):
    """Add foot_motion to terrain samples before dropping sites. Return JSON data.

    Speed is the backward difference of the heel, forefoot and toe centroid.
    Landing approach is positive toward the surface over the arrival interval.
    Drift is tangential displacement on a fixed face, not path length. Rolling
    or soft tissue motion can move a skin point without mechanical slip.
    A gap in the clock resets both velocity and contact history. Mass changes
    do not reset the physical foot landmarks. No derivatives of mass are used.
    """
    if not math.isfinite(band_m) or band_m < 0:
        raise ValueError('invalid foot motion band')
    summary = dict(landings=[], sliding_frames=[], missing_frames=[], clock_breaks=[])
    prior = {}
    for side in 'LR':
        summary[side] = dict(peak_speed_m_s=None, peak_speed_frame=None, max_drift_m=None,
                             max_drift_frame=None, sliding_frames=[], missing_frames=[])
    for i, (r, dt) in enumerate(zip(rows, sample_intervals(rows))):
        frame = r['frame']
        if i and dt is None:
            prior.clear()
            summary['clock_breaks'].append(frame)
        motion = r['foot_motion'] = {}
        diagnostics = r.get('diagnostics', r.get('terrain', {}))
        for side in 'LR':
            stats = summary[side]
            data = diagnostics.get('sides', {}).get(side, {})
            invalid = bool(diagnostics.get('penetrating')) or data.get('state') in (
                'missing', 'degenerate', 'penetrating')
            contacts = [c for c in r['contacts_world'] if c['side'] == side and not invalid]
            pts = _landmarks(r['sites'], side)
            center = tuple(sum(axis)/3 for axis in zip(*pts.values())) if len(pts)==3 else None
            old = prior.get(side, {})
            velocity = speed = None
            if center and old.get('center'):
                velocity = tuple(x/dt for x in _sub(center, old['center']))
                speed = math.hypot(*velocity)
                if stats['peak_speed_m_s'] is None or speed > stats['peak_speed_m_s']:
                    stats.update(peak_speed_m_s=speed, peak_speed_frame=frame)
            anchors, drift = _drift(pts, contacts, old.get('anchors', {}), band_m)
            if drift is not None and (stats['max_drift_m'] is None or drift > stats['max_drift_m']):
                stats.update(max_drift_m=drift, max_drift_frame=frame)
            sliding = drift is not None and drift > _SLIDE_M
            missing = invalid or not center or bool(contacts and not anchors) or bool(i and not dt)
            landing = bool(contacts and old.get('airborne'))
            if landing:
                for c in contacts:
                    summary['landings'].append(dict(frame=frame, side=side, surface=c['surface'],
                        pre_speed_m_s=old['air_speed'], speed_m_s=speed,
                        approach_m_s=-_dot(velocity, c['normal']) if velocity else None))
            motion[side] = dict(speed_m_s=speed, drift_m=drift, sliding=sliding, tracked=len(anchors),
                                missing=missing, landing=landing)
            airborne = not contacts and not invalid
            prior[side] = dict(center=center, anchors=anchors, airborne=airborne,
                               air_speed=speed if airborne and old.get('airborne') else None)
            if sliding:
                stats['sliding_frames'].append(frame)
            if missing:
                stats['missing_frames'].append(frame)
        for flag in ('sliding', 'missing'):
            if any(foot[flag] for foot in motion.values()):
                summary[flag+'_frames'].append(frame)
    return summary

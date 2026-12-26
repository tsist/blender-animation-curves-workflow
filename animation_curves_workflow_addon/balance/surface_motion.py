"""Final support and motion pass for the workbench's actual measured contact patches."""
from __future__ import annotations
from .core.landing_trend import annotate_landing
from .core.terrain_motion import annotate_motion
from .core.terrain_recovery import annotate_recovery
from .core.support import evaluate_support
from .core.trend import extrapolate


def _spans(rows):
    spans, open_sites = [], {}
    for row in rows:
        if row.get('cut') or row.get('break_before'):
            open_sites = {}
        active = {}
        for c in row['contacts_world']:
            key = (c['id'], c['surface'])
            state = 'slide' if (row.get('foot_motion', {}).get(c.get('side'), {}).get('sliding')) else c.get('mode', 'plant')
            item = open_sites.get(key)
            if not item or item['state'] != state:
                item = dict(site=key[0].split('@')[0], surface=key[1], state=state, mode=state, source='measured',
                            start=row['frame'], active=True, bearing=True, duration_s=0., tangent_drift_m=None)
                spans.append(item)
            item['end'] = row['frame']
            item['duration_s'] = row['seconds'] - item.setdefault('_t', row['seconds'])
            active[key] = item
        open_sites = active
    for item in spans:
        item.pop('_t')
    return spans


def _on_surface(row):
    """Keep the horizontal measurement convention but put the viewport line on the real slope."""
    s = row['support']
    p = s.get('plane_projection')
    if p is not None and s.get('projection') == 'ground_xy' and row.get('contacts_world'):
        row['projected_com'] = p
        c = row['contacts_world'][0]
        n = c['normal']
        if abs(n[2]) > 1.e-6 and row['terrain']['physical_kind'] == 'polygon':
            def lift(v):
                return [v[0], v[1], p[2] - ((v[0]-p[0])*n[0]+(v[1]-p[1])*n[1])/n[2]]
            row['display_hull'] = [lift(v) for v in s['hull_world']]
            if s.get('nearest_world') is not None:
                row['display_nearest'] = lift(s['nearest_world'])


def finish_contacts(report, samples, *, terrain, body_mass):
    rows = report['frames']
    stats = {}
    if terrain:
        for row, sample in zip(rows, samples, strict=True):
            row.update(sites=sample['sites'], body_com=row['mass']['body_com_world'], payloads=row['mass']['loads'])
            row.update(xcom=None, xmargin_m=None, next_support=None, support_target=None,
                       legacy_margin_m=None, ignored_without_patch=[])
        # Sliding and landing refer to the skin, never to a proxy at a fixed world height.
        stats['foot_motion'] = annotate_motion(rows, .012)
        for row in rows:
            row.pop('sites')
            row['sliding'] = any(x['sliding'] for x in row['foot_motion'].values())
            row['ambiguous'] = (bool(row.get('unconfirmed_contacts')) or
                                (row['static_loads']['status'] == 'unknown' and row['state'] != 'airborne') or
                                row['support']['kind'] not in ('polygon', 'airborne'))
            _on_surface(row)
        stats['recovery'] = annotate_recovery(rows, body_mass)
        stats['landing_trend'] = annotate_landing(rows)
        for row in rows:
            speed = row['recovery']['transport_xy_m_s']
            row['trend'] = dict(xcom=None, velocity_m_s=None, velocity_xy_m_s=speed, height_m=None,
                                status='terrain_transport' if speed is not None else 'unavailable',
                                window=row['landing_trend'].get('window'))
        stats['trend_frames'] = sum(row['recovery']['transport_xy_m_s'] is not None for row in rows)
        report['conventions'].append('Terrain uses measured horizontal transport and a separate next-touchdown estimate. No flat-ground XCoM.')
    else:
        # Re-evaluate the trend against the merged footprint. A changing hand, knee or
        # seat cannot inherit a "next foot" cue from a feet-only pass.
        gravity = report['settings']['gravity']
        for row, estimate in zip(rows, extrapolate(rows, gravity=gravity), strict=True):
            x = estimate['xcom']
            row.update(trend=estimate, xcom=x, xmargin_m=None, next_support=None)
            if x is not None and row['support'].get('margin_m') is not None:
                row['xmargin_m'] = evaluate_support(x, row['support']['contacts'], gravity=gravity)['margin_m']
    report['spans'] = _spans(rows)
    return stats

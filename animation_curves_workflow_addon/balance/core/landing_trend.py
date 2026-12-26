"""Constant-velocity XY comparison with a recorded terrain touchdown.

Future samples supply only the touchdown time, footprint and separate observed
margin. The velocity fit uses past and current COM positions in world metres.
This is a kinematic editing cue. It cannot establish force balance or recovery.
"""
from collections import Counter
import math

import numpy as np

if __package__:
    from .support import evaluate_support
else:
    from support import evaluate_support


def _unavailable(row):
    if row.get('hold'):
        return 'hold'
    if row.get('sliding'):
        return 'sliding_support'
    if (row.get('ambiguous') or row.get('static_loads', {}).get('status') == 'unknown'
            or row.get('terrain', {}).get('penetrating')
            or not row.get('feet') or row['support']['kind'] != 'polygon'
            or row['support'].get('margin_m') is None):
        return 'unconfirmed_support'
    if not all(math.isfinite(row.get(k) if row.get(k) is not None else math.nan)
               for k in ('frame', 'seconds')):
        return 'unknown_time'
    if not np.isfinite(row['com_world']).all():
        return 'unknown_com'
    return None


def _load_key(row):
    # Moving a prop does not break the series. Handing off its weight does.
    return row.get('payload_kg'), sorted((p['object'], p['mass_kg']) for p in row.get('payloads', ()))


def _boundary(a, b, max_gap):
    if b.get('cut'):
        return 'cut'
    if b.get('break_before') or _load_key(a) != _load_key(b):
        return 'load_change'
    if (not 0 < b['frame'] - a['frame'] <= 1.000001
            or not 0 < b['seconds'] - a['seconds'] <= max_gap + 1.e-10):
        return 'clock_gap'
    return None


def annotate_landing(frames):
    """Annotate terrain report rows, leaving all measured fields unchanged.

    Use at most 0.10 s of trailing data and the next foot addition within
    0.45 s. A negative static margin is eligible, an unknown contact is not.
    """
    skipped = Counter()
    events = {}
    inside = outside = 0
    unavailable = [_unavailable(row) for row in frames]
    intervals = [b['seconds'] - a['seconds']
                 for i, (a, b) in enumerate(zip(frames, frames[1:]))
                 if not unavailable[i] and not unavailable[i + 1] and b['seconds'] > a['seconds']]
    max_gap = min(.125, 1.5 * float(np.median(intervals))) if intervals else .125
    edges = [None] + [unavailable[i] or unavailable[i - 1] or
                      _boundary(frames[i - 1], frames[i], max_gap) for i in range(1, len(frames))]

    for i, row in enumerate(frames):
        cue = dict(status=None, landing_frame=None, new_foot=None, horizon_s=None,
                   velocity_xy_m_s=None, predicted_xy_m=None, margin_m=None,
                   observed_margin_m=None, window=None)
        row['landing_trend'] = cue
        reason = unavailable[i] or edges[i]
        if len(frames) == 1:
            reason = 'single_pose'
        elif not reason and len(row['feet']) != 1:
            reason = 'not_single_support'
        elif not reason and not i:
            reason = 'no_history'
        if not reason:
            reason = 'no_landing'
            for j in range(i + 1, len(frames)):
                if edges[j]:
                    reason = edges[j]
                    break
                target = frames[j]
                horizon = target['seconds'] - row['seconds']
                if horizon > .45 + 1.e-10:
                    break
                added = set(target['feet']) - set(row['feet'])
                if added:
                    reason = None
                    break
        if reason:
            cue['status'] = reason
            skipped[reason] += 1
            continue

        lo = i
        while lo and not edges[lo] and row['seconds'] - frames[lo-1]['seconds'] <= .10 + 1.e-10:
            lo -= 1
        if lo == i:
            cue['status'] = 'no_history'
            skipped['no_history'] += 1
            continue
        history = frames[lo:i+1]
        ts = np.array([r['seconds'] for r in history], dtype=float)
        xy = np.array([r['com_world'][:2] for r in history], dtype=float)
        dt = ts - ts.mean()
        velocity = dt @ (xy - xy.mean(axis=0)) / (dt @ dt)
        predicted = xy[-1] + horizon * velocity
        # Terrain stores the horizontal projection in support. Its original
        # 3D contacts_world can span different heights and plane normals.
        hull = target['support']['hull_world']
        patch = [[p[0], p[1], 0.] for p in hull]
        margin = evaluate_support([*predicted, 0.], [
            dict(point=patch[0], normal=[0., 0., 1.], patch=patch)
        ])['margin_m'] if patch else None
        if margin is None:
            cue['status'] = 'unconfirmed_support'
            skipped['unconfirmed_support'] += 1
            continue
        cue.update(status='estimated', landing_frame=target['frame'], new_foot=''.join(sorted(added)),
                   horizon_s=horizon, velocity_xy_m_s=velocity.tolist(), predicted_xy_m=predicted.tolist(),
                   margin_m=margin, observed_margin_m=target['support']['margin_m'],
                   window=[frames[lo]['frame'], row['frame']])
        inside += int(margin >= 0)
        outside += int(margin < 0)
        # Keep only the last available estimate before each touchdown.
        events[j] = dict(before=row['frame'], landing_frame=target['frame'], new_foot=cue['new_foot'],
                         margin_m=margin, observed_margin_m=cue['observed_margin_m'])

    return dict(model='constant_velocity_xy', estimated=inside + outside, inside=inside,
                outside=outside, events=list(events.values()), withheld=dict(skipped))

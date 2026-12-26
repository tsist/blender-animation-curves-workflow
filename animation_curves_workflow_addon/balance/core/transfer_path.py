"""Continuous compensation for a planted take, in horizontal world metres.

Only a prediction. Weight is not a sensor measurement. Always remeasure the
deformed skin and the full body after applying the controller channels.
"""
from __future__ import annotations

import math
import numpy as np


def _edges(support, buffer):
    if support.get('kind') != 'polygon' or support.get('margin_m') is None:
        return None
    v = np.array(support['hull_world'], dtype=float)[:, :2]
    d = np.roll(v, -1, axis=0) - v
    lengths = np.linalg.norm(d, axis=1)
    if len(v) < 3 or np.any(lengths < 1e-9):
        return None
    n = np.stack([-d[:, 1], d[:, 0]], axis=1) / lengths[:, None]
    n *= np.sign(np.sum(n * (v.mean(axis=0) - v), axis=1))[:, None]
    return n, np.sum(n * v, axis=1) + min(buffer, .6 * (support.get('inradius_m') or buffer))


def _prediction(row, by_frame, rows, i, gravity):
    """Linear change of the current XCoM or the observed next touchdown cue."""
    landing = row.get('landing_trend') or {}
    nxt = row.get('next_support') or {}
    if landing.get('status') == 'estimated':
        target = by_frame.get(landing['landing_frame'])
        base = landing['predicted_xy_m']
        window = landing.get('window')
        horizon = landing['horizon_s']
    elif row.get('xcom') is not None and row['trend'].get('height_m'):
        target = by_frame.get(nxt['frame']) if nxt else i
        base = row['xcom'][:2]
        window = row['trend'].get('window')
        horizon = math.sqrt(row['trend']['height_m'] / gravity)
    else:
        return None
    if target is None or not window or any(x not in by_frame for x in window):
        return None
    a,b = [by_frame[x] for x in window]
    if a >= b or not a <= i <= b:
        return None
    ts = np.array([r['seconds'] for r in rows[a:b+1]])
    ts -= ts.mean()
    if ts @ ts < 1e-8:
        return None
    coeff = horizon * ts / (ts @ ts)
    coeff[i-a] += 1.
    return target, base, np.arange(a, b+1), coeff


def transfer_path(rows, keep, locked, *, gravity=9.81, aggressive=False):
    """Fit a continuous body offset. No prescribed centre or extra footstep.

    Inequalities on finite hulls leave well-supported poses alone. A weight
    transfer may cross a static edge if the next plant can receive it. All
    derivatives use the real sample times, including subframe locks.
    """
    n = len(rows)
    times = np.asarray([r['seconds'] for r in rows], dtype=float)
    dt = np.diff(times) * 24.
    if n < 3 or np.any(dt <= 0) or np.any(dt > 3.00001) or gravity < .01:
        return None
    limits = np.clip(1. - np.asarray(keep), 0., 1.) * (.114 if aggressive else .073)
    limits[np.asarray(locked, bool)] = 0.
    by_frame = {r['frame']: i for i,r in enumerate(rows)}
    geometry = [_edges(r['support'], .016 if aggressive else .009) for r in rows]
    starts, indices, coefficients, weights, normals, targets = [], [], [], [], [], []

    def constrain(target, point, indices_in, coeff, weight, planes=None):
        if geometry[target] is None:
            return
        inward, bound = geometry[target] if planes is None else planes
        starts.append(len(indices))
        indices.extend(indices_in)
        coefficients.extend(coeff)
        weights.append(weight)
        normals.append(inward)
        targets.append(bound - inward @ point)
    for i,row in enumerate(rows):
        if (not geometry[i] or row.get('sliding') or row.get('ambiguous') or
                row.get('state') == 'airborne' or row.get('hold')):
            limits[i] = 0.
            continue
        pred = _prediction(row, by_frame, rows, i, gravity)
        arrives = bool(i and set(row['feet']) - set(rows[i-1]['feet']))
        changing = pred is not None and pred[0] != i
        # Near contact, favour the incoming support over the trailing foot.
        flight = rows[pred[0]]['seconds'] - row['seconds'] if changing else None
        importance = (5. if arrives else 2.5 if len(row['feet']) > 1 else
                      .42 + .58 * min(1., flight / .26) if changing else 1.)
        constrain(i, row['com_world'][:2], [i], [1.], importance)
        if pred is not None:
            target, base, ids, c = pred
            # Keep deliberate travel. A well-aimed next step should retain
            # some room to catch the body, especially just before contact.
            walking = (changing and row.get('xcom') is not None and not row.get('landing_trend')
                       and (row.get('xmargin_m') or 0.) < 0. and geometry[target] is not None)
            received = (row.get('next_support') or {}).get('xcom_vs_next_hull_m')
            protect = walking and received is not None and received > .01 and flight < .13
            landing = _edges(rows[target]['support'], min(.035, received)) if protect else None
            constrain(target, base, ids, c, 6. if protect else 2.2 if changing else .075, landing)
            if walking:
                # Correcting the static projection alone can make the body
                # accelerate outwards faster than on the uncorrected take.
                # Apply a soft velocity guard relative to the old excursion,
                # never a demand to stand still over the departing foot.
                inward, bounds = geometry[i]
                edge = int(np.argmax(bounds - inward @ base))
                normal = inward[edge:edge+1]
                gain = min(.02, -.1 * row['xmargin_m'])
                constrain(i, base, ids, c, 4., (normal, normal @ base + gain))
    if not starts:
        return np.zeros((n,2))
    # Pack ragged polygon half-planes and the short derivative windows.
    m = len(starts)
    max_edges = max(map(len, normals))
    planes = np.zeros((m, max_edges, 2))
    need = np.full((m, max_edges), -1.e6)
    for j,h in enumerate(normals):
        planes[j,:len(h)] = h
        need[j,:len(h)] = targets[j]
    ii = np.array(indices)
    cf = np.array(coefficients)[:,None]
    ww = np.array(weights)
    term = np.repeat(np.arange(m), np.diff(starts+[len(ii)]))
    # The temporal metric is normalized at 24 Hz. A finite acceleration cost
    # is more effective at eliminating impulses than a one-sided rate clamp.
    inv = 1. / np.maximum(.45, dt)
    accel = 32.
    speed = 1.6
    curv = 4 * inv.max()**2 * (4*accel + speed)
    bound = max(np.bincount(ii, weights=np.abs(cf[:,0]) *
                            (ww*np.add.reduceat(np.abs(cf[:,0]),starts))[term], minlength=n))
    step = .97 / (bound + curv + .08)
    prev = np.zeros((n,2))
    y = prev.copy()
    for k in range(190):
        delta = np.add.reduceat(y[ii]*cf, starts, axis=0)
        deficits = need - planes[:,:,0]*delta[:,0,None] - planes[:,:,1]*delta[:,1,None]
        worst = np.argmax(deficits, axis=1)
        select = (np.arange(m), worst)
        forces = planes[select] * (np.maximum(0., deficits[select]) * ww)[:,None]
        grad = .055*y
        np.add.at(grad, ii, -forces[term]*cf)
        v = np.diff(y, axis=0) * inv[:,None]
        dv = np.diff(np.pad(v, ((1,1),(0,0))), axis=0)
        g = (speed*v - accel*np.diff(dv,axis=0)) * inv[:,None]
        grad[1:] += g
        grad[:-1] -= g
        new = y - step*grad
        new *= np.minimum(1., limits / np.maximum(1e-12, np.linalg.norm(new,axis=1)))[:,None]
        y = new + (new-prev)*(k/(k+3.))
        prev = new
    # Symmetric projections keep a weight switch centered on its original beat.
    # A one-way speed clamp otherwise delays corrective motion by several frames.
    norm = lambda a: np.linalg.norm(a, axis=1)
    caps = ((.013 if aggressive else .009) * dt)[:,None]
    for k in range(16):
        delta = np.diff(prev,axis=0)
        excess = delta * np.maximum(0., 1.-caps/np.maximum(1.e-12,norm(delta)[:,None]))
        if np.max(np.abs(excess)) < 1.e-5:
            break
        prev[:-1] += .48*excess
        prev[1:] -= .48*excess
        prev *= np.minimum(1.,limits/np.maximum(1.e-12,norm(prev)))[:,None]
    return prev

"""Observed return to a horizontal hull and transport velocity on variable loads.

A change in the fraction of a box supported by the hand moves the effective
centre even when both bodies are stationary. Fit each trajectory separately,
then combine velocities at the current fraction. This is not a force estimate.
"""
import math
import numpy as np
if __package__:
    from .terrain_motion import sample_intervals
else:
    from terrain_motion import sample_intervals


def _usable(r):
    return (r['support']['margin_m'] is not None and not r.get('ambiguous')
            and not r.get('sliding') and not r.get('hold') and not (r.get('handoff') or {}).get('warnings')
            and not any(s.get('missing') for s in r.get('foot_motion',{}).values()))


def _velocity(ts,points):
    dt = ts-ts.mean()
    return dt@np.asarray(points)[:,:2]/float(dt@dt)


def exposure(rows,lo,hi):
    """Trapezoidal integral of sampled outside distance. Never bridge invalid samples."""
    window = [(r,dt) for r,dt in zip(rows,sample_intervals(rows)) if lo<=r['frame']<=hi]
    data = [r for r,dt in window]
    if not data or data[0]['frame']!=lo or data[-1]['frame']!=hi or hi<=lo:
        raise ValueError('window endpoints must be measured')
    integral = covered = 0.
    for a,(b,dt) in zip(data,window[1:]):
        if dt is None or not (_usable(a) and _usable(b)):
            continue
        integral += dt*.5*sum(max(0.,-r['support']['margin_m']) for r in (a,b))
        covered += dt
    valid = [r for r in data if _usable(r)]
    total = data[-1]['seconds']-data[0]['seconds']
    complete = bool(total>0 and math.isclose(covered,total) and len(valid)==len(data))
    return dict(window=[lo,hi],covered_s=covered,duration_s=total,complete=complete,
                outside_cm_s=100*integral if complete else None,
                worst_margin_m=min((r['support']['margin_m'] for r in valid),default=None))


def annotate_recovery(rows,body_mass):
    events = []
    gap = None
    left = 0
    for i,(r,interval) in enumerate(zip(rows,sample_intervals(rows))):
        h = r.get('handoff') or {}
        cue = r['recovery'] = dict(return_frame=None,return_s=None,body_velocity_xy_m_s=None,
            transport_xy_m_s=None,unloading=h.get('phase')=='transfer' or bool(h and r['break_before']))
        if i and interval is None:
            left = i
            gap = None
        if not _usable(r):
            left = i+1
            gap = None
            continue
        if r['support']['margin_m']<0:
            if gap is None:
                gap = i
        elif gap is not None:
            for row in rows[gap:i]:
                row['recovery'].update(return_frame=r['frame'],return_s=r['seconds']-row['seconds'])
            events.append(dict(start=rows[gap]['frame'],return_frame=r['frame'],
                               elapsed_s=r['seconds']-rows[gap]['seconds']))
            gap = None
        # Do not differentiate com_world across a load boundary. For a measured
        # handoff we have the independent body and case positions on both sides.
        if not h and r['break_before']:
            left = i
        while left<i and r['seconds']-rows[left]['seconds']>.1+1.e-9:
            left += 1
        if left==i:
            continue
        history = rows[left:i+1]
        ts = np.array([s['seconds'] for s in history])
        v = _velocity(ts,[s['body_com'] for s in history])
        cue['body_velocity_xy_m_s'] = v.tolist()
        if h:
            mass = h['hand_kg']
            if mass is None or not all((s.get('handoff') or {}).get('box_world') for s in history):
                continue
            box = _velocity(ts,[s['handoff']['box_world'] for s in history])
            velocity = (body_mass*v+mass*box)/(body_mass+mass)
        else:
            velocity = _velocity(ts,[s['com_world'] for s in history])
        cue['transport_xy_m_s'] = velocity.tolist()
    return dict(events=events,unresolved_from=rows[gap]['frame'] if gap is not None else None,
                method='measured hull re-entry; trailing body and box velocities weighted at the current load')


def shift_knots(rows, gain):
    """Fit a lateral and trailing weight shift to observed stance deficits.

    Integer knots keep the same target across half and quarter-frame scans.
    Penalize added velocity and acceleration. Include the original trajectory
    at either end of the window, especially while the hand is unloading.
    """
    by_frame={r['frame']:r for r in rows}
    result={f:np.zeros(3) for f in range(1,34)}
    for lo,hi,side,limit in ((3,22,'R',.083),(25,33,'L',.040)):
        ticks=range(lo,hi+1)
        # Only the interior knots are free. Penalize slope at the boundaries
        # relative to zero correction outside the window.
        basis=np.eye(len(ticks))[:,1:-1]
        v=np.diff(np.pad(basis,((1,1),(0,0))),axis=0)
        a=np.diff(v,axis=0)
        target=np.zeros((len(ticks),2))
        weight=np.full(len(ticks),.055)
        for i,f in enumerate(ticks):
            row=by_frame[f]
            s=row['support']
            if row['feet']!=side or s['margin_m']>=0:
                continue
            d=np.subtract(s['nearest_world'][:2],row['com_world'][:2])
            target[i]=d*min(1.55,limit/max(np.linalg.norm(d),1e-8))
            weight[i]=1.
        lhs=basis.T@(weight[:,None]*basis)+.12*v.T@v+2.8*a.T@a
        delta=basis@np.linalg.solve(lhs,basis.T@(weight[:,None]*target))
        for f,xy in zip(ticks,delta):
            result[f][:2]=gain*xy
    return result


def lead_summary(rows):
    """v006 33-frame delivery: require an unchanged, supported catch after each swing."""
    if __package__:
        from .landing_trend import annotate_landing
    else:
        from landing_trend import annotate_landing
    catches=annotate_landing(rows)['events']
    speeds=[(math.hypot(*v),r['frame']) for r in rows
            if (v:=r['recovery']['transport_xy_m_s']) is not None]
    peak,frame=max(speeds)
    return dict(lead=exposure(rows,7,18),crossing=exposure(rows,18,22),whole=exposure(rows,3,33),
                peak_transport_m_s=peak,peak_transport_frame=frame,catches=catches)


def lead_screen(before,trial,reference,rows):
    issues=[]
    for k in ('lead','late','whole'):
        if not trial[k]['complete'] or trial[k]['outside_cm_s']>=before[k]['outside_cm_s']:
            issues.append(k+'_not_reduced')
    if not trial['crossing']['complete'] or trial['crossing']['outside_cm_s']>before['crossing']['outside_cm_s']:
        issues.append('lost_crossing')
    if trial['peak_transport_m_s']>1.5*before['peak_transport_m_s']:
        issues.append('rushed_transfer')
    if (len(trial['catches'])!=2 or any(r['margin_m']<0 or r['observed_margin_m']<0
                                       for r in trial['catches'])):
        issues.append('unsupported_next_step')
    if any(a['feet']!=r['feet'] or [p['id'] for p in a['contacts_world']]!=[p['id'] for p in r['contacts_world']]
           for a,r in zip(reference,rows,strict=True)):
        issues.append('support_schedule_changed')
    if (not trial['landing'] or trial['landing']['pre_speed_m_s'] is None or
            trial['landing']['pre_speed_m_s']>=before['landing']['pre_speed_m_s'] or
            trial['landing']['speed_m_s']>before['landing']['speed_m_s']):
        issues.append('arrival_not_softer')
    # Position checks on evaluated landmarks, including the free left foot
    # and the right foot before and after its retimed approach.
    peak=max(math.dist(a['sites'][site]['point'],r['sites'][site]['point'])
             for a,r in zip(reference,rows,strict=True)
             for site in ('heel.L','forefoot.L','toe_pad.L','palm.R','heel.R','forefoot.R','toe_pad.R')
             if not (site.endswith('.R') and site!='palm.R' and 25<r['frame']<31))
    if peak>.005:
        issues.append('protected_landmark_moved')
    return issues

"""Horizontal constant-height XCoM cue only. All clocks in seconds, coordinates in metres."""
import math
import numpy as np

def extrapolate(samples, *, gravity=(0.,0.,-9.81), clock=True, reliable_scale=True,
                max_gap_s=.125, window_s=.10, height_fraction=.035, speed_z=.32):
    """Local linear fit within the same take/hold. No derivatives across missing support.
    Every sample uses com_world and support, optional cut (before), hold and break_before.
    XCoM is a point on the support plane, never the controlled foot target.
    """
    d=list(samples)
    if not d:return []
    g=np.asarray(gravity,float)
    mag=float(np.linalg.norm(g))
    if g.shape!=(3,) or not np.isfinite(g).all() or mag<1e-6:raise ValueError('invalid gravity')
    if not all(math.isfinite(x) and x>0 for x in (window_s,max_gap_s,height_fraction,speed_z)):
        raise ValueError('invalid estimator settings')
    up=-g/mag
    t=np.array([r.get('seconds') for r in d],float)
    x=np.array([r['com_world'] for r in d],float)
    if x.shape!=(len(d),3) or not np.isfinite(x).all():raise ValueError('invalid centres')
    if clock and (not np.isfinite(t).all() or np.any(np.diff(t)<=0)):raise ValueError('invalid sample clock')
    ready=[];group=[];heights=[];base=[]
    for i,r in enumerate(d):
        s=r['support']
        enabled=s['kind']=='polygon' and s.get('normal') is not None and s.get('projected_com') is not None
        p=np.asarray(s['projected_com'],float) if enabled else np.zeros(3)
        y=float((x[i]-p)@up)
        level=float(p@up)
        reason=None
        if not clock:reason='unknown_time'
        elif not reliable_scale:reason='unknown_scale'
        elif len(d)<2:reason='single_pose'
        elif not enabled:reason=r.get('state',s['kind']) if s['kind']=='airborne' else s['kind']
        elif float(np.dot(s['normal'],up))<math.cos(math.radians(.5)):reason='slope'
        elif y<=.05:reason='invalid_height'
        elif r.get('sliding'):reason='sliding_support'
        elif r.get('ambiguous'):reason='unconfirmed_contact'
        ready.append(reason);heights.append(y);base.append(level)
        restart=(i==0 or r.get('cut') or r.get('break_before') or reason or ready[i-1]
                 or t[i]-t[i-1]>max_gap_s or abs(level-base[i-1])>.002
                 or bool(r.get('hold'))!=bool(d[i-1].get('hold')))
        group.append(i if restart else group[i-1])
    result=[]
    for i,r in enumerate(d):
        def skip(reason):
            return dict(xcom=None,velocity_m_s=None,height_m=None,status=reason,window=None)
        if ready[i]:
            result.append(skip(ready[i]));continue
        lo=hi=i
        while lo>0 and group[lo-1]==group[i] and t[i]-t[lo-1]<=window_s+1e-10:lo-=1
        while hi+1<len(d) and group[hi+1]==group[i] and t[hi+1]-t[i]<=window_s+1e-10:hi+=1
        if hi==lo:
            result.append(skip('isolated'));continue
        ts=t[lo:hi+1];dt=ts-ts.mean();xx=x[lo:hi+1]
        v=dt@xx/float(dt@dt)
        h=heights[i]
        if np.ptp(heights[lo:hi+1])>h*height_fraction or abs(v@up)>speed_z:
            result.append(skip('height_change'));continue
        if r.get('hold'):
            if np.max(np.linalg.norm(xx-x[i],axis=1))>.002:
                result.append(skip('moving_hold'));continue
            v=np.zeros(3)
        tang=v-(v@up)*up
        p=np.array(r['support']['projected_com'])
        result.append(dict(xcom=(p+tang*math.sqrt(h/mag)).tolist(),velocity_m_s=v.tolist(),height_m=h,
            status='hold' if r.get('hold') else 'estimated',window=[d[lo]['frame'],d[hi]['frame']]))
    return result

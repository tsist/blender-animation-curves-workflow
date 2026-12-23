"""Flat floor adapter for the S03 balance diagnostics. Inputs are evaluated samples."""
import numpy as np
import math
if __package__:
    from .mass import segment_com
else:
    from mass import segment_com
if __package__:
    from .support import evaluate_support,_hull
else:
    from support import evaluate_support,_hull
if __package__:
    from .trend import extrapolate
else:
    from trend import extrapolate

FOOT=('heel.','forefoot.','toe_pad.')

def hand_cues(rows,band_mm=3.):
    """Index hand changes and local minima of a nonbearing pass without changing support."""
    cues={}
    def contiguous(a,b):
        return not (b['cut'] or b['break_before'] or b['hold']!=a['hold']) and 0<b['seconds']-a['seconds']<=.125
    for i,r in enumerate(rows):
        if not i or 'hands' not in r or not contiguous(rows[i-1],r):continue
        last=rows[i-1]
        for side,label in [('L','左掌'),('R','右掌')]:
            if (side in last['hands'])!=(side in r['hands']):
                cue='撑地' if side in r['hands'] else '离开支撑'
            elif (side not in r['hands'] and i+1<len(rows) and contiguous(r,rows[i+1])
                  and side not in rows[i+1]['hands']):
                a,b,c=(row['palm_evidence'][side]['gap_mm'] for row in rows[i-1:i+2])
                if not (-band_mm<=b<=band_mm and a>b<=c):continue
                cue='近地未承重'
            else:continue
            cues.setdefault(r['frame'],[]).append(label+cue)
    return cues

def jump_frames(rows,band_mm=3.):
    """Review normal pre-contact poses and first contact after observed flight."""
    jumps=[];flight=False;previous=None
    for r in rows:
        if previous is not None:
            if r.get('handoff') and r['handoff']['phase']!=previous.get('handoff',{}).get('phase'):
                jumps.append(r['frame'])
            if r.get('rail_loads') and r['rail_loads']['state']!=previous.get('rail_loads',{}).get('state'):
                jumps.append(r['frame'])
            if previous.get('landing_trend',{}).get('landing_frame')==r['frame']:
                jumps.append(previous['frame'])
            if r.get('terrain') and (r['feet']!=previous['feet'] or r['break_before'] or
                    r['static_loads']['status']!=previous['static_loads']['status']):
                jumps.append(r['frame'])
            if ('knees' in r and any(previous.get(k)!=r.get(k) for k in ('knees','seat','feet'))
                    and not r['cut'] and not r['break_before']):
                jumps.append(r['frame'])
            if (r['cut'] or r['break_before'] or previous['hold']!=r['hold'] or
                not 0<r['seconds']-previous['seconds']<=.125):
                flight=False
            elif previous['next_support'] and previous['next_support']['frame']==r['frame']:
                jumps.append(previous['frame'])
        if r['feet']:
            if flight:jumps.append(r['frame'])
            flight=False
        elif r['state']=='airborne':flight=True
        previous=r
    return sorted(set(jumps).union(hand_cues(rows,band_mm)))

def footprint(row,site,threshold,ground):
    if site.startswith('palm.') and 'regions' in row:
        if __package__:
            from .multicontact import palm_patch
        else:
            from multicontact import palm_patch
        return palm_patch(row,site,threshold,ground)
    if site not in row['sole']:
        p=row['sites'][site]['point']
        return [[*p[:2],ground]] if abs(p[2]-ground)<=threshold else []
    cloud=np.asarray(row['sole'][site]['near_m'],float)
    if not len(cloud):return []
    xy=cloud[np.abs(cloud[:,2]-ground)<=threshold,:2]
    if not len(xy):return []
    return [[float(x),float(y),ground]for x,y in _hull(xy,1e-10)]

def nearest_inside(support,clearance_m):
    """Closest point in a polygon eroded by a circular clearance; null if impossible."""
    if support['kind']!='polygon':return None
    hull=np.asarray(support['hull_world'])[:,:2]
    p=np.asarray(support['projected_com'])[:2]
    edge=np.roll(hull,-1,axis=0)-hull
    n=np.column_stack((-edge[:,1],edge[:,0]))/np.linalg.norm(edge,axis=1)[:,None]
    boundary=np.sum(hull*n,axis=1)+clearance_m
    # Clip against each displaced edge. Enumerate projections and remaining corners.
    poly=hull.copy()
    for i in range(len(n)):
        dst=poly@n[i]-boundary[i]
        new=[]
        for a,b,x,y in zip(np.roll(poly,1,axis=0),poly,np.roll(dst,1),dst):
            if (x<0)!=(y<0):new.append(a+(b-a)*x/(x-y))
            if y>=0:new.append(b)
        if not new:return None
        poly=np.array(new)
    if np.min(n@p-boundary)>=-1.e-9:return support['projected_com']
    edges=np.roll(poly,-1,axis=0)-poly
    t=np.sum((p-poly)*edges,axis=1)/np.maximum(1e-20,np.sum(edges*edges,axis=1))
    pts=poly+edges*np.clip(t,0,1)[:,None]
    return [*map(float,pts[np.linalg.norm(pts-p,axis=1).argmin()]),support['projected_com'][2]]

def window_reports(frames):
    windows=[]
    for i,r in enumerate(frames):
        kind=r['support']['kind'];margin=r['support']['margin_m']
        if r['min_gap_m']<-.002:code='penetration'
        elif r['sliding']:code='sliding'
        elif kind!='polygon':code=r['state']
        elif margin<0:code='outside'
        elif margin<.008:code='edge'
        else:continue
        score=margin if margin is not None else 0.
        if not windows or r['cut'] or windows[-1]['last']!=i-1 or (windows[-1]['code'],windows[-1]['feet'])!=(code,r['feet']):
            windows.append(dict(code=code,feet=r['feet'],start=r['frame'],worst_frame=r['frame'],
                                worst_margin_m=margin))
        win=windows[-1];win.update(last=i,end=r['frame'])
        if score<(win['worst_margin_m'] or 0):
            win.update(worst_margin_m=margin,worst_frame=r['frame'])
    for win in windows:del win['last']
    return windows

def analyze(capture,*,body_mass_kg=55.,profile='female',overrides=(),markers=(),probe_map=None,
            cuts=(),holds=(),flights=(),patch_m=.003,clock=True,reliable_scale=True,segment_overrides=None,
            percent=False,contact_options=None,multibody=False,friction=None):
    if bool(capture['spec'].get('multibody'))!=multibody:raise ValueError('palm capture mismatch')
    if multibody:
        if __package__:
            from .multicontact import probes,annotate
        else:
            from multicontact import probes,annotate
    if capture['schema']!='balance.capture.s03' or not capture['unchanged']:raise ValueError('invalid capture')
    b=capture['binding']; rows=capture['samples'];ground=capture['spec']['ground_z_m']
    gravity=b['gravity']
    if not b['gravity_enabled'] or gravity[2]>=0 or np.linalg.norm(gravity[:2])>1e-6:
        raise ValueError('this adapter requires gravity along -Z')
    if not 0<patch_m<=.012:raise ValueError('invalid contact band')
    if not rows:raise ValueError('empty take')
    registered={t['frame'] for t in rows}
    if any(x not in registered for x in cuts):raise ValueError('cut missing from sample clock')
    if any(a>b0 for a,b0 in [*holds,*flights]):raise ValueError('reversed hold or flight')
    if not clock and len(rows)>1:raise ValueError('inspect untimed poses separately')
    samples=[];mass=[];last_load=None
    # A declared flight cannot erase an observed plant. Keep the measured
    # contact and surface the contradiction to the caller.
    conflicts=[]
    for t in rows:
        m=segment_com(t['endpoints'],body_mass_kg=body_mass_kg,props=t['props'],frame=t['frame'],
                      profile=profile,overrides=segment_overrides,legacy_centers=t['legacy_centers'])
        mass.append(m)
        loads=[(x['object'],x['mass_kg']) for x in m['loads']]
        cut=t['frame'] in cuts
        handover=last_load is not None and loads!=last_load
        last_load=loads
        sites={}
        for key in sorted(set(t['sites']) | set(t['sole'])):
            raw=t['sites'].get(key) or {}
            p=raw.get('point')
            sites[key]={k:raw[k] for k in ('point','normal','occluded','visible','valid','visibility') if k in raw}
            if p is not None:
                sites[key].update(gap_m=p[2]-ground,tangent_xy=p[:2],surface='ground')
        if multibody:probes(t,sites,ground,patch_m)
        flight=any(lo<=t['frame']<=hi for lo,hi in flights)
        if flight and min(part['min_gap_m'] for part in {**t['sole'],**t.get('regions',{})}.values())<=.012:
            conflicts.append(t['frame'])
            flight=False
        samples.append(dict(frame=t['frame'],seconds=t['seconds'],sites=sites,cut=cut,break_before=handover,
                            hold=any(lo<=t['frame']<=hi for lo,hi in holds),
                            flight=flight))
    saved=capture.get('workbench_markers',[])
    if any(r.get('target')!='ground' for r in saved):
        raise ValueError('workbench marker needs a specific surface adapter')
    if saved and not probe_map:raise ValueError('supply probe_map for saved workbench markers')
    opts=contact_options or {}
    if __package__:
        from .contacts import find_spans
    else:
        from contacts import find_spans
    contacts=find_spans(samples,overrides=overrides,markers=[*saved,*markers],probe_map=probe_map,**opts)
    frames=[]
    for t,s,m,ct in zip(rows,samples,mass,contacts['frames'],strict=True):
        if t['frame'] in conflicts:ct['warnings'].append('declared_flight_near_surface')
        missing=[k for k in t['sole'] if ct['sites'][k]['state']=='missing']
        if missing:ct['warnings'].extend(k+':missing' for k in missing)
        active=ct['active'];cs=[];ignored=[]
        for key in active:
            patch=footprint(t,key,patch_m,ground)
            if not patch:
                ignored.append(key);continue
            cs.append(dict(id=key,surface='ground',point=np.mean(patch,axis=0).tolist(),
                           normal=[0,0,1],patch=patch))
        pending=[]
        if multibody:
            pending=[key for key,data in ct['sites'].items() if key.startswith('palm.')
                     and data['bearing'] and (not data['active'] or key in ignored)]
            if pending:
                ct['warnings'].append('unconfirmed_brace_check_adjacent_frames')
        su=evaluate_support(m['com_world'],cs,gravity=gravity,percent=percent)
        old=evaluate_support(m['legacy_com_world'],cs,gravity=gravity)
        feet=''.join(side for side in 'LR' if any(c['id'].startswith(FOOT) and c['id'].endswith('.'+side) for c in cs))
        low=min(part['min_gap_m'] for part in {**t['sole'],**t.get('regions',{})}.values())
        # A missing candidate is distinct from a confirmed ballistic interval.
        state=su['kind']
        if not cs:state='undetermined' if missing else 'airborne' if s['flight'] and low>.012 else 'no_floor_contact' if low>.012 else 'undetermined'
        centers=[]
        for side in feet:
            ids=[c['point'] for c in cs if c['id'].endswith('.'+side) and c['id'].startswith(FOOT)]
            centers.append(np.mean(ids,axis=0))
        target=np.mean(centers,axis=0).tolist() if centers else None
        sliding=any(data.get('state')=='slide' for key,data in ct['sites'].items() if key.startswith(FOOT))
        if pending:
            sliding |= any(ct['sites'][key]['state']=='slide' for key in pending)
            # Keep confirmed patches visible. Incomplete constraints cannot
            # establish a signed margin, even if the toe hull has an area.
            state='undetermined'
            su.update(kind=state,reason='unconfirmed_brace',margin_m=None,margin_cm=None,
                      margin_percent=None,nearest_world=None,distance_m=None,inradius_m=None)
            old['margin_m']=None
            target=None
        frames.append(dict(frame=t['frame'],seconds=t['seconds'],com_world=m['com_world'],
                           support_target=target,projected_com=su['projected_com'],xcom=None,
                           support=su,feet=feet,state=state,legacy_com_world=m['legacy_com_world'],
                           legacy_margin_m=old['margin_m'],mass=m,contact=ct,cut=s['cut'],hold=s['hold'],
                           break_before=s['break_before'],min_gap_m=low,ignored_without_patch=ignored,
                           sliding=sliding,ambiguous=bool(ignored or pending or missing) or low<-.002))
    trend=extrapolate(frames,gravity=gravity,clock=clock,reliable_scale=reliable_scale)
    for i,(r,tr) in enumerate(zip(frames,trend)):
        r['trend']=tr;r['xcom']=tr['xcom'];r['xmargin_m']=None;r['next_support']=None
        if r['xcom'] is None or r['support']['reason']=='unconfirmed_brace':continue
        r['xmargin_m']=evaluate_support(r['xcom'],r['support']['contacts'],gravity=gravity)['margin_m']
        if multibody or len(r['feet'])!=1:continue
        last=r
        for nxt in frames[i+1:]:
            dt=nxt['seconds']-r['seconds']
            if dt>.45 or nxt['cut'] or nxt['break_before'] or nxt['hold']!=r['hold'] or nxt['seconds']-last['seconds']>.125:break
            last=nxt
            if nxt['support']['kind']!='polygon' or nxt['ambiguous'] or nxt['sliding']:break
            landing=set(nxt['feet'])-set(r['feet'])
            if not landing:continue
            part=[c for c in nxt['support']['contacts'] if c['id'][-1] in landing]
            cand=evaluate_support(r['xcom'],part,gravity=gravity)
            r['next_support']=dict(frame=nxt['frame'],side=sorted(landing),seconds_ahead=dt,
                                   xcom_vs_new_foot_m=cand['margin_m'],
                                   xcom_vs_next_hull_m=evaluate_support(r['xcom'],nxt['support']['contacts'],gravity=gravity)['margin_m'])
            break
    valid=[f for f in frames if f['support']['margin_m'] is not None]
    extreme=min(valid,key=lambda f:f['support']['margin_m']) if valid else None
    summary=dict(frames=len(frames),with_area=len(valid),outside=sum(r['support']['margin_m']<0 for r in valid),
                 min_margin_mm=None if not extreme else 1000*extreme['support']['margin_m'],
                 worst_frame=extreme and extreme['frame'],trend_frames=sum(f['xcom'] is not None for f in frames))
    report=dict(schema='balance.analysis.s03',source=capture['spec'],host=capture['build'],summary=summary,
                settings=dict(body_mass_kg=body_mass_kg,profile=profile,patch_m=patch_m,gravity=gravity,
                  clock=clock,reliable_scale=reliable_scale,overrides=overrides,markers=markers,workbench=saved,
                  probe_map=probe_map,contact_options=opts,cuts=cuts,holds=holds,flights=flights,segment_overrides=segment_overrides,percent=percent),
                contact_thresholds=contacts['thresholds'],flight_conflicts=conflicts,
                conventions=['SI metres and seconds, +Z up, signed nearest finite support boundary, positive inside',
                    'Active sites are kinematic candidates. No reaction force or fall prediction.',
                    'support_target is the mean footprint reference of selected feet, not the mass centre or a solver goal',
                    'XCoM versus a new foot is a geometric cue only, not forward integration or capture proof'],
                spans=contacts['spans'],review=window_reports(frames),frames=frames)
    if multibody:
        report['settings'].update(multibody=True,friction=friction)
        return annotate(report,capture,friction)
    return report

"""Horizontal ground and a bounded, horizontal seat. No scene writes.

All distances and positions are in world metres. The two heights stay distinct
for contact tests and load analysis. Only the top-view hull and the trend cue
are projected to ground. We assume static vertical compression without shear.
"""
import math
import numpy as np

if __package__:
    from .analyze import analyze, window_reports
else:
    from analyze import analyze, window_reports
if __package__:
    from .contacts import find_spans, _runs
else:
    from contacts import find_spans, _runs
if __package__:
    from .loads import assess_loads
else:
    from loads import assess_loads
if __package__:
    from .support import _hull, evaluate_support
else:
    from support import _hull, evaluate_support
if __package__:
    from .trend import extrapolate
else:
    from trend import extrapolate

PARTS = {part+'.'+side: (surface, mode) for part,surface,mode in
         [('knee','ground','kneel'),('seat','seat','sit')] for side in 'LR'}
GROUP = {'palm':'hands','foot':'feet','knee':'knees','seat':'seat'}
MODEL = ('Static vertical compression at actual contact heights. Independent '
         'extrema in body weights. No shear, inertia, measured forces or joint limits.')
PLAN = ('Hull, margin and XCoM use a ground-plane projection of horizontal '
        'contacts. contacts_world retains their actual heights. The trend is a geometric cue.')


def _surface(seat,ground):
    if seat is None:
        return None,None
    z=float(seat['z_m'])
    bounds=np.array(seat['bounds_m'],float)
    if (not math.isfinite(z) or z<=ground or bounds.shape!=(4,) or
        not np.isfinite(bounds).all() or bounds[0]>=bounds[1] or bounds[2]>=bounds[3]):
        raise ValueError('expected a horizontal seat above ground with finite x and y intervals')
    return z,bounds


def _patch(region,z,bounds,band):
    """Clip again at the analysis boundary. A lone grazing point cannot support a knee."""
    if z is None or region.get('min_gap_m') is None:
        return [],{},0.
    cloud=np.asarray(region['near_m'],float).reshape(-1,3)
    if not np.isfinite(cloud).all() or not math.isfinite(region['min_gap_m']):
        raise ValueError('invalid knee or seat sample')
    mask=np.abs(cloud[:,2]-z)<=band
    if bounds is not None:
        x0,x1,y0,y1=bounds
        mask &= ((cloud[:,0]>=x0)&(cloud[:,0]<=x1)&(cloud[:,1]>=y0)&(cloud[:,1]<=y1))
    xy=cloud[mask,:2]
    if len(xy)<3:
        return [],{},0.
    hull=np.asarray(_hull(xy,1.e-10))
    a=hull-hull[0]
    area=float(.5*abs(a[:,0]@np.roll(a[:,1],1)-a[:,1]@np.roll(a[:,0],1)))
    if area<1.e-5:  # square metres
        return [],{},area
    ids=region.get('near_vertex_ids')
    # Synthetic edge intersections (negative IDs) do not follow the skin.
    points={} if ids is None else {i:p for i,p in zip(np.asarray(ids)[mask],xy,strict=True) if i>=0}
    return [[float(x),float(y),z] for x,y in hull],points,area


def _probe_series(rows,frames,seat,ground,band):
    z,bounds=_surface(seat,ground)
    samples=[]
    prior={}
    for row,f in zip(rows,frames,strict=True):
        sites={}
        for name,(surface,_) in PARTS.items():
            pad=row['regions'].get(name,{})
            elev,limits=(z,bounds) if surface=='seat' else (ground,None)
            patch,points,area=_patch(pad,elev,limits,band)
            p=pad.get('point')
            if elev is None:
                p=None
            gap=pad.get('min_gap_m') if elev is not None else None
            if p is None or gap is None:
                prior.pop(name,None)
                xy=None
            else:
                # Track the skin touching the surface across a rolling contact.
                # The lowest vertex can change. Using it directly invents jumps.
                xy=np.asarray(p[:2],float)
                if name in prior:
                    old,ref,path=prior[name]
                    shared=old.keys() & points.keys()
                    step=(np.median([points[k]-old[k] for k in shared],axis=0)
                          if len(shared)>=3 else xy-ref)
                    path=path+step
                else:
                    path=xy
                prior[name]=points,xy,path
                xy=path.tolist()
            sites[name]=dict(point=p,surface=surface,gap_m=gap,tangent_xy=xy,patch=patch,
                             area=area,valid=bool(p is not None and gap is not None))
        samples.append(dict(sites=sites,frame=f['frame'],seconds=f['seconds'],hold=f['hold'],
                            flight=f['contact']['flight'],cut=f['cut'] or f['break_before']))
    return samples


def _states(samples,settings,thresholds):
    """Apply the existing timing rules plus both-edge slip checks inside each plant."""
    aux=find_spans(samples,overrides=settings['overrides'],markers=[*settings['workbench'],*settings['markers']],
                   probe_map=settings['probe_map'],**thresholds)
    rows=aux['frames']
    spans=[]
    for name,(_,mode) in PARTS.items():
        sites=[s['sites'][name] for s in samples]
        data=[r['sites'][name] for r in rows]
        blocks=[]
        chunk=0
        for i,(r,d,p) in enumerate(zip(rows,data,sites,strict=True)):
            if i and (r['cut'] or r['hold']!=rows[i-1]['hold'] or 'clock_gap' in r['warnings']):
                chunk+=1
            blocks.append((chunk,d['mode'],d['bearing'],d['source'],d['target']))
            if d['active'] and (d['mode']!=mode or not p['patch']):
                d.update(active=False,state='wrong_mode' if d['mode']!=mode else 'no_patch',consistent=False)
        for lo,hi,_ in _runs(blocks):
            # Reject both ends of an in-contact speed spike, even if followed by a hold.
            for i in range(lo+1,hi):
                p,q=sites[i-1:i+1]
                if not (p['patch'] and q['patch'] and p['valid'] and q['valid'] and data[i]['bearing']):
                    continue
                dt=rows[i]['seconds']-rows[i-1]['seconds']
                speed=math.dist(p['tangent_xy'],q['tangent_xy'])/dt
                normal=(q['gap_m']-p['gap_m'])/dt
                for d in data[i-1:i+1]:
                    if speed>thresholds['exit_tangent_mps']:
                        d.update(active=False,state='slide',consistent=False,tangent_mps=speed)
                    elif abs(normal)>thresholds['exit_normal_mps']:
                        d.update(active=False,state='transient',consistent=False,normal_mps=normal)
            for a,b,active in _runs([d['active'] for d in data[lo:hi]]):
                a+=lo
                b+=lo
                if active and (b-a<2 or rows[b-1]['seconds']-rows[a]['seconds']+1e-9<thresholds['min_duration_s']):
                    for d in data[a:b]:
                        d.update(active=False,state='short',consistent=False)
            for a,b,(state,active) in _runs([(d['state'],d['active']) for d in data[lo:hi]]):
                a+=lo
                b+=lo
                d=data[a]
                if not d['mode']:
                    continue
                drift=(max(math.dist(sites[a]['tangent_xy'],p['tangent_xy']) for p in sites[a:b])
                       if active else None)
                spans.append(dict(site=name,surface=d['surface'],start=rows[a]['frame'],end=rows[b-1]['frame'],
                                  mode=d['mode'],state=state,source=d['source'],active=active,bearing=d['bearing'],
                                  duration_s=rows[b-1]['seconds']-rows[a]['seconds'] if b-a>1 else 0.,
                                  tangent_drift_m=drift))
    return rows,spans


def _loads(row,world,gravity):
    per_side=[]
    grouped=[]
    for c in world:
        key=c['id']
        part=key.split('.')[0]
        if part not in ('knee','seat','palm'):
            part='foot'
        per_side.append(dict(c,id=part+'.'+key[-1],mode=row['contact']['sites'][key]['mode'],mu=0.))
        grouped.append(dict(c,id=GROUP[part],mu=0.))
    if row['ambiguous'] or row['sliding']:
        result=dict(status='unknown',reason='sliding_support' if row['sliding'] else 'unconfirmed_contact',
                    normal_ranges_bw={})
    else:
        result=assess_loads(row['com_world'],per_side,gravity)
    result.update(group_ranges_bw={},required_groups=None,model='static_vertical_only',limitation=MODEL)
    if result['status']=='feasible':
        # The minimum total load of both knees is generally NOT the sum of
        # their independent minima. Optimise each group as one objective.
        totals=assess_loads(row['com_world'],grouped,gravity)
        if totals['status']!='feasible':
            result.update(status='unknown',reason='unverified_group_bounds',normal_ranges_bw={})
        else:
            result['group_ranges_bw']=totals['normal_ranges_bw']
            # A positive lower bound means this group cannot be removed.
            # Do not infer necessity from touching or from a large upper bound.
            result['required_groups']=sorted(k for k,(lo,_) in result['group_ranges_bw'].items() if lo>1.e-7)
    return result


def _merge(frame,extra,sample,ground,settings):
    ct=frame['contact']
    ct['warnings']=[w for w in ct['warnings'] if w.split(':')[0] not in PARTS]
    world=list(frame['support']['contacts'])
    pending=frame['support']['reason']=='unconfirmed_brace'
    frame.update(knees='',seat='',knee_evidence={},seat_evidence={})
    for name,(surface,_) in PARTS.items():
        part,side=name.split('.')
        data=extra['sites'][name]
        ct['sites'][name]=data
        probe=sample['sites'][name]
        gap=probe['gap_m']
        active=data['active']
        frame[part+'_evidence'][side]=dict(active=active,state=data['state'],bearing=data['bearing'],
            surface=surface,gap_mm=None if gap is None else 1000*gap,speed_mps=data['tangent_mps'],
            normal_mps=data['normal_mps'],area_cm2=1.e4*probe['area'])
        if active:
            frame['knees' if part=='knee' else 'seat']+=side
            ct['active'].append(name)
            ct['declared'].append(name)
            patch=probe['patch']
            world.append(dict(id=name,surface=surface,point=np.mean(patch,axis=0).tolist(),
                              patch=patch,normal=[0.,0.,1.]))
        elif data['bearing']:
            pending=True
            frame['sliding']|=data['state']=='slide'
            ct['warnings'].append(name+':unconfirmed_'+data['state'])
        elif data['state']=='penetrating':
            ct['warnings'].append(name+':penetrating')
    frame['contacts_world']=world
    projected=[dict(c,point=[*c['point'][:2],ground],patch=[[*p[:2],ground] for p in c['patch']]) for c in world]
    gravity=settings['gravity']
    support=evaluate_support(frame['com_world'],projected,gravity=gravity,percent=settings['percent'])
    support.update(projection='ground_xy',physical_heights_m=sorted({c['point'][2] for c in world}))
    state=support['kind'] if world else frame['state']
    legacy=evaluate_support(frame['legacy_com_world'],projected,gravity=gravity)['margin_m']
    if pending:
        frame['ambiguous']=True
        state='undetermined'
        support.update(kind=state,reason='unconfirmed_contact',margin_m=None,margin_cm=None,
                       margin_percent=None,nearest_world=None,distance_m=None,inradius_m=None)
        legacy=None
    frame.update(support=support,state=state,projected_com=support['projected_com'],legacy_margin_m=legacy)
    frame['static_loads']=_loads(frame,world,gravity)


def _phases(frames):
    phases=[]
    for frame in frames:
        labels={key:frame[key] for key in GROUP.values()}
        if (not phases or frame['cut'] or frame['break_before'] or 'clock_gap' in frame['contact']['warnings']
                or any(phases[-1][k]!=v for k,v in labels.items())):
            phases.append(dict(start=frame['frame'],**labels,outside=[],infeasible=[],unknown=[],group_ranges_bw={}))
        p=phases[-1]
        p['end']=frame['frame']
        loads=frame['static_loads']
        if loads['status']!='feasible':
            p[loads['status']].append(frame['frame'])
        if frame['xmargin_m'] is not None and frame['xmargin_m']<0:
            p['outside'].append(frame['frame'])
        for name,(lo,hi) in loads['group_ranges_bw'].items():
            low,high=p['group_ranges_bw'].get(name,(lo,hi))
            p['group_ranges_bw'][name]=[min(lo,low),max(hi,high)]
    return phases


def analyze_seated(capture,options):
    """Extend analyze() with knee and seat patches. Options include seat={z_m,bounds_m}.

    Bounds are [xmin,xmax,ymin,ymax]. Each knee/seat region has a fixed material
    point, min_gap_m relative to its surface, near_m world points and their
    near_vertex_ids. Missing/empty regions cannot establish a supporting patch.
    """
    opts=dict(options)
    seat=opts.pop('seat',None)
    opts.setdefault('multibody',True)
    if not opts['multibody']:
        raise ValueError('requires a multibody capture')
    if 'seat' in capture['spec'] and capture['spec']['seat']!=seat:
        raise ValueError('seat changed since capture')
    ground=capture['spec']['ground_z_m']
    # Empty seat intersections have no minimum. Keep them out of the floor-only
    # min() reduction while preserving the other regions for flight conflicts.
    floor=[]
    for row in capture['samples']:
        regions={k:v for k,v in row['regions'].items() if v.get('min_gap_m') is not None
                 and (seat is not None or not k.startswith('seat.'))}
        floor.append(dict(row,regions=regions))
    report=analyze(dict(capture,samples=floor),**opts)
    settings=report['settings']
    settings['seat']=seat
    frames=report['frames']
    samples=_probe_series(capture['samples'],frames,seat,ground,settings['patch_m'])
    aux,spans=_states(samples,settings,report['contact_thresholds'])
    report['spans']=sorted([s for s in report['spans'] if s['site'] not in PARTS]+spans,
                           key=lambda r:(r['start'],r['site']))
    for f,c,s in zip(frames,aux,samples,strict=True):
        _merge(f,c,s,ground,settings)
    trend=extrapolate(frames,gravity=settings['gravity'],clock=settings['clock'],reliable_scale=settings['reliable_scale'])
    for f,tr in zip(frames,trend,strict=True):
        f.update(trend=tr,xcom=tr['xcom'],xmargin_m=None)
        if f['xcom'] is not None:
            f['xmargin_m']=evaluate_support(f['xcom'],f['support']['contacts'],gravity=settings['gravity'])['margin_m']
    valid=[r for r in frames if r['support']['margin_m'] is not None]
    worst=min(valid,key=lambda r:r['support']['margin_m'],default=None)
    report['summary'].update(with_area=len(valid),outside=sum(r['support']['margin_m']<0 for r in valid),
        min_margin_mm=None if worst is None else 1000*worst['support']['margin_m'],
        worst_frame=worst and worst['frame'],trend_frames=sum(r['xcom'] is not None for r in frames))
    report['review']=window_reports(frames)
    changes=[]
    for frame in frames:
        loads=frame['static_loads']
        entry=dict(status=loads['status'],required_groups=loads['required_groups'])
        if (not changes or frame['break_before'] or frame['cut'] or
                'clock_gap' in frame['contact']['warnings'] or
                any(changes[-1][k]!=v for k,v in entry.items())):
            changes.append(dict(start=frame['frame'],**entry))
        changes[-1]['end']=frame['frame']
    report['multicontact'].update(phases=_phases(frames),mu=0.,load_windows=changes,limitation=MODEL,projection=PLAN,
        phase_ranges='Minima and maxima across feasible samples only. See unknown and infeasible frame lists.')
    report['conventions'].extend([MODEL,PLAN])
    return report

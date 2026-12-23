"""Use confirmed palm patches with real toe contacts. No inference of intent from proximity."""
import numpy as np
if __package__:
    from .support import _hull
else:
    from support import _hull
if __package__:
    from .loads import assess_loads
else:
    from loads import assess_loads

def probes(row,sites,ground,threshold):
    regions=row['regions']
    for side in 'LR':
        key='palm.'+side
        palm=regions[key]
        fingers=regions['digits.'+side]
        # Keep the same material landmark for tangent velocity. Minimum gap
        # comes from the whole pad. Fingertips alone cannot declare a brace.
        sites.setdefault(key,{})['gap_m']=palm['min_gap_m']
        toe='toe_pad.'+side
        sites[toe]['gap_m']=row['sole'][toe]['min_gap_m']
        normal=sites[key].get('normal')
        if normal is None or normal[2]>-.5 or fingers['min_gap_m']<-.003:
            sites[key]['valid']=False
        if palm['min_gap_m']<=threshold and len(palm_patch(row,key,threshold,ground))<3:
            sites[key]['valid']=False

def palm_patch(row,key,threshold,ground):
    parts=[]
    for label in (key,'digits.'+key[-1]):
        cloud=np.asarray(row['regions'][label]['near_m'],float).reshape(-1,3)
        xy=cloud[np.abs(cloud[:,2]-ground)<=threshold,:2]
        if not parts:
            if len(xy)<3:return []
            hull=np.asarray(_hull(xy,1.e-10))
            if len(hull)<3:return []
            area=.5*abs(hull[:,0]@np.roll(hull[:,1],1)-hull[:,1]@np.roll(hull[:,0],1))
            if area<.00004:return []
        parts.append(xy)
    return [[float(x),float(y),ground] for x,y in _hull(np.vstack(parts),1.e-10)]

def annotate(report,raw,mu):
    if mu is not None and (type(mu) not in (int,float) or not np.isfinite(mu) or mu<0):
        raise ValueError('invalid assumed friction')
    phases=[]
    for frame,row in zip(report['frames'],raw['samples'],strict=True):
        contacts=frame['support']['contacts']
        hands=''.join(s for s in 'LR' if any(p['id']=='palm.'+s for p in contacts))
        frame['hands']=hands
        frame['palm_evidence']={}
        for side in 'LR':
            site='palm.'+side
            data=frame['contact']['sites'][site]
            frame['palm_evidence'][side]=dict(active=side in hands,state=data['state'],
                gap_mm=1000*row['regions'][site]['min_gap_m'],bearing=data['bearing'],
                digits_gap_mm=1000*row['regions']['digits.'+side]['min_gap_m'],
                normal_z=((row['sites'].get(site) or {}).get('normal') or [None]*3)[2],speed_mps=data['tangent_mps'])
        group=[dict(p,id=p['id'] if p['id'].startswith('palm.') else 'foot.'+p['id'][-1],
                    mode=frame['contact']['sites'][p['id']]['mode'],mu=mu)
               for p in contacts]
        if frame['ambiguous'] or frame['sliding']:
            frozen=assess_loads(frame['com_world'],[])
            frozen['reason']='sliding_support' if frame['sliding'] else 'unconfirmed_contact'
        else:
            frozen=assess_loads(frame['com_world'],group,report['settings']['gravity'])
        frame['static_loads']=frozen
        if (not phases or frame['cut'] or frame['break_before'] or
            (hands,frame['feet'])!=(phases[-1]['hands'],phases[-1]['feet'])):
            phases.append(dict(start=frame['frame'],hands=hands,feet=frame['feet'],outside=[],infeasible=[],unknown=[]))
        p=phases[-1];p['end']=frame['frame']
        if frozen['status']!='feasible':p[frozen['status']].append(frame['frame'])
        if frame['xmargin_m'] is not None and frame['xmargin_m']<0:p['outside'].append(frame['frame'])
    report['multicontact']=dict(phases=phases,mu=mu,
        limitation='Static feasibility at a frozen pose. Check dynamic margins, contact speed and playback separately.')
    return report

def lateral_transfer(report,side,first,last,*,reserve_m=.022):
    """Minimum horizontal shift towards the planted hand over the entire reach."""
    if (side not in ('L','R') or not all(type(x) is int for x in (first,last)) or
        first>=last or not report.get('multicontact') or not 0<=reserve_m<.12):
        raise ValueError('expected a hand-support scan and a lateral reserve')
    dx=1 if side=='L' else -1
    lower=0.;upper=.118*.75
    window=[r for r in report['frames'] if first<=r['frame']<=last]
    if [r['frame'] for r in window]!=list(range(first,last+1)):
        raise ValueError('need every frame of the transfer')
    for r in window:
        if (r['hands']!=side or r['feet']!='LR' or r['ambiguous'] or r['sliding'] or
            r['cut'] or r['break_before'] or r['hold'] or r['static_loads']['status']=='unknown' or
            r['support']['kind']!='polygon' or not r['xcom']):raise ValueError(('check supports',r['frame']))
        h=np.asarray(r['support']['hull_world'])[:,:2]
        edge=np.roll(h,-1,axis=0)-h
        normals=np.c_[-edge[:,1],edge[:,0]]/np.linalg.norm(edge,axis=1)[:,None]
        for p in (r['projected_com'],r['xcom']):
            residual=reserve_m-np.sum(normals*(np.asarray(p[:2])-h),axis=1)
            for val,slope in zip(residual,normals[:,0]*dx):
                if slope>1.e-8:lower=max(lower,val/slope)
                elif slope< -1.e-8:upper=min(upper,val/slope)
                elif val>0:raise ValueError('cannot recover laterally')
    if lower>upper:raise ValueError(('no lateral recovery in budget',lower,upper))
    # Hip translation affects only part of the body. Remeasure after transfer.
    return dict(shift_m=float(lower/.75),min_com_shift_m=float(lower),reserve_m=reserve_m,
        support=side,span=[first,last],predicted_response=.75,verify='Rerun on saved candidate.')

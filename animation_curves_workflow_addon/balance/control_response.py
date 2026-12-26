"""Shared C94 response probes for pose correction and take construction."""
import math
import numpy as np


def control_response(b, job):
    import bpy
    from mathutils import Vector
    if __package__:
        from .sample import snapshot
        from .core.mass import segment_com
    else:
        from capture import snapshot
        from mass import segment_com
    scene=b.context.scene
    if b.report['write_blockers'] or b.report['units_m']!=1. or b.report['rig_data_users']!=1:
        raise ValueError('C94 write policy or unit conflict')
    rig=b.rig
    names={'torso':'躯干','ik.arm.L':'手掌IK-目标.L','ik.arm.R':'手掌IK-目标.R'}
    poles={('pole.arm.'+s):('大臂IK-极点.'+s) for s in 'LR'}
    names.update(poles)
    bones={}
    for role,name in names.items():
        p=rig.pose.bones[name]
        policy=b.report['control_policy'][role]
        if (b.report['controls'][role]!=name or p.bone.use_deform or not p.custom_shape or any(p.lock_location)
            or p.bone.use_connect or policy['constraints'] or policy['drivers'] or
            not set(c.name for c in p.bone.collections)&{'躯干控制','IK控制'}):
            raise ValueError('unsafe control '+name)
        bones[role]=p
    axes=3 if job.get('include_height') else 2
    result=[]
    for f in job['frames']:
        scene.frame_set(math.floor(f),subframe=f%1)
        before=snapshot(b,mesh=False)
        if not all(v==1. for v in before['switches'].values()):raise ValueError('full IK required')
        start={k:p.location.copy() for k,p in bones.items()}
        def center(row):return np.asarray(segment_com(row['endpoints'],**job['mass_config'])['com_world'])
        def xyz(row,k):return np.array(row['controls'][k]['world'])[:3,3]
        def displacement(key):
            c=before['controls'][key]
            parent=np.asarray(c['world'])@np.linalg.inv(c['basis'])
            return np.linalg.inv(parent[:3,:3])[:,:axes]
        mapping={k:displacement(k) for k in bones}
        for k in poles:mapping[k][:]=0.
        o=center(before)
        slopes=[]
        try:
            for axis,delta in enumerate(np.eye(axes)*.001):
                world_delta=np.zeros(3)
                world_delta[:axes]=delta
                for k,p in bones.items():p.location=start[k]+Vector(mapping[k]@delta)
                bpy.context.view_layer.update()
                moved=snapshot(b,mesh=False)
                # A pole may inherit a frame-dependent offset through the arm rig.
                # Translate only the residual in the evaluated parent basis.
                for k in poles:
                    diff=xyz(before,k)+world_delta-xyz(moved,k)
                    if np.linalg.norm(diff)<2e-6:continue
                    c=moved['controls'][k]
                    parent=np.asarray(c['world'])@np.linalg.inv(c['basis'])
                    correction=np.linalg.solve(parent[:3,:3],diff)
                    mapping[k][:,axis]=correction/.001
                    bones[k].location=start[k]+Vector(correction)
                bpy.context.view_layer.update()
                moved=snapshot(b,mesh=False)
                for k in [*names,'ik.leg.L','ik.leg.R']:
                    real=xyz(moved,k)-xyz(before,k)
                    target=np.zeros(3) if k.startswith('ik.leg') else world_delta
                    if np.linalg.norm(real-target)>5e-6:raise ValueError(('control space',k,f,real))
                slopes.append((center(moved)[:axes]-o[:axes])/.001)
        finally:
            for k,p in bones.items():p.location=start[k]
            bpy.context.view_layer.update()
        if np.linalg.norm(center(snapshot(b,mesh=False))-o)>1.e-6:raise ValueError('trial failed to restore')
        J=np.stack(slopes,axis=1)
        if not np.isfinite(J).all() or np.linalg.cond(J)>4:raise ValueError('bad controller response')
        result.append(dict(frame=f,center=o.tolist(),jacobian=J.tolist(),locations={names[k]:a.tolist() for k,a in mapping.items()}))
    return result


def body_channels(rows,moves,*,transfer=False,palm_offsets=None):
    """Local torso and arm control offsets for a single combined correction layer."""
    seq=[p['frame'] for p in rows]
    if (not len(seq) or any(f!=int(f) for f in seq) or not np.isfinite(moves).all()
        or np.shape(moves)!=(len(rows),3 if transfer else 2)
        or max(np.linalg.norm(moves,axis=1))>(.185 if transfer else .065)):raise ValueError('invalid body offsets')
    channels=[]
    for name in ('躯干','手掌IK-目标.L','手掌IK-目标.R','大臂IK-极点.L','大臂IK-极点.R'):
        applied=moves
        if palm_offsets and name in palm_offsets:
            extra=np.asarray(palm_offsets[name])
            if (not transfer or name not in ('手掌IK-目标.L','手掌IK-目标.R') or extra.shape!=moves.shape
                    or not np.isfinite(extra).all() or np.linalg.norm(extra,axis=1).max()>.011):
                raise ValueError('invalid free-palm clearance')
            applied=moves+extra
        values=np.array([np.asarray(r['locations'][name])@v for r,v in zip(rows,applied,strict=True)])
        for index,arr in enumerate(values.T):
            if abs(arr).max()<=1e-7:continue
            channels.append(dict(path='pose.bones["'+name+'"].location',index=index,interpolation='LINEAR',
                keys=[dict(frame=int(f),value=float(v)) for f,v in zip(seq,arr)]))
    return channels

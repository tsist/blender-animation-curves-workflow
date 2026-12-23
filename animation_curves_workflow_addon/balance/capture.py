"""Offline read-only Blender adapter. No save or keyframe operations."""
import sys, math, json, hashlib, time
from pathlib import Path
import numpy as np
import bpy

STAGE=Path(__file__).resolve().parent
if __package__:
    from .. import workbench
    from .c94 import bind_character, ownership
    from .sample import snapshot
    from ..fullbody_pose import rig_adapter as adapter, qp_solver as qp
    marks=workbench.marks
else:
    sys.path.insert(0,str(STAGE.parents[1]))
    import animation_curves_workflow_addon as addon
    from animation_curves_workflow_addon.balance.c94 import bind_character,ownership
    from animation_curves_workflow_addon.balance.sample import snapshot
    from animation_curves_workflow_addon.fullbody_pose import rig_adapter as adapter,qp_solver as qp
    from animation_curves_workflow_addon.workbench import marks

def read(p):
    return json.loads(Path(p).read_text(encoding='utf-8-sig'))

def sha(p):
    with Path(p).open('rb') as h:return hashlib.file_digest(h,'sha256').hexdigest()

def sole_indices(skin,spec=None):
    """Select skin by dominant deform group; exclude hair, clothing and controls."""
    groups={g.index:g.name for g in skin.vertex_groups if g.name.startswith('形变-')}
    ids={part+'.'+s:[] for part in ('heel','forefoot','toe_pad') for s in 'LR'}
    for v in skin.data.vertices:
        weight,name=max(((g.weight,groups[g.group]) for g in v.groups if g.group in groups),default=(0,''))
        if weight<=0 or not name.endswith(('.L','.R')):continue
        if '趾' in name:part='toe_pad'
        elif '跖骨' in name:part='forefoot'
        elif '脚跟' in name or '脚掌' in name:part='heel'
        else:continue
        ids[part+name[-2:]].append(v.index)
    if any(len(x)<20 for x in ids.values()):raise ValueError('foot topology is not calibrated')
    if spec and spec.get('sole_map_sha256'):
        path=STAGE/'sole-map.json'
        mapping=read(path)
        cal_raw=Path(spec['calibration']).read_bytes()
        cal_lf=cal_raw.replace(b'\r\n',b'\n')
        cal_crlf=cal_lf.replace(b'\n',b'\r\n')
        cal_hashes={hashlib.sha256(b).hexdigest() for b in (cal_raw,cal_lf,cal_crlf)}
        if (sha(path)!=spec['sole_map_sha256'] or mapping['schema']!='balance.sole.1' or
            mapping['calibration_sha256'] not in cal_hashes or set(mapping['regions'])!=set(ids)):
            raise ValueError('unexpected sole map or calibration')
        # Repartition exactly the same vertices on each foot. No new surface samples.
        def members(bins,side):
            return sorted(i for key,group in bins.items() if key.endswith('.'+side) for i in group)
        if any(members(ids,side)!=members(mapping['regions'],side) for side in 'LR'):
            raise ValueError('sole mesh identity changed')
        sites=read(spec['calibration'])['sites']
        ids=mapping['regions']
        if any(sites[k]['vertex'] not in ids[k] for k in ids):raise ValueError('landmark outside its sole region')
    return {k:np.asarray(ix,dtype=int) for k,ix in ids.items()}

def palm_indices(skin):
    """Palm pad plus fingers, with the palm itself checked separately."""
    groups={g.index:g.name for g in skin.vertex_groups if g.name.startswith('形变-')}
    regions={key+'.'+side:[] for key in ('palm','digits') for side in 'LR'}
    for v in skin.data.vertices:
        weight,name=max(((g.weight,groups[g.group]) for g in v.groups if g.group in groups),default=(0,''))
        if weight<=0 or not name.endswith(('.L','.R')):continue
        if '掌骨' in name or '手掌' in name:key='palm'
        elif any(d in name for d in ('大拇指','食指','中指','无名指','小拇指')):key='digits'
        else:continue
        regions[key+name[-2:]].append(v.index)
    if any(len(ids)<20 for ids in regions.values()):raise ValueError('unverified hand topology')
    return {name:np.asarray(ids,dtype=int) for name,ids in regions.items()}

def sample_surface(b,dg,ix,ground):
    obj=b.skin.evaluated_get(dg);mesh=obj.data
    co=np.empty((len(mesh.vertices),3),np.float32)
    mesh.vertices.foreach_get('co',co.ravel())
    w=np.asarray(obj.matrix_world)
    out={}
    for k,idx in ix.items():
        points=(co[idx]@w[:3,:3].T+w[:3,3])*b.report['units_m']
        z=points[:,2]-ground
        mask=z<=.012
        out[k]=dict(min_gap_m=float(z.min()),near_m=points[mask].tolist(),count=int(len(idx)),
                    near_vertex_ids=idx[mask].tolist(),lowest_vertex=int(idx[np.argmin(z)]),
                    fixed_vertex=b.report['sites'].get(k,{}).get('vertex'))
    return out

def evaluated_loads(view_layer,dg,props,sites,binding):
    """Scene object or an analytical payload at an evaluated palm, world offset in metres."""
    out=[]
    for prop in props:
        site=prop.get('carrier_site')
        name=prop['object']
        if site is not None:
            if site not in ('palm.R','palm.L') or view_layer.objects.get(name):
                raise ValueError('expected an unused payload identifier and an evaluated palm')
            matrix=np.eye(4)
            matrix[:3,3]=sites[site]
        else:
            obj=view_layer.objects.get(name)
            if not obj or obj in (binding.rig,binding.skin):raise ValueError('invalid prop '+name)
            matrix=np.array(obj.evaluated_get(dg).matrix_world)
            matrix[:3,3]*=binding.report['units_m']
        out.append(dict(prop,matrix_world=matrix.tolist()))
    return out

def capture(spec):
    started=time.perf_counter()
    scene=bpy.context.scene
    path=Path(bpy.data.filepath).resolve(strict=True)
    if (not bpy.app.background or path!=Path(spec['file']).resolve() or
        sha(path)!=spec['sha256'] or bpy.app.build_hash.decode()!='02f0899d78e3'):
        raise ValueError('wrong source or host')
    calibration=read(spec['calibration'])
    b=bind_character(bpy.context,dict(object=spec['object'],mesh=spec['mesh'],calibration=calibration))
    k=b.report['units_m'];ground=spec['ground_z_m']
    orig=scene.frame_current,scene.frame_subframe
    frames=spec['frames']; samples=[]
    if not frames or not all(math.isfinite(f) for f in frames) or any(a>=z for a,z in zip(frames,frames[1:])):
        raise ValueError('expected strictly increasing frames')
    wb=[r for r in marks() if r.get('object')==b.rig.name]
    ix=sole_indices(b.skin.evaluated_get(bpy.context.evaluated_depsgraph_get()),spec)
    hands=palm_indices(b.skin.evaluated_get(bpy.context.evaluated_depsgraph_get())) if spec.get('multibody') else {}
    if spec.get('seat'):
        sys.path.insert(0,str(STAGE))
        from seat_surface import regions,coordinates,measure_regions,verify_seat,seat_faces
        pads=regions(b.skin.evaluated_get(bpy.context.evaluated_depsgraph_get()))
        faces=seat_faces(b.skin.evaluated_get(bpy.context.evaluated_depsgraph_get()),pads)
    try:
        for frame in frames:
            n=math.floor(frame)
            scene.frame_set(n,subframe=frame-n)
            if abs(scene.frame_current_final-frame)>1e-4:raise ValueError('time map not supported')
            dg=bpy.context.evaluated_depsgraph_get()
            row=snapshot(b,mesh=True)
            row.update(frame=frame,seconds=(frame-frames[0])*b.report['fps_base']/b.report['fps'])
            row['sole']=sample_surface(b,dg,ix,ground)
            if hands:row['regions']=sample_surface(b,dg,hands,ground)
            if spec.get('seat'):
                verify_seat(scene,dg,spec['seat'])
                row['regions'].update(measure_regions(coordinates(b.skin.evaluated_get(dg)),pads,spec['seat'],ground,faces))
            # Reanchor the reference at each evaluated pose as in the existing workbench.
            model,_=adapter.build_articulated_model(b.rig,b.pose,depsgraph=dg)
            root,rot,q=adapter.extract_solver_state(b.rig,b.pose,model)
            xyz,R,_,_=qp.compute_fk_np(model,root,rot,q)
            row['legacy_centers']={key:((xyz[i]+R[i]@model.bone_com_local[i])*k).tolist()
                                   for i,key in enumerate(model.bone_names)}
            row['props']=evaluated_loads(bpy.context.view_layer,dg,spec.get('props',[]),
                {key:v['point'] for key,v in row['sites'].items()},b)
            samples.append(row)
    finally:
        scene.frame_set(orig[0],subframe=orig[1])
    if sha(path)!=spec['sha256'] or ownership(b.rig)!=b.report['ownership'] or (scene.frame_current,scene.frame_subframe)!=orig:
        raise ValueError('read-only check failed')
    return dict(schema='balance.capture.s03',spec=spec,binding=b.report,calibration_sha256=sha(spec['calibration']),
                restored=orig,unchanged=True,workbench_markers=wb,build=bpy.app.build_hash.decode(),
                elapsed_s=time.perf_counter()-started,samples=samples)
if __name__=='__main__':
    target=Path(sys.argv[-1])
    result=capture(read(target/'capture-request.json'))
    with (target/'samples.json').open('x',encoding='utf-8') as h:
        json.dump(result,h,ensure_ascii=False,allow_nan=False,separators=(',',':'))
    print("S03 READ",len(result['samples']),result['elapsed_s'],result['binding']['write_blockers'])

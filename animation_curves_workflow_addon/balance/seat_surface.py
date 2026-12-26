"""Bounded kneeling support on C94. Coordinates are world metres."""
import numpy as np

def regions(skin):
    groups={g.index:g.name for g in skin.vertex_groups if g.name.startswith('形变-')}
    bins={p+'.'+s:[] for s in 'LR' for p in ('knee','seat')}
    for v in skin.data.vertices:
        w,n=max(((g.weight,groups[g.group]) for g in v.groups if g.group in groups),default=(0.,''))
        if w<=0 or not n.endswith(('.L','.R')):continue
        if any(k in n for k in ('膝盖','扭转-大腿1','扭转-小腿4')):p='knee'
        elif any(k in n for k in ('臀部','骨盆','扭转-大腿3','扭转-大腿4')):p='seat'
        else:continue
        bins[p+n[-2:]].append(v.index)
    if min(map(len,bins.values()))<100:raise ValueError('unverified knee or seat region')
    return {k:np.asarray(a,int) for k,a in bins.items()}

def coordinates(obj):
    v=np.empty((len(obj.data.vertices),3),np.float32)
    obj.data.vertices.foreach_get('co',v.ravel())
    w=np.asarray(obj.matrix_world)
    return v@w[:3,:3].T+w[:3,3]

def verify_seat(scene,dg,spec):
    name=spec['object']
    obj=scene.objects.get(name)
    if obj is None or obj.type!='MESH' or obj.hide_get() or obj.hide_viewport:
        raise ValueError('seat mesh missing or hidden')
    obj=obj.evaluated_get(dg)
    verts=coordinates(obj)
    x0,x1,y0,y1=spec['bounds_m']
    z=spec['z_m']
    corners={(x,y) for x in (x0,x1) for y in (y0,y1)}
    for face in obj.data.polygons:
        pts=verts[list(face.vertices)]
        if len(pts)==4 and face.normal.length and np.max(abs(pts[:,2]-z))<.0001 and abs(verts[:,2].max()-z)<.0001:
            if all(np.min(np.linalg.norm(pts[:,:2]-xy,axis=1))<.0001 for xy in corners):
                return
    raise ValueError('expected a fixed rectangular horizontal top matching seat bounds')

def clip_top(vertices,triangles,limits):
    """Return world skin samples at the four edges of a rectangular seat."""
    x0,x1,y0,y1=limits
    xyz=vertices[triangles]
    lo=xyz.min(axis=1);hi=xyz.max(axis=1)
    hit=(hi[:,0]>=x0)&(hi[:,1]>=y0)&(lo[:,0]<=x1)&(lo[:,1]<=y1)
    hit &= ~((lo[:,0]>=x0)&(lo[:,1]>=y0)&(hi[:,0]<=x1)&(hi[:,1]<=y1))
    out=[]
    for tri in xyz[hit]:
        pts=list(tri)
        for axis,lim,sign in ((0,x0,1),(0,x1,-1),(1,y0,1),(1,y1,-1)):
            if not pts:break
            result=[]
            a=pts[-1];start=(a[axis]-lim)*sign
            for v in pts:
                end=(v[axis]-lim)*sign
                if (start<0)!=(end<0):
                    crossing=a+(v-a)*(start/(start-end))
                    crossing[axis]=lim
                    result.append(crossing)
                if end>=0:result.append(v)
                a=v;start=end
            pts=result
        out.extend(pts)
    return np.asarray(out).reshape(-1,3)

def seat_faces(skin,ids):
    faces=np.empty((len(skin.data.loop_triangles),3),np.int32)
    skin.data.loop_triangles.foreach_get('vertices',faces.ravel())
    return {k:faces[np.isin(faces,index).all(axis=1)] for k,index in ids.items() if k.startswith('seat.')}

def measure_regions(v,ids,seat,ground=0.,faces=None):
    out={}
    for key,index in ids.items():
        xyz=v[index]
        # Reference material point stays at the same index when a patch rolls.
        anchor=xyz[0].tolist()
        height=ground
        if key.startswith('seat.'):
            x0,x1,y0,y1=seat['bounds_m']
            height=seat['z_m']
            mask=(xyz[:,0]>=x0)&(xyz[:,0]<=x1)&(xyz[:,1]>=y0)&(xyz[:,1]<=y1)
            index=index[mask];xyz=xyz[mask]
            if faces is not None:
                # The front edge may cut across a triangle without a vertex
                # actually lying on the rim. Clip before finding the minimum.
                pts=clip_top(v,faces[key],seat['bounds_m'])
                if len(pts):
                    xyz=np.vstack([xyz,pts])
                    index=np.r_[index,-1-np.arange(len(pts))]
        gaps=xyz[:,2]-height
        near=gaps<=.012
        j=int(np.argmin(gaps)) if len(gaps) else None
        out[key]=dict(min_gap_m=None if j is None else float(gaps[j]),near_m=xyz[near].tolist(),
            near_vertex_ids=index[near].tolist(),count=len(index),point=anchor if j is not None else None,
            lowest_vertex=None if j is None or index[j]<0 else int(index[j]),
            lowest_world=None if j is None else xyz[j].tolist())
    return out

"""Evaluated surface and pose checks for grips, planted feet, rolls and slides."""
import json
import math
from collections import defaultdict

import bpy
from mathutils import Vector, Matrix, Quaternion
from mathutils.bvhtree import BVHTree

from . import easing_contacts
from .easing_bake import _events
from .workbench import at, obj, matrix, mm, errors, marks, require, frames, limits, MARKS, remember


def _ev(name):
    return obj(name).evaluated_get(bpy.context.evaluated_depsgraph_get())


def _surface(name):
    target = _ev(name)
    require(target.type=='MESH' and target.data.polygons,"目标必须是实际网格表面",target=name)
    return BVHTree.FromPolygons([target.matrix_world@v.co for v in target.data.vertices],
                                [tuple(p.vertices) for p in target.data.polygons])


def _sample(row):
    m = matrix(obj(row["object"]),row.get("bone"))
    t = matrix(obj(row["target"]))
    require(abs(t.determinant())>1e-12 and abs(m.determinant())>1e-12,"接触变换不可逆")
    inv=t.inverted()
    target=_surface(row["target"])
    values=[]
    for site in row['probes']:
        mesh=_ev(site['mesh'])
        require(mesh.type=='MESH',"接触测点必须来自网格")
        geo=mesh.data
        indices=site.get('patch', [site['vertex']])
        require(site['vertex'] in indices and len(indices) in (1,3)
                and len(set(indices))==len(indices) and all(type(i) is int and 0<=i<len(geo.vertices)
                    and any(i in tuple(p.vertices) for p in geo.polygons) for i in indices),
                "接触顶点越界、孤立或三点片区无效",site=site)
        point=mesh.matrix_world@geo.vertices[site['vertex']].co
        normal=None
        if len(indices)==3:
            a,b,c=[mesh.matrix_world@geo.vertices[i].co for i in indices]
            normal=(b-a).cross(c-a)
            require(normal.length>1e-14,"测点片区退化",site=site)
            normal=(t.to_3x3().transposed()@normal).normalized()
        near,n,face,d=target.find_nearest(point)
        require(near is not None and n.length>0,"找不到可用的目标面")
        signed=d*mm()*(1 if (point-near).dot(n)>=0 else -1)
        values.append(dict(local=inv@point,normal=normal,d=signed,shift=near-point,face=face))
    return m,t,values


def _points(row):
    objects={}
    for name in [row['object'],row['target'],*(p['mesh'] for p in row['probes'])]:
        ob=obj(name)
        objects[name]=ob
        if ob.type=='MESH' and ob.data.shape_keys:
            objects[name+':shapes']=ob.data.shape_keys
        for modifier in ob.modifiers:
            rig=getattr(modifier,"object",None)
            if rig:
                objects[rig.name]=rig
    a,b=row['start'],row['end']
    base=sorted(set(frames(a,b,4))|_events(objects,a,b))
    return sorted(set(base)|{x+(y-x)*f for x,y in zip(base,base[1:]) for f in (.25,.5,.75)})


def _infer(row,a,b):
    intervals=[]
    prev=None
    for f in range(math.ceil(a),math.floor(b)+1):
        at(f)
        _,t,v=_sample(row)
        pos=[p['local'] for p in v]
        close=max(abs(p['d']) for p in v)<=5
        slow=prev is not None and max((t.to_3x3()@(p-q)).length*mm() for p,q in zip(pos,prev))<=4
        if close and slow:
            if intervals and intervals[-1][1]==f-1:
                intervals[-1][1]=f
            else:
                intervals.append([f-1,f])
        prev=pos if close else None
    spans=[x for x in intervals if x[1]-x[0]>=2]
    require(len(spans)==1,"运动与表面证据不足或有多个接触区间，请指定起止帧",candidates=spans)
    return spans[0]


def resolve(req):
    saved=marks()
    rows=req.get("contacts",saved)
    require(rows,"没有标记，需指定测点与接触对象以推断接触区间")
    result=[]
    for r in rows:
        row=dict(r)
        require(row["intent"] in ("grip","plant","roll","slide"),"接触意图不明")
        require(len({(p['mesh'],p['vertex']) for p in row['probes']})>=2,"需至少两个不同的实际表面测点")
        if 'start' not in row or 'end' not in row:
            candidates=[s for s in saved if all(s.get(k)==row.get(k) for k in ('object','bone','target','intent'))
                        and ('id' not in row or s.get('id')==row['id'])]
            if not candidates:
                candidates=[s for s in easing_contacts.discover(bpy.context,[row['object']])
                            if s['object']==row['object'] and s['bone']==row.get('bone') and s['prop']==row['target']]
            require(len(candidates)<=1,"已有多个相符标记",candidates=candidates)
            if candidates:
                start,end=candidates[0]['start'],candidates[0]['end']
                row['origin']='markers'
            else:
                start,end=_infer(row,*limits(req))
                row['origin']='inferred'
            row.update(start=start,end=end)
        limits(row)
        result.append(row)
    return result


def _angle(n,m):
    return math.degrees(math.atan2(n.cross(m).length,n.dot(m)))


def audit(row,values=None):
    if values is None:values=_points(row)
    intent=row['intent']
    at(row["start"])
    initial,base,points=_sample(row)
    relative=base.inverted()@initial
    if 'position_mm' in row:
        relative.translation=Vector(row['position_mm'])/mm()
    if 'rotation_wxyz' in row:
        relative=Matrix.LocRotScale(relative.translation,Quaternion(row['rotation_wxyz']).normalized(),relative.to_scale())
    peaks={k:0.0 for k in ("pose_mm","pose_deg","slip_mm","gap_mm","penetration_mm","normal_deg")}
    worst={}
    failures=[]
    def peak(key,v,site=None):
        require(math.isfinite(v),"非有限接触误差")
        if v>peaks[key]:
            peaks[key]=v
            worst[key]=dict(frame=f,site=site)
        return v>(.5 if key.endswith('_deg') else 1.)
    for f in values:
        at(f)
        m,t,probes=_sample(row)
        expected=t@relative
        p,r=errors(m,expected)
        if intent=='roll':
            axis=Vector(row['axis'])
            require(axis.length>1e-8,"滚动轴无效")
            q0=relative.to_quaternion()
            q=(t.inverted()@m).to_quaternion()
            r=_angle(axis.normalized(),(q@q0.inverted())@axis.normalized())
        fail=peak('pose_deg',r)
        if intent in ('plant','grip'):
            fail |= peak('pose_mm',p)
        for i,(v,orig) in enumerate(zip(probes,points)):
            fail |= peak('gap_mm',max(0,v['d']),i)
            fail |= peak('penetration_mm',max(0,-v['d']),i)
            if intent!='slide':
                fail |= peak('slip_mm',(t.to_3x3()@(v['local']-orig['local'])).length*mm(),i)
            if v['normal'] is not None and intent!='roll':
                fail |= peak('normal_deg',_angle(v['normal'],orig['normal']),i)
        if fail:
            failures.append(f)
    return dict(**{k:v for k,v in row.items() if k not in ('passed','samples','peaks','worst','failed_frames')},
                passed=not failures,samples=len(values),peaks=peaks,worst=worst,failed_frames=failures)


def check(rows):
    reports=[audit(row) for row in rows]
    return dict(status='inspected',passed=all(r['passed'] for r in reports),contacts=reports,
                unit_scale=bpy.context.scene.unit_settings.scale_length,
                peak_mm=max(v for r in reports for k,v in r['peaks'].items() if k.endswith('_mm')),
                peak_deg=max(v for r in reports for k,v in r['peaks'].items() if k.endswith('_deg')))


def solve(req):
    rows=resolve(req)
    before=check(rows)
    if req['command']=='check':
        return before
    from .workbench_solve import correct
    previous=marks()
    changes,edited,info=correct(req,rows)
    after=check(edited)
    require(after['passed'],"接触修正未达绝对标准，拒绝保存",after=after)
    current=[r for r in previous if not any(all(x.get(k)==r.get(k) for k in ('object','bone','target','intent','start','end'))
                                               for x in rows)]
    bpy.context.scene[MARKS]=json.dumps(current+edited,ensure_ascii=False)
    version=remember(req,changes,previous)
    return dict(after,status='committed',before=before,version=version,**info)

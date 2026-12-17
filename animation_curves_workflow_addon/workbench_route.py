"""World-space rerouting, handles and surface-to-surface clearance."""
import json
import math
from collections import defaultdict

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import intersect_line_line

from .workbench import (require,obj,mm,matrix,errors,at,frames,limits,history,marks,remember,
                        MARKS,curves,native)
from .workbench_solve import _write,_body,_handle,_smooth,_continuity,_switches
from .workbench_contact import check,resolve
from .easing_bake import _events

ROUTES='_acw_routes_v1'


def recipes():
    return json.loads(bpy.context.scene.get(ROUTES,'{}'))


def _shape(name):
    item=obj(name).evaluated_get(bpy.context.evaluated_depsgraph_get())
    require(item.type=='MESH' and item.data.polygons,"需要实际求值的障碍或目标网格",object=name)
    mesh=item.data
    v=[item.matrix_world@p.co for p in mesh.vertices]
    faces=[tuple(p.vertices) for p in mesh.polygons]
    indices=[tuple(e.vertices) for e in mesh.edges]
    edges=[(v[i],v[j]) for i,j in indices]
    parent=list(range(len(v)))
    def root(i):
        while parent[i]!=i:
            parent[i]=parent[parent[i]]
            i=parent[i]
        return i
    for i,j in indices:parent[root(i)]=root(j)
    representatives=[v[i] for i in range(len(v)) if root(i)==i]
    closed=2*len(edges)==sum(map(len,faces))
    box=None
    if closed and len(v)==8 and len(edges)==12 and len(faces)==6 and len(representatives)==1:
        axes=[sorted(set(p[k] for p in v)) for k in range(3)]
        if all(len(axis)==2 for axis in axes) and len({tuple(p) for p in v})==8 and all(
                sum(x[k]!=y[k] for k in range(3))==1 for x,y in edges):box=axes
    return v,BVHTree.FromPolygons(v,faces),edges,closed,representatives,box


def _inside(tree,p):
    d=Vector((1,.30147,.75133)).normalized()
    count=0
    while count<2048:
        hit=tree.ray_cast(p,d)[0]
        if hit is None:return count%2
        count+=1
        p=hit+d*max(1e-6,hit.length*1e-6)
    raise ValueError("障碍网格闭合检查不确定")


def _distance(a,b):
    va,ta,ea,ca,ra,ba=a
    vb,tb,eb,cb,rb,bb=b
    if ba and bb:
        return math.hypot(*(max(0,x-v,u-y) for (x,y),(u,v) in zip(ba,bb)))
    if ta and ta.overlap(tb):return 0.
    if (cb and any(_inside(tb,p) for p in ra)) or (ca and any(_inside(ta,p) for p in rb)):return 0.
    best=min(tb.find_nearest(p)[3] for p in va)
    if ta:
        best=min(best,min(ta.find_nearest(p)[3] for p in vb))
        # A closest pair can lie in two edge interiors.
        for x,y in ea:
            xy=y-x
            for z,w in eb:
                if (x-z).length>best+xy.length+(z-w).length:continue
                line=intersect_line_line(x,y,z,w)
                if line:
                    p,q=line
                    if (p-x).dot(p-y)<=0 and (q-z).dot(q-w)<=0:
                        best=min(best,(p-q).length)
    return best


def _collision(req,rows):
    obstacles=req.get('obstacles',[])
    require(isinstance(obstacles,list),"障碍物应为对象名列表")
    item=obj(req['object'])
    meshes=req.get('meshes')
    if meshes is None:
        meshes=[item.name] if item.type=='MESH' else sorted({p['mesh'] for r in rows if _handle(req)==_handle(r) for p in r['probes']})
        if not meshes:
            meshes=[c.name for c in item.children if c.type=='MESH' and
                    (not req.get('bone') or c.parent_bone==req['bone'])]
        if req.get('bone'):
            for candidate in bpy.context.view_layer.objects:
                if candidate.type=='MESH' and any(m.type=='ARMATURE' and m.object==item and m.show_viewport
                                                   for m in candidate.modifiers):
                    meshes.append(candidate.name)
    require(not obstacles or meshes,"未找到实际测距网格，请指定 meshes",object=item.name)
    if item.type=='MESH' and item.name not in meshes:meshes=[item.name,*meshes]
    # Coupled grip sites participate over the whole shot, including approach
    # and withdrawal when they are no longer constrained to the prop.
    linked,_=_linked(req,rows)
    meshes=list(dict.fromkeys(meshes+[p['mesh'] for r in rows if r['intent']=='grip'
                                     and _handle(r) in linked for p in r['probes']]))
    require(not set(meshes).intersection(obstacles),"不能把自身当作障碍")
    for name in obstacles+meshes:
        require(obj(name).type=='MESH',"需要网格对象",object=name)
    return obstacles,meshes


def _measure(req,obstacles,meshes,direction,positions=None):
    bodies={n:_shape(n) for n in meshes}
    if positions is not None:positions.update({n:body[0] for n,body in bodies.items()})
    for obstacle in obstacles:
        other=_shape(obstacle)
        if positions is not None:positions[obstacle]=other[0]
        for name,body in bodies.items():
            gap=_distance(body,other)*mm()
            lift=(max(p.dot(direction) for p in other[0])-min(p.dot(direction) for p in body[0]))*mm()
            yield gap,lift,name,obstacle


def _direction(req):
    value=req.get('direction',[0,0,1])
    if isinstance(value,str):
        value=dict(left=(-1,0,0),right=(1,0,0),up=(0,0,1),down=(0,0,-1),front=(0,-1,0),back=(0,1,0))[value]
    v=Vector(value)
    require(len(v)==3 and math.isfinite(v.length) and v.length>1e-8,"绕行方向无效")
    return v.normalized()


def _knots(req,obstacles,meshes,direction,locks,samples,clearance):
    controls=req.get('controls')
    knots={t:Vector() for t in locks}
    low=None
    if controls is None:
        strength=native.finite(req.get('offset_mm',0 if obstacles else 100))
        risks=defaultdict(list)
        boundaries=sorted(locks)
        if obstacles:
            for t in samples:
                at(t)
                for gap,lift,name,other in _measure(req,obstacles,meshes,direction):
                    low=min(low,gap) if low is not None else gap
                    if gap<clearance+1.:
                        require(t not in locks or gap>=clearance,"锁帧与绕障净距冲突",frame=t,mm=gap)
                        if t in locks:continue
                        pair=next((x,y) for x,y in zip(boundaries,boundaries[1:]) if x<t<y)
                        risks[pair].append((t,lift+clearance+3.))
        for (l,r),hits in risks.items():
            first,last=hits[0][0],hits[-1][0]
            height=max(strength,max(z for _,z in hits))
            for t in {first,last}:
                knots[t]=direction*height
        if not risks:
            require(strength!=0,"原路线已满足净距，请指定偏移量或控制点",mm=low)
            l,r=max(zip(boundaries,boundaries[1:]),key=lambda pair:pair[1]-pair[0])
            knots[(l+r)*.5]=direction*strength
    else:
        for control in controls:
            t=curves.frame32(control['frame'])
            delta=Vector(control['offset_mm'])
            require(min(locks)<t<max(locks) and t not in knots and len(delta)==3 and math.isfinite(delta.length),
                    "控制柄与锁点重合、无效或越界",frame=t)
            knots[t]=delta
    require(any(v.length>1e-6 for v in knots.values()),"没有空间偏移")
    return dict(sorted(knots.items())),low


def _offset(knots,t):
    if t in knots:return knots[t]/mm()
    l=max(x for x in knots if x<t)
    r=min(x for x in knots if x>t)
    return knots[l].lerp(knots[r],_smooth((t-l)/(r-l)))/mm()


def _linked(req,rows):
    root=_handle(req)
    group={root}
    for _ in range(len(rows)):
        for r in rows:
            if r['intent']=='grip' and (_handle(r) in group or (r['target'],None) in group):
                group.update((_handle(r),(r['target'],None)))
    followers={_handle(r):native.finite(r.get('weight',.3))
               for x in req.get('followers',[]) for r in [dict(object=x) if isinstance(x,str) else x]}
    require(not set(followers).intersection(group),"握持项与联动控制器重复")
    def weight(h,t):
        if h in followers:return followers[h]
        if h==root or req.get('obstacles'):return 1.
        return max((_smooth(1-max(0,r['start']-t,t-r['end'])/max(.1,r.get('blend',5)))
                    for r in rows if r['intent']=='grip' and h in (_handle(r),(r['target'],None))),default=0.)
    return sorted(group|set(followers),key=str),weight


def _controls(req,knots,fixed,source,existing):
    result=[]
    for t,d in knots.items():
        if t in fixed:continue
        pos=source[t]
        if existing:
            handle=obj(next(x['object'] for x in existing if x['frame']==t))
        else:
            handle=bpy.data.objects.new("ACW · "+req['object'][:24]+f" · F{t:g}",None)
            handle.empty_display_type='SPHERE'
            handle.empty_display_size=35/mm()
            handle.hide_render=True
            handle.show_in_front=True
            handle.location=pos+d/mm()
            handle['_acw_owner']=req['object']
            bpy.context.scene.collection.objects.link(handle)
        result.append(dict(object=handle.name,frame=t,base=list(pos),offset_mm=list(d)))
    return result


def _compute(req,existing=None):
    a,b=limits(req)
    primary=_handle(req)
    previous=marks()
    rows=list(previous)
    for row in resolve(req) if req.get('contacts') else []:
        if row not in rows:rows.append(row)
    handles,weight=_linked(req,rows)
    actors={name:obj(name,True) for name,bone in handles}
    fixed={a,b,*(curves.frame32(t) for t in req.get('locks',[]))}
    require(min(fixed)==a and max(fixed)==b,"锁点越界")
    support=[]
    for row in rows:
        if _handle(row)==primary and row['intent'] in ('plant','roll','slide'):
            l,r=max(a,row['start']),min(b,row['end'])
            if l<=r:
                fixed.update((l,r))
                support.append((l,r))
    direction=_direction(req)
    obstacles,meshes=_collision(req,rows)
    clearance=native.finite(req.get('clearance_mm',10))
    require(clearance>=0,"净距不能为负")
    watch={**actors,**{n:obj(n) for n in meshes+obstacles}}
    for item in list(watch.values()):
        key=getattr(item.data,'shape_keys',None)
        if key:watch[key]=key
    events=_events(watch,a,b)
    samples=sorted(set(frames(a,b,4))|fixed|events)
    knots,low=_knots(req,obstacles,meshes,direction,fixed,samples,clearance)
    require(not any(l<t<r and v.length for t,v in knots.items() for l,r in support),"不能移动落脚支撑点")
    chosen=set(knots)
    for t in samples:
        if all(abs(t-x)>.011 for x in chosen):chosen.add(t)
    times=sorted(chosen)
    require(all(y-x>.01 for x,y in zip(times,times[1:])),"锁点或控制点太密")
    values=defaultdict(lambda:defaultdict(list))
    guards={}
    original={}
    originals={h:{} for h in handles}
    for t in sorted({a-1,b+1,*times,*range(math.ceil(a),math.floor(b)+1)}):
        at(t)
        old={h:matrix(actors[h[0]],h[1]) for h in handles}
        if t in fixed or not a<=t<=b:guards[t]=old
        if float(t).is_integer():
            for h in handles:originals[h][str(int(t))]=list(old[h].translation)
        if t not in chosen:continue
        original[t]=old[primary].translation.copy()
        step=_offset(knots,t)
        shifts={h:step*weight(h,t) for h in handles}
        for h in handles:
            name,bone=h
            body=_body(name,bone)
            inherited=Vector()
            parent=body.parent if bone else None
            while parent and (name,parent.name) not in shifts:parent=parent.parent
            if parent:inherited=shifts[(name,parent.name)]
            elif bone and (name,None) in shifts:inherited=shifts[(name,None)]
            else:
                p=actors[name].parent
                while p and (p.name,None) not in shifts:p=p.parent
                if p:inherited=shifts[(p.name,None)]
            basis=body.matrix_basis.copy()
            basis.translation+=basis.to_3x3()@old[h].to_3x3().inverted()@(shifts[h]-inherited)
            values[name][bone].append(basis)
    changes=[_write(actors[name],local,times,times) for name,local in values.items()]
    bpy.context.view_layer.update()
    locked=[]
    for t,old in guards.items():
        at(t)
        for (name,bone),ref in old.items():
            p,r=errors(matrix(actors[name],bone),ref)
            require(p<=.1 and r<=.02,"锁帧或段外姿势变化",frame=t,object=name,mm=p,deg=r)
            locked.append(dict(frame=t,object=name,bone=bone,mm=p,deg=r))
    for t in knots:
        at(t)
        diff=(matrix(actors[primary[0]],primary[1]).translation-original[t]-knots[t]/mm()).length*mm()
        require(diff<=.1,"无法到达指定控制点",frame=t,mm=diff)
    evidence=check(rows) if rows else None
    require(not evidence or evidence['passed'],"改道影响接触，候选已拦截",contacts=evidence)
    switches=[_continuity(n,f) for n,(g,h) in _switches(rows).items() for f in (h['start'],g['end'])]
    best=None
    minima={}
    probes=sorted(set(times)|events)
    checks=sorted(set(probes)|{x+(y-x)*u for x,y in zip(probes,probes[1:]) for u in (.25,.5,.75)})
    if obstacles:
        total=0
        def observe(t):
            nonlocal total,best
            total+=1
            require(total<=200000,"绕障采样超限，请缩短片段")
            at(t)
            positions={}
            distance=math.inf
            for gap,_,name,other in _measure(req,obstacles,meshes,direction,positions):
                hit=dict(frame=t,mm=gap,mesh=name,obstacle=other)
                if best is None or gap<best['mm']:best=hit
                if name not in minima or gap<minima[name]['mm']:minima[name]=hit
                distance=min(distance,gap)
                require(gap>0 and gap>=clearance,"实测网格净距不足",minimum=hit,clearance_mm=clearance)
            return t,positions,distance
        def refine(left,right,depth=0):
            t,x,d=left
            u,y,e=right
            require(all(len(x[n])==len(y[n]) for n in x),"障碍或测距网格拓扑变化")
            def travel(group):
                return max((p-q).length for n in group for p,q in zip(x[n],y[n]))*mm()
            # Refinement follows surface displacement, including angular motion
            # and deformation. A stationary object origin is insufficient.
            if travel(meshes)+travel(obstacles)<max(.01,.65*(min(d,e)-clearance)):return
            mid=curves.frame32((t+u)/2)
            if depth>=12 or not t<mid<u:
                require(min(d,e)-clearance>.001,"不能在当前帧精度下可靠验证净距",frame=t)
                return
            center=observe(mid)
            refine(left,center,depth+1)
            refine(center,right,depth+1)
        previous_sample=None
        for t in checks:
            current=observe(t)
            if previous_sample:refine(previous_sample,current)
            previous_sample=current
    scene=bpy.context.scene
    if rows!=previous:scene[MARKS]=json.dumps(rows,ensure_ascii=False)
    version=remember(req,changes,previous)
    controls=_controls(req,knots,fixed,original,existing)
    data=recipes()
    record=dict(request=req,version=version,handles=controls,bone=primary[1],original=originals[primary],
                paths=[dict(object=n,bone=b,original=originals[n,b]) for n,b in handles])
    data[primary[0]]=record
    scene[ROUTES]=json.dumps(data,ensure_ascii=False)
    return dict(status='committed',version=version,object=req['object'],handles=controls,recipe=req,
                min_distance_mm=best['mm'] if best else None,before_mm=low,minimum=best,
                meshes=meshes,mesh_minima=minima,clearance_samples=total if obstacles else 0,
                locks=locked,switches=switches,contact_check=evidence,objects=sorted(actors))


def edit(req):
    from .workbench_layers import restore
    entry=recipes().get(req['object'])
    if req['command']=='route':
        require(not entry,"已有配方，请用 recompute 或恢复旧段")
        return _compute(req)
    require(entry,"没有对应的空间配方")
    controls=[]
    for row in entry['handles']:
        handle=obj(row['object'])
        require(handle.get('_acw_owner')==req['object'] and not handle.animation_data and not handle.constraints,
                "控制柄绑定已改变")
        controls.append(dict(frame=row['frame'],offset_mm=list((handle.matrix_world.translation-Vector(row['base']))*mm())))
    restore(dict(command='restore',object=req['object'],version=entry['version']),recompute=True)
    return _compute(dict(entry['request'],controls=controls),entry['handles'])

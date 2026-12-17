"""Linked time remapping and world-space contact correction for native controllers."""
import math
from collections import defaultdict

import bpy
from mathutils import Matrix, Vector

from .workbench import (at,obj,matrix,mm,frames,limits,require,errors,snapshot,revision,
                        bind,fork,curve,splice,linear,_bag,curves)
from .workbench_contact import _sample
from .easing_bake import _events
from .production_drivers import require_undriven


def _smooth(t):
    u=max(0.,min(1.,t))
    return u*u*(3-2*u)


def _time_map(req,a,b):
    knots={a:a,b:b,**{t:t for t in req.get("locks",[])}}
    for x,y in req.get("timing",[]):
        require(a<=x<=b and a<=y<=b and (x not in knots or knots[x]==y),"重排与首尾、重拍或既有映射冲突")
        knots[x]=y
    xy=sorted(knots.items())
    curves.ordered([y for x,y in xy])
    require(xy[0]==(a,a) and xy[-1]==(b,b),"重拍越出镜头")
    slopes=[(v-y)/(u-x) for (x,y),(u,v) in zip(xy,xy[1:])]
    tangents=[slopes[0]]+[2*x*y/(x+y) for x,y in zip(slopes,slopes[1:])]+[slopes[-1]]
    def forward(t):
        if t in knots:
            return knots[t]
        for i,((x,y),(u,v)) in enumerate(zip(xy,xy[1:])):
            if x<t<u:
                f=(t-x)/(u-x)
                return y+(v-y)*_smooth(f)+(u-x)*f*(1-f)*((1-f)*tangents[i]-f*tangents[i+1])
        raise ValueError("接触越出镜头")
    def inverse(t):
        for x,y in xy:
            if y==t:
                return x
        l,r=a,b
        for _ in range(40):
            mid=(l+r)/2
            if forward(mid)<t:l=mid
            else:r=mid
        return (l+r)/2
    return forward,inverse,xy


def _handle(r):
    return r["object"],r.get("bone")


def _body(name,bone):
    item=obj(name)
    return item.pose.bones[bone] if bone else item


def _patch(times,values):
    # Continuous first derivative through each ownership switch.
    out=[linear(t,v) for t,v in zip(times,values)]
    for i,k in enumerate(out):
        l,r=max(i-1,0),min(i+1,len(out)-1)
        m=(values[r]-values[l])/(times[r]-times[l])
        k["interpolation"]="BEZIER"
        for j,side in [(l,"left"),(r,"right")]:
            dx=(times[j]-times[i])/3
            k["handle_"+side]=[times[i]+dx,values[i]+m*dx]
    return out


def _write(item,local,times,source_times):
    ad=item.animation_data_create()
    require(not ad.nla_tracks and not ad.drivers and not item.constraints and
            ad.action_blend_type=='REPLACE' and ad.action_influence==1,
            "联动修正需要可直接写入的活动控制器，复杂叠层请先烘焙独立副本",object=item.name)
    before=snapshot(ad)
    static=[]
    pose=dict(location=list(item.location),rotation_euler=list(item.rotation_euler),
              rotation_quaternion=list(item.rotation_quaternion),scale=list(item.scale))
    if before:
        action=fork(ad,"接触修正")
        slot=before["slot"]
        _,bag=_bag(action,slot)
    else:
        action=bpy.data.actions.new(item.name+" · 接触修正")
        sl=action.slots.new('OBJECT',item.name)
        slot=sl.identifier
        bag=action.layers.new("接触").strips.new(type="KEYFRAME").channelbag(sl,ensure=True)
    rows={}
    for bone,values in local.items():
        body=_body(item.name,bone)
        require(not body.constraints and body.rotation_mode!='AXIS_ANGLE' and
                not any(body.lock_location) and not any(body.lock_rotation),
                "不能写入有约束、锁定或轴角的控制器",object=item.name,bone=bone)
        last=None
        for frame,v in zip(source_times,values):
            p,q,scale=v.decompose()
            # Preserve the original quaternion hemisphere and Euler winding,
            # including multi-turn animation at the entry and exit of the cut.
            prop='rotation_quaternion' if body.rotation_mode=='QUATERNION' else 'rotation_euler'
            path=body.path_from_id(prop) if bone else prop
            native_rot=getattr(body,prop).copy()
            for i in range(len(native_rot)):
                fc=bag.fcurves.find(path,index=i)
                if fc:native_rot[i]=fc.evaluate(frame)
            if body.rotation_mode=='QUATERNION':
                if last is None:last=native_rot
                if last is not None and last.dot(q)<0:q.negate()
                rot,prop=q,"rotation_quaternion"
            else:
                rot=q.to_euler(body.rotation_mode,native_rot)
                prop='rotation_euler'
            last=rot
            for path,seq in (('location',p),(prop,rot)):
                for i,x in enumerate(seq):
                    address=(body.path_from_id(path) if bone else path,i)
                    rows.setdefault(address,[]).append(x)
    for fc in bag.fcurves:
        key=fc.data_path,fc.array_index
        if key not in rows and any(abs(x-y)>1e-5 for x,y in zip(times,source_times)):
            require(not fc.data_path.startswith('["') and all(k.interpolation!='CONSTANT' for k in fc.keyframe_points),
                    "含离散或自定义属性的整段改时需要单独指定",path=fc.data_path)
            rows[key]=[fc.evaluate(t) for t in source_times]
    require_undriven(item,rows)
    for address,values in rows.items():
        path,index=address
        if bag.fcurves.find(path,index=index):
            fc=curve(bag,address)
        else:
            static.append(dict(path=path,index=index,value=item.path_resolve(path)[index]))
            fc=bag.fcurves.new(path,index=index)
        patch=_patch(times,values)
        # Avoid modifying time outside the shot when the source has a short channel.
        splice(fc,times[0],times[-1],patch)
    bind(ad,action,slot)
    item.update_tag()
    return revision(item,before,ad,rows,times[0],times[-1],pose=pose,static=static)


def _switches(rows):
    groups=defaultdict(dict)
    for r in rows:
        if r['intent']=='grip' and r.get('role'):
            roles=groups[r['target']]
            require(r['role'] in ('giver','receiver') and r['role'] not in roles,
                    "同一道具的主导者不唯一")
            roles[r['role']]=r
    pairs={}
    for target,roles in groups.items():
        if len(roles)<2:
            continue
        g,h=roles['giver'],roles['receiver']
        require(g['start']<h['start']<g['end']<h['end'],"共握区间或先后关系不明确")
        pairs[target]=(g,h)
    return pairs


def _continuity(target,t):
    # Extrapolate one-sided positions and velocities to the same boundary.
    h=1/64
    values=[]
    for i in (-2,-1,0,1,2):
        at(t+h*i)
        values.append(matrix(obj(target)).translation)
    a,b,c,d,e=values
    jump=(2*b-a-2*d+e).length*mm()
    velocity=((3*c-4*b+a)-(-3*c+4*d-e)).length*mm()/(2*h)
    require(jump<=1 and velocity<=1,"主导切换处位置或速度不连续",frame=t,mm=jump,mm_per_frame=velocity)
    return dict(target=target,frame=t,jump_mm=jump,velocity_jump_mm_per_frame=velocity)


def correct(req,source):
    a,b=limits(req)
    forward,inverse,knots=_time_map(req,a,b)
    rows=[dict(r,start=curves.frame32(forward(r['start'])),end=curves.frame32(forward(r['end']))) for r in source]
    pairs=_switches(rows)
    body=[dict(object=x) if isinstance(x,str) else x for x in req.get("followers",[])]
    handles={_handle(r) for r in rows+body}
    handles.update((r['target'],None) for r in rows if r['intent']=='grip')
    actors={name:obj(name,True) for name,bone in handles}
    fixed={a,b,*req.get("locks",[])}
    required={*fixed,*(t for r in rows for t in (r["start"],r["end"])),*(y for x,y in knots)}
    events=_events(actors,a,b)
    for t in sorted(events):
        y=curves.frame32(forward(t))
        if all(abs(y-x)>.011 for x in required):
            required.add(y)
    times=sorted(required | {t for t in frames(a,b,4) if all(abs(t-x)>.015 for x in required)})
    require(all(y-x>.01 for x,y in zip(times,times[1:])),"映射后关键帧过密，不能无损保存")
    source_times=[inverse(t) for t in times]
    anchors={}
    pivots={}
    for r,s in zip(rows,source):
        interior=sorted(t for t in fixed if s['start']<=t<=s['end'])
        anchor_time=interior[0] if interior and r['intent'] in ('plant','grip') else s['start']
        at(anchor_time)
        hand,prop,probes=_sample(s)
        adjusted=hand.copy()
        adjusted.translation+=sum((v['shift'] for v in probes),Vector())/len(probes)
        anchor=prop.inverted()@adjusted
        if 'position_mm' in r:anchor.translation=Vector(r['position_mm'])/mm()
        if 'rotation_wxyz' in r:
            from mathutils import Quaternion
            anchor=Matrix.LocRotScale(anchor.translation,Quaternion(r['rotation_wxyz']).normalized(),anchor.to_scale())
        anchors[id(r)]=anchor
        if r['intent']=='roll':
            prev=next((x for x in rows if _handle(x)==_handle(r) and x['target']==r['target']
                       and x['intent']=='plant' and x['end']==r['start']),None)
            require(prev is None or id(prev) in anchors,"请按动作先后顺序列出踩实与滚脚")
            corrected=anchors[id(prev)] if prev else anchor
            pivots[id(r)]=[corrected@(hand.inverted()@(prop@v['local'])) for v in probes]
    values=defaultdict(lambda:defaultdict(list))
    protected={}
    def weight(r,t):
        distance=max(0.,r["start"]-t,t-r["end"])
        if not distance:return 1.
        bound=(r['start']-max(x for x in fixed if x<r['start']) if t<r['start'] else
               min(x for x in fixed if x>r['end'])-r['end'])
        length=min(float(r.get('blend',3)),bound)
        return _smooth(1-distance/max(length,1e-6))
    outside_times={a-1,b+1}
    for item in actors.values():
        ad=item.animation_data
        if ad and ad.action:
            _,bag=_bag(ad.action,ad.action_slot.identifier)
            for fc in bag.fcurves:
                for key in fc.keyframe_points:
                    x=key.co.x
                    if x<a or x>b:
                        edge=a if x<a else b
                        outside_times.update([x,edge+(x-edge)*.25,(x+edge)/2,edge+(x-edge)*.75])
    for t in sorted(outside_times):
        at(t)
        protected[t]={h:matrix(actors[h[0]],h[1]) for h in handles}
    carriers={o.parent for o in actors.values() if o.parent and (o.parent.name,None) not in handles}
    for t,src in zip(times,source_times):
        at(t)
        carry={p:matrix(p) for p in carriers}
        at(src)
        old={h:matrix(actors[h[0]],h[1]) for h in handles}
        if t in fixed:protected[t]=old
        dest={h:m.copy() for h,m in old.items()}
        for target,(g,h) in pairs.items():
            # In the shared interval the prop has authority. Ease the driving
            # hand into that exact route before release, then invert ownership.
            driver=g if t<h['start'] else h if t>g['end'] else None
            if driver:
                edge=h['start'] if driver==g else g['end']
                mix=_smooth(abs(edge-t)/max(.1,driver.get('switch_blend',3)))*weight(driver,t)
                driven=old[_handle(driver)]@anchors[id(driver)].inverted()
                key=target,None
                dest[key]=old[key].lerp(driven,mix)
        strongest={}
        for r in rows:
            h=_handle(r)
            w=weight(r,t)
            if w==0 or w<strongest.get(h,0):continue
            strongest[h]=w
            target=dest.get((r["target"],None))
            if target is None:target=matrix(obj(r["target"]))
            desired=target@anchors[id(r)]
            if r['intent'] in ('roll','slide'):
                desired=old[h].copy()
                _,_,probes=_sample(r)
                desired.translation+=sum((v['shift'] for v in probes),Vector())/len(probes)
                if r['intent']=='roll':
                    desired.translation=old[h].translation+sum((target.to_3x3()@(u-v['local'])
                        for u,v in zip(pivots[id(r)],probes)),Vector())/len(probes)
            dest[h]=old[h].lerp(desired,w)
        for follow in body:
            h=_handle(follow)
            sources=[_handle(r) for r in rows if r['object']==follow.get('driver',r['object'])]
            require(sources,"没有相符的联动控制器")
            delta=sum((dest[k].translation-old[k].translation for k in set(sources)),Vector())/len(set(sources))
            dest[h].translation+=float(follow.get("weight",.25))*delta
        for h,world in dest.items():
            name,bone=h
            body_item=_body(name,bone)
            # Use the evaluated controller's current basis, cancelling parent
            # and rest matrices. If a controlled parent moves, compensate it.
            parent_key=None
            if bone:
                ancestor=body_item.parent
                while ancestor and (name,ancestor.name) not in dest:
                    ancestor=ancestor.parent
                parent_key=(name,ancestor.name if ancestor else None)
            reference=old[h]
            if parent_key in dest:
                reference=dest[parent_key]@old[parent_key].inverted()@reference
            else:
                parent=actors[name].parent
                if parent:
                    after=dest.get((parent.name,None),carry.get(parent))
                    reference=after@matrix(parent).inverted()@reference
            values[name][bone].append(body_item.matrix_basis@reference.inverted()@world)
    changes=[_write(actors[n],local,times,source_times) for n,local in values.items()]
    bpy.context.view_layer.update()
    guard=[]
    for t,old in protected.items():
        at(t)
        for (name,bone),m in old.items():
            p,r=errors(matrix(actors[name],bone),m)
            require(p<=.1 and r<=.02,"接触与锁定姿势冲突" if t in fixed else "选段外姿态发生变化",frame=t,object=name,bone=bone,mm=p,deg=r)
            guard.append(dict(frame=t,object=name,bone=bone,mm=p,deg=r))
    switches=[_continuity(name,f) for name,(g,h) in pairs.items() for f in [h["start"],g["end"]]]
    return changes,rows,dict(timing=knots,locks=guard,switches=switches,
                            authority=[dict(target=k,giver=g['object'],receiver=h['object'],
                                            shared=[h['start'],g['end']]) for k,(g,h) in pairs.items()])

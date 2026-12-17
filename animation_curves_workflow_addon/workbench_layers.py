"""Edit the named native NLA clip in scene time without altering other users."""
import json
import math
import struct

import bpy

from . import production_layers as layers
from .production_drivers import require_undriven
from .workbench import (obj, at, matrix, errors, frames, limits, require, binding, bind, fork, curve,
                        write, splice, history, marks, remember, snapshot, revision, MARKS, curves,
                        _all_slots, _bag, linear)


def layout(s):
    return dict(name=s.name, **binding(s), **layers._clip_timing(s), reverse=s.use_reverse,
                time=s.use_animated_time, influence=s.use_animated_influence, blend=s.blend_type,
                extrapolation=s.extrapolation, mute=s.mute, sync=s.use_sync_length,
                blend_in=s.blend_in, blend_out=s.blend_out, auto=s.use_auto_blend,
                controls={f.data_path:dict(keys=curves.read(f), extrapolation=f.extrapolation,
                                           mute=f.mute, lock=f.lock, smoothing=f.auto_smoothing)
                          for f in s.fcurves})


def _prev(t):
    if t == 0:
        return -1.401298464324817e-45
    return struct.unpack('f', struct.pack('I', struct.unpack('I',struct.pack('f',t))[0]+(-1 if t>0 else 1)))[0]


def _monotonic(a,b,c,d):
    """A cubic Bézier is monotone iff its quadratic derivative never changes sign."""
    v0,v1,v2=b-a,c-b,d-c
    low=min(v0,v2)
    quadratic=v0-2*v1+v2
    if quadratic>0:
        u=(v0-v1)/quadratic
        if 0<u<1:
            low=min(low,(1-u)**2*v0+2*u*(1-u)*v1+u*u*v2)
    return d>a and low>=0


def _map(s, req, a, b):
    cycle = req.get('cycle',1)
    require(type(cycle) is int and cycle>=1, "循环编号从 1 开始")
    if not s:
        require(cycle==1, "活动动作不能指定重复")
        return lambda t:t, []
    require(s.frame_start <= a < b <= s.frame_end and not s.modifiers
            and not any(f.modifiers or f.sampled_points for f in s.fcurves),
            "选段越出条带或条带带有无法隔离的修改器")
    if s.use_animated_time:
        f = next((c for c in s.fcurves if c.data_path=='strip_time'), None)
        require(cycle==1 and s.repeat==1 and not s.use_animated_time_cyclic and f and not f.mute,
                "不能唯一定位循环的动画时间")
        # Require a monotonic mapping over the entire strip, not just the edit.
        keys = list(f.keyframe_points)
        sign = 1 if f.evaluate(b)>f.evaluate(a) else -1
        require(keys and keys[0].co.x <= s.frame_start and keys[-1].co.x >= s.frame_end,
                "条带时间曲线必须覆盖整个选段所在条带")
        for x,y in zip(keys,keys[1:]):
            require(x.interpolation in ('LINEAR','BEZIER') and (y.co.y-x.co.y)*sign>0 and
                    (x.interpolation=='LINEAR' or (_monotonic(x.co.x,x.handle_right.x,y.handle_left.x,y.co.x)
                     and _monotonic(x.co.y*sign,x.handle_right.y*sign,y.handle_left.y*sign,y.co.y*sign))),
                    "条带时间存在停顿或回绕，无法安全隔离")
        return f.evaluate, []
    period=(s.action_frame_end-s.action_frame_start)*s.scale
    n = round(s.repeat)
    require(period>0 and cycle<=math.ceil(s.repeat) and abs(s.frame_end-s.frame_start-period*s.repeat)<.001,
            "条带长度与循环或缩放不一致")
    left=curves.frame32(s.frame_start+period*(cycle-1))
    right=curves.frame32(min(s.frame_end,left+period))
    require(left<=a<b<=right, "指定选段不在单次循环内", cycle=cycle, bounds=[left,right])
    pieces=[]
    if s.repeat>1:
        require(n==s.repeat and not s.blend_in and not s.blend_out, "非整次重复或淡变无法安全拆分")
        for i,j in [(0,cycle-1),(cycle-1,cycle),(cycle,n)]:
            if i==j:
                continue
            start=curves.frame32(s.frame_start+period*i)
            # Adjacent NLA strips include their right endpoint. Native repeats instead
            # start the next cycle there. Use the preceding representable scene frame.
            end=s.frame_end if j==n else _prev(curves.frame32(s.frame_start+period*j))
            pieces.append((start,end,j-i,i==cycle-1))
    def local(t):
        value=(t-left)/s.scale
        return curves.frame32(s.action_frame_end-value if s.use_reverse else s.action_frame_start+value)
    return local, pieces


def _timing(s, spec, start, end, repeat):
    s.use_sync_length=False
    s.action_frame_end=spec['action_frame_end']
    s.action_frame_start=spec['action_frame_start']
    s.action_frame_end=spec['action_frame_end']
    s.scale=spec['scale']
    s.repeat=repeat
    s.frame_start_raw=start
    s.frame_end_raw=end
    s.use_reverse=spec['reverse']
    s.blend_type=spec['blend']
    s.extrapolation=spec['extrapolation']
    s.use_sync_length=spec['sync']
    s.use_auto_blend=spec['auto']
    require(s.frame_start==start and s.frame_end==end and s.scale==spec['scale'] and s.repeat==repeat,
            "Blender 改变了拆分条带的时间")


def _split(track, owner, pieces, candidate):
    spec=layout(owner)
    source=owner.action
    result=[]
    target=None
    for i,(start,end,n,selected) in enumerate(pieces):
        action=candidate if selected else source
        if not i:
            s=owner
        else:
            # Creation needs a free integer insertion point. Set the exact native
            # floating endpoints only after slot, action and scale have been set.
            s=track.strips.new(spec['name']+" · "+str(i+1),math.ceil(start),action)
            s.use_animated_influence=spec['influence']
            for path,control in spec['controls'].items():
                fc=next((f for f in s.fcurves if f.data_path==path),None)
                require(fc is not None, "无法复制条带控制曲线", path=path)
                fc.auto_smoothing=control['smoothing']
                fc.extrapolation=control['extrapolation']
                fc.mute,fc.lock=control['mute'],control['lock']
                write(fc,control['keys'])
        bind(s,action,spec['slot'])
        _timing(s,spec,start,end,n)
        result.append(s)
        if selected:
            target=s
    return target,result


def _rejoin(track, parts, spec):
    for s in reversed(parts[1:]):
        track.strips.remove(s)
    s=parts[0]
    bind(s,bpy.data.actions[spec['action']],spec['slot'])
    _timing(s,spec,spec['frame_start'],spec['frame_end'],spec['repeat'])
    return s


def _managed(item,track,owner):
    if track and layers._STATE in item:
        state=layers._state(item)
        if track.name==state['base']:
            state['base_binding']=binding(owner)
        elif track.name in state['layers']:
            state['layers'][track.name]=owner.action.name
        else:
            require(False,"不能修改参考层")
        item[layers._STATE]=json.dumps(state,sort_keys=True)
        layers._inventory(item,state)


def _target(item,req):
    ad=item.animation_data
    require(ad,"未找到动画")
    if not ('track' in req or 'strip' in req):
        return None,ad
    track=ad.nla_tracks.get(req['track'])
    require(track and not track.lock and not track.mute and ad.use_nla and
            not any(t.is_solo and t!=track for t in ad.nla_tracks),"轨道锁定、静音或不存在")
    s=track.strips.get(req['strip'])
    require(s and not s.mute and s.type=='CLIP',"目标条带不存在、静音或不是动作条带")
    if layers._STATE in item:
        state=layers._state(item)
        layers._inventory(item,state)
        require(track.name not in state['references'] and s.repeat==1,"不能拆分受管层或修改参考层")
    return track,s


def _observe(item, times, bones):
    snapshots={}
    for t in sorted(times):
        at(t)
        snapshots[t]=[matrix(item,bone) for bone in bones]
    return snapshots


def ease(req):
    item=obj(req['object'],True)
    track,owner=_target(item,req)
    require(binding(owner) and all(req.get(k,v)==v for k,v in binding(owner).items()),
            "动作或槽绑定已变更", actual=binding(owner))
    a,b=limits(req)
    local,pieces=_map(owner if track else None,req,a,b)
    lo,hi=sorted((local(a),local(b)))
    locks=curves.ordered(sorted(set(req.get("locks",[]))))
    require(all(a<=t<=b for t in locks),"锁帧必须在选段内")
    options=dict(req, locks=[local(t) for t in locks], mode=req.get('mode','path'))
    if local(a)>local(b):
        options['options']=dict(req.get('options',{}), reverse=not req.get('options',{}).get('reverse',False))
    require(options['mode'] in ('handles','path','dense','rebuild'),"不支持这种选段模式")
    adjust=req['command']=='adjust'
    prepared=None if adjust else curves.prepare(options)
    addresses=[(c['path'],c['index']) for c in req['channels']]
    require(addresses and len(set(addresses))==len(addresses),"需要非重复通道")
    require_undriven(item,addresses)
    before=snapshot(owner)
    spec=layout(owner) if track else None
    action=fork(owner,"选段缓动")
    _,bag=_bag(action,before['slot'])
    bones={None}
    counts=[]
    _,source=_bag(owner.action,before['slot'])
    for n,address in enumerate(addresses):
        path,index=address
        layers._channel_value(item,path,index)
        if path.startswith('pose.bones['):
            bones.add(item.path_resolve(path.rpartition('.')[0]).name)
        fc=curve(bag,address)
        def align(t):
            nearest=min((k.co.x for k in fc.keyframe_points),key=lambda x:abs(x-t))
            # Single precision time warps can round a knot by several ULP.
            # Never let FCurve.update silently merge a boundary into its neighbor.
            delta=abs(nearest-t)
            if delta<=max(abs(t-_prev(t))*4,1e-6):
                return nearest
            require(delta>.01,"选段或锁点与原键过近，不能无损插入",time=t,key=nearest)
            return t
        aligned=dict(options,locks=[align(t) for t in options['locks']])
        if adjust:
            from .workbench_adjust import plan
            planned=plan(fc,req,req['channels'][n],n,local,align(lo),align(hi),aligned['locks'],source)
            counts.append(dict(path=path,index=index,before=len(fc.keyframe_points),after=len(planned)))
        else:
            planned,_=curves.plan(fc,curves.read(fc),[(align(lo),align(hi))],aligned,prepared)
        write(fc,planned)
    hashes=_all_slots(action)
    require(all(hashes[k]==v for k,v in before['hashes'].items() if k!=before['slot']),"相邻动作槽变化")
    times=set(frames(spec["frame_start"] if track else a-1,spec["frame_end"] if track else b+1,8))
    times.update([a,b,*locks])
    if track:
        times.update([spec['frame_start']-1,spec['frame_end']+1])
        for x,y,*rest in pieces:
            times.update([x,y])
    preserve=adjust and req['tool']=='simplify_bake'
    if preserve:
        from .easing_bake import _events
        events=sorted({a,b}|_events({item.name:item},a,b))
        times.update(x+(y-x)*i/8 for x,y in zip(events,events[1:]) for i in range(9))
    snapshot_a=_observe(item,times,bones)
    if pieces:
        owner,parts=_split(track,owner,pieces,action)
    else:
        bind(owner,action,before['slot'])
        parts=[owner] if track else []
    _managed(item,track,owner)
    item.update_tag()
    bpy.context.view_layer.update()
    snapshot_b=_observe(item,times,bones)
    peak=angle=changed=0.
    for t in times:
        for old,new in zip(snapshot_a[t],snapshot_b[t]):
            p,r=errors(old,new)
            if preserve or t<=a or t>=b or t in locks:
                peak=max(peak,p)
                angle=max(angle,r)
                require(p<=.1 and r<=.02,"段外、循环边界或锁帧发生变化", frame=t,mm=p,deg=r)
            else:
                changed=max(changed,p,r)
    require(_all_slots(bpy.data.actions[before['action']])==before['hashes'],"源动作被改动")
    require(hashes!=before['hashes'],"没有可应用的曲线变化")
    from .workbench_contact import check,resolve
    from . import easing_contacts
    protected=list(marks())
    for r in req.get('contacts',[]):
        if r not in protected:
            protected.append(r)
    for legacy in easing_contacts.discover(bpy.context,[item.name]):
        require(any(r['object']==legacy['object'] and r.get('bone')==legacy['bone'] and
                    r['target']==legacy['prop'] and r.get('start')==legacy['start'] and
                    r.get('end')==legacy['end'] for r in protected),
                "旧握持标记缺少实际表面测点，需先补充接触记录",marker=legacy)
    evidence=check(resolve(dict(req,contacts=protected))) if protected else None
    require(not evidence or evidence['passed'],"选段影响接触，请先用 contact 联动修正",contacts=evidence)
    change=revision(item,before,owner,addresses,lo,hi,track=track.name if track else None,
                    original=spec,parts=[layout(s) for s in parts],strip=owner.name if track else None)
    version=remember(req,[change],marks())
    return dict(status="committed", object=item.name, version=version, **binding(owner),
                track=change['track'],strip=change['strip'],parts=change['parts'],cycle=req.get('cycle',1),
                local=[local(a),local(b)],locks=locks,peak_mm=peak,peak_deg=angle,
                samples=len(times), changed_motion=changed>0, contact_check=evidence,
                tool=req.get('tool'),channels=counts)

def _segment(fc,a,b):
    states=curves.read(fc)
    # Compare only information affecting this interval, including both cut handles.
    for t in (a,b):
        if states and states[0]['co'][0]<t<states[-1]['co'][0]:
            curves._boundary(states,t)
    keys=[]
    for k in states:
        t=k['co'][0]
        if a<=t<=b:
            keys.append([k['co'],k['handle_left'] if t>a else None,
                         k['handle_right'] if t<b else None,k['interpolation'] if t<b else None])
    return [fc.mute,fc.lock,fc.extrapolation,keys,[fc.evaluate(t) for t in frames(a,b,4)]]


def _without_selection(row):
    return {k:(_without_selection(v) if isinstance(v,dict) else
               [_without_selection(x) if isinstance(x,dict) else x for x in v] if isinstance(v,list) else v)
            for k,v in row.items() if not k.startswith('select_')}


def restore(req,recompute=False):
    versions=[v for v in history() if any(c['object']==req['object'] for c in v['changes'])
              and req.get('version','latest') in ('latest',v['id'])]
    require(versions,"找不到指定对象的版本")
    v=versions[-1]
    a,b=limits(dict(start=req.get('start',v['start']),end=req.get('end',v['end'])))
    require(v['start']<=a<b<=v['end'],"恢复范围越出记录")
    full=a==v['start'] and b==v['end']
    conflicts=[]
    plans=[]
    if marks()!=v['marks_after'] and v['marks_before']!=v['marks_after']:
        conflicts.append(dict(reason="接触标记已变化",expected=v['marks_after'],actual=marks()))
    require(full or v['marks_before']==v['marks_after'],"带接触的联动选段须作为整体恢复")
    for c in v['changes']:
        item=obj(c['object'],True)
        ad=item.animation_data
        require(ad,"动画绑定被移除",object=item.name)
        track=None
        owner=ad
        parts=[]
        if c.get('track'):
            track,owner=_target(item,c)
            parts=[track.strips.get(x['name']) for x in c['parts']]
            current=[layout(s) if s else {} for s in parts]
            if _without_selection({'p':current})!=_without_selection({'p':c['parts']}):
                conflicts.append(dict(object=item.name,reason="条带参数已变更",expected=c['parts'],actual=current))
                continue
        before,after=c['before'],c['after']
        if binding(owner)!={k:after[k] for k in ('action','slot')}:
            conflicts.append(dict(object=item.name,reason="动作绑定已变化",expected=after,actual=binding(owner)))
            continue
        source=bpy.data.actions.get(before['action']) if before else None
        if before and (not source or _all_slots(source)!=before['hashes']):
            conflicts.append(dict(object=item.name,reason="历史源动作被修改或删除",expected=before))
            continue
        same=_all_slots(owner.action)==after['hashes']
        if same and full:
            plans.append((item,track,owner,parts,c,source,True))
            continue
        baseline=bpy.data.actions.get(c['baseline'])
        require(baseline and _all_slots(baseline)==after['hashes'], "版本快照缺失或被修改")
        if track:
            local,_=_map(owner,{},a,min(b,owner.frame_end))
            l,r=sorted((local(a),local(b))) if not full else c['local']
        else:
            l,r=a,b
        _,base=_bag(baseline,after['slot'])
        _,bag=_bag(owner.action,after['slot'])
        for address in c['addresses']:
            expected=_segment(curve(base,address),l,r)
            actual=_segment(curve(bag,address),l,r)
            if expected!=actual:
                conflicts.append(dict(object=item.name,channel=address,interval=[l,r],expected=expected[:4],
                                      actual=actual[:4],peak_delta=max(abs(x-y) for x,y in zip(expected[-1],actual[-1]))))
        if not conflicts:
            dest=fork(owner,"局部恢复")
            _,db=_bag(dest,after['slot'])
            sb=_bag(source,before['slot'])[1] if source else None
            for address in c['addresses']:
                fc=curve(db,address)
                static=next((row for row in c.get('static',[]) if [row['path'],row['index']]==list(address)),None)
                if static is not None:
                    patch=[linear(t,static['value']) for t in (l,r)]
                else:
                    require(sb,"静态历史缺少原始分量")
                    old=curve(sb,address)
                    states=curves.read(old)
                    for t in (l,r):
                        curves._boundary(states,t)
                    patch=[k for k in states if l<=k['co'][0]<=r]
                require(all(abs(fc.evaluate(k['co'][0])-k['co'][1])<1e-5 for k in (patch[0],patch[-1])),
                        "切口值不一致，局部恢复将影响段外，请按完整子段恢复")
                for k in patch:
                    k.update(handle_left_type='FREE',handle_right_type='FREE')
                splice(fc,l,r,patch)
            plans.append((item,track,owner,parts,c,dest,False))
    require(not conflicts,"同段存在手调或版本差异，保留当前工程",differences=conflicts)
    for item,track,owner,parts,c,dest,original in plans:
        if original and len(parts)>1:
            owner=_rejoin(track,parts,c['original'])
        elif dest:
            bind(owner,dest,(c['before'] or c['after'])['slot'])
        else:
            owner.action=None
            for prop,value in c.get('pose',{}).items():
                setattr(item,prop,value)
        if original:
            for state in c.get('static',[]):
                item.path_resolve(state['path'])[state['index']]=state['value']
        _managed(item,track,owner)
        item.update_tag()
    if v['marks_before']!=v['marks_after']:
        bpy.context.scene[MARKS]=json.dumps(v['marks_before'],ensure_ascii=False)
    if v['command'] in ('adjust','route') and not recompute and marks():
        from .workbench_contact import check
        report=check(marks())
        require(report['passed'],"撤回会破坏现有接触",contacts=report)
    if v['command']=='route' and not recompute:
        from .workbench_route import ROUTES,recipes
        entries=recipes()
        for name,entry in list(entries.items()):
            if entry['version']==v['id']:
                for h in entry['handles']:
                    handle=bpy.data.objects.get(h['object'])
                    if handle and handle.get('_acw_owner')==name:
                        handle.hide_set(True)
                del entries[name]
        bpy.context.scene[ROUTES]=json.dumps(entries,ensure_ascii=False)
    return dict(status='restored',version=v['id'],start=a,end=b,objects=[x[0].name for x in plans],
                contacts=marks())

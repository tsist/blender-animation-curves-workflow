"""Flatten the selected visible composites in the disposable production copy."""
import bpy
from . import easing_bake
from .workbench import (require,obj,at,limits,bind,matrix,errors,marks,history,
                        _all_slots,HISTORY,frames,binding)
from .workbench_contact import check
from .workbench_route import ROUTES
from .production_layers import _STATE


def _participation(strip,track,start,end):
    strips=list(track.strips)
    i=strips.index(strip)
    first=strip.frame_start
    last=strip.frame_end
    left=start if strip.extrapolation=='HOLD' and i==0 else max(start,first)
    right=min(end,last)
    if strip.extrapolation in ('HOLD','HOLD_FORWARD'):
        right=min(end,strips[i+1].frame_start) if i+1<len(strips) else end
    if left>right:return 'outside_range'
    if strip.use_animated_influence:
        fc=next((f for f in strip.fcurves if f.data_path=='influence' and not f.mute),None)
        if fc and (fc.keyframe_points or fc.sampled_points):
            times=sorted({left,right}|{x for x in easing_bake._key_times(fc) if left<x<right})
            samples=times+[(a+b)*.5 for a,b in zip(times,times[1:])]
            if not any(fc.evaluate(x)>0 for x in samples):return 'zero_weight'
        elif strip.influence<=0:return 'zero_weight'
    return None


def _layers(item,include,start,end):
    ad=item.animation_data
    if not ad:return []
    rows=[]
    tracks=list(ad.nla_tracks)
    if include:
        # Solo and disabled NLA are explicit participation choices as well.
        for t in tracks:
            if t.is_solo:t.is_solo=False
            t.mute=False
            for strip in t.strips:strip.mute=False
        ad.use_nla=True
    solo=any(t.is_solo for t in tracks) and ad.use_nla
    if ad.action:
        reason=('solo' if solo else 'zero_weight' if ad.use_nla and tracks and not ad.action_influence else None)
        rows.append(dict(object=item.name,track=None,strip=None,**binding(ad),
                         included=not reason,reason=reason or 'active'))
    for track in tracks:
        for s in track.strips:
            reason=('nla_disabled' if not ad.use_nla else 'muted_track' if track.mute else
                    'solo' if solo and not track.is_solo else 'muted_strip' if s.mute else
                    _participation(s,track,start,end))
            rows.append(dict(object=item.name,track=track.name,strip=s.name,**binding(s),
                             included=not reason,reason=reason or 'visible'))
    item.update_tag()
    return rows


def _plain(item):
    ad=item.animation_data
    return (ad and binding(ad) and not ad.nla_tracks and not ad.drivers and not item.constraints
            and not item.parent and ad.action_blend_type=='REPLACE' and ad.action_influence==1
            and not item.pose and all(not f.modifiers and not f.sampled_points for layer in ad.action.layers
                                      for s in layer.strips for bag in s.channelbags for f in bag.fcurves))


def export(context,req):
    # This conversion is terminal. Its source is a read-only file and any failed
    # worker is discarded before the CLI creates the independent native file.
    require(bpy.app.background and bpy.data.filepath,"原生副本需从已保存文件经隔离工作进程输出")
    a,b=limits(req)
    include=req.get('include_muted',False)
    require(type(include) is bool,"include_muted 必须为布尔值")
    names=req.get('objects') or ([req['object']] if req.get('object') else [])
    require(isinstance(names,list) and names and len(set(names))==len(names),"需要独立、不重复的对象名")
    sources={n:obj(n,True) for n in names}
    parts={}
    for name,item in sources.items():
        if not _plain(item):
            parts.update(easing_bake._participants(context,item))
    parts.update(sources)
    layers=[r for item in parts.values() for r in _layers(item,include,a,b)]
    context.view_layer.update()
    events=easing_bake._events(parts,a,b)
    times=sorted(events|set(frames(a,b,8)))
    require(len(times)*len(parts)<400000,"请分段导出")
    expected={}
    for t in times:
        at(t)
        expected[t]={name:matrix(item) for name,item in parts.items()}
    reports=[]
    mapped={}
    originals=set(bpy.data.objects)
    collections=set(bpy.data.collections)
    for name,item in sorted(sources.items(),key=lambda pair:pair[1].type!='ARMATURE'):
        if name in mapped:continue
        if _plain(item):
            act=item.animation_data.action
            clone=act.copy()
            require(_all_slots(clone)==_all_slots(act),"原生通道复制失败")
            bind(item.animation_data,clone,item.animation_data.action_slot.identifier)
            reports.append(dict(source=name,method='native_key_copy',action=clone.name))
            continue
        result=easing_bake.bake(context,dict(req,object=name,bones=None))
        reports.append(dict(result,method='evaluated'))
        mapped.update({k:obj(v) for k,v in result['objects'].items()})
    for name,copy in mapped.items():
        item=parts[name]
        item.animation_data_clear()
        easing_bake._clear_constraints(item)
        item.parent=parts[copy.parent.name] if copy.parent and copy.parent.name in parts else next(
            (parts[k] for k,v in mapped.items() if v==copy.parent),None)
        item.parent_type='OBJECT'
        item.matrix_parent_inverse=copy.matrix_parent_inverse
        for prop in ('delta_location','delta_rotation_euler','delta_rotation_quaternion','delta_scale','rotation_mode'):
            setattr(item,prop,getattr(copy,prop))
        if item.pose:
            for bone in item.pose.bones:
                easing_bake._clear_constraints(bone)
                bone.rotation_mode='QUATERNION'
        ad=item.animation_data_create()
        bind(ad,copy.animation_data.action,copy.animation_data.action_slot.identifier)
        ad.use_nla=False
        if _STATE in item:del item[_STATE]
        item.update_tag()
    for c in set(bpy.data.objects)-originals:bpy.data.objects.remove(c,do_unlink=True)
    for c in set(bpy.data.collections)-collections:bpy.data.collections.remove(c)
    for handle in context.scene.objects:
        if '_acw_owner' in handle:handle.hide_set(True)
    for key in (HISTORY,ROUTES):
        if key in context.scene:del context.scene[key]
    context.view_layer.update()
    peak=angle=0.
    for t in times:
        at(t)
        for name,item in parts.items():
            p,r=errors(expected[t][name],matrix(item))
            peak,angle=max(peak,p),max(angle,r)
            require(p<=.1 and r<=.02,"最终原生副本超差",object=name,frame=t,mm=p,deg=r)
    evidence=check(marks()) if marks() else None
    require(not evidence or evidence['passed'],"原生副本接触超差",contacts=evidence)
    return dict(status='baked',passed=True,include_muted=include,layers=layers,
                included=[r for r in layers if r['included']],excluded=[r for r in layers if not r['included']],
                samples=len(times),objects={k:binding(x.animation_data) for k,x in parts.items()},
                peak_mm=max([peak]+[r.get('peak_mm',0.) for r in reports]),
                peak_deg=max([angle]+[r.get('peak_deg',0.) for r in reports]),
                reports=reports,contact_check=evidence)

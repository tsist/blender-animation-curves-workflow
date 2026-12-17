"""Pose, timing and curve edits in the selected slot, evaluated in scene time."""
import json
import math
import random

import bpy

from .workbench import obj, require, curves, mm, _bag, curve, binding, native

SETS='_acw_selections_v1'
GROUPS=(
    ('补间混合',(('tween','补间'),('blend_neighbor','邻键混合'),('bridge','连接邻键'),
               ('ease_blend','缓动混合'),('blend_default','向默认值混合'),('blend_offset','向外推混合'))),
    ('缩放推拉',(('scale_left','左端缩放'),('scale_right','右端缩放'),('scale_average','平均缩放'),
               ('scale_default','默认缩放'),('push_pull','姿势推拉'))),
    ('时间',(('time_offset','时间偏移'),('stagger','依次错帧'))),
    ('曲线',(('noise','波形噪声'),('smooth_sharpen','平滑锐化'),('simplify_bake','简化与烘焙'))))
TOOLS=dict(pair for _,pairs in GROUPS for pair in pairs)
TOOLS.update(mirror='镜像到对侧',global_offset='全局偏移')


def selections(req):
    scene=bpy.context.scene
    data=json.loads(scene.get(SETS,'{}'))
    op=req.get('operation','list')
    if op=='list':return dict(status='inspected',selections=data)
    name=req['name'].strip()
    require(name and len(name)<=100,"选择集名称无效")
    if op=='save':
        item=obj(req['object'])
        require(name not in data or req.get('replace') is True,"选择集已存在")
        bones=req.get('bones',[])
        require(all(item.pose and b in item.pose.bones for b in bones),"选择集骨骼不存在")
        channels=req.get('channels',[])
        if not channels:
            from .workbench_layers import _target
            _,owner=_target(item,req)
            require(binding(owner),"选择集没有活动动作")
            _,bag=_bag(owner.action,owner.action_slot.identifier)
            prefixes=tuple(item.pose.bones[b].path_from_id()+'.' for b in bones)
            channels=[dict(path=f.data_path,index=f.array_index) for f in bag.fcurves
                      if not bones or f.data_path.startswith(prefixes)]
        from .production_layers import _channel_value
        for ch in channels:_channel_value(item,ch['path'],ch['index'])
        require(channels,"选择集没有通道")
        data[name]=dict(object=item.name,channels=channels,bones=bones)
    elif op=='remove' and name in data:
        del data[name]
    else:raise ValueError('选择集操作无效')
    scene[SETS]=json.dumps(data,ensure_ascii=False)
    return dict(status='committed',selections=data)


def prepare(req):
    req=dict(req)
    if req.get('selection'):
        entry=selections({})['selections'].get(req['selection'])
        require(entry and entry['object']==req.get('object',entry['object']),"选择集缺失或对象不匹配")
        req.update(object=entry['object'],channels=entry['channels'])
    tool=req['tool']
    require(tool in TOOLS,"未知调节工具",tool=tool)
    amount=native.finite(req.get('amount',1.))
    overshoot=req.get('overshoot',False)
    require(type(overshoot) is bool,"过冲开关须为布尔值")
    rebound=native.finite(req.get('rebound',0.))
    require(0<=rebound<=1 and (not rebound or overshoot),"回弹量为 0–1，需开启过冲")
    if tool not in ('time_offset','stagger','global_offset'):
        require(abs(amount)<=(4 if overshoot else 1),"强度超过范围，请检查过冲开关")
    req.update(amount=amount,rebound=rebound)
    if tool=='mirror':
        item=obj(req['object'])
        dest=[]
        for ch in req['channels']:
            path=ch['path']
            prop=path.rsplit('.',1)[-1]
            require(path.startswith('pose.bones[') and prop in ('location','rotation_euler','rotation_quaternion','scale'),
                    "镜像需指定对称骨骼的变换通道")
            bone=item.path_resolve(path.rpartition('.')[0])
            other=bpy.utils.flip_name(bone.name)
            require(other!=bone.name and other in item.pose.bones,"未找到镜像骨骼",bone=bone.name)
            sign=-1 if ch['index'] in dict(location=[0],rotation_euler=[1,2],rotation_quaternion=[2,3],scale=[])[prop] else 1
            dest.append(dict(ch,path=item.pose.bones[other].path_from_id(prop),source=path,sign=sign))
        req['channels']=dest
    return req


def _reduce(fc,keys,bounds,amount,local,selected):
    lo,hi=bounds[0],bounds[-1]
    if amount<0:
        for t in local:
            if selected and not any(abs(t-s)<1e-4 for s in selected):continue
            if lo<t<hi and all(abs(t-k['co'][0])>.011 for k in keys):
                curves._boundary(keys,t)
        return keys
    # Remove a knot only when a straight chord agrees with the *original*
    # segment including the removed points, then verify the composite in 3D.
    tolerance=amount*min(1.e-5,.025/mm())
    retained=[]
    for key in keys:
        retained.append(key)
        while len(retained)>2:
            left,mid,right=retained[-3:]
            a,y=left['co'];b,z=right['co']
            if selected and not any(abs(mid['co'][0]-s)<1e-4 for s in selected):break
            if a<lo or b>hi or mid['co'][0] in bounds:break
            test=[k['co'][0] for k in keys if a<=k['co'][0]<=b]
            if any(abs(fc.evaluate(t)-(y+(z-y)*(t-a)/(b-a)))>tolerance
                   for l,r in zip(test,test[1:]) for t in (l,(3*l+r)/4,(l+r)/2,(l+3*r)/4,r)):
                break
            left['interpolation']='LINEAR'
            retained.pop(-2)
    return retained


def plan(fc,req,ch,index,local,lo,hi,locks,source):
    keys=curves.read(fc)
    require(keys and keys[0]['co'][0]<=lo<hi<=keys[-1]['co'][0],"调节区间需位于通道范围内",path=fc.data_path)
    bounds=sorted({lo,hi,*locks})
    for t in bounds:curves._boundary(keys,t)
    tool=req['tool']
    a,b=float(req['start']),float(req['end'])
    forward=local(a)<local(b)
    def scene(x):
        if not req.get('track'):return x
        l,r=a,b
        for _ in range(40):
            mid=(l+r)/2
            if (local(mid)<x)==forward:l=mid
            else:r=mid
        return (l+r)/2
    amount=req['amount']
    selected=[local(t) for t in ch.get('frames',req.get('frames',[]))]
    if selected and tool=='simplify_bake' and amount>0:
        require(all(any(abs(k['co'][0]-x)<1e-4 for k in keys) for x in selected),"所选简化键不存在")
    require(all(lo<=x<=hi for x in selected),"所选键越界")
    if tool=='simplify_bake':
        return _reduce(fc,keys,bounds,amount,(local(t) for t in range(math.ceil(a),math.floor(b)+1)),selected)
    if tool=='mirror':
        src=curve(source,(ch['source'],ch['index']))
        whole=not selected or all(any(abs(t-k.co.x)<1e-4 for t in selected)
                                  for k in src.keyframe_points if lo<k.co.x<hi)
        if amount==1 and whole and not req['rebound']:
            # Reflect the full source spline, including the two facing handles.
            # A locked destination keeps its value and the reflected tangent.
            mirrored=curves.read(src)
            for x in bounds:curves._boundary(mirrored,x)
            cuts={k['co'][0]:k for k in keys if k['co'][0] in bounds}
            result=[k for k in keys if k['co'][0]<lo]
            for k in mirrored:
                x,y=k['co']
                if not lo<=x<=hi:continue
                target=cuts.get(x)
                center=target['co'][1] if target else ch['sign']*y
                k['co'][1]=center
                for side in ('handle_left','handle_right'):
                    k[side+'_type']='FREE'
                    k[side][1]=center+ch['sign']*(k[side][1]-y)
                if x==lo:k['handle_left']=target['handle_left']
                if x==hi:
                    k['handle_right']=target['handle_right']
                    k['interpolation']=target['interpolation']
                result.append(k)
            return result+[k for k in keys if k['co'][0]>hi]
        for k in src.keyframe_points:
            if (lo<k.co.x<hi and (not selected or any(abs(t-k.co.x)<1e-4 for t in selected))
                    and all(abs(k.co.x-u['co'][0])>.01 for u in keys)):curves._boundary(keys,k.co.x)
    require(all(any(abs(k['co'][0]-x)<1e-4 for k in keys) for x in selected),"所选键不存在")
    active=lambda x: not selected or any(abs(t-x)<1e-4 for t in selected)
    prop=fc.data_path.rsplit('.',1)[-1]
    default=1. if prop=='scale' or (prop=='rotation_quaternion' and fc.array_index==0) else 0.
    default=native.finite(ch.get('default',default))
    rng=random.Random(str(req.get('seed',0))+fc.data_path+str(fc.array_index))
    phase=rng.random()*math.tau
    wave=native.finite(req.get('period',12.))
    require(wave>0,"波形周期应大于零")
    for k in keys:
        if k['co'][0] in bounds:
            k.update(handle_left_type='FREE',handle_right_type='FREE')
    for left,right in zip(bounds,bounds[1:]):
        group=[k for k in keys if left<=k['co'][0]<=right]
        if not forward:group.reverse()
        old=[tuple(k['co']) for k in group]
        first,last=old[0][1],old[-1][1]
        avg=sum(y for x,y in old)/len(old)
        width=scene(old[-1][0])-scene(old[0][0])
        for i,k in enumerate(group[1:-1],1):
            x,y=old[i]
            if not active(x):continue
            t=scene(x)
            u=(t-scene(old[0][0]))/width
            prev,nxt=old[i-1],old[i+1]
            chord=first+u*(last-first)
            side=prev if amount<0 else nxt
            f=abs(amount)
            dy=dx=0.
            if tool=='tween':dy=first+(.5+.5*amount)*(last-first)-y
            elif tool=='blend_neighbor':dy=f*(side[1]-y)
            elif tool=='bridge':dy=amount*(chord-y)
            elif tool=='ease_blend':
                s=u*u if amount>0 else 1-(1-u)**2
                dy=f*(first+s*(last-first)-y)
            elif tool=='blend_default':dy=amount*(default-y)
            elif tool=='blend_offset':dy=f*(y-side[1])
            elif tool.startswith('scale_'):
                pivot=dict(scale_left=first,scale_right=last,scale_average=avg,scale_default=default)[tool]
                dy=amount*(y-pivot)
            elif tool=='push_pull':dy=amount*(y-chord)
            elif tool in ('time_offset','stagger'):
                delta=amount*(index if tool=='stagger' else 1)
                require(a<t+delta<b,"时间偏移越出首尾范围")
                dx=local(t+delta)-x
            elif tool=='noise':
                dy=amount*native.finite(req.get('amplitude',1.))*(.75*math.sin(math.tau*t/wave+phase)+.25*rng.uniform(-1,1))
            elif tool=='smooth_sharpen':
                alpha=(t-scene(prev[0]))/(scene(nxt[0])-scene(prev[0]))
                dy=amount*(prev[1]+alpha*(nxt[1]-prev[1])-y)
            elif tool=='global_offset':dy=amount*native.finite(ch.get('factor',1.))
            elif tool=='mirror':dy=amount*(ch['sign']*src.evaluate(x)-y)
            if req['rebound']:
                dy+=req['rebound']*math.sin(4*math.pi*u)*math.exp(-2*u)*(last-first or dy)
            for field in ('co','handle_left','handle_right'):
                k[field][0]+=dx
                k[field][1]+=dy
    times=curves.ordered([k['co'][0] for k in keys])
    require(all(y-x>.01 for x,y in zip(times,times[1:])),"时间偏移跨越锁帧、与邻键重合或发生倒序")
    return keys

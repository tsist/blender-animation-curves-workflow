"""Scene-time animation workbench. Mutations run in an isolated production worker."""
import json
import math
import uuid

import bpy

from . import native, easing_curves as curves, curve_segments
from .production_slot import _editable_object
from .easing import _bag, _all_slots

HISTORY = "_acw_versions_v1"
MARKS = "_acw_contacts_v1"


def require(condition, reason, **details):
    if not condition:
        native.fail("CONFLICT", reason, details)


def obj(name, write=False):
    item = bpy.context.view_layer.objects.get(name)
    require(item is not None, "对象不在当前视图层", object=name)
    if write:
        _editable_object(item)
        require(not item.animation_data or not item.animation_data.use_tweak_mode,
                "请先退出 NLA 调整模式", object=name)
    return item


def at(t):
    f = math.floor(t)
    bpy.context.scene.frame_set(f, subframe=t-f)


def matrix(item, bone=None):
    ev = item.evaluated_get(bpy.context.evaluated_depsgraph_get())
    return ev.matrix_world @ ev.pose.bones[bone].matrix if bone else ev.matrix_world.copy()


def mm():
    return 1000 * bpy.context.scene.unit_settings.scale_length


def errors(a, b):
    p = math.dist(a.translation, b.translation) * mm()
    # atan2 avoids the precision loss of acos(dot) for tiny angles.
    x, y = a.to_quaternion().normalized(), b.to_quaternion().normalized()
    q = x.rotation_difference(y)
    return native.finite(p), native.finite(math.degrees(2 * math.atan2(math.hypot(q.x, q.y, q.z), abs(q.w))))


def frames(a, b, n):
    count = math.ceil((b-a)*n)
    require(0 < count <= 2000000, "采样范围无效或过长")
    return [a + i/n for i in range(count)] + [b]


def limits(request, interval=False):
    a, b = curves.ordered([request["start"], request["end"]])
    if interval:
        require(a.is_integer() and b.is_integer(), "需要整数镜头边界")
    return a, b


def binding(owner):
    return dict(action=owner.action.name, slot=owner.action_slot.identifier) if owner and owner.action and owner.action_slot else {}


def bind(owner, action, slot):
    owner.action = action
    owner.action_slot = action.slots[slot]
    require(binding(owner) == dict(action=action.name, slot=slot), "动作槽绑定失败")


def fork(owner, suffix):
    action = owner.action.copy()
    action.name = owner.action.name[:32] + " · " + suffix
    return action


def curve(bag, address):
    path, index = address
    fc = bag.fcurves.find(path, index=index)
    require(fc and not fc.lock and not fc.mute and not fc.modifiers and not fc.sampled_points
            and not (fc.group and (fc.group.lock or fc.group.mute)),
            "通道缺失、锁定、静音或含修改器/采样数据", path=path, index=index)
    return fc


def write(fc, states):
    curve_segments.write_states(fc, states)
    fc.update()
    fc.id_data.update_tag()


def splice(fc, a, b, patch):
    """Replace a closed interval. Keep exterior interpolation and facing handles."""
    old = curves.read(fc)
    if not old:
        write(fc, patch)
        return
    for t in (a, b):
        if old[0]["co"][0] < t < old[-1]["co"][0]:
            curves._boundary(old, t)
    for k in old:
        t = k["co"][0]
        if t == a:
            patch[0]["handle_left"] = k["handle_left"]
            patch[0]["handle_left_type"] = "FREE"
        if t == b:
            patch[-1].update(handle_right=k["handle_right"], handle_right_type="FREE",
                             interpolation=k["interpolation"])
    outside = [k for k in old if k["co"][0] < a or k["co"][0] > b]
    for k in outside:
        # Preserve exact outer handles, including auto smoothing across the cut.
        k.update(handle_right_type="FREE", handle_left_type="FREE")
    write(fc, sorted(outside + patch, key=lambda k:k["co"][0]))


def linear(t, y):
    return dict(co=[t, y], handle_left=[t, y], handle_right=[t, y], interpolation="LINEAR",
                handle_left_type="FREE", handle_right_type="FREE")


def history():
    return json.loads(bpy.context.scene.get(HISTORY, "[]"))


def marks():
    return json.loads(bpy.context.scene.get(MARKS, "[]"))


def remember(req, changes, before_marks):
    entry = dict(id=uuid.uuid4().hex[:12], command=req["command"], start=req["start"], end=req["end"],
                 changes=changes, marks_before=before_marks, marks_after=marks())
    bpy.context.scene[HISTORY] = json.dumps(history()+[entry], ensure_ascii=False)
    return entry["id"]


def snapshot(owner):
    if not binding(owner):
        return {}
    owner.action.use_fake_user = True
    return dict(**binding(owner), hashes=_all_slots(owner.action))


def revision(item, before, owner, addresses, a, b, **extra):
    after = snapshot(owner)
    baseline = fork(owner, "版本快照")
    baseline.use_fake_user = True
    return dict(object=item.name, before=before, after=after, baseline=baseline.name,
                addresses=list(addresses), local=[a, b], **extra)


def inspect(item):
    from .workbench_layers import layout
    ad = item.animation_data
    return dict(status="inspected", object=item.name, active=binding(ad),
                tracks=[dict(name=t.name, mute=t.mute, lock=t.lock, solo=t.is_solo,
                             strips=[layout(s) for s in t.strips]) for t in ad.nla_tracks] if ad else [],
                versions=[v for v in history() if any(c["object"]==item.name for c in v["changes"])],
                contacts=marks())


def handoff(capture):
    """Only the cold worker may materialize a posed, unkeyed handoff."""
    import hashlib
    from .production_drivers import require_undriven
    import pathlib
    path=pathlib.Path(bpy.data.filepath)
    require(bpy.app.background and path.samefile(capture["snapshot"]), "交接必须在独立快照进程中运行")
    with path.open('rb') as f:
        require(hashlib.file_digest(f,'sha256').hexdigest()==capture['sha256'],"快照校验失败")
    context={k:v for k,v in capture.items() if k not in ('snapshot','sha256','context_sha256')}
    require(hashlib.sha256(json.dumps(context,sort_keys=True,allow_nan=False).encode()).hexdigest()
            ==capture["context_sha256"],"手调与现场指纹不符")
    t=capture['frame']+capture['subframe']
    at(t)
    records=[]
    for row in capture['objects']:
        item=obj(row['object'],True)
        ad=item.animation_data
        require(binding(ad)==row['active'] and (not row['active'] or _all_slots(ad.action)==row['hashes']),
                "现场动作或槽与快照不符")
        changes=[]
        for pose in row['transforms']:
            body=item.pose.bones[pose['bone']] if pose['bone'] else item
            require(body.rotation_mode==pose['mode'],"旋转模式变化")
            for prop,vector in pose['values'].items():
                require(prop in {"location","rotation_euler","rotation_quaternion","rotation_axis_angle","scale"},
                        "未授权的交接属性")
                current=getattr(body,prop)
                require(len(current)==len(vector),"手调维度错误")
                for i,(observed,v) in enumerate(zip(current,vector)):
                    if abs(v-observed)>1e-7:
                        changes.append(dict(object=item.name,bone=pose['bone'],path=body.path_from_id(prop),
                                            index=i,value=v,evaluated=observed,frame=t))
        if not changes:
            continue
        require(ad and ad.action and not ad.nla_tracks and ad.action_influence==1 and ad.action_blend_type=='REPLACE',
                "未打键姿态叠加在复杂动作上，已保留快照和现场清单，停止自动续写",unkeyed=changes)
        require_undriven(item,[(r['path'],r['index']) for r in changes])
        before=snapshot(ad)
        action=fork(ad,"现场姿态")
        _,bag=_bag(action,before['slot'])
        for change in changes:
            fc=curve(bag,(change['path'],change['index']))
            fc.keyframe_points.insert(t,change['value'])
            fc.update()
        bind(ad,action,before['slot'])
        item.update_tag()
        records.extend(changes)
    at(t)
    for r in records:
        require(abs(obj(r['object']).path_resolve(r['path'])[r['index']]-r['value'])<1e-6,
                "未能重现手调姿态",change=r)
    bpy.context.scene["_acw_handoff_v1"]=json.dumps(dict(unkeyed=records,source=capture["sha256"]),ensure_ascii=False)
    return dict(status='captured',unkeyed=records,frame=t,source_sha256=capture["sha256"])


class _Rollback:
    """Keep direct API failures as non-destructive as a discarded production job."""
    def __init__(self,req):
        from .production_layers import _STATE
        from .workbench_layers import layout
        self.props=(HISTORY,MARKS,"_acw_routes_v1")
        self.handles=set(bpy.data.objects) if req['command'] in ('route','recompute') else None
        self.scene=bpy.context.scene
        self.metadata={k:self.scene.get(k) for k in self.props}
        self.actions={a:a.use_fake_user for a in bpy.data.actions}
        self.targets={}
        self.strip=None
        if req['command'] in ('ease','adjust') and req.get('track') and req.get('strip'):
            ob=obj(req['object'])
            ad=ob.animation_data
            track=ad.nla_tracks.get(req['track']) if ad else None
            clip=track.strips.get(req['strip']) if track else None
            if clip and clip.type=='CLIP' and binding(clip):
                self.strip=(track,clip,layout(clip),set(track.strips),ob,ob.get(_STATE))
        if req['command'] in ('restore','recompute'):
            names={req['object']}
            for version in history():
                if any(c['object']==req['object'] for c in version['changes']):
                    names.update(c['object'] for c in version['changes'] if c['object'] in bpy.context.view_layer.objects)
        elif req['command'] in ('contact','handoff','route'):
            names={r['object'] for r in req.get('capture',{}).get('objects',[])}
            if req.get('object'):names.add(req['object'])
            for r in req.get('contacts',[])+marks():
                names.update([r['object'],r['target']])
            names.update(x if isinstance(x,str) else x['object'] for x in req.get('followers',[]))
        else:
            names={req['object']}
        for name in names:
            ob=obj(name)
            ad=ob.animation_data
            self.targets[ob]=(binding(ad),ad is not None,ob.matrix_basis.copy(),
                              {bone.name:bone.matrix_basis.copy() for bone in ob.pose.bones} if ob.pose else {})
    def revert(self):
        from .workbench_layers import _timing, layout
        from .production_layers import _STATE
        if self.handles is not None:
            for item in set(bpy.data.objects)-self.handles:
                if '_acw_owner' in item:bpy.data.objects.remove(item,do_unlink=True)
        if self.strip:
            track,clip,spec,old,ob,meta=self.strip
            for s in tuple(track.strips):
                if s not in old:
                    track.strips.remove(s)
            if layout(clip)!=spec:
                bind(clip,bpy.data.actions[spec['action']],spec['slot'])
                _timing(clip,spec,spec['frame_start'],spec['frame_end'],spec['repeat'])
            if meta is not None and ob.get(_STATE)!=meta:
                ob[_STATE]=meta
        for ob,(ref,had,pose,bones) in self.targets.items():
            ad=ob.animation_data
            if binding(ad)!=ref:
                if ref:
                    bind(ad,bpy.data.actions[ref['action']],ref['slot'])
                elif ad:
                    ad.action=None
                ob.matrix_basis=pose
                for name,m in bones.items():
                    ob.pose.bones[name].matrix_basis=m
                ob.update_tag()
            if ad and not had:
                ob.animation_data_clear()
        for a in tuple(bpy.data.actions):
            if a not in self.actions:
                a.use_fake_user=False
                if not a.users:
                    bpy.data.actions.remove(a)
            elif a.use_fake_user!=self.actions[a]:
                a.use_fake_user=self.actions[a]
        for k,value in self.metadata.items():
            if value is None and k in self.scene:
                del self.scene[k]
            elif value is not None and self.scene.get(k)!=value:
                self.scene[k]=value


def apply(context, req):
    if not isinstance(req, dict):
        native.fail("INVALID_REQUEST", "工作台请求必须为对象")
    command = req.get("command")
    # Accept both top-level "object" and unified "target": {"object": ...} schema.
    if "object" not in req and isinstance(req.get("target"), dict) and isinstance(req["target"].get("object"), str):
        req = dict(req, object=req["target"]["object"])
    # Multi-target commands validate targets (trail) or objects (native) in their own handlers.
    if command in ("inspect", "ease", "adjust", "restore", "route", "recompute", "bake"):
        if not isinstance(req.get("object"), str) or not req["object"]:
            native.fail("INVALID_REQUEST", "缺少目标对象名称：请提供 \"object\"（或 \"target\": {\"object\": \"...\"}）",
                        {"command": command})
    current = context.scene.frame_current + context.scene.frame_subframe
    if command=="adjust":
        from .workbench_adjust import prepare
        req=prepare(req)
        if not req['amount'] and req['tool']!='tween' and not req['rebound']:
            return dict(status="unchanged",object=req['object'],tool=req['tool'])
    if command=="selection":
        from .workbench_adjust import selections
        return selections(req)
    checkpoint=_Rollback(req) if command in ("ease","adjust","contact","restore","handoff","route","recompute") else None
    try:
        if command == "handoff":
            return handoff(req["capture"])
        if command == "trail":
            from .workbench_trails import read
            return read(context,req)
        if command == "inspect":
            return inspect(obj(req["object"]))
        if command=="adjust":
            from .workbench_layers import ease
            return ease(req)
        if command in ("ease", "restore"):
            from . import workbench_layers
            return getattr(workbench_layers, command)(req)
        if command in ("route","recompute"):
            from .workbench_route import edit
            return edit(req)
        if command == "native":
            from .workbench_native import export
            return export(context,req)
        if command == "bake":
            from .easing_bake import bake
            return bake(context, req)
        if command in ("contact", "check"):
            from .workbench_contact import solve
            return solve(req)
        raise ValueError("未知的动画工作台命令")
    except Exception:
        if checkpoint:
            checkpoint.revert()
        raise
    finally:
        at(current)

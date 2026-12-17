"""Incremental dependency-graph motion trails, scoped to a window and scene."""
import math
import time
import uuid
from contextlib import contextmanager

import bpy
from bpy.app.handlers import persistent
from .workbench import at, obj, marks, history, require, binding, bind, matrix, mm
from .easing import _all_slots

_tasks = {}
_draw_handle = None
COLORS = dict(original=(.23,.56,1.,.85),candidate=(.12,1.,.78,1.),
              contact=(1.,.69,.06,1.),failed=(1.,.085,.09,1.))


def _key(context):
    return (context.window.as_pointer() if context.window else 0,context.scene.as_pointer())


def _targets(req):
    targets=req.get('targets',[])
    require(0<len(targets)<=64,"请指定一到六十四个目标")
    for row in targets:
        for name in (row['object'],row.get('original')):
            if name:
                item=obj(name)
                require(not row.get('bone') or (item.pose and row['bone'] in item.pose.bones),
                        "轨迹骨骼不存在",object=name,bone=row.get('bone'))
    return targets


def _coords(name,bone):
    pos=matrix(obj(name),bone).translation
    require(all(math.isfinite(x) for x in pos),"轨迹中出现非有限位置")
    return list(pos)


@contextmanager
def _original_bindings(version,names):
    """Read the previous active actions inside a private worker only."""
    from .workbench_layers import layout
    require(bpy.app.background,"交互比较请提供独立原版对象或配方中的原版轨迹")
    versions=[v for v in history() if version in ('latest',v['id']) and
              any(c['object'] in names for c in v['changes'])]
    require(versions,"未找到轨迹比较版本")
    saved=[]
    try:
        for c in versions[-1]['changes']:
            item=obj(c['object'])
            owner=item.animation_data
            if c.get('track'):
                owner=owner.nla_tracks[c['track']].strips[c['strip']]
                require(any(layout(owner)==part for part in c['parts']),"目标条带已变化")
            before=c['before']
            require(before and binding(owner)=={k:c['after'][k] for k in ('action','slot')}
                    and _all_slots(bpy.data.actions[before['action']])==before['hashes'],
                    "无法可靠读取原版动作",object=item.name)
            saved.append((owner,owner.action,owner.action_slot.identifier,item))
            bind(owner,bpy.data.actions[before['action']],before['slot'])
            for row in c.get('static',[]):
                item.path_resolve(row['path'])[row['index']]=row['value']
            item.update_tag()
        yield
    finally:
        for owner,action,slot,item in reversed(saved):
            bind(owner,action,slot)
            item.update_tag()


class Job:
    def __init__(self,context,req):
        self.t0=time.perf_counter()
        self.key=_key(context)
        self.scene=context.scene
        self.layer=context.view_layer
        self.request=req
        self.start=req.get('start',self.scene.frame_start)
        self.end=req.get('end',self.scene.frame_end)
        self.frame=req.get('frame',self.scene.frame_current)
        require(all(type(t) is int for t in (self.start,self.end,self.frame)) and
                self.start<=self.frame<=self.end and self.end-self.start<=100000,"需要含当前帧的整数轨迹范围")
        self.targets=_targets(req)
        self.contacts=req.get('contacts',marks())
        self.failed=set(req.get('failed_frames',[]))
        self.checks={}
        self.priority=list(range(max(self.start,self.frame-24),min(self.end,self.frame+24)+1))
        self.pending=self.priority+list(range(self.start,self.priority[0]))+list(range(self.priority[-1]+1,self.end+1))
        self.order=[]
        self.points=[dict(object=t['object'],bone=t.get('bone'),samples=[]) for t in self.targets]
        self.token=uuid.uuid4().hex
        self.status='running'
        self.ready=None
        self.error=None
        self.timer=None
        self.original={}
        self.source_positions={}
        # Route edits retain their pre-edit path in the recipe.
        if '_acw_routes_v1' in self.scene:
            import json
            self.source_positions=json.loads(self.scene['_acw_routes_v1'])

    def sample(self,t):
        from .workbench_contact import audit
        for row in self.contacts:
            if row.get('probes') and row.get('intent') and row['start']<=t<=row['end']:
                self.checks[id(row),t]=not audit(row,[t])['passed']
        at(t)
        for i,row in enumerate(self.targets):
            name,bone=row['object'],row.get('bone')
            current=_coords(name,bone)
            original=self.original.get((i,t))
            if row.get('original'):
                original=_coords(row['original'],row.get('original_bone',bone))
            elif not original:
                path=self.source_positions.get(name,{}).get('original',{})
                if self.source_positions.get(name,{}).get('bone')==bone:
                    original=path.get(str(t))
                if original is None:
                    for entry in reversed(list(self.source_positions.values())):
                        original=next((p['original'].get(str(t)) for p in entry.get('paths',[])
                                       if p['object']==name and p['bone']==bone),None)
                        if original is not None:break
            relevant=[r for r in self.contacts if name in (r['object'],r.get('target'))
                      and (name==r.get('target') or not r.get('bone') or bone==r['bone'])]
            contact=any(r['start']<=t<=r['end'] for r in relevant)
            failed=t in self.failed or any(abs(t-f)<=.5 for r in relevant for f in r.get('failed_frames',()))
            diff=None if original is None else math.dist(current,original)*mm()
            failed |= any(self.checks.get((id(r),t),False) for r in relevant)
            if 'limit_mm' in row and diff is not None:
                failed |= diff>row['limit_mm']
            self.points[i]['samples'].append(dict(frame=t,position=current,original=original,
                                                  delta_mm=diff,contact=contact,failed=failed))
        self.order.append(t)
        if len(self.order)==len(self.priority):
            self.ready=time.perf_counter()-self.t0
        if len(self.order)==len(self.pending):
            self.status='complete'

    def result(self):
        return dict(status=self.status,id=self.token,count=len(self.order),total=len(self.pending),
                    order=self.order.copy(),priority=self.priority,priority_seconds=self.ready,
                    points=[dict(row,samples=sorted(row['samples'],key=lambda x:x['frame'])) for row in self.points],
                    colors=COLORS,error=self.error,unit_scale=self.scene.unit_settings.scale_length)


def read(context,req):
    job=Job(context,req)
    if req.get('version'):
        with _original_bindings(req['version'],[t['object'] for t in job.targets]):
            for t in job.pending:
                at(t)
                for i,row in enumerate(job.targets):
                    job.original[i,t]=_coords(row['object'],row.get('bone'))
    for t in job.pending:
        job.sample(t)
    return dict(job.result(),status='inspected',complete=True)


def _redraw(context):
    if context.screen:
        for area in context.screen.areas:
            if area.type=='VIEW_3D':
                area.tag_redraw()


def _pose_state(scene):
    # Captured for *each* main-thread slice. Edits between two timer events
    # belong to the artist and must never be replaced with a startup snapshot.
    import ast,re
    from .easing_bake import _animation_paths
    states=[]
    # Frame changes can also overwrite keyed constraint influences, shape keys,
    # custom properties, materials, cameras and other non-transform channels.
    for collection in bpy.data.bl_rna.properties:
        if collection.type!='COLLECTION':
            continue
        for item in getattr(bpy.data,collection.identifier):
            ad=getattr(item,'animation_data',None)
            if not ad:continue
            for path in set(_animation_paths(ad)):
                try:
                    value=item.path_resolve(path)
                    vector=not isinstance(value,(int,float,bool,str))
                    if vector:value=tuple(value)
                    suffix=re.search(r'(\["(?:\\.|[^"\\])*"\])$',path)
                    if suffix:
                        key=ast.literal_eval(suffix.group(1))[0]
                        parent=path[:suffix.start()]
                        states.append((item.path_resolve(parent) if parent else item,key,value,True))
                    else:
                        parent,sep,prop=path.rpartition('.')
                        states.append((item.path_resolve(parent) if sep else item,prop,value,False))
                except (ValueError,AttributeError,TypeError,KeyError):
                    require(False,"无法可靠保护动画属性，已停止轨迹取样",object=item.name,path=path)
    return states


def _restore_pose(states):
    for body,prop,value,custom in states:
        observed=body[prop] if custom else getattr(body,prop)
        if (tuple(observed) if isinstance(value,tuple) else observed)!=value:
            if custom:body[prop]=value
            else:setattr(body,prop,value)


def start(context,request):
    global _draw_handle
    require(not bpy.app.background and context.window and not context.screen.is_animation_playing,
            "交互轨迹需要已暂停的 Blender 窗口")
    require(not request.get('version'),"交互比较使用同场景的原版对象或保留的原始路径")
    job=Job(context,request)
    cancel(context)
    _tasks[job.key]=job
    if _draw_handle is None:
        _draw_handle=bpy.types.SpaceView3D.draw_handler_add(_draw,(),'WINDOW','POST_VIEW')
    def tick():
        if _tasks.get(job.key)!=job or job.status!='running':
            return None
        c=bpy.context
        if _key(c)!=job.key or c.view_layer!=job.layer or c.screen.is_animation_playing:
            job.status='cancelled'
            return None
        t=c.scene.frame_current+c.scene.frame_subframe
        try:
            state=_pose_state(c.scene)
            deadline=time.perf_counter()+.088
            while job.status=='running':
                job.sample(job.pending[len(job.order)])
                if time.perf_counter()>deadline or len(job.order)==len(job.priority):
                    break
        except Exception as exc:
            job.status,job.error='failed',str(exc)
        finally:
            if 'state' in locals():
                try:
                    at(t)
                    _restore_pose(state)
                except Exception as exc:
                    job.status,job.error='failed',str(exc)
            _redraw(c)
        return .001 if job.status=='running' else None
    job.timer=tick
    bpy.app.timers.register(tick,first_interval=.001)
    return dict(status='running',id=job.token,total=len(job.pending),priority=job.priority)


def status(context):
    job=_tasks.get(_key(context))
    return job.result() if job else dict(status='idle',count=0)


def cancel(context):
    job=_tasks.pop(_key(context),None)
    if job and job.timer and bpy.app.timers.is_registered(job.timer):
        bpy.app.timers.unregister(job.timer)
    _redraw(context)
    return dict(status='cancelled',count=len(job.order) if job else 0)


def _draw():
    context=bpy.context
    job=_tasks.get(_key(context))
    if not job or job.status in ('failed','cancelled'):
        return
    import gpu
    from gpu_extras.batch import batch_for_shader
    shader=gpu.shader.from_builtin('UNIFORM_COLOR')
    def plot(points,kind,color):
        if not points:return
        shader.bind()
        shader.uniform_float('color',COLORS[color])
        batch_for_shader(shader,kind,{'pos':points}).draw(shader)
    gpu.state.blend_set('ALPHA')
    try:
        for row in job.points:
            samples=sorted(row['samples'],key=lambda s:s['frame'])
            for field,color in [('original','original'),('position','candidate')]:
                points=[s[field] for s in samples if s[field] is not None]
                lines=[p for a,b in zip(samples,samples[1:]) if b['frame']==a['frame']+1
                       and a[field] is not None and b[field] is not None for p in (a[field],b[field])]
                gpu.state.line_width_set(2)
                plot(lines,'LINES',color)
                gpu.state.point_size_set(4)
                plot(points,'POINTS',color)
            for color,size in [('contact',7),('failed',10)]:
                gpu.state.point_size_set(size)
                plot([s['position'] for s in samples if s[color]],'POINTS',color)
    finally:
        gpu.state.blend_set('NONE')
        gpu.state.line_width_set(1)
        gpu.state.point_size_set(1)


@persistent
def _clear(*args):
    for job in _tasks.values():
        if job.timer and bpy.app.timers.is_registered(job.timer):
            bpy.app.timers.unregister(job.timer)
    _tasks.clear()


def register():
    bpy.app.handlers.load_pre.append(_clear)
    bpy.app.handlers.undo_pre.append(_clear)


def unregister():
    global _draw_handle
    _clear()
    for handlers in (bpy.app.handlers.load_pre,bpy.app.handlers.undo_pre):
        if _clear in handlers:handlers.remove(_clear)
    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle,'WINDOW')
        _draw_handle=None

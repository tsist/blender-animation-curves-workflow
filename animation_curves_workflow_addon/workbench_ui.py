"""A compact picker and cancellable mouse-driven curve adjustments."""
import bpy
from bpy.props import BoolProperty,EnumProperty,FloatProperty,PointerProperty,StringProperty
from . import workbench as w,workbench_adjust as adj,workbench_trails as trail
from .workbench_route import recipes

_ITEMS=tuple((k,v,v) for k,v in adj.TOOLS.items())
_STAR=('tween','blend_neighbor','push_pull','time_offset')
_KEYS=[('NONE','未分配','')]+[(k,k,'') for k in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ']
_HOT=[]
_REGISTERED_CLASSES=[]


def _unbind():
    while _HOT:
        km,kmi=_HOT.pop()
        km.keymap_items.remove(kmi)


def _shortcut(settings,context):
    _unbind()
    config=context.window_manager.keyconfigs.addon
    if config and settings.key!='NONE':
        km=config.keymaps.new(name='3D View',space_type='VIEW_3D')
        item=km.keymap_items.new('acw.quick_popup',settings.key,'PRESS',ctrl=settings.ctrl,
                                 alt=settings.alt,shift=settings.shift)
        _HOT.append((km,item))


class ACWQuickKeys(bpy.types.PropertyGroup):
    key:EnumProperty(name="快捷键",items=_KEYS,default='NONE',update=_shortcut)
    ctrl:BoolProperty(name='Ctrl',default=True,update=_shortcut)
    alt:BoolProperty(name='Alt',default=True,update=_shortcut)
    shift:BoolProperty(name='Shift',update=_shortcut)


class ACWQuickSettings(bpy.types.PropertyGroup):
    config:BoolProperty(name="收藏与键位")
    extras:BoolProperty(name="选择集与镜像")
    use_set:BoolProperty(name="使用选择集")
    selection:StringProperty(name="选择集",default="动作组")
    amount:FloatProperty(name="强度 / 帧",default=.5,soft_min=-1,soft_max=1,precision=3)
    overshoot:BoolProperty(name="允许过冲")
    rebound:FloatProperty(name="回弹",min=0,max=1)
    locked:StringProperty(name="锁帧",description="以逗号分隔的场景帧号")
    original:StringProperty(name="原版对象",description="可留空，优先读取改道配方")
    obstacle:StringProperty(name="障碍网格")
    clearance:FloatProperty(name="净距 mm",default=20,min=0)
    direction:EnumProperty(name="方向",items=[(v,k,k) for v,k in zip(
        ('up','left','right','front','back','down'),'上左右前后下')])
    distance:FloatProperty(name="偏移 mm",default=100,min=0)
    for i in range(4):
        __annotations__['group'+str(i)]=BoolProperty(name=adj.GROUPS[i][0])
        __annotations__['star'+str(i)]=EnumProperty(name='收藏 '+str(i+1),items=_ITEMS,default=_STAR[i])


def _range(c):
    s=c.scene
    return (s.frame_preview_start,s.frame_preview_end) if s.use_preview_range else (s.frame_start,s.frame_end)


def _locks(c):
    return [float(x) for x in c.scene.acw_quick.locked.replace('，',',').split(',') if x.strip()]


def _target(c):
    w.require(c.object,"需要活动物体")
    return dict(object=c.object.name,bone=c.active_pose_bone.name if c.mode=='POSE' and c.active_pose_bone else None)


def _request(c,tool,amount):
    s=c.scene.acw_quick
    a,b=_range(c)
    req=dict(object=_target(c)['object'],tool=tool,command='adjust',start=a,end=b,locks=_locks(c),
             amount=amount,overshoot=s.overshoot,rebound=s.rebound if s.overshoot else 0.)
    if s.use_set:
        req['selection']=s.selection
        return req
    ad=c.object.animation_data
    w.require(w.binding(ad),"请选择已绑定活动动作的物体")
    _,bag=w._bag(ad.action,ad.action_slot.identifier)
    bones=tuple(p.path_from_id()+'.' for p in c.selected_pose_bones or ())
    rows=[]
    for f in bag.fcurves:
        if f.lock or f.mute or (bones and not f.data_path.startswith(bones)):continue
        if f.data_path.rsplit('.',1)[-1] not in ('location','rotation_euler','rotation_quaternion','scale'):continue
        keys=[k.co.x for k in f.keyframe_points if a<=k.co.x<=b]
        if len(keys)<2:continue
        selected=[k.co.x for k in f.keyframe_points if k.select_control_point and a<=k.co.x<=b]
        rows.append((f,keys,selected))
    w.require(rows,"请选择包含变换键的曲线或骨骼")
    focus=[x for x in rows if x[2]] or [x for x in rows if x[0].select] or rows
    a=max(keys[0] for f,keys,sel in focus)
    b=min(keys[-1] for f,keys,sel in focus)
    w.require(a<b,"选中通道没有共同编辑区间")
    req.update(start=a,end=b,channels=[dict(path=f.data_path,index=f.array_index,
                 frames=[t for t in selected if a<=t<=b]) for f,keys,selected in focus])
    return req


def _protect(c):
    w.require(not c.screen or not c.screen.is_animation_playing,"请先暂停播放")
    states=trail._pose_state(c.scene)
    try:
        w.at(c.scene.frame_current+c.scene.frame_subframe)
        for body,prop,value,custom in states:
            observed=body[prop] if custom else getattr(body,prop)
            if isinstance(value,tuple):observed=tuple(observed)
            w.require(observed==value,"存在未打键手调，请先保存姿态或使用现场交接")
    finally:
        trail._restore_pose(states)


class ACW_OT_quick_adjust(bpy.types.Operator):
    bl_idname='acw.quick_adjust'
    bl_label='拖动调节'
    bl_description='移动鼠标水平预览，Shift 微调，左键或回车确认，右键或 Esc 取消'
    bl_options={'UNDO','BLOCKING'}
    tool:EnumProperty(items=_ITEMS)
    amount:FloatProperty(default=.5)
    drag:BoolProperty(default=True)

    def execute(self,c):
        try:
            _protect(c)
            w.apply(c,_request(c,self.tool,self.amount))
            return {'FINISHED'}
        except Exception as e:
            self.report({'ERROR'},str(e))
            return {'CANCELLED'}

    def invoke(self,c,event):
        if not self.drag:return self.execute(c)
        try:
            _protect(c)
            self.req=_request(c,self.tool,self.amount)
            self.item=c.object
            ad=self.item.animation_data
            self.origin=ad.action
            self.slot=ad.action_slot.identifier
            self.started=self.origin.name
            self.snapshot=w._all_slots(self.origin)
            self.x=event.mouse_x
            self.temp=None
            self.frame=c.scene.frame_current+c.scene.frame_subframe
            self.amount=0.
            self.preview(c)
            c.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except Exception as e:
            if hasattr(self,'temp'):self.finish(c)
            self.report({'ERROR'},str(e))
            return {'CANCELLED'}

    def preview(self,c):
        req=adj.prepare(dict(self.req,amount=self.amount))
        ad=self.item.animation_data
        if not self.temp:
            self.temp=w.fork(ad,'临时预览')
            self.temp.use_fake_user=False
            w.bind(ad,self.temp,self.slot)
        _,source=w._bag(self.origin,self.slot)
        _,dest=w._bag(self.temp,self.slot)
        for i,ch in enumerate(req['channels']):
            address=ch['path'],ch['index']
            original=w.curve(source,address)
            states=adj.plan(original,req,ch,i,lambda t:t,req['start'],req['end'],req['locks'],source)
            w.write(w.curve(dest,address),states)
        self.item.update_tag()
        w.at(self.frame)
        c.area.header_text_set(f"{adj.TOOLS[self.tool]}   {self.amount:+.3f}    左键确认 · Esc 撤回 · Shift 微调")

    def finish(self,c):
        if self.temp:
            ad=self.item.animation_data
            if ad and ad.action==self.temp:
                chosen=ad.action_slot.identifier if ad.action_slot else None
                if chosen and chosen in self.origin.slots:
                    w.bind(ad,self.origin,chosen)
                elif chosen is None:
                    ad.action=self.origin
                    ad.action_slot=None
                # A new slot created on the preview has no source counterpart.
                # Keep that new binding intact instead of rebinding another slot.
            if not self.temp.users:bpy.data.actions.remove(self.temp)
            self.temp=None
            self.item.update_tag()
            w.at(self.frame)
        if c.area:c.area.header_text_set(None)

    def cancel(self,c):
        self.finish(c)

    def modal(self,c,event):
        try:
            if event.type in ('ESC','RIGHTMOUSE','WINDOW_DEACTIVATE'):
                self.finish(c)
                return {'CANCELLED'}
            ad=self.item.animation_data
            w.require(ad and ad.action==self.temp and ad.action_slot and ad.action_slot.identifier==self.slot,
                      "预览期间动作或槽已切换，保留新绑定并停止确认")
            if event.type=='MOUSEMOVE':
                dx=event.mouse_x-self.x
                self.x=event.mouse_x
                limit=4. if self.req['overshoot'] else 1.
                time=self.tool in ('time_offset','stagger')
                if time:limit=100.
                self.amount=max(-limit,min(limit,self.amount+dx*(.04 if time else .006)*(.1 if event.shift else 1.)))
                self.preview(c)
            if event.type in ('LEFTMOUSE','RET','NUMPAD_ENTER') and event.value=='PRESS':
                w.require(w._all_slots(self.origin)==self.snapshot,
                          "预览时源动作或绑定已变化")
                self.finish(c)
                w.apply(c,dict(self.req,amount=self.amount))
                return {'FINISHED'}
            return {'RUNNING_MODAL'}
        except Exception as e:
            self.finish(c)
            self.report({'ERROR'},str(e))
            return {'CANCELLED'}


class ACW_OT_quick_task(bpy.types.Operator):
    bl_idname='acw.quick_task'
    bl_label='动画操作'
    bl_options={'UNDO'}
    action:StringProperty()

    def execute(self,c):
        try:
            s=c.scene.acw_quick
            op=self.action
            a,b=_range(c)
            if op=='cancel':trail.cancel(c)
            elif op=='trail':
                targets=[dict(object=c.object.name,bone=p.name) for p in c.selected_pose_bones or ()]
                targets.extend(dict(object=o.name) for o in c.selected_objects if o!=c.object or not targets)
                if s.original:
                    for t in targets:t['original']=s.original
                trail.start(c,dict(start=a,end=b,targets=targets))
            elif op=='save':
                req=_request(c,'tween',0.)
                w.require('channels' in req,"保存新集合前请关闭使用选择集")
                adj.selections(dict(req,operation='save',name=s.selection,bones=[p.name for p in c.selected_pose_bones or ()]))
            elif op=='select':
                entry=adj.selections({})['selections'].get(s.selection)
                w.require(entry and c.object.name==entry['object'],"请激活选择集的对象")
                if c.object.pose:
                    for p in c.object.pose.bones:p.select=p.name in entry['bones']
                ad=c.object.animation_data
                _,bag=w._bag(ad.action,ad.action_slot.identifier)
                for fc in bag.fcurves:
                    channel=next((x for x in entry['channels'] if x['path']==fc.data_path and x['index']==fc.array_index),None)
                    fc.select=channel is not None
                    for k in fc.keyframe_points:k.select_control_point=bool(channel and (not channel.get('frames') or k.co.x in channel['frames']))
                s.use_set=True
            else:
                _protect(c)
                target=_target(c)
                if op=='route':
                    w.apply(c,dict(target,command=op,start=a,end=b,locks=_locks(c),direction=s.direction,
                            obstacles=[s.obstacle] if s.obstacle else [],clearance_mm=s.clearance,offset_mm=s.distance))
                else:
                    w.require(op in ('recompute','restore'),"操作无效")
                    name=c.object.get('_acw_owner',target['object'])
                    w.apply(c,dict(command=op,object=name))
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}


def _button(layout,tool,s):
    row=layout.row(align=True)
    row.operator('acw.quick_adjust',text=adj.TOOLS[tool],icon='ARROW_LEFTRIGHT').tool=tool
    op=row.operator('acw.quick_adjust',text='',icon='CHECKMARK')
    op.tool,op.amount,op.drag=tool,s.amount,False


def _fold(layout,s,prop):
    enabled=getattr(s,prop)
    layout.prop(s,prop,emboss=False,icon='TRIA_DOWN' if enabled else 'TRIA_RIGHT')
    return enabled


def _task(row,name,label):
    row.operator('acw.quick_task',text=label).action=name


class ACW_OT_quick_popup(bpy.types.Operator):
    bl_label='动画快速调节'
    bl_idname='acw.quick_popup'

    def execute(self,c):
        # Blender draws the custom operator UI only with an execute callback.
        return {'CANCELLED'}

    def invoke(self,c,event):
        return c.window_manager.invoke_popup(self,width=312)

    def draw(self,c):
        s=c.scene.acw_quick
        layout=self.layout
        layout.operator_context='INVOKE_DEFAULT'
        layout.prop(s,'amount',slider=True)
        for i in range(4):_button(layout,getattr(s,'star'+str(i)),s)
        for i,(label,pairs) in enumerate(adj.GROUPS):
            if _fold(layout,s,'group'+str(i)):
                box=layout.box()
                for tool,_ in pairs:_button(box,tool,s)
        if _fold(layout,s,'extras'):
            box=layout.box()
            box.prop(s,'selection')
            row=box.row(align=True)
            _task(row,'save','保存选择集')
            _task(row,'select','选中')
            box.prop(s,'use_set')
            for tool in ('mirror','global_offset'):_button(box,tool,s)
        if _fold(layout,s,'config'):
            box=layout.box()
            for i in range(4):box.prop(s,'star'+str(i))
            key=c.window_manager.acw_quick_keys
            box.prop(key,'key')
            row=box.row(align=True)
            for prop in ('ctrl','alt','shift'):row.prop(key,prop,toggle=True)
        layout.prop(s,'locked')
        layout.prop(s,'overshoot')
        if s.overshoot:layout.prop(s,'rebound',slider=True)


class ACW_PT_quick(bpy.types.Panel):
    bl_label='调键与运动轨迹'
    bl_space_type='VIEW_3D'
    bl_region_type='UI'
    bl_category='A·动画'
    bl_order=1

    def draw(self,c):
        layout=self.layout
        s=c.scene.acw_quick
        layout.operator('acw.quick_popup',icon='IPO_BEZIER')
        row=layout.row(align=True)
        _task(row,'trail','所选轨迹')
        _task(row,'cancel','取消 / 清除')
        job=trail._tasks.get(trail._key(c))
        if job:
            layout.label(text=job.error or f"{len(job.order)} / {len(job.pending)} · 蓝原版 绿候选")
            layout.label(text="黄接触 · 红超差")
        layout.prop_search(s,'original',c.scene,'objects')
        layout.prop_search(s,'obstacle',c.scene,'objects')
        layout.prop(s,'direction')
        row=layout.row(align=True)
        row.prop(s,'clearance')
        row.prop(s,'distance')
        row=layout.row(align=True)
        _task(row,'route','空间改道')
        _task(row,'recompute','按柄重算')
        _task(layout,'restore','恢复上一版')


def register():
    for cls in (ACWQuickKeys,ACWQuickSettings,ACW_OT_quick_adjust,ACW_OT_quick_task,ACW_OT_quick_popup,ACW_PT_quick):
        bpy.utils.register_class(cls)
        _REGISTERED_CLASSES.append(cls)
    bpy.types.Scene.acw_quick=PointerProperty(type=ACWQuickSettings)
    bpy.types.WindowManager.acw_quick_keys=PointerProperty(type=ACWQuickKeys)


def unregister():
    _unbind()
    for owner,prop in ((bpy.types.Scene,'acw_quick'),(bpy.types.WindowManager,'acw_quick_keys')):
        if hasattr(owner,prop):delattr(owner,prop)
    while _REGISTERED_CLASSES:bpy.utils.unregister_class(_REGISTERED_CLASSES.pop())

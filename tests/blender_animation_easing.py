"""Run in a clean Blender 5.3 background process. No user file is saved."""
from pathlib import Path
import json
import math
import sys
import time

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from animation_curves_workflow_addon import easing as engine
from animation_curves_workflow_addon import easing_curves as curves, easing_presets as presets
from animation_curves_workflow_addon import native

C = bpy.context
results = {}


def call(command="apply", **kw):
    return engine.apply(C, {"command":command, **kw})


def make(name, pairs, axes=1, linear=True):
    o = bpy.data.objects.new(name,None)
    C.scene.collection.objects.link(o)
    C.view_layer.update()
    for f,v in pairs:
        for i in range(axes):
            o.location[i] = v if i == 0 else v*v/10
            o.keyframe_insert(data_path="location", index=i, frame=f)
    if linear:
        for i in range(axes):
            curve = fc(o,i)
            for k in curve.keyframe_points:
                k.interpolation = 'LINEAR'
            curve.update()
    return o


def ch(o, i=0, frames=()):
    return dict(object=o.name, path="location", index=i, frames=list(frames))


def fc(o,i=0):
    return engine._bag(*engine._binding(o))[1].fcurves.find("location",index=i)


def pairs(o):
    return [tuple(k.co) for k in fc(o).keyframe_points]


def rejected(test, part):
    try:
        test()
    except (native.WorkflowError, ValueError) as error:
        assert part in str(error), str(error)
    else:
        raise AssertionError("Expected rejection: " + part)


def case(func):
    start = time.perf_counter()
    func()
    assert not call("status")["active"]
    results[func.__name__] = round(time.perf_counter()-start, 4)
    print("OK",func.__name__,flush=True)


@case
def selection_protection_and_cancel():
    a = make("Segment", [(1,1),(6,2),(12,6),(21,4),(33,-1),(41,6)],linear=False)
    source = engine._binding(a)
    outside = {t:fc(a).evaluate(t) for t in (1,3,8,11,22,28,32)}
    initial = len(bpy.data.actions)
    request = dict(channels=[ch(a,0,[1,6,21,33])],mode="handles",preset="quick_stop")
    call("preview",**request)
    call("validate")
    assert len(pairs(a))==6
    for t in (8,11):
        assert math.isclose(outside[t],fc(a).evaluate(t),abs_tol=1e-5)
    assert not math.isclose(outside[3],fc(a).evaluate(3),abs_tol=1e-5)
    old = engine._binding(a)
    rejected(lambda:call("preview",mode="bad"), "方式")
    assert engine._binding(a)==old
    call("compare")
    assert engine._binding(a)==source
    call("preview",**request,options={"strength":0})
    assert engine._fingerprint(*engine._binding(a))==engine._fingerprint(*source)
    call("cancel")
    assert engine._binding(a)==source and len(bpy.data.actions)==initial


@case
def fixed_pose_and_fractional_locks():
    a = make("Protected",[(1,0),(9,1),(17,3),(29,5)])
    req = dict(channels=[ch(a)],start=3,end=24,locks=[9,11.5],mode="rebuild",preset="ease_in")
    k = fc(a).evaluate(11.5)
    result=call(**req)
    assert result["counts"]["replaced"]==1 and (9,1) in pairs(a)
    assert math.isclose(fc(a).evaluate(11.5),k,abs_tol=1e-5)
    assert 17 not in dict(pairs(a))
    assert math.isclose(fc(a).evaluate(2),.125,abs_tol=1e-6)


@case
def timing_and_dense():
    a = make("Timing",[(1,0),(10,4),(25,2)],linear=False)
    samples = [fc(a).evaluate(t/4) for t in range(4,101)]
    req = dict(channels=[ch(a)],start=1,end=25)
    call(mode="stamp",timing=[1,5.5,14,25],**req)
    assert max(abs(v-fc(a).evaluate(t/4)) for t,v in enumerate(samples,4))<2e-5
    assert call("capture_timing",**req)["timing"]==[1,5.5,10,14,25]
    rejected(lambda:call(mode="retime",timing=[1,4,11,18,25],locks=[10],**req),"锁定")
    call(mode="retime",timing=[1,4,11,18,25],**req)
    assert (11,4) in pairs(a)
    b = make("Dense",[(x,math.sin(x)) for x in range(1,42)])
    before = pairs(b)
    call(mode="dense",preset="ease_in",channels=[ch(b)],start=1,end=41,locks=[21])
    assert pairs(b)[20]==before[20] and pairs(b)[10][0]>11
    assert [k[1] for k in pairs(b)]==[k[1] for k in before]
    rejected(lambda:curves.ordered([50000.,50000.00001]),"重合")


@case
def transfer_and_partial_mapping():
    s=make("From",[(0,0),(1,2),(4,1)])
    shape=call("capture",channels=[ch(s)],start=0,end=4)["shape"]
    for first,last,peak in [(8,20,11),(20,44,26)]:
        a=make("To",[(first,4),(last,2)])
        call(mode="add",preset=shape,allow_overshoot=True,channels=[ch(a)],start=first,end=last)
        assert (peak,0) in pairs(a)
    b=make("Mapped",[(1,0),(8,1),(10,4),(13,3),(21,2)])
    req=dict(channels=[ch(b)],start=1,end=21,mode="add",preset=shape,allow_overshoot=True)
    rejected(lambda:call(**req),"对应")
    original=pairs(b)
    call(mapping=[[1,10]],**req)
    assert pairs(b)==original
    up=make("Up",[(1,5),(8,7),(20,5)])
    sh=call("capture",channels=[ch(up)],start=1,end=20)["shape"]
    down=make("Back",[(1,10),(20,10)])
    call(mode="add",preset=sh,channels=[ch(down)],start=1,end=20)
    assert (8,12) in pairs(down)


@case
def overshoot_and_limits():
    a=make("Overshoot",[(1,0),(20,3)])
    shape=presets.profile("linear")
    shape["points"][0]["right"][1]=3
    req=dict(channels=[ch(a)],mode="handles",preset=shape,start=1,end=20)
    rejected(lambda:call(**req),"越界")
    reply=call(**req,allow_overshoot=True)
    assert any("帧" in w for w in reply["warnings"])
    cam=bpy.data.cameras.new("Lens")
    for t,v in [(1,10),(20,1)]:
        cam.lens=v
        cam.keyframe_insert(data_path="lens",frame=t)
    request=dict(channels=[dict(owner_type="CAMERA",object=cam.name,path="lens")],start=1,end=20,
                 mode="add",preset="overshoot",allow_overshoot=True,options={"amplitude":.5})
    rejected(lambda:call(**request),"属性范围")


@case
def linked_slots_and_drivers():
    a=make("Shared",[(1,0),(21,2)],2)
    source, slot = engine._binding(a)
    b=a.copy()
    C.scene.collection.objects.link(b)
    extra=source.slots.new("OBJECT","AnotherSlot")
    bag=source.layers[0].strips[0].channelbag(extra,ensure=True)
    bag.fcurves.new("location",index=2).keyframe_points.insert(5,3)
    other=engine._fingerprint(source,extra.identifier)
    req=dict(channels=[ch(a,i) for i in (0,1)],start=1,end=21)
    fc(a,1).lock=True
    rejected(lambda:call(**req),"锁定")
    fc(a,1).lock=False
    a.driver_add("location",1)
    rejected(lambda:call(**req),"驱动")
    a.driver_remove("location",1)
    call(**req)
    assert engine._binding(b)==(source,slot)
    assert engine._fingerprint(engine._binding(a)[0],extra.identifier)==other
    assert fc(a).evaluate(5)!=fc(b).evaluate(5)


@case
def quaternion_and_linked_progress():
    a=make("Path",[(1,0),(11,4),(21,3)],2,False)
    y = fc(a,1)
    y.keyframe_points.remove(y.keyframe_points[1])
    y.update()
    for f in (1,21):
        a.rotation_quaternion=(1,0,0,(f-1)*.05)
        a.keyframe_insert(data_path="rotation_quaternion",frame=f)
    q=[dict(object=a.name,path="rotation_quaternion",index=i) for i in range(4)]
    rejected(lambda:call(channels=q[:3],start=1,end=21),"四元数")
    result=call(channels=[ch(a),ch(a,1),*q],start=1,end=21)
    assert result["max_path_error"]<.000065 and 11 in [k.co.x for k in fc(a,1).keyframe_points]


@case
def save_record_conflict_and_batch_rollback():
    a=make("First",[(1,0),(11,1)])
    b=make("Second",[(1,1),(11,2)])
    requests=[dict(channels=[ch(obj)],start=1,end=11,preset="ease_out") for obj in (a,b)]
    origin=engine._binding(a)
    count=len(bpy.data.actions)
    scene=C.scene
    if engine._RECORD in scene:
        del scene[engine._RECORD]
    rejected(lambda:call("batch", requests=[requests[0],dict(requests[1],mode="bad")]),"方式")
    assert len(bpy.data.actions)==count and engine._binding(a)==origin and engine._RECORD not in scene
    call("batch",requests=requests)
    assert call("reopen",object=a.name)["request"]["channels"][0]["object"]==a.name
    call("cancel")
    fc(b).keyframe_points[-1].co.y=3
    assert call("reopen")["status"]=="conflict"
    call("reopen",basis="source")
    assert pairs(b)[-1][1]==2
    call("cancel")
    call("reopen",basis="current")
    assert pairs(b)[-1][1]==3
    call("cancel")


@case
def second_slot_and_group_edits():
    obj=make("SlotRecovery",[(1,0),(21,1)])
    action,slot=engine._binding(obj)
    extra=action.slots.new("OBJECT","EditMe")
    extra_id=extra.identifier
    bag=action.layers[0].strips[0].channelbag(extra,ensure=True)
    bag.fcurves.new("location",index=0).keyframe_points.insert(5,3)
    call("preview",channels=[ch(obj)],start=1,end=21)
    result=engine._binding(obj)[0]
    engine._bind(obj,result,extra_id)
    fc(obj).keyframe_points[0].co.y=41
    rejected(lambda:call("commit"),"绑定")
    call("cancel")
    assert engine._binding(obj)==(result,extra_id) and pairs(obj)==[(5,41)]
    engine._bind(obj,action,slot)
    call("preview",channels=[ch(obj)],start=1,end=21)
    result=engine._binding(obj)[0]
    fc(obj).group.lock=True
    rejected(lambda:call("commit"),"手调")
    call("cancel")
    assert result.use_fake_user and engine._binding(obj)==(action,slot)


@case
def disconnected_resume_and_rename():
    obj=make("TwoSpans",[(f,f/10) for f in range(0,51,10)])
    call(channels=[ch(obj,0,[0,10,40,50])],mode="handles",preset="quick_stop")
    obj.name="ChangedObject"
    assert call("reopen",object=obj.name)["status"]=="preview"
    call("cancel")
    fc(obj).keyframe_points[2].co.y=2.2
    source=[fc(obj).evaluate(t) for t in range(11,40)]
    assert call("reopen",object=obj.name)["status"]=="conflict"
    call("reopen",object=obj.name,basis="current")
    call("commit")
    assert max(abs(v-fc(obj).evaluate(t)) for t,v in enumerate(source,11))<1e-5


@case
def dense_irregular_axes():
    obj=make("Diagonal",[(1,0),(11,1),(21,2)],3)
    x=fc(obj)
    x.keyframe_points.remove(x.keyframe_points[1])
    x.update()
    for i,k in enumerate(fc(obj,1).keyframe_points):
        k.co.y=i
    call(channels=[ch(obj,i) for i in range(3)],start=1,end=21,preset="ease_in",mode="dense")
    assert max(abs(fc(obj).evaluate(i/2)-fc(obj,1).evaluate(i/2)) for i in range(2,43))<1e-5


@case
def subframe_shape_key_limits():
    o=bpy.data.objects["Cube"]
    o.shape_key_add(name="Basis")
    key=o.shape_key_add(name="Smile")
    for frame,value in [(1,.8),(21,.9)]:
        key.value=value
        key.keyframe_insert(data_path='value',frame=frame)
    address=dict(owner_type="KEY",object=o.data.shape_keys.name,path=key.path_from_id("value"))
    shape=presets.profile("linear")
    shape["points"][0]["right"]=[0,8]
    shape["points"][1]["left"]=[0,-4]
    rejected(lambda:call(channels=[address],mode="handles",preset=shape,
                         start=1,end=21,allow_overshoot=True),"属性范围")


@case
def hold_between_frames_and_finger_slip():
    data=bpy.data.armatures.new("Hand")
    actor=bpy.data.objects.new("HoldActor",data)
    C.scene.collection.objects.link(actor)
    C.view_layer.update()
    C.view_layer.objects.active=actor
    actor.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    palm=data.edit_bones.new("Palm")
    palm.tail=(0,1,0)
    finger=data.edit_bones.new("Digit")
    finger.head=(0,1,0)
    finger.tail=(0,2,0)
    finger.parent=palm
    bpy.ops.object.mode_set(mode="OBJECT")
    b=actor.pose.bones['Digit']
    for t,x in [(1,0),(10,.8)]:
        b.location.x=x
        b.keyframe_insert(data_path="location",frame=t,index=0)
    prop=make("Held",[(1,0),(1.5,0),(10,0)])
    contact=[dict(object=actor.name,bone="Palm",prop=prop.name,start=1,end=10)]
    channel=dict(object=actor.name,path=b.path_from_id("location"),index=0)
    rejected(lambda:call(channels=[channel],mode="handles",start=1,end=10,
                         contacts=contact,preset="quick_stop"),"Digit")
    src=make("Spike",[(1,0),(2,.1),(3,0)])
    shape=call("capture",channels=[ch(src)],start=1,end=3)["shape"]
    rejected(lambda:call(channels=[ch(prop)],mode="add",preset=shape,start=1,end=1.5,
                         contacts=contact),"1.25")
    assert fc(prop).evaluate(1.25)==0


print(json.dumps({"blender":bpy.app.version_string,"build":bpy.app.build_hash.decode(),
                  "passed":len(results),"seconds":results},sort_keys=True))

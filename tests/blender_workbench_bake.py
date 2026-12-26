# SPDX-License-Identifier: GPL-3.0-or-later
import bpy, sys, math, json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from animation_curves_workflow_addon import production_operations as prod
from animation_curves_workflow_addon.workbench import at, errors, matrix
C=bpy.context
s=C.scene
s.unit_settings.scale_length=10
o=s.objects['Cube']
for i, vals in enumerate(([0,.33,.2,.72,1],[0,-.1,.22,.16,0],[.1,.22,.03,.15,.1])):
    for t,x in zip((1,4,8,13,17),vals):
        o.location[i]=x
        o.rotation_euler[i]=x*2.1
        o.keyframe_insert("location",index=i,frame=t)
        o.keyframe_insert("rotation_euler",index=i,frame=t)
req=dict(op='workbench',command='bake',object=o.name,start=1,end=17,bones=[])
try:
    prod.apply(C,dict(req,max_substeps=1))
    raise AssertionError("expected density guard")
except Exception as e:
    assert getattr(e,'code',None)=='VALIDATION_FAILED',str(e)
for op in ('workbench','easing'):
    try:
        result=prod.apply(C,dict(req,op=op))
    except Exception as e:
        print(e.details,flush=True)
        raise
    dup=s.objects[result["object"]]
    E=[]
    for i in range(16*93+1):
        at(1+i/93)
        E.append(errors(matrix(o),matrix(dup)))
    peak=[max(x) for x in zip(*E)]
    print(op,json.dumps(result,ensure_ascii=False),peak,flush=True)
    assert peak[0]<=.1 and peak[1]<=.02, peak


def check_multi_target_requests():
    # The public trail and native APIs take lists, without a primary object.
    # Only exercise native conversion in a disposable, saved factory scene.
    import tempfile
    assert bpy.app.background and not bpy.data.filepath
    second = bpy.data.objects.new("Parcel", None)
    s.collection.objects.link(second)
    for f, x in ((1, 1), (8, 2), (17, 3)):
        second.location.x = x
        second.keyframe_insert("location", index=0, frame=f)
    names = [o.name, second.name]
    s.frame_set(8)
    info = prod.apply(C, dict(op="workbench", command="inspect", target=dict(object=o.name)))
    assert info["active"]["action"] == o.animation_data.action.name
    trail = prod.apply(C, dict(op="workbench", command="trail", start=1, end=17,
                               frame=8, targets=[dict(object=n) for n in names]))
    assert trail["complete"] and [p["object"] for p in trail["points"]] == names
    assert trail["points"][1]["samples"][7]["position"][0] == 2
    assert s.frame_current == 8
    with tempfile.TemporaryDirectory() as folder:
        scratch = Path(folder) / "two.blend"
        assert bpy.ops.wm.save_as_mainfile(filepath=str(scratch)) == {"FINISHED"}
        result = prod.apply(C, dict(op="workbench", command="native", objects=names,
                                    start=1, end=17, include_muted=False))
        assert result["passed"] and set(result["objects"]) == set(names)
        assert result["peak_mm"] <= .1 and result["peak_deg"] <= .02


check_multi_target_requests()
print("OK multi-target trail and native export")

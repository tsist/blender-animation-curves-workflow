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

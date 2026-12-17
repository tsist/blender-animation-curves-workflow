# SPDX-License-Identifier: GPL-3.0-or-later
"""Native animation channels, isolated users, signed sliders and restores."""
import bpy,sys,json,math,traceback
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from animation_curves_workflow_addon import workbench as w,workbench_adjust as sliders
C=bpy.context

ob=C.object
for i in range(1,26,2):
    ob.location=(i/50+math.sin(i*.72)*.022,i/80 if i<13 else 13/80+(i-13)/32,.20)
    ob.keyframe_insert(data_path='location',frame=i)
ad=ob.animation_data
source=ad.action
_,bag=w._bag(source,ad.action_slot.identifier)
for fc in bag.fcurves:
    for k in fc.keyframe_points:k.interpolation='LINEAR'
    fc.update()
hashes=w._all_slots(source)
other=ob.copy()
C.collection.objects.link(other)
w.at(3)
res={}
for tool in list(sliders.TOOLS)[:16]+['global_offset']:
    for amount in [.38,-.41]:
        req=dict(command='adjust',tool=tool,object=ob.name,start=1,end=25,amount=amount,locks=[13],
                 channels=[dict(path='location',index=i) for i in (0,1)])
        key=tool+str(amount)
        try:
            r=w.apply(C,req)
            assert r['status']=='committed' and r['peak_mm']<=.1
            assert ad.action!=source and other.animation_data.action==source and w._all_slots(source)==hashes
            res[key]=dict(keys=r['channels'],mm=r['peak_mm'])
            w.apply(C,dict(command='restore',object=ob.name))
            assert ad.action==source
        except Exception:
            res[key]=traceback.format_exc()
            assert ad.action==source
print(json.dumps(res,ensure_ascii=False,indent=2))
assert all(type(x)==dict for x in res.values()),[k for k,v in res.items() if isinstance(v,str)]

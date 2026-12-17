# SPDX-License-Identifier: GPL-3.0-or-later
import sys, json, bpy
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from animation_curves_workflow_addon import production_operations as prod
from animation_curves_workflow_addon.workbench import at, matrix, errors, _bag
C=bpy.context
o=C.scene.objects['Cube']
for t,x in [(1,0.),(7,.2),(12,.8),(17,1.)]:
    o.location.x=x
    o.keyframe_insert('location',index=0,frame=t)
ad=o.animation_data
act=ad.action
slot=ad.action_slot
sibling=act.slots.new(id_type='OBJECT',name='Other')
bag=act.layers[0].strips[0].channelbag(sibling,ensure=True)
fc=bag.fcurves.new('location',index=1)
fc.keyframe_points.insert(1,.2)
fc.keyframe_points.insert(17,2)
for other,s in [('Same',slot),('Other',sibling)]:
    ob=bpy.data.objects.new(other,None)
    C.scene.collection.objects.link(ob)
    od=ob.animation_data_create()
    od.action=act
    od.action_slot=s
ad.action=None
t=ad.nla_tracks.new()
s=t.strips.new("walk",1,act)
s.action_slot=slot
s.scale=1.375
s.repeat=3
s.frame_start_raw=1.25
s.frame_end_raw=67.25
s.use_animated_influence=True
f=s.fcurves[0]
f.keyframe_points.clear()
for x,v in [(1,.2),(25,.6),(46,.85),(67,.3)]:
    f.keyframe_points.insert(x,v)
req=dict(op='workbench',command='ease',object=o.name,track=t.name,strip=s.name,action=act.name,slot=slot.identifier,
         cycle=2,start=24.625,end=43.875,locks=[34.25],channels=[dict(path="location",index=0)],preset='ease_in')
def sample():
    rows={}
    for i in range(69*16+1):
        at(i/16)
        rows[i/16]=[matrix(C.scene.objects[n]) for n in ('Cube','Same','Other')]
    return rows
def run(req):
    try:
        return prod.apply(C,req)
    except Exception as e:
        print(getattr(e,'details',None),flush=True)
        raise
old=sample()
x=run(req)
print('OK',x['strip'],x['peak_mm'],x['local'])
new=sample()
peak=inner=0
for frame,row in old.items():
    for i,m in enumerate(row):
        p,r=errors(m,new[frame][i])
        if i or frame<=req["start"] or frame>=req["end"] or frame==34.25:
            peak=max(p,peak)
        else: inner=max(p,inner)
print("Outer/inner mm",peak,inner,flush=True)
assert peak<.1 and inner>1
restore=dict(op='workbench',command='restore',object=o.name,version='latest',start=req['start'],end=req['end'])
y=run(restore)
assert len(t.strips)==1
recovered=sample()
restored=max(errors(m,recovered[frame][i])[0] for frame,row in old.items() for i,m in enumerate(row))
print("Restored",restored,flush=True)
assert restored < .1

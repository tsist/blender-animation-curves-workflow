"""Read evaluated C94 samples. Scene frames in, seconds/metres out."""
from math import floor, isfinite
from mathutils.bvhtree import BVHTree
from .c94 import require, ownership, switches, topology


def metres(matrix, scale):
    m=matrix.copy()
    m.translation*=scale
    return [list(row) for row in m]


def point_sites(binding,dg,surfaces=()):
    """One evaluated skin and one BVH per requested surface. Do not infer support."""
    c=binding.context
    k=c.scene.unit_settings.scale_length
    ev=binding.skin.evaluated_get(dg)
    require(topology(ev.data)==binding.report["identity"]["topology"],"skin topology changed")
    trees={}
    for name in surfaces:
        obj=c.view_layer.objects.get(name)
        require(obj and obj.type=="MESH" and obj!=binding.skin,"expected external mesh "+name)
        ob=obj.evaluated_get(dg)
        require(len(ob.data.polygons)>0,"empty external surface")
        trees[name]=BVHTree.FromPolygons([k*(ob.matrix_world@v.co) for v in ob.data.vertices],
                                        [tuple(p.vertices) for p in ob.data.polygons])
    out={}
    for key,site in binding.report["sites"].items():
        p,a,b=[k*(ev.matrix_world@ev.data.vertices[j].co) for j in site["patch"]]
        n=(a-p).cross(b-p)
        require(n.length>1.e-12,"collapsed landmark triangle")
        contacts={}
        for name,tree in trees.items():
            near,normal,face,distance=tree.find_nearest(p)
            require(near is not None and normal.length>.99,"degenerate target")
            contacts[name]=dict(point=list(near),normal=list(normal),face=face,
                                gap_m=(p-near).dot(normal),distance_m=distance)
        out[key]=dict(point=list(p),normal=list(n.normalized()),surfaces=contacts)
    return out


def snapshot(binding, *, surfaces=(), mesh=True):
    c=binding.context
    dg=c.evaluated_depsgraph_get()
    r=binding.rig.evaluated_get(dg)
    W=r.matrix_world
    k=c.scene.unit_settings.scale_length
    ctrl={}
    for role,name in binding.report["controls"].items():
        b=r.pose.bones[name]
        ctrl[role]=dict(world=metres(W@b.matrix,k),basis=metres(b.matrix_basis,k))
    points={}
    for role,name in binding.report["deform"].items():
        b=r.pose.bones[name]
        points[role]=dict(head=list(k*(W@b.head)),tail=list(k*(W@b.tail)),
                          world=metres(W@b.matrix,k))
    return dict(controls=ctrl,endpoints=points,switches=switches(r,binding.pose),
                sites=point_sites(binding,dg,surfaces) if mesh else None)


def sample_take(binding,times,surfaces=(),*,mesh_frames=None):
    """Preserve the original subframe even on invalid geometry or a cancelled run."""
    scene=binding.context.scene
    require(scene.name==binding.report["scene"] and
            binding.context.view_layer.name==binding.report["view_layer"],"context changed")
    require((scene.render.fps,scene.render.fps_base,scene.unit_settings.scale_length,
             list(scene.gravity),scene.use_gravity)==tuple(binding.report[k] for k in
             ("fps","fps_base","units_m","gravity","gravity_enabled")), "clock, scale or gravity changed")
    require(ownership(binding.rig)==binding.report["ownership"],"stale NLA binding")
    frames=list(times)
    require(frames and all(type(f) in (int,float) and isfinite(f) and -1048574<=f<=1048574
                           for f in frames) and all(b>a for a,b in zip(frames,frames[1:])),
            "expected increasing finite scene frames")
    dense=set(frames if mesh_frames is None else mesh_frames)
    require(dense.issubset(frames),"landmark request outside sample times")
    initial=scene.frame_current,scene.frame_subframe
    render=scene.render
    require(render.fps>0 and render.fps_base>0,"invalid fps")
    data=[]
    try:
        for f in frames:
            scene.frame_set(floor(f),subframe=f-floor(f))
            row=snapshot(binding,surfaces=surfaces,mesh=f in dense)
            row.update(frame=f,seconds=(f-frames[0])*render.fps_base/render.fps)
            data.append(row)
    finally:
        scene.frame_set(initial[0],subframe=initial[1])
    return data

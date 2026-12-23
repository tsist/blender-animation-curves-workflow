"""S01. Distinguish travel, torso, pelvis and evaluated anatomy on C94."""
from dataclasses import dataclass
from hashlib import sha256
from array import array
from mathutils import Vector
import math
from ..fullbody_pose import rig_adapter as pose
try:
    from ..video_mocap_rig import probe, skins
except ImportError:
    def skins(scene, target):
        return [obj for obj in scene.objects if obj.type == "MESH" and
                (obj.parent == target or any(m.type == "ARMATURE" and m.object == target
                                             for m in obj.modifiers))]

    def probe(target, options):
        if target is None or target.type != "ARMATURE" or not target.pose:
            raise ValueError("An Armature target is required")
        bones = target.pose.bones
        mapping = {}
        if "根骨骼" in bones:
            mapping["root"] = "根骨骼"
        if "盆骨控制器" in bones:
            mapping["hips"] = "盆骨控制器"
        blockers = []
        matrix = target.matrix_world.to_3x3()
        axes = list(matrix.col)
        scale = [v.length for v in axes]
        if (not all(math.isfinite(v) for v in scale) or min(scale) < 1e-8 or matrix.determinant() <= 0
                or max(scale) - min(scale) > max(scale) * 1e-4
                or any(abs(v.normalized().dot(w.normalized())) > 1e-5
                       for i, v in enumerate(axes) for w in axes[:i])):
            blockers.append("世界变换含负手性、剪切或非均匀缩放，需要单独校准")
        if any(c.influence and not c.mute for c in target.constraints):
            blockers.append("骨架对象存在有效约束，不能直接冻结世界变换")
        if target.mode != "OBJECT":
            blockers.append("请先退出姿态或编辑模式")
        anim = target.animation_data
        if anim and anim.use_tweak_mode:
            blockers.append("当前在编辑 NLA 条带")
        if "root" in mapping and "hips" in mapping:
            if bones[mapping["root"]] not in bones[mapping["hips"]].parent_recursive:
                blockers.append("root 必须位于 hips 祖先链")
        travel = mapping.get("root", mapping.get("hips"))
        if travel and (bones[travel].bone.use_connect or any(bones[travel].lock_location)):
            blockers.append("位移骨已连接或锁定 " + travel)
        for name in mapping.values():
            if bones[name].rotation_mode == "AXIS_ANGLE":
                blockers.append("不支持轴角旋转控件 " + name)
        if anim:
            prefixes = {bones[name].path_from_id() for name in mapping.values()}
            for c in anim.drivers:
                owner, _, channel = c.data_path.rpartition(".")
                if (owner in prefixes or not owner) and channel in (
                        "location", "rotation_quaternion", "rotation_euler", "rotation_axis_angle", "scale"):
                    blockers.append("已有变换驱动 " + c.data_path)
        return {"target": target.name, "profile": "C94", "mapping": mapping,
                "blockers": blockers, "supported": not blockers}

CORE = {"travel":"根骨骼", "torso":"躯干", "pelvis":"盆骨控制器"}
ANATOMY = {"pelvis":"形变-骶骨", "spine":"形变-脊柱1", "spine2":"形变-脊柱2",
           "chest":"形变-胸腔1", "chest2":"形变-胸腔2", "neck":"形变-颈椎", "head":"形变-头颅"}
for side in "LR":
    for role, stem in {"hip":"骨盆", "thigh":"扭转-大腿4", "knee":"膝盖",
                       "shin":"扭转-小腿4", "foot":"脚掌","ball":"跖骨","toe":"脚趾",
                       "heel":"脚跟","arm":"扭转-大臂4","forearm":"扭转-小臂5",
                       "hand":"手掌","index":"食指1","little":"小拇指1","middle":"中指1"}.items():
        ANATOMY[role+"."+side] = "形变-"+stem+"."+side


def require(ok, message):
    if not ok:
        raise ValueError(message)


def topology(mesh):
    # Subdivision changes indices. Check evaluated connectivity as well as counts.
    indices = array("i", [0])*len(mesh.loops)
    mesh.loops.foreach_get("vertex_index", indices)
    return [len(mesh.vertices), len(mesh.polygons), sha256(indices.tobytes()).hexdigest()]


def signature(rig, mesh, evaluated):
    h = sha256()
    for key, name in sorted(ANATOMY.items()):
        b = rig.data.bones[name]
        h.update(str((key, tuple(b.head_local), tuple(b.tail_local))).encode())
    v = array('f',[0])*(len(mesh.data.vertices)*3)
    mesh.data.vertices.foreach_get('co',v)
    h.update(v.tobytes())
    return {"rest":h.hexdigest(), "topology":topology(evaluated.data),
            "groups":[g.name for g in mesh.vertex_groups if g.name in ANATOMY.values()]}


def targets(context, selector):
    require(isinstance(selector,dict) and isinstance(selector.get("object"),str)
            and isinstance(selector.get("mesh"),str), "explicit C94 object and skin mesh required")
    rig, mesh = (context.view_layer.objects.get(selector[k]) for k in ("object","mesh"))
    require(rig and rig.type=="ARMATURE" and mesh and mesh.type=="MESH", "invalid target or view layer")
    require(mesh in skins(context.scene,rig) and any(m.type=="ARMATURE" and m.object==rig
            and m.show_viewport for m in mesh.modifiers), "mesh must deform with the selected rig")
    require(rig.data.pose_position=="POSE", "armature must evaluate the pose")
    for name in ANATOMY.values():
        b=rig.data.bones.get(name)
        require(b and b.use_deform, "missing deformation bone "+name)
    return rig,mesh


def calibrate_sites(context, selector):
    """Require an upright neutral C94 copy. Use actual subdivided skin, never a bone height."""
    rig, mesh = targets(context,selector)
    dg=context.evaluated_depsgraph_get()
    skin=mesh.evaluated_get(dg)
    arm=rig.evaluated_get(dg)
    inv=arm.matrix_world.inverted() @ skin.matrix_world
    out={}
    groups={v.index:v.name for v in skin.vertex_groups}
    for side in "LR":
        def head(role):
            return arm.pose.bones[ANATOMY[role+"."+side]].head.copy()
        for role in ("heel","ball","toe","hand","index","little","middle"):
            key=ANATOMY[role+"."+side]
            require((head(role)-arm.data.bones[key].head_local).length < .003,
                    "calibrate on an upright rest copy: "+key)
        # The palm side faces the thumb pad. Resolve the normal from the hand's own plane.
        wrist=head("hand")
        distal=head("middle")-wrist
        n=distal.cross(head("little")-head("index")).normalized()
        thumb=arm.pose.bones["形变-大拇指1."+side].head
        if n.dot(thumb-wrist)<0:
            n.negate()
        require(n.length>.99 and abs(n.dot(thumb-wrist)) > .002, "indeterminate palm orientation")
        heel, toe=head('heel'),head('toe')
        axis=toe-heel
        axis.z=0
        require(axis.length>.08 and axis.y<0, "unsupported foot orientation")
        foot_prefix=("形变-脚掌.","形变-脚跟.","形变-跖骨","形变-脚趾.")
        palm_prefix=("形变-手掌.","形变-掌骨")
        bins={"heel":[],"forefoot":[],"toe_pad":[],"palm":[]}
        for v in skin.data.vertices:
            names=[groups[g.group] for g in v.groups if g.weight>.08 and
                   g.group in groups and groups[g.group].endswith("."+side)]
            if not names:
                continue
            p=inv@v.co
            if any(name.startswith("形变-") and "趾" in name for name in names):
                if (p-heel).dot(axis)/axis.length_squared>1.12:
                    bins["toe_pad"].append((p.z,v.index))
            if any(name.startswith(foot_prefix) for name in names):
                t=(p-heel).dot(axis)/axis.length_squared
                if -.10<t<.32:
                    bins["heel"].append((p.z,v.index))
                elif .73<t<1.14:
                    bins["forefoot"].append((p.z,v.index))
            if any(name.startswith(palm_prefix) for name in names):
                d=p-(wrist+.49*distal)
                depth=d.dot(n)
                if depth>0 and (d-n*depth).length<distal.length*.23:
                    bins["palm"].append((-depth,v.index))
        for role, candidates in bins.items():
            require(len(candidates)>=3,"insufficient skin for "+role+"."+side)
            _,idx=min(candidates)
            v=skin.data.vertices[idx]
            face=next((f for f in skin.data.polygons if idx in f.vertices),None)
            require(face is not None,"isolated landmark")
            ids=list(face.vertices)
            i=ids.index(idx)
            out[role+"."+side]={"vertex":idx,"patch":[idx,ids[(i+1)%len(ids)],ids[i-1]],
                                "neutral_m":list((skin.matrix_world@v.co)*context.scene.unit_settings.scale_length),
                                "candidates":len(candidates)}
    return {"schema":"c94.sites.1", "reference_mesh":mesh.name, "sites":out,
            "identity":signature(rig,mesh,skin)}


def validate_landmarks(skin, sites):
    """A valid triangle on another foot or a different finger is not a substitute."""
    regions={"heel":("脚跟",), "forefoot":("跖骨",), "toe_pad":("大脚趾","第二趾","第三趾","第四趾","第五趾"),
             "palm":("手掌","掌骨")}
    require(set(sites)=={r+"."+s for s in "LR" for r in regions}, "incomplete landmarks")
    require(len({s["vertex"] for s in sites.values()})==len(sites), "repeated landmark")
    faces={}
    for name,site in sites.items():
        region,side=name.split(".")
        patch=site["patch"]
        require(len(patch)==len(set(patch))==3 and site["vertex"]==patch[0] and
                all(type(v) is int and 0<=v<len(skin.data.vertices) for v in patch),"invalid landmark")
        v=skin.data.vertices[patch[0]]
        names=[skin.vertex_groups[g.group].name for g in v.groups if g.weight>.08]
        require(any(n.startswith(tuple("形变-"+p for p in regions[region])) and n.endswith("."+side)
                    for n in names),"landmark side or anatomical region changed: "+name)
        faces[patch[0]]=tuple(patch[1:])
    for face in skin.data.polygons:
        vs=tuple(face.vertices)
        for i,v in enumerate(vs):
            if v in faces and faces[v]==(vs[(i+1)%len(vs)],vs[i-1]):
                del faces[v]
        if not faces:
            break
    require(not faces, "landmark triangle or winding changed")


def strip_curves(strip):
    return [dict(path=c.data_path,index=c.array_index,mute=c.mute,extrapolation=c.extrapolation,
                 modifiers=[m.type for m in c.modifiers],
                 keys=[[list(k.co),list(k.handle_left),list(k.handle_right),k.interpolation]
                       for k in c.keyframe_points]) for c in strip.fcurves]


def ownership(obj):
    anim=obj.animation_data
    def ref(a,slot):
        if a is None:
            return None
        require(slot is not None, "ambiguous action slot")
        return {"action":a.name, "slot":slot.identifier, "users":a.users,
                "other_slots":[s.identifier for s in a.slots if s!=slot],
                "other_users":sorted(o.name for o in slot.users() if o!=obj)}
    if not anim:
        return {"active":None,"tracks":[],"drivers":[]}
    require(not anim.use_tweak_mode, "leave NLA tweak mode before binding")
    tracks=[]
    for track in anim.nla_tracks:
        clips=[]
        for s in track.strips:
            clips.append(dict(name=s.name,type=s.type,binding=ref(s.action,s.action_slot) if s.action else None,
                scene_range=[s.frame_start,s.frame_end], action_range=[s.action_frame_start,s.action_frame_end],
                scale=s.scale,repeat=s.repeat,reverse=s.use_reverse,time_curve=s.use_animated_time,
                blend=s.blend_type,extrapolation=s.extrapolation,muted=s.mute,
                animated_influence=s.use_animated_influence,
                influence=s.influence if not s.use_animated_influence else None,
                cyclic_time=s.use_animated_time_cyclic,curves=strip_curves(s)))
        tracks.append(dict(name=track.name,muted=track.mute,solo=track.is_solo,locked=track.lock,strips=clips))
    return {"active":ref(anim.action,anim.action_slot),"tracks":tracks,"nla":anim.use_nla,
            "drivers":[[d.data_path,d.array_index] for d in anim.drivers]}


def switches(rig, mapping):
    return {k:float(rig.pose.bones[s.switch_bone][s.switch_prop]) for k,s in mapping.ik_specs.items()}


@dataclass
class Binding:
    context: object
    rig: object
    skin: object
    pose: object
    report: dict


def bind_character(context,selector):
    rig,mesh=targets(context,selector)
    dg=context.evaluated_depsgraph_get()
    raw=probe(rig,{"profile":"C94"})
    mapping=pose._detect_c94(rig)
    require(mapping and mapping.role_to_bone["hips"]==CORE["torso"] and
            raw["mapping"].get("root")==CORE["travel"] and raw["mapping"].get("hips")==CORE["pelvis"],
            "ambiguous C94 root mapping")
    bones=rig.pose.bones
    require(bones[CORE["pelvis"]].parent==bones[CORE["torso"]] and
            bones[CORE["torso"]].parent==bones[CORE["travel"]],"unexpected parent chain")
    require(set(mapping.ik_specs)=={"arm.L","arm.R","leg.L","leg.R"}, "incomplete C94 switches")
    calibration=selector.get("calibration")
    require(isinstance(calibration,dict) and calibration.get("schema")=="c94.sites.1",
            "neutral calibration required")
    ev=mesh.evaluated_get(dg)
    require(signature(rig,mesh,ev)==calibration["identity"], "rest mesh or evaluated topology changed")
    sites=calibration["sites"]
    validate_landmarks(ev,sites)
    controls={**CORE,**{k:v for k,v in mapping.role_to_bone.items() if k!="hips"}}
    for k,s in mapping.ik_specs.items():
        controls["ik."+k]=s.target_bone
        controls["pole."+k]=s.pole_bone
    require(len(controls)==len(set(controls.values())), "duplicate control")
    owner=ownership(rig)
    if "expected_owner" in selector:
        require(selector["expected_owner"]==owner,"action/slot or NLA binding changed")
    policy={}
    for role,name in controls.items():
        b=bones[name]
        driven=[(p,i) for p,i in owner["drivers"] if p.startswith(b.path_from_id()+".")]
        policy[role]=dict(bone=name, rotation=b.rotation_mode,lock_location=list(b.lock_location),
            lock_rotation=list(b.lock_rotation),lock_w=b.lock_rotation_w and b.lock_rotations_4d,
            connected=b.bone.use_connect,drivers=driven,
            constraints=[q.type for q in b.constraints if not q.mute and q.influence>0])
    guard=list(raw["blockers"])
    for track in owner["tracks"]:
        for clip in track["strips"]:
            if (clip["type"]!="CLIP" or clip["time_curve"] or clip["cyclic_time"]
                    or clip["repeat"]!=1 or clip["reverse"] or any(fc["modifiers"] for fc in clip["curves"])):
                guard.append("read-only NLA timing: "+track["name"]+"/"+clip["name"])
    refs=[owner["active"]]+[s["binding"] for t in owner["tracks"] for s in t["strips"]]
    if any(ref and ref["other_users"] for ref in refs):
        guard.append("shared slot must be isolated")
    if rig.library or rig.data.library or rig.data.users!=1:
        guard.append("linked or shared armature data")
    if len(rig.users_scene)>1:
        guard.append("object shared across scenes")
    if any(0.0 < value < 1.0 for value in switches(rig.evaluated_get(dg),mapping).values()):
        guard.append("blended FK/IK requires a separate write policy")
    render=context.scene.render
    report=dict(schema="c94.binding.1",object=rig.name,mesh=mesh.name,
        scene=context.scene.name,view_layer=context.view_layer.name,
        units_m=context.scene.unit_settings.scale_length,gravity=list(context.scene.gravity),
        gravity_enabled=context.scene.use_gravity, fps=render.fps,fps_base=render.fps_base,
        ownership=owner, mesh_users=mesh.data.users,rig_data_users=rig.data.users,
        control_policy=policy,controls=controls,deform=ANATOMY,pose_hips=mapping.role_to_bone["hips"],
        pose_space="matrix_basis in bone space; final transforms in world metres",
        switches=switches(rig.evaluated_get(dg),mapping),sites=sites,identity=calibration["identity"],
        write_blockers=guard, protection="read only; original actions, other slots/users and non-target channels protected")
    return Binding(context,rig,mesh,mapping,report)

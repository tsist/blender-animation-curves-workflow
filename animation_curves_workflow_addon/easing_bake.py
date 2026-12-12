"""Bake evaluated transforms to a separate, editable Blender 5.3 working copy."""

from dataclasses import dataclass
import math
import struct

import bpy
from mathutils import Matrix

from . import native
from .production_motion import _residual


_OBJECT_TYPES = {"ARMATURE", "MESH", "EMPTY", "CAMERA", "LIGHT"}
_STATIC_MODIFIERS = {"BEVEL", "DECIMATE", "SOLIDIFY", "SUBSURF", "TRIANGULATE", "WEIGHTED_NORMAL"}
_TRANSFORMS = {
    "location", "scale", "rotation_euler", "rotation_quaternion", "rotation_axis_angle",
    "delta_location", "delta_scale", "delta_rotation_euler", "delta_rotation_quaternion",
}
_BENDY_PROPERTIES = (
    "bbone_curveinx", "bbone_curveoutx", "bbone_curveinz", "bbone_curveoutz",
    "bbone_rollin", "bbone_rollout", "bbone_scalein", "bbone_scaleout", "bbone_easein", "bbone_easeout",
)
_MAX_FRAMES = 8192
_MAX_TRANSFORMS = 300_000
_MAX_REFINEMENTS = 4


@dataclass
class _Sample:
    basis: dict
    bendy: dict
    matrices: dict
    meshes: dict


def _argument(value, name, minimum, maximum):
    if type(value) not in {int, float} or not minimum <= value <= maximum:
        native.fail("INVALID_REQUEST", f"{name} 必须是 {minimum} 到 {maximum} 之间的数值")
    return float(value)


def _frame_value(value):
    # F-Curve key times are stored in single precision by Blender.
    return struct.unpack("<f", struct.pack("<f", value))[0]


def _time(scene, frame):
    integer = math.floor(frame)
    scene.frame_set(integer, subframe=frame - integer)


def _has_animation(data):
    animation = getattr(data, "animation_data", None)
    return animation and (animation.action or animation.nla_tracks or animation.drivers)


def _action_paths(action, slot):
    if action is None:
        return
    slots = (slot,) if slot is not None else action.slots
    for layer in action.layers:
        for strip in layer.strips:
            if strip.type == "KEYFRAME":
                for entry in slots:
                    bag = strip.channelbag(entry)
                    if bag is not None:
                        yield from (curve.data_path for curve in bag.fcurves if not curve.mute)


def _strip_paths(strips):
    for strip in strips:
        yield from _action_paths(strip.action, strip.action_slot)
        if strip.type == "META":
            yield from _strip_paths(strip.strips)


def _animation_paths(animation):
    yield from (curve.data_path for curve in animation.drivers if not curve.mute)
    yield from _action_paths(animation.action, animation.action_slot)
    for track in animation.nla_tracks:
        if not track.mute:
            yield from _strip_paths(track.strips)


def _validate_object(context, obj, armature):
    details = {"object": obj.name}
    if obj.library or obj.override_library or context.view_layer.objects.get(obj.name) != obj:
        native.fail("UNSUPPORTED", "烘焙对象必须是当前视图层中的本地对象", details)
    if obj.type not in _OBJECT_TYPES or obj.instance_type != "NONE":
        native.fail("UNSUPPORTED", "只支持直接的网格、空物体、骨架、相机和灯光", details)
    if obj.rigid_body or obj.rigid_body_constraint or obj.particle_systems:
        native.fail("UNSUPPORTED", "刚体和粒子需要各自的模拟烘焙流程", details)
    if obj.animation_data:
        if obj.animation_data.use_tweak_mode:
            native.fail("CONFLICT", "请先退出非线性动画的动作编辑模式", details)
        for path in set(_animation_paths(obj.animation_data)):
            if path not in _TRANSFORMS and not path.startswith(("constraints[", "pose.bones[", "[", "nla_tracks[")):
                native.fail("UNSUPPORTED", "动画包含变换烘焙无法保存的属性", {**details, "path": path})
    if obj.data is not None and (obj.data.library or _has_animation(obj.data)):
        native.fail("UNSUPPORTED", "对象的数据块必须是本地且没有独立动画", details)
    if obj.type == "MESH" and _has_animation(obj.data.shape_keys):
        native.fail("UNSUPPORTED", "含动画形态键的网格需要另外烘焙形态键", details)
    for modifier in obj.modifiers:
        if modifier.type == "ARMATURE" and armature is not None and modifier.object == armature:
            continue
        if modifier.type not in _STATIC_MODIFIERS:
            native.fail("UNSUPPORTED", "修改器可能保留外部依赖或模拟，无法独立烘焙",
                        {**details, "modifier": modifier.name, "type": modifier.type})


def _participants(context, source):
    participants = {source.name: source}
    armature = source if source.type == "ARMATURE" else None
    if armature is not None:
        for obj in context.scene.objects:
            bound = any(mod.type == "ARMATURE" and mod.object == source for mod in obj.modifiers)
            if obj != source and (obj.parent == source or bound):
                if obj.type == "ARMATURE" or obj.children or (obj.parent == source and obj.parent_type != "OBJECT"):
                    native.fail("UNSUPPORTED", "骨架副本只支持直接附属对象与单一蒙皮层级", {"object": obj.name})
                if obj.parent and obj.parent != source:
                    native.fail("UNSUPPORTED", "蒙皮对象还挂在其他父物体下", {"object": obj.name})
                participants[obj.name] = obj
    for obj in participants.values():
        _validate_object(context, obj, armature)
    return participants


def _bake_bones(source, requested):
    if requested is None:
        return set(source.pose.bones.keys()) if source.pose else set()
    if not isinstance(requested, (list, tuple)) or any(not isinstance(name, str) or not name for name in requested):
        native.fail("INVALID_REQUEST", "bones 必须是骨骼名称列表")
    if source.pose is None:
        native.fail("INVALID_REQUEST", "只有骨架可以指定 bones")
    if len(set(requested)) != len(requested):
        native.fail("INVALID_REQUEST", "bones 不能重复指定同一根骨骼")
    baked = set()
    for name in requested:
        bone = source.pose.bones.get(name)
        if bone is None:
            native.fail("NOT_FOUND", f"找不到要烘焙的骨骼 {name}")
        while bone is not None and bone.name not in baked:
            baked.add(bone.name)
            bone = bone.parent
    return baked


def _mesh_points(obj):
    vertices = obj.data.vertices
    total = len(vertices)
    if not total:
        return total, ()
    count = min(total, 25)
    ids = [round((total - 1) * i / (count - 1)) for i in range(count)] if count > 1 else [0]
    matrix = obj.matrix_world
    return total, tuple(tuple(matrix @ vertices[index].co) for index in ids)


def _observe(context, objects, root, include_basis):
    depsgraph = context.evaluated_depsgraph_get()
    evaluated = {name: obj.evaluated_get(depsgraph) for name, obj in objects.items()}
    root_world = evaluated[root].matrix_world.copy()
    basis, bendy, matrices, meshes = {}, {}, {}, {}
    for name, obj in evaluated.items():
        world = obj.matrix_world.copy()
        matrices[(name, None)] = world
        if include_basis:
            if name != root and objects[name].parent == objects[root]:
                try:
                    basis[(name, None)] = root_world.inverted() @ world
                except ValueError:
                    native.fail("UNSUPPORTED", "骨架的世界矩阵不可逆，无法烘焙附属对象", {"object": name})
            else:
                basis[(name, None)] = world
        if obj.type == "MESH":
            meshes[name] = _mesh_points(obj)
        if obj.pose is None:
            continue
        for bone in obj.pose.bones:
            key = name, bone.name
            matrices[key] = world @ bone.matrix
            if include_basis:
                basis[key] = obj.convert_space(pose_bone=bone, matrix=bone.matrix, from_space="POSE", to_space="LOCAL")
            if bone.bone.bbone_segments > 1:
                if include_basis:
                    bendy[key] = {prop: _components(getattr(bone, prop)) for prop in _BENDY_PROPERTIES}
                for index in range(bone.bone.bbone_segments + 1):
                    matrices[(*key, index)] = bone.bbone_segment_matrix(index, rest=False)
    return _Sample(basis, bendy, matrices, meshes)


def _components(value):
    return (float(value),) if isinstance(value, (int, float)) else tuple(value)


def _local_values(matrix, previous, tolerance, details):
    if not all(math.isfinite(component) for row in matrix for component in row):
        native.fail("UNSUPPORTED", "最终变换包含无效数值", details)
    location, rotation, scale = matrix.decompose()
    if _residual(matrix, Matrix.LocRotScale(location, rotation, scale)) > tolerance:
        native.fail("UNSUPPORTED", "最终变换含有普通位置、旋转和缩放曲线无法表示的剪切", details)
    if previous is not None and rotation.dot(previous) < 0.0:
        rotation.negate()
    return {"location": tuple(location), "rotation_quaternion": tuple(rotation), "scale": tuple(scale)}, rotation


def _clear_constraints(owner):
    for constraint in tuple(owner.constraints):
        owner.constraints.remove(constraint)


def _copy_objects(context, objects, root, owned):
    copies = {}
    collection = bpy.data.collections.new(f"{root} · 烘焙副本")
    owned.append(collection)
    context.scene.collection.children.link(collection)
    for name, source in objects.items():
        copy = source.copy()
        owned.append(copy)
        for key in ("ac_instance_uuid", "ac_template_owner", "ac_practice_owner", "acw_prop_contact"):
            if key in copy:
                del copy[key]
        copy.name = f"{name} · 烘焙"
        if source.data is not None:
            data = source.data.copy()
            owned.append(data)
            for key in ("ac_instance_uuid", "ac_template_owner", "ac_practice_owner"):
                if key in data:
                    del data[key]
            if source.type == "MESH" and data.shape_keys is not None:
                if data.shape_keys == source.data.shape_keys:
                    native.fail("UNSUPPORTED", "网格形态键未能独立复制", {"object": name})
                owned.append(data.shape_keys)
            copy.data = data
        copy.animation_data_clear()
        _clear_constraints(copy)
        copy.parent = copies[root] if name != root and source.parent == objects[root] else None
        copy.parent_type = "OBJECT"
        copy.matrix_parent_inverse = Matrix.Identity(4)
        copy.delta_location = (0, 0, 0)
        copy.delta_scale = (1, 1, 1)
        copy.delta_rotation_euler = (0, 0, 0)
        copy.delta_rotation_quaternion = (1, 0, 0, 0)
        copy.rotation_mode = "QUATERNION"
        copy.hide_select = copy.hide_viewport = False
        copy.lock_location = copy.lock_rotation = copy.lock_scale = (False, False, False)
        copy.lock_rotation_w = False
        for modifier in copy.modifiers:
            if modifier.type == "ARMATURE":
                modifier.object = copies[root]
        if copy.pose:
            for bone in copy.pose.bones:
                _clear_constraints(bone)
                bone.custom_shape = None
                bone.rotation_mode = "QUATERNION"
                bone.lock_location = bone.lock_rotation = bone.lock_scale = (False, False, False)
                bone.lock_rotation_w = False
        collection.objects.link(copy)
        copies[name] = copy
    return copies


def _new_action(obj, owned):
    action = bpy.data.actions.new(f"{obj.name} · 最终变换")
    owned.append(action)
    slot = action.slots.new(id_type="OBJECT", name=obj.name)
    strip = action.layers.new("最终变换").strips.new(type="KEYFRAME")
    animation = obj.animation_data_create()
    animation.action = action
    animation.action_slot = slot
    animation.use_nla = False
    return strip.channelbag(slot, ensure=True)


def _write_curves(objects, bags, sampled, frames, baked_bones, tolerance):
    for name, obj in objects.items():
        bag = bags[name]
        for curve in tuple(bag.fcurves):
            bag.fcurves.remove(curve)
        receivers = [(None, obj)]
        if obj.pose:
            receivers.extend(obj.pose.bones.items())
        for bone, receiver in receivers:
            key = name, bone
            previous = None
            paths = {}
            for frame in frames if bone is None or bone in baked_bones else frames[:1]:
                sample = sampled[frame]
                values, previous = _local_values(sample.basis[key], previous, tolerance,
                                                 {"object": name, "bone": bone, "frame": frame})
                values.update(sample.bendy.get(key, {}))
                if bone is not None and bone not in baked_bones:
                    for prop, components in values.items():
                        setattr(receiver, prop, components[0] if len(components) == 1 else components)
                else:
                    for prop, components in values.items():
                        for index, value in enumerate(components):
                            if not math.isfinite(value):
                                native.fail("UNSUPPORTED", "最终变换包含无效数值", {"object": name, "bone": bone})
                            paths.setdefault((prop, index), []).extend((frame, value))
            for (prop, index), coordinates in paths.items():
                path = receiver.path_from_id(prop) if bone is not None else prop
                curve = bag.fcurves.new(path, index=index)
                curve.keyframe_points.add(len(frames))
                curve.keyframe_points.foreach_set("co", coordinates)
                for point in curve.keyframe_points:
                    point.interpolation = "LINEAR"
                curve.update()
        obj.animation_data.action.update_tag()
        obj.update_tag()


def _compare(expected, actual):
    worst, subject = 0.0, None
    for key, matrix in expected.matrices.items():
        error = _residual(matrix, actual.matrices[key])
        if not math.isfinite(error):
            return math.inf, key
        if error > worst:
            worst, subject = error, key
    for name, (size, points) in expected.meshes.items():
        actual_size, actual_points = actual.meshes[name]
        if size != actual_size:
            return math.inf, (name, "网格顶点数")
        for point, observed in zip(points, actual_points):
            error = max(abs(a - b) for a, b in zip(point, observed))
            if not math.isfinite(error):
                return math.inf, (name, "网格")
            if error > worst:
                worst, subject = error, (name, "网格")
    return worst, subject


def _probes(frames):
    return {
        _frame_value(left + (right - left) * fraction)
        for left, right in zip(frames, frames[1:])
        for fraction in (0.25, 0.5, 0.75)
    }.difference(frames)


def bake(context, request):
    """Copy evaluated motion into native transform keys and verify before returning.

    A local armature includes direct attachments and objects skinned to it in
    the scene. A bone subset includes ancestors and leaves all other bones in
    their starting local poses; any resulting mismatch rejects the whole copy.
    Only the resulting motion is independent; static materials remain shared.
    """
    if context.mode not in {"OBJECT", "POSE"}:
        native.fail("CONFLICT", "请在物体模式或姿态模式烘焙最终变换")
    name = request.get("object")
    source = context.scene.objects.get(name) if isinstance(name, str) else None
    if source is None:
        native.fail("NOT_FOUND", "找不到要烘焙的物体", {"object": name})
    start = _frame_value(_argument(request.get("start"), "起始帧", -1048574, 1048574))
    end = _frame_value(_argument(request.get("end"), "结束帧", -1048574, 1048574))
    substeps = request.get("substeps", 1)
    if type(substeps) is not int or not 1 <= substeps <= 16 or not end > start:
        native.fail("INVALID_REQUEST", "起止帧必须递增，每帧子步数必须是 1 到 16 的整数")
    tolerance = _argument(request.get("tolerance", 0.001), "核验误差", 1e-6, 0.1)
    if (end - start) * substeps >= _MAX_FRAMES:
        native.fail("UNSUPPORTED", "取样范围太长，请分段烘焙")
    frames = sorted({start, end} | {
        _frame_value(index / substeps)
        for index in range(math.ceil(start * substeps), math.floor(end * substeps) + 1)
    })
    sources = _participants(context, source)
    bones = _bake_bones(source, request.get("bones"))
    units = len(sources) + (len(source.pose.bones) if source.pose else 0)
    scene = context.scene
    original_frame = scene.frame_current, scene.frame_subframe
    owned = []
    sampled = {}

    def observe_frames(times):
        if len(times | sampled.keys()) > _MAX_FRAMES or len(times | sampled.keys()) * units > _MAX_TRANSFORMS:
            native.fail("UNSUPPORTED", "取样数量超过单次烘焙范围，请缩短片段")
        for frame in sorted(times - sampled.keys()):
            _time(scene, frame)
            sampled[frame] = _observe(context, sources, name, include_basis=True)

    try:
        try:
            observe_frames(set(frames) | _probes(frames))
            copies = _copy_objects(context, sources, name, owned)
            bags = {key: _new_action(obj, owned) for key, obj in copies.items()}
            for round_index in range(_MAX_REFINEMENTS + 1):
                _write_curves(copies, bags, sampled, frames, bones, tolerance)
                probes = _probes(frames)
                observed_frames = set(frames) | probes
                observe_frames(observed_frames)
                frame_keys = set(frames)
                refinements = set()
                max_error = 0.0
                for frame in sorted(observed_frames):
                    _time(scene, frame)
                    measured = _observe(context, copies, name, include_basis=False)
                    error, subject = _compare(sampled[frame], measured)
                    max_error = max(max_error, error)
                    if error <= tolerance:
                        continue
                    if frame in frame_keys or round_index == _MAX_REFINEMENTS or not math.isfinite(error):
                        native.fail("VALIDATION_FAILED", "烘焙副本的最终变换与源动作不一致，已撤回副本", {
                            "frame": frame, "subject": subject, "error": error if math.isfinite(error) else None,
                            "tolerance": tolerance,
                        })
                    refinements.add(frame)
                if not refinements:
                    break
                frames = sorted(frame_keys | refinements)
            result = copies[name]
            return {
                "status": "baked", "message": "已生成可编辑的最终变换副本，并检查关键帧及子帧",
                "source": name, "object": result.name, "action": result.animation_data.action.name,
                "objects": {key: obj.name for key, obj in copies.items()},
                "bones": sorted(bones), "start": start, "end": end, "substeps": substeps,
                "sample_count": len(frames), "verification_count": len(observed_frames),
                "refinements": round_index, "max_error": max_error, "tolerance": tolerance,
            }
        finally:
            scene.frame_set(original_frame[0], subframe=original_frame[1])
    except Exception:
        if owned:
            bpy.data.batch_remove(ids=owned)
        raise

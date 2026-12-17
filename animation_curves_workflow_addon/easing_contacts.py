"""Read authored holds and compare evaluated wrist-to-prop motion."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
import math


_POSITION_LIMIT_MM = 1.0
_ROTATION_LIMIT_DEG = 0.5
_APPROACH_FRAMES = 3
_APPROACH_POSITION_MM = 10.0
_APPROACH_ROTATION_DEG = 8.0
_MAX_SAMPLES = 20_000
_MAX_FRAME = 1_048_574


@dataclass(frozen=True)
class _Contact:
    object: str
    bone: str
    prop: str
    start: float
    end: float

    def record(self):
        return {"object": self.object, "bone": self.bone, "prop": self.prop, "start": self.start, "end": self.end}


@dataclass(frozen=True)
class _Snapshot:
    unit_scale: float
    holds: dict
    approach: dict
    fingers: dict


def _field(record, name, default=None):
    value = getattr(record, name, None)
    if value is not None:
        return value
    get = getattr(record, "get", None)
    return get(name, default) if get else default


def _frame_number(value, label):
    if type(value) not in {int, float} or not -_MAX_FRAME <= value <= _MAX_FRAME:
        raise ValueError(f"{label}必须是 Blender 可用的有限帧号")
    return float(value)


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"接触区间缺少{label}")
    return value


def _range(record):
    if not isinstance(record, Mapping):
        raise ValueError("每条握持区间必须包含物体、手掌骨骼、道具和起止帧")
    actor = _text(record.get("object"), "角色物体名")
    bone = _text(record.get("bone"), "手掌骨骼名")
    prop = _text(record.get("prop"), "道具名")
    start = _frame_number(record.get("start"), "接住帧")
    end = _frame_number(record.get("end"), "松开帧")
    if actor == prop or start > end:
        raise ValueError(f"{actor} 的握持区间需要不同的角色与道具，且松开帧不能早于接住帧")
    return _Contact(actor, bone, prop, start, end)


def _wrist_bone(rig, side):
    if type(side) is int:
        side = {0: "L", 1: "R"}.get(side)
    if side not in ("L", "R") or getattr(rig, "type", None) != "ARMATURE":
        raise ValueError(f"{rig.name} 的旧握持记录无法辨认左手或右手，请补写手侧与手掌骨骼")
    for name in (f"形变-手掌.{side}", f"DEF-hand.{side}", f"手掌.{side}"):
        if name in rig.pose.bones:
            return name
    from .fullbody_pose import prop_contact

    return prop_contact.hand_bone(rig, side)


def discover(context, object_names):
    """List legacy holds associated with the named rigs or props in this scene."""
    if isinstance(object_names, (str, bytes)):
        raise ValueError("读取握持区间需要物体名称列表")
    try:
        names = {_text(name, "物体名") for name in object_names}
    except TypeError as error:
        raise ValueError("读取握持区间需要物体名称列表") from error
    if not names:
        return []

    rows = set()
    for prop in context.scene.objects:
        setup = _field(prop, "acw_prop_contact")
        if setup is None:
            continue
        rig = _field(setup, "rig")
        contacts = _field(setup, "contacts", ())
        rig_name = getattr(rig, "name", None)
        if not contacts or (prop.name not in names and rig_name not in names):
            continue
        if rig_name is None:
            raise ValueError(f"{prop.name} 的旧握持记录找不到关联骨架")
        for item in contacts:
            rows.add(_range({
                "object": rig.name, "bone": _wrist_bone(rig, _field(item, "side", 0)), "prop": prop.name,
                "start": _field(item, "start", 1), "end": _field(item, "end", 20),
            }))
    return [row.record() for row in sorted(rows, key=lambda row: (row.object, row.bone, row.prop, row.start, row.end))]


def _half_frames(start, end):
    return {start, end} | {index / 2 for index in range(math.ceil(start * 2), math.floor(end * 2) + 1)}


def _rigid(matrix, label):
    if not all(math.isfinite(value) for row in matrix for value in row):
        raise ValueError(f"{label}的变换不可用于握持检测")
    lengths = [matrix.col[index].to_3d().length for index in range(3)]
    if min(lengths) <= 1e-12 or abs(matrix.to_3x3().determinant()) <= 1e-8 * math.prod(lengths):
        raise ValueError(f"{label}的缩放使旋转无法确定，无法核对握持")
    orientation = matrix.to_quaternion()
    orientation.normalize()
    return matrix.translation, orientation


def _relative(prop, wrist):
    prop_location, prop_rotation = prop
    wrist_location, wrist_rotation = wrist
    inverse = prop_rotation.conjugated()
    return tuple(inverse @ (wrist_location - prop_location)), tuple(inverse @ wrist_rotation)


def inspect(context, contacts, extra_frames=()):
    """Sample actual holds every half frame and preserve the current scene frame."""
    if not isinstance(contacts, (list, tuple)):
        raise ValueError("握持区间必须是列表")
    ranges = dict.fromkeys(_range(row) for row in contacts)
    scene = context.scene
    units = float(scene.unit_settings.scale_length)
    if not math.isfinite(units) or units <= 0:
        raise ValueError("场景单位比例无效，无法换算握持偏差")
    holds, approach = {row: {} for row in ranges}, {row: {} for row in ranges}
    snapshot = _Snapshot(units, holds, approach, {row: {} for row in ranges})
    if not ranges:
        return snapshot

    objects = {}
    for row in ranges:
        for name in (row.object, row.prop):
            obj = context.view_layer.objects.get(name)
            if obj is None:
                raise ValueError(f"当前视图层找不到握持物体 {name}")
            objects[name] = obj
        rig = objects[row.object]
        if rig.type != "ARMATURE" or row.bone not in rig.pose.bones:
            raise ValueError(f"{row.object} 找不到握持骨骼 {row.bone}")

    schedule = defaultdict(list)
    fingers = {row: [b.name for b in objects[row.object].pose.bones[row.bone].children_recursive
                     if b.bone.use_deform] for row in ranges}
    samples = 0
    for row in ranges:
        if math.ceil((row.end - row.start) * 2) + samples > _MAX_SAMPLES:
            raise ValueError("握持区间太长，请分段核对")
        held = _half_frames(row.start, row.end)
        held.update(time for time in extra_frames if row.start <= time <= row.end)
        near = set() if row.start <= -_MAX_FRAME else _half_frames(max(-_MAX_FRAME, row.start - _APPROACH_FRAMES), row.start)
        near.difference_update(held)
        for frame in held:
            schedule[frame].append((row, holds[row]))
        for frame in near:
            schedule[frame].append((row, approach[row]))
        samples += len(held) + len(near)
        if samples > _MAX_SAMPLES:
            raise ValueError("接触取样过多，请缩小选段后再检查")

    previous = scene.frame_current, scene.frame_subframe
    try:
        for frame, readings in sorted(schedule.items()):
            integer = math.floor(frame)
            scene.frame_set(integer, subframe=frame - integer)
            graph = context.evaluated_depsgraph_get()
            props, wrists = {}, {}
            for row, destination in readings:
                if row.prop not in props:
                    world = objects[row.prop].evaluated_get(graph).matrix_world
                    props[row.prop] = _rigid(world, row.prop)
                key = row.object, row.bone
                if key not in wrists:
                    rig = objects[row.object].evaluated_get(graph)
                    world = rig.matrix_world @ rig.pose.bones[row.bone].matrix
                    wrists[key] = _rigid(world, f"{row.object} · {row.bone}")
                destination[frame] = _relative(props[row.prop], wrists[key])
                if destination is holds[row] and fingers[row]:
                    rig = objects[row.object].evaluated_get(graph)
                    snapshot.fingers[row][frame] = {
                        name: _relative(props[row.prop], _rigid(rig.matrix_world @ rig.pose.bones[name].matrix,
                                                                name)) for name in fingers[row]}
    finally:
        scene.frame_set(previous[0], subframe=previous[1])
    return snapshot


def _difference(left, right, unit_scale):
    position = math.dist(left[0], right[0]) * unit_scale * 1000
    # The length between the sign-aligned unit quaternions gives a more
    # accurate small angle than computing acos of a nearly unit dot product.
    first, second = left[1], right[1]
    first_length, second_length = math.hypot(*first), math.hypot(*second)
    sign = -1 if sum(a * b for a, b in zip(first, second)) < 0 else 1
    chord = math.hypot(*(a / first_length - sign * b / second_length for a, b in zip(first, second)))
    angle = math.degrees(4 * math.asin(min(1, chord / 2)))
    return position, angle


def _peak(values, index):
    frame, difference = max(values.items(), key=lambda item: (item[1][index], -item[0]))
    return difference[index], frame


def _metrics(values):
    position, position_frame = _peak(values, 0)
    angle, angle_frame = _peak(values, 1)
    return {"position_mm": position, "position_frame": position_frame,
            "rotation_deg": angle, "rotation_frame": angle_frame}


def _near_pose(measurement):
    return measurement[0] <= _APPROACH_POSITION_MM and measurement[1] <= _APPROACH_ROTATION_DEG


def _approach_warning(row, before, after):
    original_grip = before.holds[row][row.start]
    new_grip = after.holds[row][row.start]
    for frame, pose in sorted(after.approach[row].items()):
        if any(other.object == row.object and other.bone == row.bone and other.prop == row.prop
               and other.start <= frame <= other.end for other in after.holds):
            continue
        previous = _difference(before.approach[row][frame], original_grip, before.unit_scale)
        current = _difference(pose, new_grip, after.unit_scale)
        if _near_pose(current) and not _near_pose(previous):
            return {**row.record(), "frame": frame, "position_mm": current[0], "rotation_deg": current[1],
                    "message": f"{row.object} 的 {row.bone} 在第 {frame:g} 帧已接近 {row.prop} 的握姿，建议检查是否提前触碰"}
    return None


def compare(before, after):
    """Absolute slip and edit-induced drift are independent rejection gates."""
    if (not isinstance(before, _Snapshot) or not isinstance(after, _Snapshot)
            or before.unit_scale != after.unit_scale or before.holds.keys() != after.holds.keys()):
        raise ValueError("前后握持区间或场景单位不同，无法核对")
    report = {"status": "passed", "contacts": [], "warnings": [], "max_added_position_mm": 0.0,
              "max_added_rotation_deg": 0.0}
    for row, old in before.holds.items():
        new = after.holds[row]
        if old.keys() != new.keys() or before.approach[row].keys() != after.approach[row].keys():
            raise ValueError("前后握持取样时间不同，无法核对")
        changes = {frame: _difference(old[frame], new[frame], before.unit_scale) for frame in sorted(old)}
        for frame, (position, angle) in changes.items():
            if position > _POSITION_LIMIT_MM or angle > _ROTATION_LIMIT_DEG:
                raise ValueError(f"{row.object} 的 {row.bone} 相对 {row.prop} 在第 {frame:g} 帧新增偏差 "
                                 f"{position:.3f} 毫米、{angle:.3f} 度，超过握持保护范围")
        old_slide = _metrics({frame: _difference(old[row.start], pose, before.unit_scale) for frame, pose in old.items()})
        new_slide = _metrics({frame: _difference(new[row.start], pose, after.unit_scale) for frame, pose in new.items()})
        if (new_slide["position_mm"] > _POSITION_LIMIT_MM or new_slide["rotation_deg"] > _ROTATION_LIMIT_DEG):
            raise ValueError(f"{row.object} 的 {row.bone} 仍有绝对滑移 "
                             f"{new_slide['position_mm']:.4f} 毫米、{new_slide['rotation_deg']:.4f} 度，"
                             "请按实际表面测点使用 workbench contact 修正")
        added = _metrics(changes)
        finger_peak = {"position_mm": 0.0, "rotation_deg": 0.0}
        for frame, bones in before.fingers[row].items():
            for bone, pose in bones.items():
                position, angle = _difference(pose, after.fingers[row][frame][bone], before.unit_scale)
                if position > _POSITION_LIMIT_MM or angle > _ROTATION_LIMIT_DEG:
                    raise ValueError(f"{row.object} 的 {bone} 第 {frame:g} 帧握持姿势改变了 "
                                     f"{position:.3f} 毫米、{angle:.3f} 度，请保留手指接触动作")
                if position > finger_peak["position_mm"]:
                    finger_peak.update(position_mm=position, bone=bone, frame=frame)
                finger_peak["rotation_deg"] = max(finger_peak["rotation_deg"], angle)
        report["contacts"].append({**row.record(), "sample_count": len(old), "before_slip": old_slide,
                                   "after_slip": new_slide, "added_drift": added, "finger_drift": finger_peak})
        report["max_added_position_mm"] = max(report["max_added_position_mm"], added["position_mm"])
        report["max_added_rotation_deg"] = max(report["max_added_rotation_deg"], added["rotation_deg"])
        warning = _approach_warning(row, before, after)
        if warning is not None:
            report["warnings"].append(warning)
    return report

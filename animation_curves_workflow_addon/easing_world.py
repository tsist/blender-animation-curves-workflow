"""Verify a retimed transform against its original evaluated world motion."""

from collections import defaultdict
from dataclasses import dataclass
import math

import bpy


_POSITION_TOLERANCE_MM = 0.1
_ROTATION_TOLERANCE_DEG = 0.02
_MAX_EVALUATIONS = 2400
_MAX_OBSERVATIONS = 12000
_FRAME_STEP = 0.5
_MIN_SEGMENT_STEPS = 8
_DIMENSIONS = {'location': 3, 'rotation_quaternion': 4}
_ATTRIBUTES = {'location': '位置', 'rotation_quaternion': '朝向'}


@dataclass
class _Target:
    owner: object
    bone: str | None
    attribute: str
    rows: list
    spans: list

    @property
    def name(self):
        return self.owner.name if self.bone is None else f'{self.owner.name} · {self.bone}'


def _targets(rows):
    channels = defaultdict(dict)
    for row in rows:
        owner = row['owner']
        if not isinstance(owner, bpy.types.Object):
            continue
        channel = row['channel']
        prefix, _, attribute = channel['path'].rpartition('.')
        if attribute not in _DIMENSIONS:
            continue
        bone = None
        if prefix:
            if not prefix.startswith('pose.bones['):
                continue
            receiver = owner.path_resolve(prefix)
            if not isinstance(receiver, bpy.types.PoseBone):
                continue
            bone = receiver.name
        channels[owner, bone, attribute][channel['index']] = row

    result = []
    for (owner, bone, attribute), group in channels.items():
        if set(group) != set(range(_DIMENSIONS[attribute])):
            continue
        spans = {}
        for row in group.values():
            for start, end in row['checks']:
                spans.setdefault((start, end), row['progress'])
        if spans:
            ordered = [(start, end, progress) for (start, end), progress in sorted(spans.items())]
            result.append(_Target(owner, bone, attribute, [group[index] for index in sorted(group)], ordered))
    return result


def _span_samples(start, end, progress, budget):
    width = end - start
    steps = max(_MIN_SEGMENT_STEPS, math.ceil(width / _FRAME_STEP))
    if steps + 1 > budget:
        raise ValueError('联动路径取样超出单次上限，请分段检查')

    def point(fraction):
        return start + width * fraction, start + width * progress(fraction)

    probes = [(start, start), *(point(index / steps) for index in range(1, steps)), (end, end)]
    intervals = list(zip(probes, probes[1:]))
    while intervals:
        left, right = intervals.pop()
        middle = point(((left[0] - start) + (right[0] - start)) / (2 * width))
        # At high speed, one output half-frame may traverse several source frames.
        # Keep the source-time samples dense as well, including sampled reversals.
        source_width = max(left[1], middle[1], right[1]) - min(left[1], middle[1], right[1])
        if source_width <= _FRAME_STEP + 1e-6:
            continue
        if len(probes) >= budget or not left[0] < middle[0] < right[0]:
            raise ValueError('联动路径取样超出单次上限，请分段检查')
        probes.append(middle)
        intervals.extend(((left, middle), (middle, right)))
    return probes


def _schedules(targets):
    source, result = defaultdict(list), defaultdict(list)
    observations = 0
    for index, target in enumerate(targets):
        pairs = {}
        for start, end, progress in target.spans:
            budget = min(_MAX_EVALUATIONS, _MAX_OBSERVATIONS - observations - len(pairs) + 1)
            for frame, mapped in _span_samples(start, end, progress, budget):
                if frame in pairs and not math.isclose(pairs[frame], mapped, abs_tol=1e-6, rel_tol=0.0):
                    raise ValueError(f'{target.name} 第 {frame:.3f} 帧的联动通道使用了不同的调速区间，请分组选段')
                pairs[frame] = mapped
        observations += len(pairs)
        if observations > _MAX_OBSERVATIONS:
            raise ValueError('联动路径取样超出单次上限，请分段检查')
        for frame, mapped in pairs.items():
            source[mapped].append((index, frame))
            result[frame].append(index)
        if len(source) + len(result) > _MAX_EVALUATIONS:
            raise ValueError('联动路径取样超出单次上限，请分段检查')
    return source, result, observations


def _frame(scene, time):
    whole = math.floor(time)
    scene.frame_set(whole, subframe=time - whole)


def _unit_quaternion(values, label):
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm < 1e-10:
        raise ValueError(f'{label} 的四元数无法确定朝向')
    return tuple(value / norm for value in values)


def _world(target, evaluated):
    matrix = evaluated.matrix_world
    if target.bone is not None:
        bone = evaluated.pose.bones.get(target.bone)
        if bone is None:
            raise ValueError(f'无法在场景求值中找到 {target.name}')
        matrix = matrix @ bone.matrix
    if target.attribute == 'location':
        values = tuple(matrix.translation)
        if not all(math.isfinite(value) for value in values):
            raise ValueError(f'{target.name} 求值后的世界位置无效')
        return values
    if not all(math.isfinite(value) for row in matrix for value in row):
        raise ValueError(f'{target.name} 求值后的世界变换无效')
    basis = matrix.to_3x3()
    scale = math.prod(column.length for column in basis.col)
    if scale <= 1e-18 or abs(basis.determinant()) <= scale * 1e-8:
        raise ValueError(f'{target.name} 的缩放接近零，无法核对世界朝向')
    return _unit_quaternion(tuple(matrix.to_quaternion()), target.name)


def _sample_targets(context, targets, indices):
    depsgraph = context.evaluated_depsgraph_get()
    evaluated, readings = {}, {}
    for index in indices:
        if index in readings:
            continue
        target = targets[index]
        if target.owner not in evaluated:
            evaluated[target.owner] = target.owner.evaluated_get(depsgraph)
        readings[index] = _world(target, evaluated[target.owner])
    return readings


def _error(attribute, reference, value, units):
    if attribute == 'location':
        return math.dist(reference, value) * units * 1000.0
    sign = -1.0 if sum(a * b for a, b in zip(reference, value)) < 0.0 else 1.0
    chord = math.hypot(*(a - sign * b for a, b in zip(reference, value)))
    return math.degrees(4 * math.asin(min(1.0, chord * 0.5)))


def _environment(target):
    owner = target.owner
    receiver = owner if target.bone is None else owner.pose.bones[target.bone]
    constraints = [item.name for item in receiver.constraints if not item.mute]
    prefix = receiver.path_from_id() + '.' if target.bone else ''
    drivers = bool(owner.animation_data and any(
        not item.mute and (item.data_path == prefix + target.attribute or
                           item.data_path.startswith(prefix + 'constraints['))
        for item in owner.animation_data.drivers))
    notes = []
    if target.bone and receiver.parent is not None:
        notes.append(f'父骨骼 {receiver.parent.name}')
    if owner.parent is not None:
        notes.append(f'父物体 {owner.parent.name}')
    if constraints:
        notes.append('约束 ' + '、'.join(constraints[:3]))
    if drivers:
        notes.append('驱动')
    if owner.rigid_body:
        notes.append('刚体模拟')
    return notes, bool(constraints or drivers or owner.rigid_body)


def _mask_checks(targets):
    checks = {}
    for index, target in enumerate(targets):
        notes, can_override = _environment(target)
        if can_override:
            checks[index] = {'notes': notes, 'local': None, 'world': None, 'local_range': 0.0, 'world_range': 0.0}
    return checks


def _observe_override(target, check, time, world, units):
    local = tuple(row['curve'].evaluate(time) for row in target.rows)
    if target.attribute == 'rotation_quaternion':
        local = _unit_quaternion(local, target.name)
    if check['local'] is None:
        check['local'], check['world'] = local, world
    check['local_range'] = max(check['local_range'], _error(target.attribute, check['local'], local, units))
    check['world_range'] = max(check['world_range'], _error(target.attribute, check['world'], world, units))


def _limits(attribute):
    return ((_POSITION_TOLERANCE_MM, '毫米') if attribute == 'location'
            else (_ROTATION_TOLERANCE_DEG, '度'))


def _record_error(report, target, frame, source_time, value):
    suffix = 'position' if target.attribute == 'location' else 'rotation'
    field = 'max_position_error_mm' if suffix == 'position' else 'max_rotation_error_deg'
    if value > report[field]:
        report[field] = value
        report[f'worst_{suffix}'] = {'target': target.name, 'frame': frame, 'source_frame': source_time}
    tolerance, unit = _limits(target.attribute)
    if not math.isfinite(value) or value > tolerance:
        notes, _ = _environment(target)
        dependencies = f'请检查 {"、".join(notes)} 是否也需要联动。' if notes else '请检查同一物体的其他变换是否也需要联动。'
        raise ValueError(f'{target.name} 第 {frame:.3f} 帧的世界{_ATTRIBUTES[target.attribute]}偏离原路径 '
                         f'{value:.4g} {unit}，对应原动作第 {source_time:.3f} 帧。'
                         f'{dependencies}可先把最终动画烘焙到独立副本，再调速。')


def validate(context, session):
    """Check fully selected positions and quaternion orientations on a common clock."""
    report = {'groups': 0, 'samples': 0, 'scene_evaluations': 0,
              'position_tolerance_mm': _POSITION_TOLERANCE_MM, 'rotation_tolerance_deg': _ROTATION_TOLERANCE_DEG,
              'max_position_error_mm': 0.0, 'max_rotation_error_deg': 0.0}
    if session.request.get('mode', 'path') != 'path':
        return report
    targets = _targets(session.rows)
    if not targets:
        return report
    source, result, observed_count = _schedules(targets)
    scene = context.scene
    units = float(scene.unit_settings.scale_length)
    if not math.isfinite(units) or units <= 0.0:
        raise ValueError('场景单位比例无效，无法核对世界位置')
    previous_frame = scene.frame_current, scene.frame_subframe
    previous_binding = 'source' if session.showing_source else 'result'
    reference = {}
    override_checks = _mask_checks(targets)
    try:
        session.bind('source')
        for time, samples in sorted(source.items()):
            _frame(scene, time)
            readings = _sample_targets(context, targets, (index for index, _ in samples))
            for index, frame in samples:
                world = readings[index]
                reference[index, frame] = time, world
            for index in readings.keys() & override_checks.keys():
                _observe_override(targets[index], override_checks[index], time, readings[index], units)

        for index, check in override_checks.items():
            target = targets[index]
            tolerance, unit = _limits(target.attribute)
            if check['local_range'] > tolerance * 5 and check['world_range'] <= tolerance / 4:
                raise ValueError(f'{target.name} 的局部{_ATTRIBUTES[target.attribute]}在变化，但求值后的世界'
                                 f'{_ATTRIBUTES[target.attribute]}变化不到 {tolerance / 4:g} {unit}。'
                                 f'请检查 {"、".join(check["notes"])} 是否覆盖了动作，或将最终动画烘焙到独立副本。')

        session.bind('result')
        for frame, indices in sorted(result.items()):
            _frame(scene, frame)
            readings = _sample_targets(context, targets, indices)
            for index, world in readings.items():
                target = targets[index]
                source_time, expected = reference[index, frame]
                _record_error(report, target, frame, source_time, _error(target.attribute, expected, world, units))
    finally:
        try:
            session.bind(previous_binding)
        finally:
            scene.frame_set(previous_frame[0], subframe=previous_frame[1])
    return {**report, 'groups': len(targets), 'samples': observed_count,
            'scene_evaluations': len(source) + len(result)}

# SPDX-License-Identifier: GPL-3.0-or-later
"""Measured neutral hand anatomy and grip templates for production characters."""
from dataclasses import dataclass
from functools import lru_cache
import importlib
import json
from math import pi
from pathlib import Path
import re

from mathutils import Matrix, Vector


@dataclass(frozen=True)
class CalibratedGrip:
    angles: dict
    wrist_position: Vector
    wrist_rotation: object
    tangent_world: Vector
    surface_targets: dict
    mode: str
    rig_name: str
    sample_size_m: float
    references_m: tuple


@lru_cache(maxsize=1)
def _records():
    try:
        module = importlib.import_module('.finger_character_data', __package__)
    except ModuleNotFoundError as error:
        if error.name != __package__ + '.finger_character_data':
            raise
        return ()
    return module.HANDS


@lru_cache(maxsize=1)
def _wrap_records():
    path = Path(__file__).with_name('calibrated_wrap.json')
    if not path.is_file():
        return ()
    records = json.loads(path.read_text(encoding='utf-8'))
    if isinstance(records, dict):
        records = next((value for value in records.values() if isinstance(value, list)), ())
    return tuple(records)


def _rig_identity(rig):
    return re.sub(r'\.\d{3,}$', '', rig.name)


def profile_for(hand):
    """Use only known data if the actual animation and deformation controls agree."""
    name = _rig_identity(hand.rig)
    for record in _records():
        if record['rig'] != name or record['side'] != hand.side:
            continue
        profile = record['profile']
        if profile['wrist'] != hand.wrist or profile['palm'] != hand.palm:
            continue
        if any(d not in hand.digits or hand.digits[d].controls != tuple(data['controls'])
               or hand.digits[d].deform != tuple(data['deform'])
               for d, data in profile['digits'].items()):
            continue
        return record
    return None


def _frame(axis, radial):
    first = Vector(axis).normalized()
    reference = Vector(radial)
    second = (reference - first * reference.dot(first)).normalized()
    return Matrix((first, second, first.cross(second))).transposed()


def _size(template):
    return template.get('thickness_m', 2. * template.get('radius_m', 0.))


def _linear(a, b, fraction):
    return tuple(x + (y - x) * fraction for x, y in zip(a, b))


def _rotation_blend(first, second, fraction):
    return tuple(x + ((y - x + pi) % (2. * pi) - pi) * fraction for x, y in zip(first, second))


def _between(lo, hi, thickness):
    a, b = _size(lo), _size(hi)
    ratio = (thickness - a) / (b - a)
    left = _frame(lo['axis_wrist'], lo['radial_wrist']).to_quaternion()
    right = _frame(hi['axis_wrist'], hi['radial_wrist']).to_quaternion()
    blend = left.slerp(right, ratio).to_matrix()
    index = lo.get('targets_wrist', {})
    upper = hi.get('targets_wrist', {})
    angles = {name: _rotation_blend(values, hi['angles'].get(name, values), ratio)
              for name, values in lo['angles'].items()}
    angles.update({name: values for name, values in hi['angles'].items() if name not in angles})
    points = {name: _linear(values, upper.get(name, values), ratio) for name, values in index.items()}
    points.update({name: values for name, values in upper.items() if name not in points})
    return {'axis_wrist': tuple(blend.col[0]), 'radial_wrist': tuple(blend.col[1]),
            'center_wrist': _linear(lo['center_wrist'], hi['center_wrist'], ratio),
            'angles': angles, 'targets_wrist': points}


def _same_bend_branch(a, b):
    """Sparse samples from distinct finger configurations are unsafe to average."""
    a_frame = _frame(a['axis_wrist'], a['radial_wrist']).to_quaternion()
    b_frame = _frame(b['axis_wrist'], b['radial_wrist']).to_quaternion()
    if abs(a_frame.dot(b_frame)) < .98:
        return False
    return all(max(abs((end - start + pi) % (2. * pi) - pi) for start, end in zip(angles, b['angles'][name])) < .58
               for name, angles in a['angles'].items() if name in b['angles'])


def fit(hand, mode, near, normal, tangent, thickness, wrist_rotation, *, explicit_tangent):
    """Place a measured pose around the clicked section, limited to validated sizes."""
    record = profile_for(hand)
    if record is None:
        return None
    extra = [row for row in _wrap_records() if row['rig'] == record['rig'] and row['side'] == hand.side]
    candidates = sorted((template for template in (*record['modes'], *extra)
                         if template.get('mode', 'WRAP') == mode), key=_size)
    if not candidates:
        return None
    template = min(candidates, key=lambda row: abs(thickness - _size(row)))
    measured = _size(template)
    references = (measured,)
    if not template.get('surface_anchor') and abs(thickness - measured) > .00015:
        for lower, upper in zip(candidates, candidates[1:]):
            if _size(lower) < thickness < _size(upper):
                if mode in {'WRAP', 'HOOK'} and not _same_bend_branch(lower, upper):
                    # A larger measured grip stays outside this smaller
                    # cylinder when the two control poses disagree.
                    template = upper
                    measured = _size(upper)
                    references = (measured,)
                else:
                    references = (_size(lower), _size(upper))
                    template = _between(lower, upper, thickness)
                    measured = thickness
                break
        else:
            size_range = template.get('thickness_range_m', [measured - .0009, measured + .0009])
            if measured <= 0. or not size_range[0] <= thickness <= size_range[1]:
                return None
    inverse = _frame(template['axis_wrist'], template['radial_wrist']).transposed()
    directions = (tangent,) if explicit_tangent else (tangent, -tangent)
    options = [(direction, (_frame(direction, normal) @ inverse).to_quaternion()) for direction in directions]
    aligned_tangent, rotation = max(options, key=lambda pair: abs(pair[1].dot(wrist_rotation)))
    center = near if template.get('surface_anchor') else near - normal * (thickness * .5)
    wrist_position = center - rotation @ Vector(template['center_wrist'])
    targets = {name: wrist_position + rotation @ Vector(point)
               for name, point in template.get('targets_wrist', {}).items()}
    return CalibratedGrip(template['angles'], wrist_position, rotation, aligned_tangent.copy(), targets, mode,
                          record['rig'], measured, references)

# SPDX-License-Identifier: GPL-3.0-or-later
"""Geometry-guided hand posing on existing character controls."""
from collections import OrderedDict
from dataclasses import dataclass, replace
from math import atan2, cos, isfinite, sin
import json
import time

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, StringProperty
from bpy_extras.view3d_utils import region_2d_to_location_3d, region_2d_to_origin_3d, region_2d_to_vector_3d
from mathutils import Euler, Matrix, Quaternion, Vector
from mathutils.bvhtree import BVHTree
import numpy as np

from . import contact_geometry, finger_calibration
from .rig_adapter import detect_mapping, role_eval_world_matrix


DIGITS = ('thumb', 'index', 'middle', 'ring', 'little')
DIGIT_LABELS = dict(zip(DIGITS, ('拇指', '食指', '中指', '无名指', '小指')))
C94_STEMS = ('大拇指', '食指', '中指', '无名指', '小拇指')
MODES = (
    ('WRAP', '包握', '四指围住物体，拇指从另一侧对握'),
    ('PINCH', '拇食指捏取', '在物体相对两侧放置指腹'),
    ('POINT', '指尖点按', '将食指末端对准表面'),
    ('PALM', '掌面扶撑', '以掌面和伸开的手指接触表面'),
    ('HOOK', '勾住细柄', '用弯曲的指节勾住把手'),
    ('SIDE_PINCH', '侧捏薄片', '用拇指与食指侧部夹住薄边'),
)
_SIDE = (('L', '左手', ''), ('R', '右手', ''))
_DIGIT = tuple((name, label, '') for name, label in DIGIT_LABELS.items())
_MAPPING = '_acw_hand_mapping_v1'
_HOLDS = '_acw_fixed_fingers_v1'
_MESH_CACHE = OrderedDict()
_AXES = tuple(Vector(i) for i in ((1, 0, 0), (0, 1, 0), (0, 0, 1)))
_INSIDE_RAY = Vector((.681, .523, .513)).normalized()


@dataclass(frozen=True)
class Digit:
    controls: tuple
    deform: tuple
    palm_control: str = ''


@dataclass(frozen=True)
class HandMapping:
    rig: object
    side: str
    wrist: str
    palm: str
    digits: dict
    body: object


@dataclass(frozen=True)
class FingerTarget:
    point: Vector
    normal: Vector
    use_pad: bool = True
    region: str = ''


@dataclass
class ContactPlan:
    mapping: HandMapping
    prop: object
    point_world: Vector
    normal_world: Vector
    tangent_world: Vector
    mode: str
    wrist_position: Vector
    wrist_rotation: Quaternion
    targets: dict
    surface: object
    palm_normal: Vector
    preferred_curl: dict
    independent_digit: str | None = None
    fixed_targets: dict | None = None
    calibration: finger_calibration.CalibratedGrip | None = None
    calibration_hint: str = ''
    couple_palm: bool = False
    handle_axis: Vector | None = None


def _json_prop(owner, key):
    try:
        data = json.loads(owner.get(key, '{}'))
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _control_is_writable(rig, bone, driven_paths=None):
    if not bone or all(bone.lock_rotation):
        return False
    if any(c.type in {'COPY_TRANSFORMS', 'ARMATURE'} and c.influence > .999 and
           not c.mute and getattr(c, 'mix_mode', 'REPLACE') == 'REPLACE' for c in bone.constraints):
        return False
    if driven_paths is None:
        ad = rig.animation_data
        driven_paths = {f.data_path for f in ad.drivers} if ad else set()
    base = bone.path_from_id()
    return not any(base + '.' + channel in driven_paths
                   for channel in ('rotation_euler', 'rotation_quaternion', 'rotation_axis_angle'))


def _connected(rig, names):
    return all(rig.pose.bones[b].parent == rig.pose.bones[a] for a, b in zip(names, names[1:]))


def _names_for_digit(rig, digit, stem, side, driven_paths):
    aliases = (digit, 'pinky') if digit == 'little' else (digit,)
    bones = rig.pose.bones
    sideword = 'Left' if side == 'L' else 'Right'
    side_aliases = (f'.{side}', f'_{side}', f'.{side.lower()}', f'_{side.lower()}')
    candidates = [(tuple(f'{stem}{i}.{side}' for i in range(1, n + 1)),
                   tuple(f'形变-{stem}{i}.{side}' for i in range(1, n + 1)))
                  for n in ((3, 2) if digit == 'thumb' else (3,))]
    for alias in aliases:
        cap = alias.capitalize()
        for n in ((3, 2) if digit == 'thumb' else (3,)):
            for suffix in side_aliases:
                for pattern in (f'f_{alias}.{{:02d}}{suffix}', f'{alias}{{}}{suffix}',
                                f'{alias}_{{:02d}}{suffix}', f'{alias}_{{}}{suffix}'):
                    control = tuple(pattern.format(i) for i in range(1, n + 1))
                    candidates.append((control, tuple('DEF-' + name for name in control)))
            for prefix in ('', 'mixamorig:'):
                control = tuple(f'{prefix}{sideword}Hand{cap}{i}' for i in range(1, n + 1))
                candidates.append((control, control))
    for controls, deform in candidates:
        if not all(_control_is_writable(rig, bones.get(name), driven_paths) for name in controls) or not _connected(rig, controls):
            continue
        if all(name in bones and bones[name].bone.use_deform for name in deform):
            return controls, deform
        if all(bones[name].bone.use_deform for name in controls):
            return controls, controls
    return (), ()


def resolve_hand(rig, side, *, require_all=True):
    if rig is None or rig.type != 'ARMATURE' or side not in {'L', 'R'}:
        raise ValueError('请选择人形骨架和要编辑的手')
    body = detect_mapping(rig)
    wrist = body.role_to_bone.get(f'hand.{side}')
    if not wrist:
        raise ValueError('请先校准该侧手腕骨')
    override = _json_prop(rig, _MAPPING).get(side, {})
    ad = rig.animation_data
    driven_paths = {f.data_path for f in ad.drivers} if ad else set()
    palm = override.get('palm') or next((name for name in (f'形变-手掌.{side}', f'DEF-hand.{side}', wrist)
                                         if name in rig.pose.bones), wrist)
    digits = {}
    for index, (digit, stem) in enumerate(zip(DIGITS, C94_STEMS)):
        controls, deform = _names_for_digit(rig, digit, stem, side, driven_paths)
        if digit in override:
            candidate = override[digit]
            controls, deform = tuple(candidate.get('controls', ())), tuple(candidate.get('deform', ()))
            if len(controls) != len(deform) or len(controls) not in (2, 3) or not (
                    all(_control_is_writable(rig, rig.pose.bones.get(n), driven_paths) for n in controls)
                    and all(n in rig.pose.bones and rig.pose.bones[n].bone.use_deform for n in deform)
                    and _connected(rig, controls)):
                raise ValueError(f'{DIGIT_LABELS[digit]}校准失效，请核对指节顺序和变形骨')
        if controls:
            parent = rig.pose.bones[controls[0]].parent
            # C94 metacarpals are intentional animator inputs; other mapped rigs
            # can still be posed without a separately writable metacarpal.
            palm_control = (parent.name if parent and parent.name == f'掌骨{index+1}.{side}'
                            and index in (0, 1, 4) and _control_is_writable(rig, parent, driven_paths) else '')
            digits[digit] = Digit(controls, deform, palm_control)
    missing = [DIGIT_LABELS[name] for name in DIGITS if name not in digits]
    if require_all and missing:
        raise ValueError('这只手缺少可写指节或变形骨，请校准：' + '、'.join(missing))
    return HandMapping(rig, side, wrist, palm, digits, body)


def _unit(vec, message='方向长度为零'):
    value = Vector(vec)
    if len(value) != 3 or not all(isfinite(i) for i in value) or value.length_squared < 1e-12:
        raise ValueError(message)
    return value.normalized()


def _tangent(vec, normal):
    t = vec - normal * vec.dot(normal)
    if t.length_squared < 1e-8:
        t = min(_AXES, key=lambda axis: abs(axis.dot(normal)))
        t = t - normal * t.dot(normal)
    return t.normalized()


class Surface:
    """A regular scene object's evaluated shape in world units."""

    def __init__(self, prop, depsgraph):
        if prop is None or prop.type != 'MESH':
            raise ValueError('请选择一个网格道具')
        self.prop = prop
        evaluated = prop.evaluated_get(depsgraph)
        mesh = evaluated.data
        invert = evaluated.matrix_world.to_3x3().determinant() < 0.
        polygons = [tuple(reversed(p.vertices)) if invert else tuple(p.vertices) for p in mesh.polygons]
        if not polygons:
            raise ValueError('道具没有可触碰的面')
        verts = [evaluated.matrix_world @ v.co for v in mesh.vertices]
        self.tree = BVHTree.FromPolygons(verts, polygons)
        self.bounds = tuple((min(p[i] for p in verts), max(p[i] for p in verts)) for i in range(3))
        self.lower, self.upper = np.asarray(self.bounds).T
        counts = {}
        for polygon in polygons:
            for a, b in zip(polygon, (*polygon[1:], polygon[0])):
                edge = (min(a, b), max(a, b))
                counts[edge] = counts.get(edge, 0) + 1
        self.closed = all(count == 2 for count in counts.values())
        center = sum((evaluated.matrix_world @ Vector(v) for v in evaluated.bound_box), Vector()) / 8
        self.extent = max((center - v).length for v in verts) * 2

    def nearest(self, point):
        p, n, _, d = self.tree.find_nearest(point)
        return p, n, d

    def signed(self, point, toward):
        p, n, d = self.nearest(point)
        if p is None:
            return 1., toward, point
        if not self.closed and n.dot(toward) < 0.:
            n.negate()
        # Outside the finite boundary of an open surface the closest edge
        # does not divide space into inside and outside.
        side = (point - p).dot(n)
        if self.closed:
            inside = False
            if d > 1e-7 and all(lower <= point[i] <= upper for i, (lower, upper) in enumerate(self.bounds)):
                # At a sharp edge, the sign of the nearest face is
                # ambiguous. Classify using the first crossing instead.
                hit, face_normal, _, _ = self.tree.ray_cast(point, _INSIDE_RAY, self.extent * 1.1)
                inside = hit is not None and face_normal.dot(_INSIDE_RAY) > 1e-6
        else:
            inside = side < -1e-7 and -side > .55 * d
        return (-d if inside else d), n, p

    def cast(self, point, direction, limit=None):
        distance = limit or max(.12, self.extent * 1.05)
        p, n, _, _ = self.tree.ray_cast(point, direction, distance)
        return p, n

    def deepest_penetration(self, points, outward):
        if self.closed:
            points = points[np.all((points >= self.lower) & (points <= self.upper), axis=1)]
        nearest = min((self.signed(Vector(row), outward)[0] for row in points), default=0.)
        return max(0., -nearest)


def _mesh_regions(mapping, context, graph):
    rig = mapping.rig
    visible = [obj for obj in context.view_layer.objects if obj.type == 'MESH' and obj.visible_get()
               and any(m.type == 'ARMATURE' and m.object == rig and m.show_viewport for m in obj.modifiers)
               and len(obj.data.vertices) >= 50]
    by_region = {}
    relevant = {digit: set(chain.deform) for digit, chain in mapping.digits.items()}
    relevant.update({digit + '_tip': {chain.deform[-1]} for digit, chain in mapping.digits.items()})
    if 'index' in mapping.digits:
        relevant['index_side'] = {mapping.digits['index'].deform[1]}
    relevant['palm'] = {mapping.palm, *(f'形变-掌骨{i}.{mapping.side}' for i in range(1, 6))}
    for obj in visible:
        evaluated = obj.evaluated_get(graph)
        mesh = evaluated.data
        group_names = {g.name: g.index for g in obj.vertex_groups}
        groups = {region: {group_names[name] for name in names if name in group_names}
                  for region, names in relevant.items()}
        key = (obj.as_pointer(), obj.data.as_pointer(), len(mesh.vertices),
               tuple((name, tuple(sorted(indices))) for name, indices in groups.items()))
        indices = _MESH_CACHE.get(key)
        coords = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
        mesh.vertices.foreach_get('co', coords)
        mat = evaluated.matrix_world
        rotation = np.asarray(mat.to_3x3())
        origin = np.asarray(mat.translation)
        xyz = coords.reshape(-1, 3) @ rotation.T + origin
        if indices is None:
            present = {idx for ids in groups.values() for idx in ids}
            if not present:
                continue
            regions = {name: [] for name in relevant}
            by_group = {g: [region for region, ids in groups.items() if g in ids] for g in present}
            evaluated_rig = rig.evaluated_get(graph)
            points = [_bone_world(evaluated_rig, mapping.palm).translation]
            points.extend(evaluated_rig.matrix_world @ evaluated_rig.pose.bones[name].tail
                          for chain in mapping.digits.values() for name in chain.deform)
            lo = np.min(np.asarray(points), axis=0) - .065
            hi = np.max(np.asarray(points), axis=0) + .065
            nearby = np.flatnonzero(np.all((xyz >= lo) & (xyz <= hi), axis=1))
            for index in nearby:
                vertex = mesh.vertices[int(index)]
                weights = {}
                for weight in vertex.groups:
                    for region in by_group.get(weight.group, ()):
                        weights[region] = weights.get(region, 0.) + weight.weight
                for region, weight in weights.items():
                    if weight >= .45:
                        regions[region].append(vertex.index)
            indices = {region: np.asarray(ids, dtype=int) for region, ids in regions.items() if ids}
            _MESH_CACHE[key] = indices
            while len(_MESH_CACHE) > 12:
                _MESH_CACHE.popitem(last=False)
        if not indices:
            continue
        for region, ids in indices.items():
            by_region.setdefault(region, []).append(xyz[ids])
    return {region: np.concatenate(coords) for region, coords in by_region.items()}


def _bone_world(rig_eval, name):
    return rig_eval.matrix_world @ rig_eval.pose.bones[name].matrix


def _basis(mapping, rig_eval):
    wrist = role_eval_world_matrix(rig_eval, mapping.body, 'hand.' + mapping.side)
    knuckles = {d: _bone_world(rig_eval, mapping.digits[d].deform[0]).translation for d in DIGITS}
    center = (knuckles['middle'] + knuckles['ring']) * .5
    forward = _unit(center - wrist.translation)
    across = _tangent(knuckles['index'] - knuckles['little'], forward)
    # Normal toward the volar side for anatomical rather than mirrored bone axes.
    inward = across.cross(forward) if mapping.side == 'R' else forward.cross(across)
    control = mapping.rig.pose.bones[mapping.digits['middle'].controls[1]]
    limit = next((c for c in control.constraints if c.type == 'LIMIT_ROTATION' and c.use_limit_z
                  and c.owner_space == 'LOCAL' and not c.mute), None)
    if limit and abs(limit.max_z + limit.min_z) > .35:
        basis = _bone_world(rig_eval, control.name).to_quaternion()
        flex = (basis @ _AXES[2]).cross(basis @ _AXES[1])
        if flex.dot(inward) * (limit.max_z + limit.min_z) < 0.:
            inward.negate()
    return wrist, knuckles, center, forward, across, inward


def _pad_point(points, tail, axis, inward, use_pad):
    if points is None or not len(points):
        return tail.copy()
    delta = points - np.asarray(tail)
    along = delta @ np.asarray(axis)
    underside = delta @ np.asarray(inward)
    score = along + (.75 if use_pad else .15) * underside
    return Vector(points[int(np.argmax(score))])


def _surface_target(surface, point, outward):
    n = outward.normalized()
    p, actual = surface.cast(point + n * .018, -n, .05)
    if p is None:
        p, actual, _ = surface.nearest(point)
    if p is None:
        p, actual = point, n
    if actual.dot(n) < 0.:
        actual = -actual
    return FingerTarget(p.copy(), actual.copy())


def _opposite(surface, near, normal):
    if not surface.closed:
        return near, 0.
    for offset in (.0003, .00006, .001):
        far, _ = surface.cast(near - normal * offset, -normal)
        if far is not None and (near - far).length > offset + .00002:
            return far, (near - far).length
    return near, 0.


def _palm_contact(samples, reference, forward, across, inward):
    skin = samples.get('palm')
    if skin is None:
        return reference + inward * .009
    relative = skin - np.asarray(reference)
    distances = np.linalg.norm(relative @ np.asarray((forward, across)).T, axis=1)
    patch = skin[distances < .040]
    if not len(patch):
        patch = skin
    return Vector(patch[np.argmax(patch @ np.asarray(inward))])


def _nearest_edge(surface, point, n, tangent):
    solutions = []
    across = n.cross(tangent)
    for direction in (tangent, -tangent, across, -across):
        far = .080
        q, _ = surface.cast(point + n * .015 + direction * far, -n, .025)
        if q is not None:
            continue
        near = 0.
        for _ in range(10):
            middle = (near + far) * .5
            q, qn = surface.cast(point + n * .015 + direction * middle, -n, .025)
            if q is not None and qn.dot(n) > .3:
                near = middle
            else:
                far = middle
        solutions.append((near, direction))
    return min(solutions, key=lambda s: s[0]) if solutions else (.080, -tangent)


def _project_calibrated_targets(surface, measured, mode, normal):
    targets = {}
    for digit, point in measured.surface_targets.items():
        if mode == 'HOOK' and digit == 'thumb':
            continue
        if mode == 'PALM':
            # Fingers outside a finite face can rest beyond its edge.
            on_surface, outward = surface.cast(point + normal * .015, -normal, .030)
            if outward is not None and outward.dot(normal) < .95:
                continue
        else:
            on_surface, outward, _ = surface.nearest(point)
        if on_surface is None:
            continue
        region = 'index_side' if digit == 'index' and mode == 'SIDE_PINCH' else ''
        if mode in {'WRAP', 'HOOK', 'PALM'}:
            region = digit
        targets[digit] = FingerTarget(on_surface, outward, region != 'index_side', region)
    return targets


def retwist_calibrated(plan, tangent_world):
    """Reorient one captured contact about its point, without resampling the scene."""
    if tangent_world is None:
        return plan
    measured = plan.calibration
    normal = plan.normal_world
    previous = measured.tangent_world
    tangent = _tangent(_unit(tangent_world), normal)
    if plan.handle_axis is not None:
        tangent = plan.handle_axis.copy() if plan.handle_axis.dot(tangent) >= 0. else -plan.handle_axis
    angle = atan2(normal.dot(previous.cross(tangent)), previous.dot(tangent))
    rotation = Quaternion(normal, angle)
    p = plan.point_world
    wrist_position = p + rotation @ (measured.wrist_position - p)
    wrist_rotation = rotation @ measured.wrist_rotation
    points = {name: p + rotation @ (point - p) for name, point in measured.surface_targets.items()}
    oriented = replace(measured, wrist_position=wrist_position, wrist_rotation=wrist_rotation,
                       tangent_world=tangent, surface_targets=points)
    return replace(plan, tangent_world=tangent, wrist_position=wrist_position, wrist_rotation=wrist_rotation,
                   targets=_project_calibrated_targets(plan.surface, oriented, plan.mode, normal),
                   calibration=oriented)


def make_contact(rig, side, prop, point_world, normal_world, tangent_world=None, mode='POINT', *,
                 mapping=None, depsgraph=None, context=None, surface=None):
    """Plan from the clicked surface point. For wrap/hook, tangent is the handle axis."""
    if mode not in {name for name, _, _ in MODES}:
        raise ValueError('未知的手部接触方式')
    context = context or bpy.context
    graph = depsgraph or context.evaluated_depsgraph_get()
    hand = mapping or resolve_hand(rig, side)
    source = rig.evaluated_get(graph)
    wrist, knuckles, center, forward, across, inward = _basis(hand, source)
    n = _unit(normal_world, '表面法线无效')
    p = Vector(point_world)
    if len(p) != 3 or not all(isfinite(i) for i in p):
        raise ValueError('表面接触点无效')
    t = _tangent(_unit(tangent_world) if tangent_world is not None else (
        across if mode in {'WRAP', 'HOOK'} else forward), n)
    surface = surface or Surface(prop, graph)
    near = _surface_target(surface, p, n).point
    far, thickness = _opposite(surface, near, n)
    handle_axis = None
    if mode in {'WRAP', 'HOOK'}:
        n, fitted_axis = contact_geometry.grasp_frame(surface, near, n, t, thickness)
        if fitted_axis is not t:
            handle_axis = fitted_axis
            t = fitted_axis
    measured = finger_calibration.fit(hand, mode, near, n, t, thickness, wrist.to_quaternion(),
                                      explicit_tangent=tangent_world is not None)
    if measured is not None:
        targets = _project_calibrated_targets(surface, measured, mode, n)
        return ContactPlan(hand, prop, p, n, t, mode, measured.wrist_position, measured.wrist_rotation,
                           targets, surface, inward, {digit: (0., 0., 0.) for digit in DIGITS},
                           calibration=measured, handle_axis=handle_axis)
    samples = _mesh_regions(hand, context, graph)
    positions = {}
    for digit, chain in hand.digits.items():
        bone = source.pose.bones[chain.deform[-1]]
        tail = source.matrix_world @ bone.tail
        heading = _unit(tail - _bone_world(source, bone.name).translation)
        positions[digit] = _pad_point(samples.get(digit + '_tip'), tail, heading, inward, mode != 'POINT')

    close = (.28, .90, .85, .82)
    curl = {'thumb': (.45, .45, .30), **{digit: close for digit in DIGITS[1:]}}
    desired_inward = -n
    edge_depth = None
    if mode == 'POINT':
        # Approach the surface at an angle. A palm-parallel approach pushes
        # fingers through the target before the fingertip reaches it.
        desired_forward = (t * .56 - n * .83).normalized()
        desired_inward = _tangent(-n, desired_forward)
    elif mode in {'WRAP', 'HOOK'}:
        desired_forward = t.cross(n)
        if desired_forward.dot(forward) < 0:
            desired_forward.negate()
    elif mode in {'PINCH', 'SIDE_PINCH'}:
        edge_depth, toward_edge = _nearest_edge(surface, near, n, t)
        # Approach the pinched point past its nearest free border. Angle
        # the wrist to put one digit on each face of the edge.
        desired_forward = -toward_edge
        if mode == 'SIDE_PINCH':
            desired_inward = (-n * .65 + desired_forward.cross(n) * .76).normalized()
    else:
        desired_forward = t
    from_basis = Matrix((forward, inward, forward.cross(inward))).transposed()
    to_basis = Matrix((desired_forward, desired_inward, desired_forward.cross(desired_inward))).transposed()
    orient = (to_basis @ from_basis.transposed()).to_quaternion()
    palm_offset = center - wrist.translation
    palm_offset -= forward * min(.023, palm_offset.length * .3)
    palm_surface = _palm_contact(samples, wrist.translation + palm_offset, forward, across, inward)
    targets = {}
    if mode == 'POINT':
        targets['index'] = FingerTarget(near, n, False)
        curl['index'] = (0., 0., 0.)
        root = near + n * .0005 - orient @ (positions['index'] - wrist.translation)
    elif mode == 'PALM':
        root = near - orient @ (palm_surface - wrist.translation) + n * .001
        for digit in DIGITS:
            estimated = root + orient @ (positions[digit] - wrist.translation)
            targets[digit] = _surface_target(surface, estimated, n)
        curl = {digit: (0., 0., 0.) for digit in DIGITS}
    elif mode in {'PINCH', 'SIDE_PINCH'}:
        if not surface.closed or thickness < .0003:
            raise ValueError('捏取需要有厚度且闭合的道具网格')
        thumb = far + desired_forward * (.004 if mode == 'SIDE_PINCH' else 0.)
        targets = {'index': _surface_target(surface, near, n), 'thumb': _surface_target(surface, thumb, -n)}
        if mode == 'SIDE_PINCH':
            targets['index'] = FingerTarget(near, n, False)
        # Thumb reach, not the length of an outstretched index, limits how
        # far the hand may be placed behind a pinched edge.
        center_pair = near.lerp(far, .5)
        reach = min((positions['thumb'] - wrist.translation).length * .85, .095)
        reach = max(reach, min(.105, edge_depth + .060))
        root = center_pair - desired_forward * reach + n * (.034 if mode == 'PINCH' else .023)
        root -= orient @ ((knuckles['index'] - center) * .45)
    else:
        if not surface.closed or thickness < .002:
            raise ValueError('包握和勾柄需要有厚度且闭合的道具网格')
        radius = thickness * .5
        cylinder_center = near.lerp(far, .5)
        span = (knuckles['index'] - knuckles['little']).length
        thumb_lateral = float((orient @ (knuckles['index'] - knuckles['little'])).dot(t))
        along_axis = t if thumb_lateral >= 0. else -t
        # Soft profile around the measured cross-section: proximal pads
        # approach the near face, distal pads turn around its far shoulder.
        arc = 2.05 if mode == 'WRAP' else 2.35
        for index, digit in enumerate(DIGITS[1:]):
            bearing = n * cos(arc) + desired_forward * sin(arc)
            offset = along_axis * ((1.5 - index) * span / 3.2)
            seed = cylinder_center + offset + bearing * radius
            targets[digit] = _surface_target(surface, seed, bearing)
        if mode == 'WRAP':
            bearing = n * .34 - desired_forward * .94
            targets['thumb'] = _surface_target(surface, cylinder_center + bearing * radius
                                               + along_axis * (span * .27), bearing)
        else:
            curl['thumb'] = (.2, .35, .15)
            for digit in DIGITS[1:]:
                curl[digit] = (.35, 1.15, 1.10)
        root = near + n * .003 - orient @ (palm_surface - wrist.translation)
    hint = ('超出角色的已标定尺寸，使用普通求解' if finger_calibration.profile_for(hand)
            else '当前骨架使用普通求解')
    return ContactPlan(hand, prop, p, n, t, mode, root, orient @ wrist.to_quaternion(),
                       targets, surface, inward, curl, calibration_hint=hint, handle_axis=handle_axis)


def _bone_angles(bone):
    if bone.rotation_mode == 'AXIS_ANGLE':
        return Quaternion(tuple(bone.rotation_axis_angle[1:]), bone.rotation_axis_angle[0]).to_euler()
    if bone.rotation_mode == 'QUATERNION':
        return bone.rotation_quaternion.to_euler()
    return bone.rotation_euler.copy()


def _set_angles(bone, values):
    euler = Euler(tuple(values), bone.rotation_mode if bone.rotation_mode not in {'QUATERNION', 'AXIS_ANGLE'} else 'XYZ')
    if bone.rotation_mode == 'QUATERNION':
        rotation = euler.to_quaternion()
        if bone.rotation_quaternion.dot(rotation) < 0.:
            rotation.negate()
        bone.rotation_quaternion = rotation
    elif bone.rotation_mode == 'AXIS_ANGLE':
        axis, angle = euler.to_quaternion().to_axis_angle()
        bone.rotation_axis_angle = (angle, *axis)
    else:
        bone.rotation_euler = euler


def _angle_limits(bone, palm):
    limit = next((c for c in bone.constraints if c.type == 'LIMIT_ROTATION' and
                  c.owner_space == 'LOCAL' and c.influence > .999 and not c.mute), None)
    rest = _bone_angles(bone)
    bounds = []
    for i, axis in enumerate('xyz'):
        if bone.lock_rotation[i]:
            bounds.append((rest[i], rest[i]))
        elif limit and getattr(limit, 'use_limit_' + axis):
            bounds.append((getattr(limit, 'min_' + axis), getattr(limit, 'max_' + axis)))
        else:
            bounds.append((rest[i] - (.50 if palm else 1.55), rest[i] + (.50 if palm else 1.55)))
    return bounds


def _keep_skin(points, origin, axis, inward, how_many=8):
    if points is None or not len(points):
        return ()
    offsets = points - np.asarray(origin)
    score_a = offsets @ np.asarray(axis)
    score_n = offsets @ np.asarray(inward)
    order = np.argsort(score_a)
    indices = {int(order[0]), int(order[-1]), int(np.argmax(score_n)), int(np.argmin(score_n))}
    for chunk in np.array_split(order, 4):
        if len(chunk):
            indices.add(int(chunk[np.argmax(score_n[chunk])]))
    return tuple(Vector(points[i]) for i in sorted(indices)[:how_many])


class _DigitSolve:
    """Small bounded least-squares solve. Evaluated skin samples travel with the joints."""

    def __init__(self, hand, digit, graph, skin, inward, use_pad, permit_palm, obstacle=None):
        self.rig = hand.rig
        chain = hand.digits[digit]
        # The thumb metacarpal supplies opposition and cannot be approximated
        # by bending the terminal hinge alone.
        palm = bool(chain.palm_control and (digit == 'thumb' or permit_palm))
        names = (chain.palm_control, *chain.controls) if palm else chain.controls
        self.bones = [hand.rig.pose.bones[name] for name in names]
        self.initial = np.asarray([tuple(_bone_angles(bone)) for bone in self.bones])
        self.bounds = np.asarray([_angle_limits(bone, i == 0 and palm)
                                  for i, bone in enumerate(self.bones)])
        self.active = np.argwhere(self.bounds[:, :, 1] - self.bounds[:, :, 0] > 1e-6)
        self.mode = [bone.rotation_mode if bone.rotation_mode not in {'QUATERNION', 'AXIS_ANGLE'}
                     else 'XYZ' for bone in self.bones]
        evaluated = hand.rig.evaluated_get(graph)
        worlds = [_bone_world(evaluated, name) for name in names]
        self.relative = [worlds[0], *(a.inverted_safe() @ b for a, b in zip(worlds, worlds[1:]))]
        self.orig_rot = [Euler(tuple(v), m).to_quaternion().inverted() for v, m in zip(self.initial, self.mode)]
        tip_bone = evaluated.pose.bones[chain.deform[-1]]
        tail = evaluated.matrix_world @ tip_bone.tail
        heading = _unit(tail - _bone_world(evaluated, tip_bone.name).translation)
        self.probe = worlds[-1].inverted_safe() @ _pad_point(skin.get(digit + '_tip'), tail, heading, inward, use_pad)
        self.has_skin = bool(digit + '_tip' in skin)
        self.skin = [[] for _ in worlds]
        # Assign each sampled skin point to its closest joint segment,
        # preserving mid-knuckle collision checks as well as the tip.
        samples = _keep_skin(skin.get(digit), worlds[0].translation, heading, inward)
        if obstacle and digit in skin:
            # Include the real deepest points on the current hand, in
            # addition to the sparse preview skin probes.
            penetrating = []
            for row in skin[digit]:
                point = Vector(row)
                distance, _, _ = obstacle.signed(point, -inward)
                if distance < -.0004:
                    penetrating.append((distance, point))
            samples = (*samples, *(v for _, v in sorted(penetrating, key=lambda pair: pair[0])[:6]))
        for point in samples:
            i = min(range(int(palm), len(worlds)), key=lambda i: (
                point - worlds[i].translation.lerp(worlds[i+1].translation if i + 1 < len(worlds) else tail, .5)
            ).length_squared)
            self.skin[i].append(worlds[i].inverted_safe() @ point)
        # Local flex axes differ on the two sides and between characters.
        self.flex = []
        for i, world in enumerate(worlds):
            direction = (worlds[i+1].translation if i + 1 < len(worlds) else tail) - world.translation
            allowed = [j for k, j in self.active if k == i]
            scores = [(j, (world.to_quaternion() @ _AXES[j]).cross(direction).dot(inward)) for j in allowed]
            self.flex.append(max(scores, key=lambda pair: abs(pair[1])) if scores else (2, 1.))

    def _forward(self, angles):
        m = Matrix.Identity(4)
        checkpoints = []
        for i, (relative, inv, mode, local) in enumerate(zip(self.relative, self.orig_rot, self.mode, angles)):
            q = inv @ Euler(tuple(local), mode).to_quaternion()
            m = m @ relative @ q.to_matrix().to_4x4()
            checkpoints.extend(m @ p for p in self.skin[i])
        return m @ self.probe, checkpoints

    def _safe_value(self, value):
        return np.clip(value, self.bounds[:, :, 0], self.bounds[:, :, 1])

    def solve(self, target, surface, inward, style, *, refine, iterations=None):
        initial = self._safe_value(self.initial)
        reference = initial.copy()
        for i, amount in enumerate(reversed(style[-len(self.bones):]), start=1):
            segment = len(self.bones) - i
            axis, sign = self.flex[segment]
            if len(self.bones) != len(style) and segment == 0 and len(self.bones) == 4:
                continue
            amount = amount if sign >= 0. else -amount
            reference[segment, axis] = amount
        reference = self._safe_value(reference)
        if not len(self.active):
            return initial, np.inf
        rs, cs = self.active.T
        scale = np.full(len(rs), .004 if target else .01)
        if target:
            scale[rs == 0] *= .85
        def residual(angles):
            probe, points = self._forward(angles)
            regularizer = scale * (angles[rs, cs] - reference[rs, cs])
            if target is None:
                primary = np.empty((0,))
            else:
                requested = target.point + target.normal * .0006
                primary = np.asarray(probe - requested)
            penalties = []
            if refine:
                for point in (*points, probe):
                    d, _, _ = surface.signed(point, target.normal if target else -inward)
                    penalties.append(2.8 * min(0., d + .00025))
            return np.concatenate((primary, regularizer, penalties))
        candidates = (initial, reference) if target else (reference,)
        poses = [(residual(a), a.copy()) for a in candidates]
        residual_now, angles = min(poses, key=lambda row: float(row[0] @ row[0]))
        cost = float(residual_now @ residual_now)
        for _ in range(iterations if iterations is not None else 15 if refine else 8):
            if cost < 1e-8:
                break
            jac = np.empty((len(residual_now), len(rs)))
            eps = .0015
            for k, (i, j) in enumerate(self.active):
                trial = angles.copy()
                trial[i, j] += eps
                jac[:, k] = (residual(trial) - residual_now) / eps
            delta = np.linalg.solve(jac.T @ jac + np.eye(len(rs)) * .000004,
                                    -(jac.T @ residual_now))
            delta = np.clip(delta, -.30, .30)
            improved = False
            for m in (1., .45, .18):
                trial = angles.copy()
                trial[rs, cs] += delta * m
                trial = self._safe_value(trial)
                next_res = residual(trial)
                new_cost = float(next_res @ next_res)
                if new_cost + 1e-10 < cost:
                    residual_now, angles, cost = next_res, trial, new_cost
                    improved = True
                    break
            if not improved:
                break
        return angles, cost

    def apply(self, angles, strength):
        for bone, values in zip(self.bones, self.initial + (angles - self.initial) * strength):
            _set_angles(bone, values)


def fit_wrist_pose(context, plan):
    """Balance reach and palm clearance before moving the rig to a grasp."""
    if plan.mode == 'POINT' or plan.calibration:
        return plan
    hand = plan.mapping
    graph = context.evaluated_depsgraph_get()
    wrist, _, _, forward, _, inward = _basis(hand, hand.rig.evaluated_get(graph))
    skin = _mesh_regions(hand, context, graph)
    palm = _keep_skin(skin.get('palm'), wrist.translation, forward, inward)
    targets = {**plan.targets, **(plan.fixed_targets or {})}
    moving = {digit: _DigitSolve(hand, digit, graph, skin, inward, goal.use_pad, True)
              for digit, goal in targets.items()}
    roots = {digit: solver.relative[0].copy() for digit, solver in moving.items()}
    goal_pos, goal_rot = plan.wrist_position.copy(), plan.wrist_rotation.copy()
    original = wrist.inverted_safe()
    best = None
    shift_total = Vector()
    rotation_total = Vector()

    for _ in range(5):
        transform = Matrix.LocRotScale(goal_pos, goal_rot, None) @ original
        jac, error = [], []
        cost = 0.
        for digit, solver in moving.items():
            target = targets[digit]
            solver.relative[0] = transform @ roots[digit]
            angles, _ = solver.solve(target, plan.surface, transform.to_3x3() @ inward,
                                     plan.preferred_curl[digit], refine=True, iterations=8)
            probe, checkpoints = solver._forward(angles)
            residual = target.point + target.normal * .001 - probe
            weight = 1.6 if digit == 'thumb' else 1.
            cost += weight * residual.length_squared
            for axis_index, axis in enumerate(_AXES):
                angular = (probe - goal_pos).cross(axis)
                jac.append([*(axis * weight), *(angular * 8 * weight)])
                error.append(residual[axis_index] * weight)
            samples = [(*plan.surface.signed(p, target.normal), p) for p in checkpoints]
            deep = min(samples, key=lambda row: row[0], default=None)
            if deep and deep[0] < -.001:
                depth, outward, _, p = deep
                angular = (p - goal_pos).cross(outward)
                jac.append([*(outward * 2.4), *(angular * 8 * 2.4)])
                error.append((-depth - .001) * 2.4)
                cost += 4. * depth ** 2

        for point in palm:
            p = transform @ point
            depth, outward, _ = plan.surface.signed(p, plan.normal_world)
            if depth < -.0007:
                angular = (p - goal_pos).cross(outward)
                jac.append([*(outward * 3.5), *(angular * 8 * 3.5)])
                error.append((-depth - .0007) * 3.5)
                cost += 6. * depth ** 2
        cost += .025 * shift_total.length_squared + .0002 * rotation_total.length_squared
        if best is None or cost < best[0]:
            best = (cost, goal_pos.copy(), goal_rot.copy())
        if not jac or cost <= 1e-6:
            break
        A, b = np.asarray(jac), np.asarray(error)
        delta = np.linalg.solve(A.T @ A + np.diag((.30, .30, .30, .20, .20, .20)), A.T @ b)
        translation, rotation = Vector(delta[:3]), Vector(delta[3:] * 8)
        if translation.length > .012:
            translation = translation.normalized() * .012
        if rotation.length > .13:
            rotation = rotation.normalized() * .13
        if (translation.length < .0005 and rotation.length < .02) or (
                (shift_total + translation).length > .055 or (rotation_total + rotation).length > .50):
            break
        goal_pos += translation
        shift_total += translation
        if rotation.length > 1e-6:
            goal_rot = Quaternion(rotation.normalized(), rotation.length) @ goal_rot
            rotation_total += rotation
    if best:
        _, plan.wrist_position, plan.wrist_rotation = best
    return plan


def measure_contact(context, plan, *, skin=None):
    """Distances on the evaluated skin, with stated target and penetration separately."""
    graph = context.evaluated_depsgraph_get()
    if skin is None:
        skin = _mesh_regions(plan.mapping, context, graph)
    result = {}
    for digit in (*DIGITS, 'palm'):
        values = skin.get(digit)
        target = (plan.fixed_targets or {}).get(digit, plan.targets.get(digit))
        if digit == 'palm' and plan.mode == 'PALM' and target is None and not plan.calibration:
            target = FingerTarget(plan.point_world, plan.normal_world)
        if values is None or not len(values):
            result[digit] = {'skin_samples': 0}
            continue
        penetration = plan.surface.deepest_penetration(values, plan.normal_world)
        patch = skin.get(target.region or digit + '_tip', values) if target else values
        closest = (float(np.linalg.norm(patch - np.asarray(target.point), axis=1).min()) * 1000
                   if target else None)
        result[digit] = {'skin_samples': len(values), 'closest_to_target_mm': closest,
                         'deepest_penetration_mm': penetration * 1000}
    return result


def _rotation_property(bone):
    return {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}.get(
        bone.rotation_mode, 'rotation_euler')


def write_pose_keys(rig, bone_names, frame, *, key_location_bones=()):
    """Write a full hand pose to an isolated Action, respecting existing channels."""
    from .. import native, production_layers, production_slot
    from ..production_drivers import require_undriven

    if type(frame) not in (int, float) or not isfinite(frame):
        raise ValueError('手部关键帧需要有效的帧数')
    if rig.library or rig.override_library:
        raise ValueError('请在本地可编辑的骨架副本上写入手部关键帧')
    loc_names = set(key_location_bones)
    values = {}
    for name in dict.fromkeys(bone_names):
        bone = rig.pose.bones.get(name)
        if bone is None:
            raise ValueError(f'待插键骨骼不存在：{name}')
        if name in loc_names:
            path = bone.path_from_id('location')
            values.update({(path, index): float(value) for index, value in enumerate(bone.location)
                           if not bone.lock_location[index]})
        if all(bone.lock_rotation):
            continue
        prop = _rotation_property(bone)
        path = bone.path_from_id(prop)
        values.update({(path, index): float(value) for index, value in enumerate(getattr(bone, prop))
                       if prop != 'rotation_euler' or not bone.lock_rotation[index]})
    if not values:
        return {'channels': 0, 'action': None, 'source_action': None, 'slot_identifier': None}
    require_undriven(rig, values)
    binding = native.binding_state(rig)
    source, slot = binding['action'], binding['slot']
    ad = rig.animation_data
    if ad and ad.use_tweak_mode:
        raise ValueError('请退出非线性动画调整模式后写入手部关键帧')
    if source:
        if slot is None:
            raise ValueError('当前活动动作没有已绑定的骨架槽')
        bags = production_slot._slot_bags(source)
        bag = bags.get(slot.identifier, (None, None))[1]
        for path, index in values:
            curve = bag.fcurves.find(path, index=index) if bag else None
            if curve is not None and (curve.lock or curve.mute or curve.modifiers or curve.sampled_points):
                raise ValueError(f'手部关键帧与锁定、静音或带修改器的曲线冲突：{path}[{index}]')
    action = None
    try:
        if source:
            action = source.copy()
            action.name = '手部摆姿 · ' + source.name
            action.use_fake_user = False
            target_slot, target_bag = production_slot._slot_bags(action)[slot.identifier]
            if not target_bag:
                target_bag = action.layers[0].strips[0].channelbag(target_slot, ensure=True)
        else:
            action, target_slot, target_bag = production_layers._new_action(rig, '手部摆姿')
        for (path, index), value in values.items():
            curve = target_bag.fcurves.find(path, index=index) or target_bag.fcurves.new(path, index=index)
            curve.keyframe_points.insert(frame, value, options={'FAST'})
            curve.update_autoflags(rig)
            curve.update()
        ad = rig.animation_data_create()
        ad.action = action
        ad.action_slot = target_slot
    except Exception:
        native.restore_binding(rig, binding)
        if action is not None:
            bpy.data.actions.remove(action)
        raise
    if source is not None and source.library is None:
        source.use_fake_user = True
    return {'channels': len(values), 'action': action.name, 'source_action': source.name if source else None,
            'slot_identifier': target_slot.identifier}


def apply_fingers(context, plan, *, strength=1., fixed_digits=(), refine=True, keyframe=None):
    """Change only mapped animator controls. A failed polish leaves the best evaluated hand."""
    if not 0. <= float(strength) <= 1.:
        raise ValueError('手指摆姿强度必须在 0 到 1 之间')
    hand = plan.mapping
    if plan.calibration and not plan.independent_digit:
        return _apply_calibrated(context, plan, strength, set(fixed_digits), refine, keyframe)
    graph = context.evaluated_depsgraph_get()
    _, _, _, _, _, inward = _basis(hand, hand.rig.evaluated_get(graph))
    fixed = set(fixed_digits) - set(plan.fixed_targets or ())
    skin = _mesh_regions(hand, context, graph)
    changed = []
    old = {}
    scores = {}

    def score(name, points):
        target = (plan.fixed_targets or {}).get(name, plan.targets.get(name))
        surf = plan.surface
        rows = points.get(name)
        if rows is None:
            return None
        closest = min((Vector(row) - target.point).length for row in points.get(name + '_tip', rows)) if target else 0.
        deepest = surf.deepest_penetration(rows, target.normal if target else plan.normal_world)
        return closest + 3.0 * max(0., deepest - .001)

    try:
        held = set(plan.fixed_targets or {})
        order = [name for name in DIGITS if name not in held] + [name for name in DIGITS if name in held]
        for index, name in enumerate(order):
            if name in fixed or name not in hand.digits:
                continue
            target = (plan.fixed_targets or {}).get(name, plan.targets.get(name))
            if plan.independent_digit and target is None:
                continue
            if name in held and (index == 0 or order[index-1] not in held):
                context.view_layer.update()
                graph = context.evaluated_depsgraph_get()
                skin = _mesh_regions(hand, context, graph)
            solver = _DigitSolve(hand, name, graph, skin, inward, target.use_pad if target else True,
                                 not plan.independent_digit or (plan.couple_palm and name in {'index', 'little'}))
            for bone in solver.bones:
                old.setdefault(bone.name, (bone, tuple(_bone_angles(bone))))
            scores[name] = score(name, skin) if refine else None
            solved, _ = solver.solve(target, plan.surface, inward, plan.preferred_curl[name], refine=refine)
            solver.apply(solved, strength)
            changed.extend(solver.bones)
        context.view_layer.update()
        if refine:
            after = _mesh_regions(hand, context, graph)
            if plan.independent_digit or plan.mode in {'POINT', 'PALM'}:
                for name in scores:
                    before, later = scores[name], score(name, after)
                    # The user's previously authored pose may already be good.
                    if before is None or later is None or later <= before + .0002:
                        continue
                    chain = hand.digits[name]
                    for bone_name in (chain.palm_control, *chain.controls):
                        if bone_name in old:
                            _set_angles(*old[bone_name])
                context.view_layer.update()
        measured = measure_contact(context, plan) if refine else None
        keys = write_pose_keys(hand.rig, [bone.name for bone in changed], keyframe) if keyframe is not None else None
    except Exception:
        for bone, value in old.values():
            _set_angles(bone, value)
        context.view_layer.update()
        raise

    return {'written_bones': list(dict.fromkeys(b.name for b in changed)), 'keys': keys, 'contact': measured}


def _apply_calibrated(context, plan, strength, fixed, refine, keyframe, *, evaluate=True):
    """Apply a measured pose absolutely, preserving animator locks and source actions."""
    hand = plan.mapping
    controls = {bn for digit, chain in hand.digits.items() if digit not in fixed
                for bn in (chain.palm_control, *chain.controls) if bn}
    ad = hand.rig.animation_data
    driven_paths = {f.data_path for f in ad.drivers} if ad else set()
    old = {}
    moved = []
    try:
        for name, angles in plan.calibration.angles.items():
            bone = hand.rig.pose.bones.get(name)
            if name not in controls or not _control_is_writable(hand.rig, bone, driven_paths):
                continue
            moved.append(name)
            raw = _bone_angles(bone)
            low, high = np.array(_angle_limits(bone, '掌骨' in bone.name)).T
            wanted = np.clip(angles, low, high)
            delta = (wanted - np.asarray(raw)) * strength
            if float(np.max(np.abs(delta))) > 1e-7:
                old[name] = bone.matrix_basis.copy()
                _set_angles(bone, np.asarray(raw) + delta)
        if evaluate:
            context.view_layer.update()
        if plan.fixed_targets:
            fixed_plan = replace(plan, targets=plan.fixed_targets, independent_digit=next(iter(plan.fixed_targets)),
                                 calibration=None)
            for digit in plan.fixed_targets:
                chain = hand.digits[digit]
                for name in (chain.palm_control, *chain.controls):
                    if name and name not in old:
                        old[name] = hand.rig.pose.bones[name].matrix_basis.copy()
            result = apply_fingers(context, fixed_plan, refine=refine)
            moved = list(dict.fromkeys((*moved, *result['written_bones'])))
        measured = measure_contact(context, plan) if refine else None
        if (measured and plan.mode == 'HOOK' and 'thumb' not in fixed
                and measured['thumb'].get('deepest_penetration_mm', 0.) > 1.5):
            measured = _relax_hook_thumb(context, plan, measured)
        keys = write_pose_keys(hand.rig, moved, keyframe) if keyframe is not None else None
    except Exception:
        for name, matrix in old.items():
            hand.rig.pose.bones[name].matrix_basis = matrix
        context.view_layer.update()
        raise
    return {'written_bones': moved, 'keys': keys,
            'calibration': {'character': plan.calibration.rig_name,
                            'sample_thickness_m': plan.calibration.sample_size_m,
                            'reference_sizes_m': plan.calibration.references_m},
            'contact': measured}


def _relax_hook_thumb(context, plan, before):
    """Leave the hook's four holding fingers in place while clearing the free thumb."""
    hand = plan.mapping
    graph = context.evaluated_depsgraph_get()
    _, _, _, _, _, inward = _basis(hand, hand.rig.evaluated_get(graph))
    skin = _mesh_regions(hand, context, graph)
    solver = _DigitSolve(hand, 'thumb', graph, skin, inward, True, True, obstacle=plan.surface)
    old = {bone.name: bone.matrix_basis.copy() for bone in solver.bones}
    rotations, _ = solver.solve(None, plan.surface, inward, (), refine=True, iterations=12)
    solver.apply(rotations, 1.)
    context.view_layer.update()
    after = measure_contact(context, plan)
    if (after['thumb'].get('deepest_penetration_mm', 0.) <
            before['thumb'].get('deepest_penetration_mm', 0.) - .15
            and all(after[d].get('deepest_penetration_mm', 0.) <= before[d].get('deepest_penetration_mm', 0.) + .10
                    for d in (*DIGITS[1:], 'palm'))):
        return after
    for name, basis in old.items():
        hand.rig.pose.bones[name].matrix_basis = basis
    context.view_layer.update()
    return before


def current_finger_contact(context, mapping, digit, *, use_pad=True):
    """Return a visible endpoint, suitable for a fixed target or an animator measurement."""
    graph = context.evaluated_depsgraph_get()
    evaluated = mapping.rig.evaluated_get(graph)
    _, _, _, _, _, inward = _basis(mapping, evaluated)
    chain = mapping.digits[digit]
    bound = evaluated.pose.bones[chain.deform[-1]]
    tail = evaluated.matrix_world @ bound.tail
    axis = _unit(tail - _bone_world(evaluated, bound.name).translation)
    skin = _mesh_regions(mapping, context, graph)
    return FingerTarget(_pad_point(skin.get(digit + '_tip'), tail, axis, inward, use_pad), -inward, use_pad)


def _fixed_targets(mapping):
    records = _json_prop(mapping.rig, _HOLDS).get(mapping.side, {})
    if isinstance(records, list):
        return {digit: None for digit in records if digit in mapping.digits}
    return {digit: FingerTarget(Vector(item['point']), Vector(item['normal']), bool(item['use_pad']))
            for digit, item in records.items() if digit in mapping.digits}


def solve_digit(context, plan, digit, point_world, normal_world=None, *, fixed_targets=None,
                couple_palm=False, keyframe=None):
    """Move just a chosen fingertip. Optional fixed fingertip goals are solved together."""
    if digit not in plan.mapping.digits:
        raise ValueError('所选手指未校准')
    target = FingerTarget(Vector(point_world), Vector(normal_world) if normal_world is not None else plan.normal_world)
    changed = replace(plan, targets={digit: target}, independent_digit=digit, fixed_targets=fixed_targets,
                      couple_palm=couple_palm)
    return apply_fingers(context, changed, keyframe=keyframe)


def prepare_wrist_solve(hand):
    """Freeze body topology and fast writeback references for a reversible drag."""
    from . import fast_writeback as fw, rig_adapter as ra

    rig, mapping = hand.rig, hand.body
    model, _ = ra.build_articulated_model(rig, mapping)
    return model, fw.capture_ik_sync_offsets(rig, mapping), fw.capture_fast_drag_cache(rig, mapping, model)


def prepare_calibrated_drag(context, plan):
    """Capture one stroke's wrist basis. The returned writer never evaluates Blender."""
    from . import fast_writeback as fw, prop_contact, qp_solver as qp, rig_adapter as ra

    hand = plan.mapping
    rig, mapping, side = hand.rig, hand.body, hand.side
    role = 'hand.' + side
    evaluated = rig.evaluated_get(context.evaluated_depsgraph_get())
    spec = mapping.ik_specs.get('arm.' + side)
    if spec is not None and ra.is_limb_ik_active(rig, spec):
        ctrl = rig.pose.bones[spec.target_bone]
        ctrl_arm = evaluated.pose.bones[ctrl.name].matrix.copy()
        arm_inverse = evaluated.matrix_world.inverted_safe()
        logical = role_eval_world_matrix(evaluated, mapping, role)
        controller_offset = logical.inverted_safe() @ prop_contact.hand_matrix(evaluated, ctrl.name)
        loc, _, scale = ctrl.matrix_basis.decompose()
        rest_rotation = fw._clamped_basis_rot_quat(ctrl)
        if ctrl.bone.use_local_location:
            basis_projection = (Matrix.LocRotScale(loc, rest_rotation, scale) @ ctrl_arm.inverted_safe()
                                @ arm_inverse)
            def pose_writer(value):
                goal = Matrix.LocRotScale(value.wrist_position, value.wrist_rotation, None) @ controller_offset
                translation, rotation, _ = (basis_projection @ goal).decompose()
                basis = Matrix.LocRotScale(translation, rotation, scale)
                fw._apply_basis_to_bone(rig, None, ctrl.name, basis, write_location=True, use_fast=False)
                return [ctrl.name]
        else:
            parent = evaluated.pose.bones.get(ctrl.parent.name) if ctrl.parent else None
            parent_inverse = parent.matrix.to_3x3().inverted_safe() if parent else Matrix.Identity(3)
            arm_rotation = ctrl_arm.to_3x3().normalized().to_quaternion()
            rotation_delta = rest_rotation @ arm_rotation.inverted()
            ctrl_location = ctrl_arm.translation.copy()
            def pose_writer(value):
                goal = Matrix.LocRotScale(value.wrist_position, value.wrist_rotation, None) @ controller_offset
                desired = arm_inverse @ goal
                final_rotation = rotation_delta @ desired.to_3x3().normalized().to_quaternion()
                final_translation = loc + parent_inverse @ (desired.translation - ctrl_location)
                basis = Matrix.LocRotScale(final_translation, final_rotation, scale)
                fw._apply_basis_to_bone(rig, None, ctrl.name, basis, write_location=True, use_fast=False)
                return [ctrl.name]
        return pose_writer

    model, _, cache = prepare_wrist_solve(hand)
    start_position, start_rotation, start_pose = ra.extract_solver_state(rig, mapping, model)
    movable = {f'{part}.{side}' for part in ('shoulder', 'upper_arm', 'forearm', 'hand')}
    frozen = np.ones(model.n_dofs, dtype=np.uint8)
    for name in movable & model.bone_index.keys():
        index = model.bone_index[name]
        start = model.dof_offset[index]
        frozen[start:start+model.dof_count[index]] = 0
    settings = qp.SolveConfig(max_iters=8, damping=.065)
    inactive = set(model.bone_names) - movable
    def pose_writer(value):
        target = qp.SpatialTask(model.bone_index[role], qp.TASK_FRAME6D_L3,
                                target_pos=tuple(value.wrist_position), target_quat=tuple(value.wrist_rotation),
                                weight_pos=6000., weight_rot=110.)
        result = qp.solve_fullbody(model, start_position, start_rotation, start_pose, tasks=[target],
                                   dof_frozen=frozen, config=settings)
        fw.apply_solved_pose(rig, mapping, model, result.world_pos, result.world_quat,
                            exact=False, use_fast=True, sync_ik=False, skip_roles=inactive, drag_cache=cache)
        return [mapping.role_to_bone[name] for name in movable if name in mapping.role_to_bone]
    return pose_writer


def solve_wrist(context, plan, *, pose_prior=True, precision=True, prepared=None):
    """Bring the selected hand to its suggested start pose using the common body solver."""
    from . import fast_writeback as fw, foot_contact as fc, neural_prior as npr, qp_solver as qp, rig_adapter as ra

    rig, mapping = plan.mapping.rig, plan.mapping.body
    if plan.calibration:
        from . import prop_contact

        side = plan.mapping.side
        hand_name = prop_contact.hand_bone(rig, side, mapping)
        re = rig.evaluated_get(context.evaluated_depsgraph_get())
        logical = role_eval_world_matrix(re, mapping, 'hand.' + side)
        skin_wrist = prop_contact.hand_matrix(re, hand_name)
        offset = logical.inverted_safe() @ skin_wrist
        goal = Matrix.LocRotScale(plan.wrist_position, plan.wrist_rotation, None) @ offset
        spec = mapping.ik_specs.get('arm.' + side)
        if not precision and spec is not None and ra.is_limb_ik_active(rig, spec):
            # Apply the same native IK transform as move_wrists. Finger
            # writeback shares the single dependency graph refresh.
            control = prop_contact.hand_matrix(re, spec.target_bone)
            desired = goal @ skin_wrist.inverted_safe() @ control
            basis = fw._world_to_basis_matrix(rig, re, spec.target_bone, desired, write_location=True)
            fw._apply_basis_to_bone(rig, re, spec.target_bone, basis, write_location=True, use_fast=False)
            return [spec.target_bone]
        return sorted(prop_contact.move_wrists(context, rig, {side: goal}, mapping=mapping,
                        wrist_bones={side: hand_name}, batch_fk=not precision,
                        max_passes=3 if precision else 1))
    model, ik, start_cache = prepared or prepare_wrist_solve(plan.mapping)
    rpos, rquat, q = ra.extract_solver_state(rig, mapping, model)
    goal = plan.wrist_rotation
    role = 'hand.' + plan.mapping.side
    bp = model.bone_index[role]
    task = qp.SpatialTask(bp, qp.TASK_FRAME6D_L3, target_pos=tuple(plan.wrist_position),
                          target_quat=tuple(goal), weight_pos=6000., weight_rot=110.)
    def mask(allowed):
        values = np.ones(model.n_dofs, dtype=np.uint8)
        for name in allowed:
            i = model.bone_index.get(name)
            if i is not None:
                start = model.dof_offset[i]
                values[start:start+model.dof_count[i]] = 0
        return values
    side = plan.mapping.side
    arm = {part + '.' + side for part in ('shoulder', 'upper_arm', 'forearm', 'hand')}
    arm_frozen = mask(arm)
    original = qp.compute_fk_np(model, rpos, rquat, q)
    changed = set()
    def write(tasks, frozen, inactive, exact, cached=None):
        rpos, rquat, q = ra.extract_solver_state(rig, mapping, model)
        result = qp.solve_fullbody(model, rpos, rquat, q, tasks=tasks, dof_frozen=frozen,
                                   config=qp.SolveConfig(max_iters=16 if precision else 8, damping=.04))
        names = fw.apply_solved_pose(rig, mapping, model, result.world_pos, result.world_quat,
                                     exact=exact, use_fast=not exact, sync_ik=True, ik_offsets=ik,
                                     skip_roles=inactive, drag_cache=cached)
        changed.update(name for name in names if mapping.bone_to_role.get(name) not in inactive)
        context.view_layer.update()

    def error():
        re = rig.evaluated_get(context.evaluated_depsgraph_get())
        wrist = role_eval_world_matrix(re, mapping, role)
        turn = goal.rotation_difference(wrist.to_quaternion()).angle
        return (wrist.translation - plan.wrist_position).length, min(turn, 2 * np.pi - turn)

    inactive = set(model.bone_names) - arm
    first_tolerance = (.0004, .008) if plan.calibration else (.0015, .03)
    final_tolerance = (.0007, .012) if plan.calibration else (.002, .04)
    write([task], arm_frozen, inactive, False, start_cache)
    if not precision or all(e <= t for e, t in zip(error(), first_tolerance)):
        return sorted(changed)
    write([task], arm_frozen, inactive, False)
    if all(e <= t for e, t in zip(error(), final_tolerance)):
        return sorted(changed)
    wpos, wrot, wquat, _ = original
    anchors = fc.detect_foot_anchors(rig, mapping, model)
    tasks = [task]
    for s, a in anchors.items():
        h, b, t = fc.anchor_world_points(a, wpos, wquat)
        tasks.extend(fc.build_foot_contact_tasks(a, fc.FOOT_MODE_FLAT, h, b, t,
                                                a.floor_z_detected, preserve_z=True))
    other = {'upper_arm', 'forearm', 'shoulder', 'hand'}
    other_side = 'L' if side == 'R' else 'R'
    inactive = {f'{part}.{other_side}' for part in other} | {'head', 'neck'}
    frozen = mask(set(model.bone_names) - inactive)
    if pose_prior:
        guidance, _ = npr.build_prior_guidance_tasks(model, wpos, wrot, tasks, prior_strength=.33,
                            floor_z=min((a.floor_z_detected for a in anchors.values()), default=0.),
                            height_m=mapping.height_m, front_axis_world=mapping.front_axis_world,
                            dof_frozen=frozen, active_bones={bp}, foot_planted_lr=(1., 1.))
        tasks.extend(guidance)
    write(tasks, frozen, inactive, False)
    if not all(e <= t for e, t in zip(error(), final_tolerance)):
        write(tasks, frozen, inactive, True)
    return sorted(changed)


def _canvas(context, event):
    area = context.area
    if area is None or area.type != 'VIEW_3D':
        return None, None, None
    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
    if region is None:
        return None, None, None
    pixel = Vector((event.mouse_x - region.x, event.mouse_y - region.y))
    return region, area.spaces.active.region_3d, pixel


def _pick_prop(context, rig, origin, direction):
    graph = context.evaluated_depsgraph_get()
    def is_prop(obj):
        return obj.type == 'MESH' and not any(mod.type == 'ARMATURE' and mod.object == rig
                                              for mod in obj.modifiers)
    found, point, normal, _, obj, _ = context.scene.ray_cast(graph, origin, direction)
    if not found:
        return None
    if is_prop(obj):
        return obj, point, normal if normal.dot(direction) <= 0. else -normal
    # Reuse the original ray when the character occludes the prop. Advancing
    # from the skin hit can accidentally start inside a thin nearby prop.
    best_distance = float('inf')
    best = None
    for obj in context.view_layer.objects:
        if not is_prop(obj) or not obj.visible_get():
            continue
        evaluated = obj.evaluated_get(graph)
        matrix = evaluated.matrix_world
        inverse = matrix.inverted_safe()
        local_direction = (inverse.to_3x3() @ direction).normalized()
        hit, local, normal, _ = evaluated.ray_cast(inverse @ origin, local_direction)
        if not hit:
            continue
        point = matrix @ local
        distance = (point - origin).dot(direction)
        if distance < 0. or distance >= best_distance:
            continue
        normal = (inverse.to_3x3().transposed() @ normal).normalized()
        best = obj, point, normal if normal.dot(direction) <= 0. else -normal
        best_distance = distance
    return best


class ACW_OT_pose_hand_surface(bpy.types.Operator):
    bl_idname = 'animation_curves.pose_hand_surface'
    bl_label = '在道具上摆手姿'
    bl_options = {'REGISTER', 'UNDO'}

    side: EnumProperty(name='手', items=_SIDE, default='R')
    mode: EnumProperty(name='接触方式', items=MODES, default='WRAP')
    adjust_digit: BoolProperty(name='只调单指', default=False)
    digit: EnumProperty(name='手指', items=_DIGIT, default='index')
    couple_palm: BoolProperty(name='允许食指、小指带动掌骨微调', default=False)
    place_wrist: BoolProperty(name='移动手腕并联动身体', default=True)
    insert_keys: BoolProperty(name='为结果插键', default=False)
    strength: FloatProperty(name='摆姿强度', min=0., max=1., default=1.)

    @classmethod
    def poll(cls, context):
        return bool(context.object and context.object.type == 'ARMATURE' and
                    context.area and context.area.type == 'VIEW_3D')

    def invoke(self, context, event):
        try:
            self._mapping = resolve_hand(context.object, self.side)
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self._hit = self._surface = self._preview = self._prepared_wrist = None
        self._calibrated_stroke = self._preview_wrist_writer = None
        self._pending_evaluation = False
        self._preview_grip_written = False
        self._initial_pose = {}
        self._written = set()
        self._last_draw = 0.
        context.area.header_text_set('在道具表面按住左键，拖动可指定抓握朝向，松手完成。Esc 取消')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _restore(self, context):
        rig = self._mapping.rig
        for name in self._written:
            rig.pose.bones[name].matrix_basis = self._initial_pose[name]
        if self._written:
            context.view_layer.update()
        self._written.clear()
        self._pending_evaluation = False
        self._preview_grip_written = False

    def _plan(self, context, region, rv, pixel):
        prop, point, normal, start = self._hit
        tangent = None
        if (pixel - start).length >= 5.:
            tangent = region_2d_to_location_3d(region, rv, pixel, point) - point
        if self._calibrated_stroke is not None:
            return retwist_calibrated(self._calibrated_stroke, tangent), {}
        plan = make_contact(self._mapping.rig, self.side, prop, point, normal, tangent,
                            'POINT' if self.adjust_digit else self.mode, mapping=self._mapping,
                            context=context, surface=self._surface)
        self._surface = plan.surface
        fixed = _fixed_targets(self._mapping)
        if self.adjust_digit:
            if self.digit in fixed:
                raise ValueError('请先解除该手指的锁定')
            target = FingerTarget(point, normal, self.digit != 'index')
            plan = replace(plan, targets={self.digit: target}, independent_digit=self.digit,
                           couple_palm=self.couple_palm)
        plan.fixed_targets = {name: target for name, target in fixed.items() if target is not None}
        return plan, fixed

    def _apply(self, context, plan, fixed, *, precision):
        if not precision and self._calibrated_stroke is not None:
            if self._preview_wrist_writer is not None:
                self._written.update(self._preview_wrist_writer(plan))
            # Dragging turns the wrist about the picked point. The captured
            # finger angles stay the same for the entire calibrated stroke.
            if not self._preview_grip_written:
                result = _apply_calibrated(context, plan, self.strength, set(), False, None, evaluate=False)
                self._written.update(result['written_bones'])
                self._preview_grip_written = True
            self._pending_evaluation = True
            context.area.tag_redraw()
            return
        if not self.adjust_digit and self.place_wrist:
            if precision:
                fit_wrist_pose(context, plan)
            self._written.update(solve_wrist(context, plan, precision=precision, prepared=self._prepared_wrist))
        output = apply_fingers(context, plan, strength=self.strength, fixed_digits=fixed, refine=precision)
        self._written.update(output['written_bones'])
        return output

    @staticmethod
    def _measurement_rank(result):
        penetration = max((entry.get('deepest_penetration_mm', 0.) for entry in result.values()), default=0.)
        errors = [entry['closest_to_target_mm'] for entry in result.values()
                  if entry.get('closest_to_target_mm') is not None]
        # Treat a submillimetre change as noise. Once a collision is visible,
        # shortening a different gap does not compensate for making it deeper.
        return max(0., penetration - 1.), sum(errors)

    @staticmethod
    def _close_enough(result):
        targets = [r['closest_to_target_mm'] for r in result.values()
                   if r.get('closest_to_target_mm') is not None]
        deepest = max((r.get('deepest_penetration_mm', 0.) for r in result.values()), default=0.)
        return bool(targets) and max(targets) <= 2. and deepest <= 2.

    def _finalize(self, context, region, rv, pixel):
        rig = self._mapping.rig
        frame = context.scene.frame_current_final if self.insert_keys else None
        if self._preview and (pixel - self._preview[0]).length < 3.:
            _, plan, fixed = self._preview
        else:
            self._restore(context)
            plan, fixed = self._plan(context, region, rv, pixel)
            self._apply(context, plan, fixed, precision=False)
        if self._pending_evaluation:
            context.view_layer.update()
            self._pending_evaluation = False
        preview_measure = measure_contact(context, plan)
        contacts = preview_measure
        if not plan.calibration or not self._close_enough(preview_measure):
            preview_pose = {name: rig.pose.bones[name].matrix_basis.copy() for name in self._written}
            self._restore(context)
            contacts = self._apply(context, plan, fixed, precision=True)['contact']
            preview_p, preview_target = self._measurement_rank(preview_measure)
            updated_p, updated_target = self._measurement_rank(contacts)
            if updated_p > preview_p + .30 or (
                    updated_p >= preview_p - .30 and updated_target > preview_target + 1.):
                self._restore(context)
                for name, basis in preview_pose.items():
                    rig.pose.bones[name].matrix_basis = basis
                self._written.update(preview_pose)
                context.view_layer.update()
                contacts = preview_measure

        if frame is not None:
            write_pose_keys(rig, sorted(self._written), frame, key_location_bones={
                self._mapping.body.role_to_bone['hips'],
                *(spec.target_bone for spec in self._mapping.body.ik_specs.values()),
            })
        if not contacts or not any(r['skin_samples'] for r in contacts.values()):
            self.report({'WARNING'}, '已应用指节姿势，当前未找到可测量的手部蒙皮')
        else:
            deepest = max(r.get('deepest_penetration_mm', 0.) for r in contacts.values())
            furthest = max((r.get('closest_to_target_mm') or 0. for r in contacts.values()), default=0.)
            level = 'WARNING' if max(deepest, furthest) > 2. else 'INFO'
            prefix = (plan.calibration_hint + '。') if plan.calibration_hint else ''
            self.report({level}, f'{prefix}最大穿入 {deepest:.1f} 毫米，最远接触差 {furthest:.1f} 毫米')

    def modal(self, context, event):
        if event.type in {'ESC', 'RIGHTMOUSE'}:
            self._restore(context)
            context.area.header_text_set(None)
            return {'CANCELLED'}
        if event.type in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'MIDDLEMOUSE'}:
            return {'PASS_THROUGH'}
        if event.type not in {'LEFTMOUSE', 'MOUSEMOVE'}:
            return {'RUNNING_MODAL'}
        region, rv, pixel = _canvas(context, event)
        if region is None:
            return {'RUNNING_MODAL'}
        if event.type == 'MOUSEMOVE':
            now = time.perf_counter()
            if self._hit and (pixel - self._hit[3]).length >= 5. and now - self._last_draw >= .045:
                previous = self._preview
                incremental = self._calibrated_stroke is not None or (
                    previous and previous[1].calibration and not previous[2] and not previous[1].independent_digit)
                if not incremental:
                    self._restore(context)
                try:
                    plan, fixed = self._plan(context, region, rv, pixel)
                    if incremental and (not plan.calibration or fixed):
                        self._restore(context)
                        plan, fixed = self._plan(context, region, rv, pixel)
                    self._apply(context, plan, fixed, precision=False)
                    self._preview = (pixel.copy(), plan, fixed)
                except (ValueError, RuntimeError, np.linalg.LinAlgError) as error:
                    self._restore(context)
                    self._preview = None
                    context.area.header_text_set(str(error))
                self._last_draw = time.perf_counter()
            return {'RUNNING_MODAL'}
        if event.value == 'PRESS':
            origin = region_2d_to_origin_3d(region, rv, pixel)
            direction = region_2d_to_vector_3d(region, rv, pixel)
            self._restore(context)
            self._hit = self._surface = self._preview = self._prepared_wrist = None
            self._calibrated_stroke = self._preview_wrist_writer = None
            hit = _pick_prop(context, self._mapping.rig, origin, direction)
            if hit is not None:
                self._hit = (*hit, pixel)
            if self._hit is None:
                self.report({'WARNING'}, '请点击可见的道具表面')
            else:
                self._initial_pose = {bone.name: bone.matrix_basis.copy() for bone in self._mapping.rig.pose.bones}
                try:
                    plan, fixed = self._plan(context, region, rv, pixel)
                    if plan.calibration is not None and not self.adjust_digit and not fixed:
                        self._calibrated_stroke = plan
                        if self.place_wrist:
                            self._preview_wrist_writer = prepare_calibrated_drag(context, plan)
                    elif self.place_wrist and not self.adjust_digit and plan.calibration is None:
                        self._prepared_wrist = prepare_wrist_solve(self._mapping)
                except (ValueError, RuntimeError) as error:
                    self._hit = None
                    context.area.header_text_set(str(error))
                    return {'RUNNING_MODAL'}
            return {'RUNNING_MODAL'}
        if event.value != 'RELEASE' or self._hit is None:
            return {'RUNNING_MODAL'}
        context.area.header_text_set(None)
        try:
            self._finalize(context, region, rv, pixel)
        except (ValueError, RuntimeError, np.linalg.LinAlgError) as error:
            self._written.update(self._initial_pose)
            self._restore(context)
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return {'FINISHED'}


class ACW_OT_hold_finger(bpy.types.Operator):
    bl_idname = 'animation_curves.hold_finger'
    bl_label = '锁定或解除一个手指'
    bl_options = {'REGISTER', 'UNDO'}

    side: EnumProperty(name='手', items=_SIDE, default='R')
    digit: EnumProperty(name='手指', items=_DIGIT)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        rig = context.object
        try:
            hand = resolve_hand(rig, self.side)
            if self.digit not in hand.digits:
                raise ValueError('所选手指未校准')
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        holds = _json_prop(rig, _HOLDS)
        digits = holds.get(self.side, {})
        if isinstance(digits, list):
            digits = {}
        if self.digit in digits:
            digits.pop(self.digit)
        else:
            target = current_finger_contact(context, hand, self.digit)
            digits[self.digit] = {'point': list(target.point), 'normal': list(target.normal), 'use_pad': target.use_pad}
        holds[self.side] = digits
        rig[_HOLDS] = json.dumps(holds)
        self.report({'INFO'}, ('已锁定' if self.digit in digits else '已解除') + DIGIT_LABELS[self.digit])
        return {'FINISHED'}


class ACW_OT_calibrate_finger(bpy.types.Operator):
    bl_idname = 'animation_curves.calibrate_finger'
    bl_label = '校准一根手指'
    bl_options = {'REGISTER', 'UNDO'}

    side: EnumProperty(name='手', items=_SIDE, default='R')
    digit: EnumProperty(name='手指', items=_DIGIT)
    controls: StringProperty(name='控制骨，从掌部到指尖，用逗号分隔')
    deform: StringProperty(name='变形骨，从掌部到指尖，用逗号分隔')

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=460)

    def execute(self, context):
        rig = context.object
        try:
            resolve_hand(rig, self.side, require_all=False)
            source = _json_prop(rig, _MAPPING)
            names = [part.strip() for part in self.controls.split(',') if part.strip()]
            deform = [part.strip() for part in self.deform.split(',') if part.strip()] or names
            if len(names) != len(deform) or len(names) not in ((2, 3) if self.digit == 'thumb' else (3,)):
                raise ValueError('请按从掌部到指尖的顺序填写对应的指节骨名')
            if not (all(_control_is_writable(rig, rig.pose.bones.get(n)) for n in names)
                    and all(n in rig.pose.bones and rig.pose.bones[n].bone.use_deform for n in deform)
                    and _connected(rig, names)):
                raise ValueError('控制骨必须可写并按顺序连接，变形骨必须存在并启用变形')
            source.setdefault(self.side, {})[self.digit] = {'controls': names, 'deform': deform}
            rig[_MAPPING] = json.dumps(source, ensure_ascii=False)
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return {'FINISHED'}


class ACW_OT_hand_tool(bpy.types.Operator):
    bl_idname = 'animation_curves.hand_tool'
    bl_label = '手部摆姿'
    bl_options = {'INTERNAL'}

    side: EnumProperty(name='手', items=_SIDE, default='R')
    mode: EnumProperty(name='接触方式', items=MODES, default='WRAP')
    adjust_digit: BoolProperty(name='只调整一根手指', default=False)
    digit: EnumProperty(name='手指', items=_DIGIT, default='index')
    couple_palm: BoolProperty(name='允许食指、小指带动掌骨微调', default=False)
    place_wrist: BoolProperty(name='移动手腕并联动身体', default=True)
    insert_keys: BoolProperty(name='为结果插键', default=False)
    strength: FloatProperty(name='摆姿强度', min=0., max=1., default=1.)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'side', expand=True)
        layout.prop(self, 'adjust_digit')
        if self.adjust_digit:
            layout.prop(self, 'digit')
            if self.digit in {'index', 'little'}:
                layout.prop(self, 'couple_palm')
        else:
            layout.prop(self, 'mode')
            layout.prop(self, 'place_wrist')
            layout.prop(self, 'strength')
        layout.prop(self, 'insert_keys')

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        result = bpy.ops.animation_curves.pose_hand_surface('INVOKE_DEFAULT', side=self.side, mode=self.mode,
            adjust_digit=self.adjust_digit, digit=self.digit, place_wrist=self.place_wrist,
            insert_keys=self.insert_keys, strength=self.strength, couple_palm=self.couple_palm)
        return {'FINISHED'} if result == {'RUNNING_MODAL'} else {'CANCELLED'}


CLASSES = (ACW_OT_pose_hand_surface, ACW_OT_hold_finger, ACW_OT_calibrate_finger, ACW_OT_hand_tool)


def draw(layout, context):
    rig = context.object
    if not rig or rig.type != 'ARMATURE':
        return
    box = layout.box()
    box.label(text='五指摆姿与表面接触', icon='POSE_HLT')
    box.operator('animation_curves.hand_tool', text='选择握法并拾取道具')
    row = box.row(align=True)
    row.operator('animation_curves.hold_finger', text='锁定手指')
    row.operator('animation_curves.calibrate_finger', text='校准指节')
    box.operator('animation_curves.turn_held_fingertip', text='固定指腹并调整指向')

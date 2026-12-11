# SPDX-License-Identifier: GPL-3.0-or-later
"""Place the leading skin of the index finger on the picked face."""
from dataclasses import dataclass
import re

import numpy as np
from mathutils import Quaternion, Vector


@dataclass
class HandSurface:
    obj: object
    vertex_count: int
    indices: np.ndarray
    distal: np.ndarray

    def points(self, graph):
        owner = self.obj.evaluated_get(graph)
        vertices = owner.data.vertices
        if len(vertices) != self.vertex_count:
            return None
        coords = np.empty(len(vertices) * 3, dtype=np.float32)
        vertices.foreach_get("co", coords)
        transform = np.asarray(owner.matrix_world)
        return coords.reshape(-1, 3)[self.indices] @ transform[:3, :3].T + transform[:3, 3]


def find_hand_surface(objects, side, graph):
    side_word = "left" if side == "L" else "right"
    found = []
    for obj in objects:
        hand_groups = set()
        tip_groups = set()
        for group in obj.vertex_groups:
            name = group.name.lower()
            sided = name.endswith(("." + side.lower(), "_" + side.lower())) or side_word in name
            if not sided:
                continue
            if any(token in name for token in (
                "手掌", "掌骨", "指", "hand", "palm", "thumb", "index", "middle", "ring", "pinky", "little",
            )):
                hand_groups.add(group.index)
            if ("食指" in name or "index" in name) and re.search(r"(?:0?3|tip|distal)(?:[._-][lr])?$", name):
                tip_groups.add(group.index)
        if not tip_groups:
            continue
        vertices = obj.evaluated_get(graph).data.vertices
        indices, distal = [], []
        for vertex in vertices:
            weights = [g.group for g in vertex.groups if g.weight > 0.35 and g.group in hand_groups]
            if weights:
                indices.append(vertex.index)
                distal.append(any(g in tip_groups for g in weights))
        if sum(distal) >= 3:
            found.append(HandSurface(obj, len(vertices), np.array(indices), np.array(distal)))
    return max(found, key=lambda s: np.count_nonzero(s.distal), default=None)


class PointingPose:
    """Find a contact direction in which the fingertip is exposed relative to the other digits."""
    def __init__(self, surface, world_points, wrist_position, wrist_rotation):
        self.surface = surface
        local = (world_points - wrist_position) @ wrist_rotation
        index = local[surface.distal]
        rest = local[~surface.distal]
        # Directions are sampled in the current hand frame, so wrist roll and
        # left/right symmetry follow the character instead of a global axis.
        axis = index.mean(axis=0)
        axis /= max(1.e-8, np.linalg.norm(axis))
        k = np.arange(192)
        z = 1 - (2*k + 1)/len(k)
        radial = np.sqrt(1-z*z)
        theta = k * (np.pi * (3 - np.sqrt(5)))
        directions = np.column_stack((radial*np.cos(theta), radial*np.sin(theta), z))
        directions = np.vstack((axis, directions[directions @ axis > 0.20]))
        projections = index @ directions.T
        self.offsets = index[projections.argmax(axis=0)]
        leading = projections.max(axis=0)
        clearance = leading - (rest @ directions.T).max(axis=0) if len(rest) else np.ones(len(directions))
        self.scores = np.minimum(clearance, .004) * 1000 + directions @ axis
        self.world_directions = directions @ wrist_rotation.T
        self.forward = Vector(wrist_rotation @ axis)

    def target(self, normal, wrist_quaternion, hit, elbow):
        inward = -Vector(normal)
        approach = (Vector(hit) - Vector(elbow)).normalized()
        best = None
        for i, direction in enumerate(self.world_directions):
            delta = Vector(direction).rotation_difference(inward)
            forward = delta @ self.forward
            # Surface contact leaves one rotational degree of freedom. Use
            # it to continue the forearm into the palm rather than folding
            # the wrist back towards the elbow.
            a = forward - inward * forward.dot(inward)
            b = approach - inward * approach.dot(inward)
            if min(a.length, b.length) > .01:
                angle = np.arctan2(inward.dot(a.cross(b)), a.dot(b))
                delta = Quaternion(inward, float(angle) * .85) @ delta
            score = (self.scores[i] + 7 * (delta @ self.forward).dot(approach)
                     + abs(delta.w))
            if best is None or score > best[0]:
                best = score, i, delta
        _, pick, delta = best
        return tuple(self.offsets[pick]), tuple(delta @ Quaternion(wrist_quaternion))

    def measure(self, graph, hit, normal):
        pts = self.surface.points(graph)
        if pts is None:
            return None
        distal = pts[self.surface.distal]
        distances = np.linalg.norm(distal - hit, axis=1)
        # Support on the local tangent plane is conservative for convex faces.
        # This also avoids pushing adjacent fingers through the picked face.
        depths = (pts - hit) @ normal
        tip_depths = depths[self.surface.distal]
        # Aim the exposed fingertip patch at the click. The nearest vertex
        # alone may be on the side of the digit, above its projecting tip.
        leading = np.flatnonzero(tip_depths <= tip_depths.min() + .00018)
        contact = distal[leading[distances[leading].argmin()]]
        return contact, float(distances.min()), float(depths.min()), distal[distances.argmin()]


def place_arm(indices, positions, rotations, side, wrist_goal, wrist_rotation):
    """Place a wrist using the current arm lengths and elbow plane. Operates on world FK arrays."""
    roles = [prefix + "." + side for prefix in ("upper_arm", "forearm", "hand")]
    if any(role not in indices for role in roles):
        return False
    upper, fore, hand = (indices[role] for role in roles)
    shoulder, elbow, wrist = (Vector(positions[b]) for b in (upper, fore, hand))
    u, v = elbow-shoulder, wrist-elbow
    a, b = u.length, v.length
    gap = Vector(wrist_goal) - shoulder
    if min(a, b, gap.length) < 1.e-5:
        return False
    direction = gap.normalized()
    length = min(a+b-1.e-6, max(abs(a-b)+1.e-6, gap.length))
    end = shoulder + length * direction
    bend = u - direction * u.dot(direction)
    if bend.length < 1.e-5:
        bend = direction.orthogonal()
    along = (a*a - b*b + length*length) / (2*length)
    joint = shoulder + along*direction + max(0., a*a-along*along)**.5 * bend.normalized()
    swing = u.rotation_difference(joint-shoulder)
    roll = (swing @ v).rotation_difference(end-joint)
    rotations[upper] = tuple(swing @ Quaternion(rotations[upper]))
    rotations[fore] = tuple(roll @ swing @ Quaternion(rotations[fore]))
    rotations[hand] = tuple(wrist_rotation)
    positions[fore], positions[hand] = tuple(joint), tuple(end)
    return True

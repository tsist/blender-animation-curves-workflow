"""Geometric check of declared hand/load pairs on the evaluated C94 mesh.

The mass solver alone cannot prove a grasp. Grip probes never create an external
support patch or change the mass model. Distances are SI metres; these checks
are geometric corroboration, not a grip-strength or friction estimate.
"""
from __future__ import annotations

from collections import Counter
import numpy as np

CONTACT_M = .008
NEIGHBOUR_M = .025
PENETRATION_M = .005


def _vertices_m(obj, scale_m):
    points = np.empty((len(obj.data.vertices), 3), dtype=np.float32)
    obj.data.vertices.foreach_get("co", points.ravel())
    matrix = np.asarray(obj.matrix_world, dtype=float)
    return (points @ matrix[:3, :3].T + matrix[:3, 3]) * scale_m


def _payload_bvh(context, dg, payload, scale_m, excluded):
    """Include attached handle meshes. Only infer depth on closed shells."""
    from mathutils.bvhtree import BVHTree

    vertices, faces, signed_faces = [], [], []
    stack = [payload]
    while stack:
        obj = stack.pop()
        if obj.name in excluded or obj.type not in ("EMPTY", "MESH"):
            continue
        stack.extend(child for child in obj.children
                     if child.parent_type == "OBJECT" and child.name in context.view_layer.objects)
        evaluated = obj.evaluated_get(dg)
        if evaluated.type != "MESH" or not evaluated.data.polygons:
            continue
        points = _vertices_m(evaluated, scale_m)
        if not np.isfinite(points).all():
            return None
        # Closed oriented surfaces allow an approximate signed nearest-plane test.
        # On open handles use unsigned distances; a back face is not necessarily inside.
        mesh = evaluated.data
        polygons = [tuple(p.vertices) for p in mesh.polygons]
        edges = Counter(e for p in mesh.polygons for e in p.edge_keys)
        signed = 0
        if edges and all(count == 2 for count in edges.values()):
            mesh.calc_loop_triangles()
            idx = np.empty((len(mesh.loop_triangles), 3), np.int32)
            mesh.loop_triangles.foreach_get("vertices", idx.ravel())
            a, b, c = (points[idx] - points.mean(axis=0)).transpose(1, 0, 2)
            volume6 = np.einsum("ij,ij->", a, np.cross(b, c))
            signed = int(np.sign(volume6))
        start = len(vertices)
        vertices.extend(points.tolist())
        faces.extend(tuple(start + i for i in indices) for indices in polygons)
        signed_faces.extend([signed] * len(polygons))
    if not faces:
        return None
    return BVHTree.FromPolygons(vertices, faces), signed_faces


def _contact(points, palm, digits, tree):
    bvh, signed_faces = tree
    near_count = 0
    min_gaps = []
    depth = 0.
    for indices in (palm, digits):
        gap = float("inf")
        for point in points[indices]:
            nearest, normal, face, distance = bvh.find_nearest(point)
            if face is None:
                return {"status": "unverified", "reason": "invalid_surface"}
            gap = min(gap, distance)
            near_count += int(distance <= CONTACT_M)
            if signed_faces[face] and distance > PENETRATION_M:
                # Test only candidates deeper than the visible tolerance.
                projection = sum((point[i] - nearest[i]) * normal[i] for i in range(3))
                depth = max(depth, -float(projection) * signed_faces[face])
        min_gaps.append(gap)
    if depth > PENETRATION_M:
        state = "penetrating"
    elif min(min_gaps) > CONTACT_M:
        state = "detached"
    elif max(min_gaps) > NEIGHBOUR_M or near_count < 3:
        state = "unverified"
    else:
        state = "contact"
    return dict(status=state, min_gap_m=min(min_gaps), palm_gap_m=min_gaps[0],
                digits_gap_m=min_gaps[1], close_samples=near_count,
                excessive_depth_m=depth, depth_checked=all(signed_faces))


def sample_grips(context, dg, ev_skin, palm_ix, request, frame, scale_m):
    """Return one row per active hand and object, ignoring released hands.

    A payload without an active grip remains a mass estimate only. Two hands on
    the same payload are assessed independently without counting the mass twice.
    """
    rows, points = [], None
    loads = request.get("loads") or ()
    names = {item["object"] for item in loads}
    for item in loads:
        name = item["object"]
        lo, hi = item["carried"]
        if frame < lo:
            continue
        hands = sorted({c["part"] for c in request.get("contacts") or ()
                        if c["mode"] == "grip" and c["surface"] == name
                        and c["span"][0] <= frame <= c["span"][1]})
        if frame > hi or not hands:
            rows.append(dict(object=name, part=None, status="released" if frame > hi else "mass_only"))
            continue
        payload = context.view_layer.objects.get(name)
        tree = None
        if payload is not None and payload.name != ev_skin.name:
            tree = _payload_bvh(context, dg, payload, scale_m, names - {name} | {ev_skin.name})
        for hand in hands:
            row = dict(object=name, part=hand, status="unverified")
            if tree is None:
                row["reason"] = "missing_mesh"
            elif hand not in ("palm.L", "palm.R"):
                row["reason"] = "unsupported_grip_part"
            else:
                palm = palm_ix.get(hand, ())
                digits = palm_ix.get("digits." + hand[-1], ())
                if not len(palm) or not len(digits):
                    row["reason"] = "missing_hand_samples"
                else:
                    if points is None:
                        points = _vertices_m(ev_skin, scale_m)
                    row.update(_contact(points, palm, digits, tree))
            rows.append(row)
    return rows


def grip_summary(frames):
    """Collate explicit failures per hand and load without flooding CLI output."""
    summary = {}
    spans = {}
    for frame in frames:
        f = float(frame["frame"])
        for grip in frame.get("grips", ()):
            key = (grip["object"], grip["part"])
            row = summary.setdefault(key, dict(object=key[0], part=key[1], counts={}))
            state = grip["status"]
            row["counts"][state] = row["counts"].get(state, 0) + 1
            if "min_gap_m" in grip:
                row["max_gap_m"] = max(row.get("max_gap_m", 0.), grip["min_gap_m"])
            if state not in ("contact", "released"):
                spans.setdefault((*key, state), []).append(f)
    if not summary:
        return None
    warnings = []
    for (name, part, state), times in spans.items():
        warnings.append(f"grip_{state}:{name}:{part or '-'}:first={times[0]:g}:samples={len(times)}")
    return {"pairs": list(summary.values()), "warnings": warnings}

"""S03: read-only C94 segment estimates. Inputs are evaluated world landmarks.

No Blender imports. Coordinates in S01 take.json already use metres. Legacy
comparisons use FK centres if supplied, or a labelled anatomical surrogate.
See mass-notes.md for landmarks, reference populations and limitations.
"""
from collections.abc import Mapping
import math
import numpy as np

SOURCE = "de Leva 1996, J Biomech 29(9):1223-1230, doi:10.1016/0021-9290(95)00178-6"
# (mass in percent of body, COM station from the first named landmark).
# One value per side. The trunk includes the pelvis. No extra shoulder mass.
TABLES = {
    "female": {
        "head": (6.68, .4841), "trunk": (42.57, .4964),
        "upper_arm": (2.55, .5754), "forearm": (1.38, .4559), "hand": (.56, .7474),
        "thigh": (14.78, .3612), "shin": (4.81, .4416), "foot": (1.29, .4014),
    },
    "male": {
        "head": (6.94, .5002), "trunk": (43.46, .5138),
        "upper_arm": (2.71, .5772), "forearm": (1.62, .4574), "hand": (.61, .7900),
        "thigh": (14.16, .4095), "shin": (4.33, .4459), "foot": (1.37, .4415),
    },
}

# Frozen from fullbody_pose/rig_adapter.py CANONICAL_TREE. For Anon v006
# upper_chest and both toes are normally absent from the control-role map.
LEGACY = {"hips": 14., "spine": 10., "chest": 12., "upper_chest": 8.,
          "neck": 2., "head": 4.5}
for _side in "LR":
    LEGACY.update({name + "." + _side: mass for name, mass in (
        ("shoulder", 1.5), ("upper_arm", 2.2), ("forearm", 1.4), ("hand", .6),
        ("thigh", 7.), ("shin", 3.5), ("foot", 1.), ("toe", .3))})
DEFAULT_ROLES = set(LEGACY) - {"upper_chest", "toe.L", "toe.R"}


def _num(value, name):
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise ValueError(f"{name}: expected number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name}: not finite")
    return value


def _positive(value, name):
    value = _num(value, name)
    if value <= 0:
        raise ValueError(f"{name}: must be positive")
    return value


def _array(value, shape, name):
    x = np.asarray(value)
    if x.shape != shape or x.dtype.kind not in "iuf" or not np.isfinite(x).all():
        raise ValueError(f"{name}: expected a finite numeric array of shape {shape}")
    return x.astype(float, copy=False)


def weighted_center(points, masses):
    """Mass-weighted world position. Zero weight is allowed for excluded parts."""
    p, m = list(points), list(masses)
    xyz = _array(p, (len(p), 3), "points")
    weights = _array(m, (len(p),), "masses")
    if np.any(weights < 0) or not (0 < weights.sum() < math.inf):
        raise ValueError("need finite nonnegative weights with positive total mass")
    return np.average(xyz, axis=0, weights=weights).tolist()


def _landmarks(endpoints, scale):
    def at(role, tip="head"):
        try:
            x = endpoints[role][tip]
        except (KeyError, TypeError) as e:
            raise ValueError(f"missing evaluated {role}.{tip}") from e
        return _array(x, (3,), f"{role}.{tip}") * scale

    # A twist bone's own tail covers only a fraction of a long bone.
    # Use adjacent joint centres, never stack successive twist/helper weights.
    hip = (at("thigh.L") + at("thigh.R")) * .5
    parts = {
        "head": (at("head", "tail"), at("head")),
        "trunk": (at("neck"), hip),
    }
    for s in (".L", ".R"):
        for name, a, b in (("upper_arm", "arm", "forearm"),
                           ("forearm", "forearm", "hand"), ("hand", "hand", "middle"),
                           ("thigh", "thigh", "shin"), ("shin", "shin", "foot")):
            parts[name+s] = (at(a+s), at(b+s))
        parts["foot"+s] = (at("heel"+s), at("toe"+s, "tail"))
    for role, (a, b) in parts.items():
        if np.linalg.norm(b-a) < 1e-8:
            raise ValueError(f"coincident landmarks {role}")
    return parts


def _legacy(endpoints, scale, parts, centers):
    if centers is not None:
        if not DEFAULT_ROLES <= set(centers) <= set(LEGACY):
            raise ValueError("incomplete or unknown C94 workbench roles")
        # Caller supplies workbench centres already in world metres.
        values = {k: _array(centers[k], (3,), k) for k in LEGACY if k in centers}
        mode = "provided_workbench_centers_m"
    else:
        # Anatomical fallback. FK controls cannot be reconstructed from the S01
        # deform endpoints alone. This is a matched-role midpoint comparison.
        def at(role, tip="head"):
            try:
                return _array(endpoints[role][tip], (3,), role) * scale
            except (KeyError, TypeError) as e:
                raise ValueError(f"missing legacy proxy {role}.{tip}") from e
        values = {k: (a+b)*.5 for k, (a,b) in parts.items() if k != "trunk"}
        for k, a, b in (("hips","pelvis","spine"), ("spine","spine","chest"),
                        ("chest","chest","neck"), ("neck","neck","head")):
            values[k] = (at(a)+at(b))*.5
        for s in (".L", ".R"):
            values["shoulder"+s] = (at("neck")+at("arm"+s))*.5
        mode = "c94_anatomical_midpoint_proxy"
    weights = [LEGACY[k] for k in values]
    return np.average(list(values.values()), axis=0, weights=weights), mode, sum(weights)


def _props(props, frame, scale):
    """Return active objects only. 'carried' is a closed scene-frame interval."""
    active = {}
    for p in props:
        if not isinstance(p, Mapping) or not isinstance(p.get("object"), str) or not p["object"].strip():
            raise ValueError("every load requires a stable object name")
        name = p["object"]
        if "carried" in p:
            lo, hi = _array(p["carried"], (2,), "carried")
            if lo > hi or frame is None:
                raise ValueError("carried needs an ordered interval and a scene frame")
            if not lo <= frame <= hi:
                continue
        if p.get("bearing", False):
            raise ValueError(f"{name}: external support cannot also be a carried mass")
        mass = _positive(p.get("mass_kg"), name + ".mass_kg")
        local = _array(p.get("center_local_m"), (3,), name + ".center_local_m")
        m = _array(p.get("matrix_world"), (4, 4), name + ".matrix_world")
        if not np.allclose(m[3], [0,0,0,1], rtol=0, atol=1e-9):
            raise ValueError(f"{name}: expected affine world matrix")
        center = m[:3,:3] @ local + m[:3,3] * scale
        prior = active.get(name)
        if prior is not None:
            if prior[0] != mass or not np.array_equal(prior[1], local) or not np.array_equal(prior[2], m):
                raise ValueError(f"{name}: conflicting simultaneous load declarations")
            continue
        active[name] = (mass, local, m, center)
    return [{"object": k, "mass_kg": v[0], "com_world": v[3].tolist()}
            for k,v in sorted(active.items())]


def segment_com(endpoints, *, body_mass_kg=55., props=(), frame=None,
                unit_scale_m=1., profile="female", overrides=None, legacy_centers=None):
    """Estimate body + carried-object COM in metres for one evaluated pose.

    overrides maps a part (e.g. 'thigh' or 'thigh.L') to {mass_pct, station}.
    Side-specific entries win. Percentages are renormalized after any edit.
    'props' is a snapshot of loads with evaluated 'matrix_world' per object.
    Never pass a scene-unit scale twice. S01 data already uses metres.
    """
    body = _positive(body_mass_kg, "body_mass_kg")
    scale = _positive(unit_scale_m, "unit_scale_m")
    if frame is not None:
        frame = _num(frame, "frame")
    if profile not in TABLES:
        raise ValueError("unknown anthropometry profile")
    parts = _landmarks(endpoints, scale)
    edits = {} if overrides is None else overrides
    if not isinstance(edits, Mapping) or set(edits)-set(parts)-set(TABLES[profile]):
        raise ValueError("unknown segment override")
    for spec in edits.values():
        if not isinstance(spec, Mapping) or set(spec) - {"mass_pct", "station"}:
            raise ValueError("segment overrides support mass_pct and station")
        if "mass_pct" in spec:
            _positive(spec["mass_pct"], "mass_pct")
        if "station" in spec and not 0 <= _num(spec["station"], "station") <= 1:
            raise ValueError("station must lie in [0,1]")

    def estimate(table, settings):
        centers, weights, fractions = [], [], []
        for role, (start, end) in parts.items():
            kind = role.split(".")[0]
            weight, fraction = table[kind]
            for key in (kind, role):
                spec = settings.get(key, {})
                weight = float(spec.get("mass_pct", weight))
                fraction = float(spec.get("station", fraction))
            centers.append(start + fraction * (end-start))
            weights.append(weight)
            fractions.append(fraction)
        total = _positive(math.fsum(weights), "mass percentage sum")
        ratios = np.array(weights) / total
        return ratios @ np.array(centers), centers, fractions, ratios

    body_com, locations, stations, ratios = estimate(TABLES[profile], edits)
    legacy, mode, raw_kg = _legacy(endpoints, scale, parts, legacy_centers)
    loads = _props(props, frame, scale)
    load_mass = math.fsum(p["mass_kg"] for p in loads)
    moment = sum((np.array(p["com_world"]) * p["mass_kg"] for p in loads), np.zeros(3))

    def carried(x, kg=body):
        return (kg * x + moment) / (kg + load_mass)

    com = carried(body_com)
    alt = "male" if profile == "female" else "female"
    other = estimate(TABLES[alt], {})[0]
    midpoint = ratios @ np.array([(a+b)*.5 for a,b in parts.values()])

    def delta(p):
        return float(np.linalg.norm(p-com)*1000.)

    return {
        "com_world": com.tolist(), "body_com_world": body_com.tolist(),
        "body_mass_kg": body, "total_mass_kg": body + load_mass,
        "legacy_com_world": carried(legacy).tolist(), "legacy_body_com_world": legacy.tolist(),
        "legacy_mode": mode, "legacy_weight_sum": raw_kg,
        "segments": {
            role: {"mass_kg": float(r * body), "mass_fraction": float(r),
                   "station": f, "com_world": pos.tolist()}
            for role, r, f, pos in zip(parts, ratios, stations, locations, strict=True)
        },
        "loads": loads, "profile": profile, "source": SOURCE,
        "assumptions": ["anthropometric prior, not a measured mass distribution",
                        "C94 head, neck base, middle knuckle, heel and toe are landmark proxies",
                        "body mass supplied or default 55 kg; hair and clothing not separately weighed"],
        "sensitivity_mm": {
            "alternate_" + alt + "_reference": delta(carried(other)),
            "same_mass_midpoints": delta(carried(midpoint)),
            "legacy": delta(carried(legacy)),
            "body_mass_minus_10pct": delta(carried(body_com, body*.9)),
            "body_mass_plus_10pct": delta(carried(body_com, body*1.1)),
        },
    }

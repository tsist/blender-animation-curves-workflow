"""Free-flight windows and COM targets for the animation workbench (SI).

Boundaries are the *last* observed support and *first* catching support.
No extrapolation across an unobserved exposure, handover or shot change.
"""
import math
import numpy as np


def _array(values, shape, label):
    x = np.asarray(values)
    if x.shape != shape or x.dtype.kind not in "iuf" or not np.isfinite(x).all():
        raise ValueError(f"expected finite {label} with shape {shape}")
    return x.astype(float, copy=False)


def _clock(seconds):
    t = _array(seconds, (len(seconds),), "seconds")
    if len(t) < 2 or np.min(np.diff(t)) <= 1.e-8:
        raise ValueError("need two or more distinct, increasing sample times")
    return t


def _contacts(row):
    """Use the union of real support observations, never a projected hull alone."""
    active = set(row.get("contact", {}).get("active", ()))
    for key, limb in (("feet", "foot"), ("hands", "palm"), ("knees", "knee"), ("seat", "seat")):
        sides = row.get(key, "") or ""
        if sides is True:
            active.add(limb)
            continue
        for side in sides:
            if not any(name.split("@")[0].endswith("."+side) and
                       name.split(".")[0] in (("heel", "forefoot", "toe_pad", "foot") if
                                               limb == "foot" else (limb,)) for name in active):
                active.add(limb+"."+side)
    for name in ("support", "contacts_world", "external_contacts"):
        records = row.get("support", {}).get("contacts") if name == "support" else row.get(name)
        for item in records or ():
            if isinstance(item, str):
                active.add(item)
            elif item.get("bearing", True):
                active.add(str(item.get("id") or item.get("surface") or "contact"))
    if row.get("rail", {}).get("state") == "active":
        active.add("palm.L@rail")
    if _transferring(row):
        active.add("load@table")
    return sorted(active)


def _transferring(row):
    h = row.get("handoff", {})
    return h.get("phase") == "transfer" or (h.get("on_table") and (h.get("hand_kg") or 0.) > 0.)


def _system(row):
    mass = row.get("mass", {})
    loads = mass.get("loads", row.get("payloads", ()))
    return (mass.get("body_mass_kg"), mass.get("total_mass_kg"), row.get("payload_kg"),
            tuple(sorted((p["object"], p["mass_kg"]) for p in loads)))


def segment_flight(rows, flight_frames=None, *, clearance_m=.003, max_step_s=.125):
    """Find supported-to-supported flights in analysis['frames'].

    Supply a [takeoff_frame, landing_frame] pair to validate one explicit
    interval. In discovery mode only gaps enclosed by observed supports are
    tested. A missing contact alone is never sufficient. Review conflicts
    before generating any keys. Densify the boundary samples when needed.
    """
    rows = list(rows)
    times = _clock([r["seconds"] for r in rows])
    frames = _array([r["frame"] for r in rows], (len(rows),), "frames")
    if (np.any(np.diff(frames) <= 0) or not math.isfinite(clearance_m) or clearance_m < 0
            or not math.isfinite(max_step_s) or max_step_s <= 0):
        raise ValueError("invalid frame order, contact band or time gap")
    contacts = [_contacts(r) for r in rows]
    report = dict(intervals=[], conflicts=[])
    if flight_frames is not None:
        start, end = _array(flight_frames, (2,), "flight boundaries")
        if start >= end:
            raise ValueError("flight must start before landing")
        lookup = {f: i for i, f in enumerate(frames)}
        if start not in lookup or end not in lookup:
            raise ValueError("sample both flight boundaries explicitly")
        pairs = [(lookup[start], lookup[end])]
    else:
        indices = [i for i, active in enumerate(contacts) if active]
        pairs = [(i, j) for i, j in zip(indices, indices[1:]) if j > i+1]
    for lo, hi in pairs:
        bad = []
        for i in range(lo, hi+1):
            r = rows[i]
            interior = lo < i < hi
            gap = r.get("min_gap_m")
            issue = None
            if i > lo and (r.get("cut") or r.get("break_before") or
                           times[i]-times[i-1] > max_step_s or _system(r) != _system(rows[lo])):
                issue = "clock_or_load_change"
            elif r.get("hold") and interior:
                issue = "protected_hold"
            elif (r.get("ambiguous") or r.get("sliding") or r.get("ignored_without_patch") or
                  r.get("rail", {}).get("state") not in (None, "active", "off") or
                  r.get("handoff", {}).get("warnings")):
                issue = "unconfirmed_contact"
            elif _transferring(r):
                issue = "load_transfer"
            elif interior and contacts[i]:
                issue = "support_in_flight"
            elif not interior and not contacts[i]:
                issue = "missing_boundary_support"
            elif not interior and r.get("state") in ("airborne", "no_floor_contact", "undetermined"):
                issue = "unconfirmed_boundary"
            elif interior and (gap is None or not math.isfinite(gap) or gap <= clearance_m):
                issue = "check_clearance"
            if issue:
                bad.append(dict(frame=float(frames[i]), reason=issue, contacts=contacts[i]))
        if hi == lo+1:
            bad.append(dict(frame=float(frames[lo]), reason="need_interior_sample"))
        window = dict(flight_frames=[float(frames[lo]), float(frames[hi])], indices=[lo, hi],
                      duration_s=float(times[hi]-times[lo]), takeoff=contacts[lo], landing=contacts[hi])
        if bad:
            report["conflicts"].append(dict(**window, issues=bad))
        else:
            report["intervals"].append(dict(**window,
                min_clearance_m=float(min(r["min_gap_m"] for r in rows[lo+1:hi])),
                boundary_steps_s=[float(times[lo+1]-times[lo]), float(times[hi]-times[hi-1])]))
    return report


def ballistic(seconds, start_com, end_com, *, gravity=(0., 0., -9.81), hover=0.):
    """Solve the COM arc through two locked contacts under constant gravity.

    A hover of one flattens the middle 20% of the *vertical* arc at its
    apex. Keep real time, horizontal travel and both contact velocities.
    Return the physical reference even when the artistic variant is used.
    """
    t = _clock(seconds)
    c0, c1 = (_array(c, (3,), "COM") for c in (start_com, end_com))
    g = _array(gravity, (3,), "gravity")
    mag = float(np.linalg.norm(g))
    if mag < 1.e-8 or isinstance(hover, bool) or not 0. <= hover <= 1.:
        raise ValueError("expected gravity and hover strength in [0,1]")
    up = -g/mag
    tau = t-t[0]
    duration = tau[-1]
    v0 = (c1-c0)/duration - g*duration*.5
    apex = float(np.clip(v0 @ up / mag, 0., duration))
    physical = c0 + tau[:, None]*(v0 + .5*tau[:, None]*g)
    physical[-1] = c1
    velocity = v0 + tau[:, None]*g
    curve = physical.copy()
    if hover:
        if not 0. < apex < duration:
            raise ValueError("hover needs an apex inside the flight")
        # Map each side of the apex independently. Cubic Hermite rise from
        # the plateau to the original end slope preserves landing speed.
        side = np.where(tau < apex, apex, duration-apex)
        x = np.abs(tau-apex)/side
        y = np.clip((x-.2)/.8, 0., 1.)
        z = y*y*(2.2 - 1.2*y)
        dz = y*(4.4 - 3.6*y)/.8
        lift = .5*mag*side**2*(x*x-z*z)
        slope = mag*side*(x-z*dz)*np.sign(tau-apex)
        lift[[0, -1]] = slope[[0, -1]] = 0.
        curve += hover*lift[:, None]*up
        velocity += hover*slope[:, None]*up
    return dict(com_world=curve.tolist(), physical_com_world=physical.tolist(),
                velocity=velocity.tolist(), v0=v0.tolist(), gravity=g.tolist(),
                duration_s=float(duration), apex_seconds=float(t[0]+apex),
                hover=float(hover), style="hover" if hover else "ballistic")


def root_offsets(target_com, measured_com, quaternions_wxyz=None, pivots=None, *,
                 locked_indices=(), lock_tolerance_m=1.e-6):
    """World translations after active root rotation around each supplied pivot.

    measured_com is the *whole system* before applying any global correction.
    When the input pose already includes the spin, omit quaternions_wxyz.
    Never accumulate the correction on the already corrected pose.
    """
    n = len(target_com)
    desired = _array(target_com, (n, 3), "target COM")
    current = _array(measured_com, (n, 3), "measured COM")
    if not n or lock_tolerance_m < 0 or not math.isfinite(lock_tolerance_m):
        raise ValueError("empty samples or invalid lock tolerance")
    if quaternions_wxyz is not None:
        q = _array(quaternions_wxyz, (n, 4), "quaternions")
        if np.max(np.abs(np.linalg.norm(q, axis=1)-1.)) > 1.e-5:
            raise ValueError("expected unit quaternions in wxyz order")
        q = q / np.linalg.norm(q, axis=1)[:, None]
        r = current if pivots is None else current - _array(pivots, (n, 3), "pivots")
        v = 2*np.cross(q[:, 1:], r)
        current = current + q[:, :1]*v + np.cross(q[:, 1:], v)
    delta = desired-current
    for i in locked_indices:
        if type(i) is not int or not 0 <= i < n:
            raise ValueError("lock outside flight")
        if np.linalg.norm(delta[i]) > lock_tolerance_m:
            raise ValueError(f"root lock conflicts with COM target at sample {i}")
    return delta.tolist()

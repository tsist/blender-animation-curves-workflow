"""C94 flight shape dynamics. Pure NumPy, SI, active quaternions in wxyz order.

The input shapes are evaluated with the global spin removed. They can translate
freely. About the moving system COM, world angular momentum is constant:
    L = R @ (I_shape @ omega_shape + h_shape)
Here h_shape includes orbital and segment swing momentum. A constant world
vector is shot through the entire animation, never reset at a key.
"""
import math
import numpy as np

if __package__:
    from .mass import _landmarks, segment_com
    from .flight import _array, _clock
else:
    from mass import _landmarks, segment_com
    from flight import _array, _clock


# Illustrative radius / length ratios for solid circular cylinders. These
# are shape priors, not measured inertias or de Leva regression coefficients.
_RADIUS_RATIO = dict(head=.42, trunk=.24, upper_arm=.15, forearm=.13,
                     hand=.28, thigh=.15, shin=.10, foot=.19)
_LIMITS = ("Segment radii are proxies. Axial twist of individual limbs is not "
           "observable from endpoints. Carried objects use point masses. "
           "Verify body shape, contacts and the result on the evaluated rig.")


class _Manual(Exception):
    """Do not replace an artist's root spin with an unverified numerical curve."""


def _shape_data(t, endpoints, props, frames, body_mass_kg, profile, overrides, undo=None):
    n = len(t)
    if len(endpoints) != n or (props is not None and len(props) != n):
        raise ValueError("provide one shape and optional load snapshot per time")
    if frames is not None:
        frames = _array(frames, (n,), "frames")
        if np.any(np.diff(frames) <= 0):
            raise ValueError("need increasing frame identifiers")
    c, r, rods = [], [], []
    for i, e in enumerate(endpoints):
        try:
            mass = segment_com(e, props=() if props is None else props[i],
                               frame=None if frames is None else frames[i], profile=profile,
                               body_mass_kg=body_mass_kg, overrides=overrides)
        except ValueError as exc:
            if str(exc).startswith(("coincident landmarks", "missing evaluated")):
                raise _Manual(str(exc)) from exc
            raise
        points = [*mass["segments"].values(), *mass["loads"]]
        ids = [(p["object"], p["mass_kg"]) for p in mass["loads"]]
        if i == 0:
            carried = ids
            m = np.array([p["mass_kg"] for p in points])
            roles = list(mass["segments"])
        elif ids != carried:
            raise _Manual("load identity or carried mass changes during flight")
        center = np.array(mass["com_world"])
        c.append(center)
        r.append(np.array([p["com_world"] for p in points])-center)
        parts = _landmarks(e, 1.)
        rods.append([parts[k][1]-parts[k][0] for k in roles])
    r, rods = np.array(r), np.array(rods)
    if undo is not None:
        # Undo the measured global spin for the relative limb rates only.
        # COM stays in world coordinates for an independent flight check.
        r = np.einsum("nij,nsj->nsi", undo, r)
        rods = np.einsum("nij,nsj->nsi", undo, rods)
    length = np.linalg.norm(rods, axis=2)
    if np.min(length) < 1.e-5:
        raise _Manual("unreliable segment lengths in metres")
    u = rods / length[:, :, None]
    radius = length * [_RADIUS_RATIO[k.split(".")[0]] for k in roles]
    axial = m[:len(roles)] * radius**2 / 2
    perp = m[:len(roles)] * (length**2 / 12 + radius**2 / 4)
    # Parallel-axis contributions include *all* carried point masses.
    orbital = np.einsum("nsi,nsj,s->nij", r, r, m)
    scalar = np.trace(orbital, axis1=1, axis2=2) + perp.sum(axis=1)
    inertia = (scalar[:, None, None]*np.eye(3) - orbital +
               np.einsum("nsi,nsj,ns->nij", u, u, axial-perp))
    eigen = np.linalg.eigvalsh(inertia)
    if np.min(eigen) < 1.e-8 or np.max(eigen[:, 2]/eigen[:, 0]) > 1.e6:
        raise _Manual("ill-conditioned inertia")
    # Each interval uses the exact signed shortest swing of the segment axis
    # and the COM-relative chord. Reject a nearly reversed, ambiguous axis.
    cross = np.cross(u[:-1], u[1:])
    sine = np.linalg.norm(cross, axis=2)
    angle = np.arctan2(sine, (u[:-1]*u[1:]).sum(axis=2))
    if np.max(angle) > math.radians(150.):
        raise _Manual("densify unresolved segment swing")
    log = cross * np.divide(angle, sine, out=np.ones_like(sine), where=sine>1.e-12)[:, :, None]
    internal = (np.einsum("nsi,s->ni", np.cross(r[:-1], r[1:]), m) +
                np.einsum("nsi,ns->ni", log, (perp[:-1]+perp[1:])/2)) / np.diff(t)[:, None]
    return np.array(c), inertia, internal


def _mat(q):
    w, x, y, z = q
    return np.array(((1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w)),
                     (2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w)),
                     (2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y))))


def _derivative(q, L, inv, h):
    q = q / math.sqrt(float(q@q))
    # Body angular velocity, so quaternion multiplication is on the right.
    a, b, c = inv @ (_mat(q).T @ L-h)
    w, x, y, z = q
    return .5*np.array((-x*a-y*b-z*c, w*a+y*c-z*b,
                        w*b+z*a-x*c, w*c+x*b-y*a))


def _prepare(t, tensor, h, magnitude, substeps):
    # Bound both sample spacing and turn per RK4 substep. Use the same
    # substep grid throughout shooting so finite differences are consistent.
    dt = np.diff(t)
    low = np.linalg.eigvalsh(tensor)[:, 0]
    bound = (magnitude+np.linalg.norm(h, axis=1)) / np.minimum(low[1:], low[:-1])
    n = np.maximum(substeps, np.ceil(dt*np.maximum(120., bound/.35)))
    if not np.isfinite(n).all() or n.sum() > 50000:
        raise _Manual("unreliable spin rate or flight duration")
    n = n.astype(int)
    ends = np.cumsum(n)
    idx = np.repeat(np.arange(len(n)), n)
    frac = (np.arange(ends[-1])-np.repeat(ends-n, n))/n[idx]
    frac = frac[:, None]+np.array([0., .5, 1.])[None, :]/n[idx, None]
    base = tensor[idx, None]
    inv = np.linalg.inv(base + frac[:, :, None, None]*(tensor[idx+1, None]-base))
    return list(zip(dt[idx]/n[idx], inv, h[idx])), np.r_[0, ends]


def _integrate(grid, L):
    q = np.array([1., 0., 0., 0.])
    path = [q]
    for dt, inv, h in grid:
        k1 = _derivative(q, L, inv[0], h)
        k2 = _derivative(q+.5*dt*k1, L, inv[1], h)
        k3 = _derivative(q+.5*dt*k2, L, inv[1], h)
        k4 = _derivative(q+dt*k3, L, inv[2], h)
        q = q + (dt/6.)*(k1+2*(k2+k3)+k4)
        q /= math.sqrt(float(q@q))
        path.append(q)
    return np.array(path)


def _phase(path, axis):
    """Unwrap twist about the chosen axis, retaining complete signed turns."""
    cs = path[:, 0]
    sn = path[:, 1:]@axis
    if np.min(cs*cs+sn*sn) < 1.e-8:
        raise _Manual("spin axis becomes indeterminate")
    return 2*np.unwrap(np.arctan2(sn, cs))


def _shoot(grid, axis, target, seed):
    """Solve final twist and transverse swing with a single world momentum."""
    def trial(value):
        q = _integrate(grid, value)
        end = q[-1, 1:]
        swing = end-axis*(end@axis)
        length = np.linalg.norm(swing)
        # Near the landing, 2*the quaternion vector is a local angle.
        if length > 1.e-10:
            swing *= 2*math.asin(min(1., float(length)))/length
        error = swing + (_phase(q, axis)[-1]-target)*axis
        return error, q

    value = seed.copy()
    error, path = trial(value)
    first_error = float(np.linalg.norm(error))
    iterations = 0
    for _ in range(10):
        if np.linalg.norm(error) < 1.e-8:
            break
        scale = max(1., np.linalg.norm(value))
        eps = 2.e-6*scale
        jac = np.column_stack([(trial(value+e)[0]-error)/eps for e in np.eye(3)*eps])
        step = np.linalg.lstsq(jac, -error, rcond=1.e-7)[0]
        step *= min(1., .35*scale/max(1.e-12, np.linalg.norm(step)))
        for gain in (1., .5, .25, .125, .0625):
            candidate = value+gain*step
            try:
                res, candidate_path = trial(candidate)
            except _Manual:
                continue
            if np.linalg.norm(res) < np.linalg.norm(error):
                value, error, path = candidate, res, candidate_path
                iterations += 1
                break
        else:
            break
    return value, path, iterations, math.degrees(first_error)


def _fit(t, tensor, h, axis, target, substeps):
    """Follow the near-axis solution even for an unstable intermediate axis.

    At mix=0 the spin axis is a principal axis of every sampled shape.
    The reciprocal of the linearly interpolated axial inertia integrates
    exactly. Continue this solution to the actual tensors and momentum at
    mix=1. No artificial symmetry terms remain in the delivered trajectory.
    """
    scalar = (tensor @ axis) @ axis
    diff = np.diff(scalar)
    mean_inv = np.divide(np.log1p(diff/scalar[:-1]), diff,
                         out=1./scalar[:-1], where=np.abs(diff)>1.e-14)
    weight = mean_inv*np.diff(t)
    value = axis*((target+weight@(h@axis))/weight.sum())
    P = np.outer(axis, axis)
    Q = np.eye(3)-P
    cross = P@tensor@Q + Q@tensor@P
    side = h@Q
    mix, step = 0., .05
    previous = None
    count = 0
    if np.max(np.abs(cross)) < 1.e-10 and np.max(np.abs(side)) < 1.e-10:
        step = 1.
    initial_error = None
    for _ in range(16):
        test = min(1., mix+step)
        seed = value if previous is None else value+(test-mix)*(value-old)/(mix-previous)
        grid, samples = _prepare(t, tensor-(1.-test)*cross, h-(1.-test)*side,
                                 float(np.linalg.norm(seed)), substeps)
        try:
            fit, path, iterations, error = _shoot(grid, axis, target, seed)
        except _Manual:
            step *= .5
            continue
        count += iterations
        if test == 1. and initial_error is None:
            initial_error = error
        twist = _phase(path, axis)[-1]
        transverse = path[-1, 1:]@Q
        if abs(twist-target) < 1.e-5 and np.linalg.norm(transverse) < 1.e-5:
            if test == 1.:
                return fit, path, samples, len(grid), count, initial_error
            previous, old = mix, value
            mix, value = test, fit
            step *= 4. if iterations < 4 else 1.5
        else:
            step *= .5
    raise _Manual("constant momentum cannot meet the selected landing and spin branch")


def _solve(seconds, endpoints, axis_world, turns, momentum_world, props, frames,
           body_mass_kg, profile, overrides, substeps, reliable, max_tilt_deg):
    t = _clock(seconds)
    axis = _array(axis_world, (3,), "axis_world")
    if not math.isclose(float(np.linalg.norm(axis)), 1., abs_tol=1.e-6):
        raise ValueError("need a unit world spin axis")
    axis = axis/np.linalg.norm(axis)
    if type(substeps) is not int or not 1 <= substeps <= 256:
        raise ValueError("substeps must be an integer in [1,256]")
    fitting = turns is not None
    if fitting:
        target = float(_array(turns, (), "turns")) * math.tau
        if not 0 < max_tilt_deg <= 180:
            raise ValueError("max_tilt_deg must be in (0,180]")
    else:
        L = _array(momentum_world, (3,), "momentum_world")
    try:
        if reliable is not True:
            raise _Manual("unverified shape or inertia")
        com, tensor, h = _shape_data(t, endpoints, props, frames, body_mass_kg, profile, overrides)
        if fitting:
            L, path, samples, steps, iterations, initial_error = _fit(
                t, tensor, h, axis, target, substeps)
        else:
            grid, samples = _prepare(t, tensor, h, float(np.linalg.norm(L)), substeps)
            steps = len(grid)
            path = _integrate(grid, L)
        phase = _phase(path, axis)
        angles = phase[samples]
        quats = path[samples]
        if (np.any(np.sum(quats[1:]*quats[:-1], axis=1) <= 0.) or
                np.max(np.abs(np.diff(angles))) >= math.pi):
            raise _Manual("densify root keys to preserve the signed turn")
    except _Manual as exc:
        return dict(status="manual", reason=str(exc), can_land=False, quaternions_wxyz=None,
                    assumptions=_LIMITS)

    # Report one-sided velocities at endpoints and centered estimates
    # elsewhere. h itself was integrated on intervals, not differentiated
    # from a wrapped Euler curve.
    dt = np.diff(t)
    inside = (dt[1:, None]*h[:-1]+dt[:-1, None]*h[1:])/(dt[1:]+dt[:-1])[:, None]
    relative = np.vstack((h[0], inside, h[-1]))
    R = np.array([_mat(q) for q in quats])
    world = R @ tensor @ R.transpose(0, 2, 1)
    internal = np.einsum("nij,nj->ni", R, relative)
    omega = np.linalg.solve(world, (L-internal)[:, :, None])[:, :, 0]
    tilt = 2*np.arccos(np.sqrt(np.clip(path[:, 0]**2+(path[:, 1:]@axis)**2, 0., 1.)))
    data = dict(status="solved", com_world=com.tolist(), quaternions_wxyz=quats.tolist(),
                turns=float(angles[-1]/math.tau), angle_rad=angles.tolist(),
                max_axis_tilt_deg=math.degrees(float(np.max(tilt))),
                transverse_residual_deg=math.degrees(float(tilt[-1])),
                momentum_world=L.tolist(), omega_world=omega.tolist(),
                internal_world=internal.tolist(), inertia_world=world.tolist(),
                inertia_axis=((world@axis)@axis).tolist(), axis_world=axis.tolist(),
                substeps_total=steps, assumptions=_LIMITS)
    if fitting:
        dot = math.cos(target/2)*quats[-1, 0]+math.sin(target/2)*(quats[-1, 1:]@axis)
        residual = math.degrees(2*math.acos(min(1., abs(float(dot)))))
        twist_error = math.degrees(float(angles[-1]-target))
        reversed_spin = bool(target and np.min(np.sign(target)*np.diff(phase)) < -1.e-6)
        tilt_exceeded = data["max_axis_tilt_deg"] > max_tilt_deg
        ok = residual < .01 and abs(twist_error) < .01 and not reversed_spin and not tilt_exceeded
        data.update(can_land=ok, residual_deg=residual, twist_error_deg=twist_error,
                    reversed_spin=reversed_spin, iterations=iterations,
                    initial_error_deg=initial_error, target_turns=float(turns))
        if not ok:
            data.update(status="manual", quaternions_wxyz=None,
                        reason="spin reversal" if reversed_spin else "axis deviation" if tilt_exceeded
                        else "landing orientation conflict")
    return data


def fit_spin(seconds, endpoints, *, axis_world=(-1., 0., 0.), turns=1., props=None,
             frames=None, body_mass_kg=55., profile="female", overrides=None,
             substeps=4, reliable=True, max_tilt_deg=20.):
    """Fit constant world angular momentum for a signed turn and landing.

    endpoints[i] is an evaluated C94 shape at seconds[i], *before* the
    global rotation. props[i] holds any still-carried snapshots in the same
    coordinate system. Inspect status before authoring the returned keys.
    """
    if turns is None:
        raise ValueError("missing target turns")
    return _solve(seconds, endpoints, axis_world, turns, None, props, frames,
                  body_mass_kg, profile, overrides, substeps, reliable, max_tilt_deg)


def integrate_spin(seconds, endpoints, momentum_world, *, axis_world=(-1., 0., 0.),
                   props=None, frames=None, body_mass_kg=55., profile="female",
                   overrides=None, substeps=4, reliable=True):
    """Integrate a supplied world angular momentum. No landing target is imposed."""
    return _solve(seconds, endpoints, axis_world, None, momentum_world, props, frames,
                  body_mass_kg, profile, overrides, substeps, reliable, None)


def _delta(q1, q0):
    """Active world increment q1 * conjugate(q0), with broadcasting."""
    scalar = np.sum(q1*q0, axis=1, keepdims=True)
    vector = (q1[:, 1:]*q0[:, :1] - q0[:, 1:]*q1[:, :1] +
              np.cross(q0[:, 1:], q1[:, 1:]))
    return np.hstack((scalar, vector))


def audit_spin(seconds, endpoints, quaternions_wxyz, *, axis_world=(-1., 0., 0.),
               momentum_world=None, props=None, frames=None, body_mass_kg=55.,
               profile="female", overrides=None):
    """Estimate momentum independently from a reopened, already spinning take.

    Supply actual world endpoints and world root orientations. World angular
    velocities and momenta are interval estimates. Sample densely enough
    to resolve every turn with less than 180 degrees between observations.
    """
    t = _clock(seconds)
    raw = _array(quaternions_wxyz, (len(t), 4), "measured orientations")
    norms = np.linalg.norm(raw, axis=1)
    if np.max(np.abs(norms-1.)) > 1.e-4:
        raise ValueError("expected normalized measured orientations")
    raw = raw/norms[:, None]
    axis = _array(axis_world, (3,), "axis_world")
    if not math.isclose(float(np.linalg.norm(axis)), 1., abs_tol=1.e-6):
        raise ValueError("need a unit world spin axis")
    axis = axis/np.linalg.norm(axis)
    dots = np.sum(raw[1:]*raw[:-1], axis=1)
    if np.min(np.abs(dots)) < 1.e-6:
        return dict(status="manual", reason="180 degree step needs intermediate observations")
    signs = np.cumprod(np.r_[1., np.sign(dots)])
    q = _delta(raw, raw[:1])*signs[:, None]
    R = np.array([_mat(x) for x in q])
    try:
        phase = _phase(q, axis)
        com, tensor, h = _shape_data(t, endpoints, props, frames, body_mass_kg, profile,
                                     overrides, undo=R.transpose(0, 2, 1))
    except _Manual as exc:
        return dict(status="manual", reason=str(exc))
    dt = np.diff(t)
    delta = _delta(q[1:], q[:-1])
    s = np.linalg.norm(delta[:, 1:], axis=1)
    angle = 2*np.arctan2(s, delta[:, 0])
    omega = delta[:, 1:]*(np.divide(angle, s, out=np.full_like(s, 2.), where=s>1.e-12)/dt)[:, None]
    mid = q[1:]+q[:-1]
    rotation = np.array([_mat(x) for x in mid/np.linalg.norm(mid, axis=1)[:, None]])
    world = rotation @ ((tensor[1:]+tensor[:-1])/2) @ rotation.transpose(0, 2, 1)
    internal = np.einsum("nij,nj->ni", rotation, h)
    L = np.einsum("nij,nj->ni", world, omega) + internal
    ref = (np.average(L, axis=0, weights=dt) if momentum_world is None else
           _array(momentum_world, (3,), "momentum_world"))
    norm = float(np.linalg.norm(ref))
    error = np.linalg.norm(L-ref, axis=1)
    rms = math.sqrt(float(np.average(error*error, weights=dt)))
    tilt = 2*np.arccos(np.sqrt(np.clip(q[:, 0]**2+(q[:, 1:]@axis)**2, 0., 1.)))
    return dict(status="measured", com_world=com.tolist(), turns=float(phase[-1]/math.tau),
                angle_rad=phase.tolist(), max_axis_tilt_deg=math.degrees(float(np.max(tilt))),
                transverse_residual_deg=math.degrees(float(tilt[-1])),
                quaternion_sign_changes=(np.flatnonzero(dots < 0.)+1).tolist(),
                interval_seconds=((t[1:]+t[:-1])/2).tolist(), omega_world=omega.tolist(),
                inertia_axis=((world@axis)@axis).tolist(), internal_world=internal.tolist(),
                momentum_world=L.tolist(), reference_momentum_world=ref.tolist(),
                reference="supplied" if momentum_world is not None else "time_mean",
                rms_error=rms, peak_error=float(np.max(error)),
                rms_error_pct=100*rms/norm if norm > 1.e-8 else None,
                peak_error_pct=100*float(np.max(error))/norm if norm > 1.e-8 else None,
                assumptions=_LIMITS)

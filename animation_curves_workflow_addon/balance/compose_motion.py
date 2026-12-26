"""C94 media authoring in Blender's Python. Angles are in upright rig axes.

The estimator has no ground/camera calibration. This path therefore seeds a
planted gesture or a declared flight, never infers steps from a noisy ankle.
Use the footfall planner for authored travel. Only the outer flight solver
rotates/translates the root. No active pose, FCurve, or NLA state is mutated.
"""
from __future__ import annotations

from fractions import Fraction
import math
from pathlib import Path

from mathutils import Euler, Quaternion, Vector
import numpy as np

from .. import native
from .c94 import ANATOMY
from .capture import read, sha


def _unit(v):
    return v / max(float(np.linalg.norm(v)), 1.e-8)


def _angle(x, y):
    return math.degrees(math.atan2(x, max(.01, y)))


def _smooth(u):
    t = min(1., max(0., u))
    return t * t * (3. - 2. * t)


def _curve(t, knots):
    """Interpolate beats without overshoot. Each anchor owns its exact time."""
    times = sorted(knots)
    if t <= times[0]:
        return np.asarray(knots[times[0]], dtype=float)
    if t >= times[-1]:
        return np.asarray(knots[times[-1]], dtype=float)
    j = int(np.searchsorted(times, t))
    lo, hi = times[j-1], times[j]
    mix = _smooth((t - lo) / (hi - lo))
    return (1.-mix) * np.asarray(knots[lo]) + mix * np.asarray(knots[hi])


def _landmark(points, key):
    xyz = (points.get(key) or {}).get('estimate_xyz_m')
    if not xyz or len(xyz) != 3 or not np.all(np.isfinite(xyz)):
        return None
    return np.asarray(xyz, dtype=float)


# shift, compression, pitch, side tilt, heading, gaze delta, arm vectors L/R
_REST = np.array([0., .028, 2., 0., 0., 0., .14, -.045, -.40, -.14, -.045, -.40])


def _features(points):
    """Read body-relative intent, independent of image scale and hip origin."""
    bones = [_landmark(points, name) for name in ('shoulder_l', 'shoulder_r', 'hip_l', 'hip_r')]
    if any(p is None for p in bones):
        return None
    l, r, hl, hr = bones
    trunk = (l + r - hl - hr) * .5
    width = l - r
    if np.linalg.norm(trunk) < .1 or np.linalg.norm(width) < .06:
        return None
    # Camera yaw becomes part of the stage pose, not an unbounded spin.
    yaw = np.clip(_angle(width[1], abs(width[0])), -80., 80.)
    base = _REST.copy()
    base[0] = np.clip(-trunk[0] * .30, -.043, .043)
    base[2] = np.clip(.52 * _angle(-trunk[1], abs(trunk[2])), -12., 22.)
    base[3] = np.clip(.48 * _angle(trunk[0], abs(trunk[2])), -10., 10.)
    base[4] = yaw * .61
    nose, head = _landmark(points, 'nose'), _landmark(points, 'head')
    if nose is not None and head is not None:
        direction = nose - head
        base[5] = np.clip(_angle(direction[0], -direction[1]) - base[4], -37., 37.)
    # A single gross ankle error must not pull a planted pelvis to the floor.
    bends = []
    for sign, side, hip, shoulder, k in ((1, 'l', hl, l, 6), (-1, 'r', hr, r, 9)):
        wrist = _landmark(points, 'wrist_' + side)
        if wrist is None:
            base[k:k+3] = np.nan
        else:
            rel = wrist - shoulder
            # Keep the wrist on the exterior of the chest. Ground-side
            # reach is constrained by arm length when fitting the actual rig.
            rel[0] = sign * np.clip(sign * rel[0], .185, .41)
            rel[1] = np.clip(rel[1], -.40, .075)
            rel[2] = np.clip(rel[2], -.47, .39)
            base[k:k+3] = rel
        knee, ankle = _landmark(points, 'knee_' + side), _landmark(points, 'ankle_' + side)
        if knee is not None and ankle is not None and hip[2] > knee[2] > ankle[2]:
            bends.append(np.clip(1. - np.linalg.norm(hip - ankle) /
                                 max(.01, np.linalg.norm(hip-knee)+np.linalg.norm(knee-ankle)), 0., .27))
    if bends:
        base[1] += .38 * min(bends)
    return base


def _observe(inp, media, start, end, fps, warnings):
    """Records are (scene time, features | None). Keep all source exposures."""
    continuous = inp['kind'] != 'poses'
    records, misses = [], []
    if continuous:
        origin = Fraction(str(inp['start_frame']))
        rows = media.get('exposures') or []
        if not rows:
            native.fail('INVALID_REQUEST', 'Continuous input has no verified exposures')
        last_end = None
        for i, h in enumerate(rows):
            pts, dur = Fraction(h['pts']), Fraction(h['duration'])
            if dur <= 0 or (last_end is not None and pts != last_end):
                native.fail('INVALID_REQUEST', 'Discontinuous or invalid source clock')
            last_end = pts + dur
            f = float(origin + pts * fps)
            observed = _features(h.get('points') or {}) if h.get('status') == 'detected' else None
            if observed is None:
                misses.append(str(i+1))
            records.append((f, observed))
        boundary = float(origin + last_end * fps)
        if start >= boundary or end < records[0][0]:
            native.fail('INVALID_REQUEST', 'Requested span does not overlap media clock')
        if records[0][0] < start - 1.e-6 or records[-1][0] > end + 1.e-6:
            warnings.append(f'media_trimmed_to_span:{start:g}-{end:g}:end_boundary={boundary:g}')
    else:
        obs = {(float(h['frame']), h['resource_index']): h for h in media.get('keys', ())}
        for k in inp['keys']:
            t, idx = float(k['frame']), k['resource_index']
            h = obs.get((t, idx)) or {}
            observed = _features(h.get('points') or {}) if h.get('status') == 'detected' else None
            if observed is None:
                warnings.append(f'no_pose_detected:resource_{idx}({h.get("status", "missing")}):frame={t:g}')
            records.append((t, observed))
        records.sort(key=lambda r: r[0])
    if misses:
        warnings.append('no_pose_detected:exposures_1_based=' + ','.join(misses) +
                        ':interpolate_neighbours_or_hold_edge')
    if any(t1 >= t2 for (t1, _), (t2, _) in zip(records, records[1:])):
        native.fail('INVALID_REQUEST', 'Media poses need distinct ascending scene times')
    return records


def _fill_features(records, fps, continuous, warnings):
    """Missing joints interpolate in real time. Outliers use bounded local statistics.

    A median rejects one-off depth flips. A time-weighted low-pass then softens
    estimator noise without moving any key or shortening a repeated exposure.
    """
    times = np.asarray([t for t, _ in records])
    arr = np.stack([row if row is not None else np.full_like(_REST, np.nan) for _, row in records])
    for side, col in (('left', 6), ('right', 9)):
        misses = [i+1 for i, (_, row) in enumerate(records) if row is not None and np.isnan(row[col])]
        if misses:
            source = 'exposures' if continuous else 'keys'
            warnings.append(f'missing_{side}_wrist:{source}_1_based=' + ','.join(map(str, misses)) +
                            ':interpolate_or_default_if_absent')
    for j, rest in enumerate(_REST):
        known = np.isfinite(arr[:, j])
        if not known.any():
            arr[:, j] = rest
        elif not known.all():
            arr[:, j] = np.interp(times, times[known], arr[known, j])
    if not continuous or len(arr) < 3:
        return arr
    # Use searchsorted, not a quadratic all-pairs matrix for longer sources.
    sigma = float(fps) * .065
    med = np.empty_like(arr)
    for i, t in enumerate(times):
        a, b = np.searchsorted(times, (t - .10*float(fps), t + .10*float(fps)), side='left')
        med[i] = np.median(arr[a:b], axis=0)
    smoothed = np.empty_like(arr)
    for i, t in enumerate(times):
        a, b = np.searchsorted(times, (t - 3*sigma, t + 3*sigma), side='left')
        weights = np.exp(-.5*((times[a:b] - t)/sigma)**2)
        smoothed[i] = np.average(med[a:b], axis=0, weights=weights)
    # Preserve any explicitly repeated detections as holds.
    for i in range(1, len(arr)):
        if records[i][1] is not None and np.array_equal(arr[i], arr[i-1]):
            smoothed[i] = smoothed[i-1]
    return smoothed


def _gesture(records, request, ticks, fps, warnings):
    continuous = request['input']['kind'] != 'poses'
    if not any(v is not None for _, v in records):
        if not request.get('flights') or continuous:
            native.fail('INVALID_REQUEST', 'No usable body landmarks. Supply a clearer full-body reference.')
        warnings.append('flight_designed_from_intent_without_landmarks')
    feats = _fill_features(records, fps, continuous, warnings)
    beats = {t: v for (t, _), v in zip(records, feats)}
    start, end = ticks[0], ticks[-1]
    if not continuous and len(beats) == 1 and end > start and not request.get('flights'):
        key, pose = next(iter(beats.items()))
        story = (request['intent'] + request['input']['keys'][0]['beat']).lower()
        if any(word in story for word in ('turn','pivot','look back','回身','转身','回望','回头')):
            side = -1. if '右' in story or 'right' in story else 1.
            pose = pose.copy()
            pose[4] = side * max(abs(pose[4]), 34.)
            pose[5] = side * max(abs(pose[5]), 18.)
            pose[0] = side * .05
            pose[2] = min(10., pose[2])
            beats[key] = pose
            # A held shot can place the only supplied key at either endpoint.
            if key > start:
                beats[start] = _REST.copy()
                if key - start > 6:
                    anticipation = _REST.copy()
                    anticipation[:6] = [-side*.026, .052, 7., -side*3., -side*10., side*6.]
                    beats[key - min(float(fps)*.62, .58*(key-start))] = anticipation
            if key < end:
                beats[end] = _REST * .6 + pose * .4
            warnings.append('designed_turn_from_single_pose:planted_feet')
    if continuous:
        t = [f for f, _ in records]
        return np.column_stack([np.interp(ticks, t, col) for col in feats.T])
    return np.asarray([_curve(f, beats) for f in ticks])

def _flight(ticks, features, request, fps, warnings):
    """Add an intent-directed compression, throw, fold and catch around flight.

    Reuse the C94 native_take arm transport and flip_take proportions in
    normalized flight time. No global travel here; the batch solver measures
    the resulting articulated COM, solves angular momentum and owns the root.
    """
    legs = np.zeros((len(ticks), 3))  # forward reach, lift, foot pitch
    weights = np.zeros(len(ticks))
    flights = sorted(request.get('flights', ()), key=lambda f: f['flight_frames'][0])
    beats = request['input'].get('keys', ())
    for j, spec in enumerate(flights):
        lo, hi = map(float, spec['flight_frames'])
        duration = hi - lo
        mid = (lo + hi) * .5
        left_bound = ticks[0] if not j else (lo + flights[j-1]['flight_frames'][1]) * .5
        right_bound = ticks[-1] if j+1 == len(flights) else (hi + flights[j+1]['flight_frames'][0]) * .5
        action = ' '.join([request['intent']] + [k['beat'] for k in beats
                           if left_bound <= k['frame'] <= right_bound]).lower()
        axis = _unit(np.array(spec['axis_world'], dtype=float))
        sagittal = abs(axis[0]) > .86 and abs(spec['turns']) >= .5
        tuck = sagittal and not any(k in action for k in ('layout', 'straight body', '直体', '展体'))
        form = 'tuck' if tuck else 'extend'
        warnings.append(f'flight_body_designed:{form}:{lo:g}-{hi:g}')
        # Use available pose beats as explicit extrema; when no beat was placed
        # by the author, keep a time-scaled anticipation and absorbing phase.
        def beat(start, end, target, words):
            options = [k['frame'] for k in beats if start <= k['frame'] <= end and
                       any(w in k['beat'].lower() for w in words)]
            return float(min(options, key=lambda x: abs(x-target))) if options else target
        step = min(.25*float(fps), .37*duration)
        low = beat(max(left_bound, lo-2*step), lo-.3*step,
                   max(left_bound, lo-step), ('预备','蓄力','蹲','anticip','crouch','wind'))
        peak = beat(lo+.28*duration, hi-.28*duration, mid,
                    ('峰','收','倒','展','peak','tuck','layout'))
        absorb = beat(hi+.3*step, min(right_bound, hi+2*step),
                      min(right_bound, hi+step), ('落','缓冲','land','catch','absorb'))
        enter = max(left_bound, low - 1.9*step)
        leave = min(right_bound, absorb + 2.*step)
        # Compression, forward angle, bilateral wrist vector, leg reach and curl.
        # Each side receives the same pitch to keep the spin axis stable.
        standing = [.028, 2., .16, -.05, -.40, 0., 0., 0.]
        depth = min(.17, .09 + .075*duration/float(fps))
        coil = [depth, 22., .30, .22, -.22, 0., 0., 0.]
        toe = [.030, 8., .26, -.18, .26, 0., 0., 0.]
        # Pull heels behind the hip as the knees come up. Moving ankles
        # forward here changes the inertia branch of a full turn on C94.
        fold = [.160, 42., .25, -.30, -.24, -.10, .42, 62.] if tuck else [
            # Keep the elbows outside the swept hair while opening. A
            # narrow, high wrist pulls the left elbow through the rear locks.
            .035, 5., .395, -.14, .18, .01, .025, 7.]
        landing = [.045, 14., .24, -.22, -.12, 0., 0., 0.]
        catch = [depth, 22., .22, -.26, -.20, 0., 0., 0.]
        close = [.09, 28., .26, -.32, -.14, -.042, .17, 35.]
        opening = [.09, 22., .25, -.25, -.11, -.23, .18, 24.]
        # Short gaps and clipped flight spans share boundary keys. Last
        # ground contact / first landing always take precedence.
        knots = {enter: standing, leave: standing, low: coil, absorb: catch,
                 peak: fold, lo: toe, hi: landing}
        if tuck:
            knots[lo+.36*(peak-lo)] = close
            knots[hi-.40*(hi-peak)] = opening
        for i in np.flatnonzero((ticks >= enter) & (ticks <= leave)):
            t = ticks[i]
            p = _curve(t, knots)
            # Avoid settling to zero speed immediately before release and
            # immediately after touchdown. Peak bend still owns its beat.
            if low < t < lo:
                u = (t - low) / (lo - low)
                p[0] = coil[0] + (toe[0] - coil[0]) * u**3
            elif hi < t < absorb:
                u = (t - hi) / (absorb - hi)
                p[0] = catch[0] + (landing[0] - catch[0]) * (1. - u)**3
            # Keep a little of the measured trunk pitch and arm spread. A
            # hand-braced reference can be inverted, so never treat its foot
            # heights as ground control targets during a standing catch.
            pose = features[i].copy()
            mix = 1.
            if t < low:
                mix = _smooth((t-enter)/(low-enter))
            elif t > absorb:
                mix = _smooth((leave-t)/(leave-absorb))
            guided = np.zeros_like(_REST)
            guided[1] = p[0]
            guided[2] = p[1] + .12 * np.clip(pose[2] - p[1], -10., 10.)
            spread = .5 * (pose[6] - pose[9])
            arm = p[2:5].copy()
            arm[0] += .16 * np.clip(spread - arm[0], -.09, .09)
            arm[2] += .09 * np.clip(.5*(pose[8]+pose[11])-arm[2], -.12, .12)
            guided[6:9] = arm
            guided[9:12] = arm * [-1., 1., 1.]
            features[i] = mix*guided + (1.-mix)*pose
            legs[i] = p[5:]
            weights[i] = mix
    return legs, weights


def _rotate(x=0., y=0., z=0.):
    return Euler(tuple(map(math.radians, (x, y, z))), 'XYZ').to_quaternion()


def _apply(q, v):
    return np.asarray(q @ Vector(v), dtype=float)


class _Body:
    """Convert stage-space intent into neutral-basis C94 control channels."""
    def __init__(self, rig):
        self.bones = rig.data.bones
        self.basis = {}
        self.mode = {}
        self.pivot = self._pos('躯干')
        self.joints = {key: self._pos(name) for key, name in ANATOMY.items()
                       if key.startswith(('arm.', 'forearm.', 'hand.'))}
        for side in 'LR':
            for stem in ('手掌IK-目标.', '大臂IK-极点.', '腿部IK-目标.', '腿部IK-极点.'):
                self._control(rig, stem + side)
        for name in ('根骨骼', '躯干', '头颅控制器', '胸腔控制器', '颈椎控制器'):
            self._control(rig, name)
        self.back = [f'后发-{n:02d}' for n in (1, 9, 16, 23, 29, 36, 42, 49, 56, 62, 69, 77)]
        self.sides = ['左侧发-01', '右侧发-01']
        for name in self.back + self.sides:
            if self.bones.get(name):
                self._control(rig, name)

    def _pos(self, name):
        return np.array(self.bones[name].head_local, dtype=float)

    def _control(self, rig, name):
        pb = rig.pose.bones.get(name)
        if not pb or pb.bone.use_deform or name.startswith(('形变-', '传递-', '机制-')):
            native.fail('CONFLICT', f'Expected native C94 control {name}')
        self.basis[name] = pb.bone.matrix_local.to_quaternion()
        self.mode[name] = pb.rotation_mode

    def _location(self, name, delta):
        self.pose[name, 'location'] = _apply(self.basis[name].inverted(), delta)

    def _orient(self, name, q):
        basis = self.basis[name]
        turn = basis.inverted() @ q @ basis
        if self.mode[name] == 'QUATERNION':
            self.pose[name, 'rotation_quaternion'] = np.asarray(turn)
        elif self.mode[name] == 'XYZ':
            self.pose[name, 'rotation_euler'] = np.asarray(turn.to_euler('XYZ'))
        else:
            native.fail('CONFLICT', f'Unsupported rotation mode on {name}')

    def _arm(self, side, sign, top, shift, target):
        # Two-link reach, hand parallel transport, and child elbow pole.
        u, v, w = (self.joints[k+'.'+side] for k in ('arm', 'forearm', 'hand'))
        shoulder = self.pivot + shift + _apply(top, u-self.pivot)
        upper, lower = np.linalg.norm(v-u), np.linalg.norm(w-v)
        axis = _unit(target)
        distance = np.clip(np.linalg.norm(target), abs(upper-lower)+.085, (upper+lower)*.932)
        wrist = shoulder + axis * distance
        h = (upper**2-lower**2+distance**2) / (2.*distance)
        bend = np.array([sign*.58, .84, -.20])
        normal = _unit(bend - axis * np.dot(bend, axis))
        offset = math.sqrt(max(0., upper*upper - h*h))
        fore = _unit(axis*(distance-h) - normal*offset)
        ik, pole = '手掌IK-目标.'+side, '大臂IK-极点.'+side
        self._location(ik, wrist-self._pos(ik))
        self._orient(ik, Vector(w-v).rotation_difference(Vector(fore)))
        self._location(pole, _apply(top.inverted(), axis*h+normal*(.32+offset))+u-self._pos(pole))

    def sample(self, feature, leg, in_flight_pose):
        self.pose = {}
        x, down, pitch, tilt, yaw, gaze = feature[:6]
        shift = np.array([x, 0., -down])
        hip = _rotate(.34*pitch, .34*tilt, .29*yaw)
        chest = _rotate(.66*pitch, .66*tilt, .71*yaw)
        top = hip @ chest
        self._location('根骨骼', [0., 0., 0.])
        self._orient('根骨骼', Quaternion())
        self._location('躯干', shift)
        self._orient('躯干', hip)
        self._orient('胸腔控制器', chest)
        self._orient('颈椎控制器', _rotate(0., 0., .25*gaze))
        self._orient('头颅控制器', _rotate((-.25+.45*in_flight_pose)*pitch, -.18*tilt, .75*gaze))
        reach, lift, roll = leg
        for side, sign, k in (('L', 1, 6), ('R', -1, 9)):
            foot = '腿部IK-目标.'+side
            width = .09 + min(.02, .05*lift)
            self._location(foot, [sign*width-self._pos(foot)[0], -reach, lift])
            self._orient(foot, _rotate(roll))
            self._location('腿部IK-极点.'+side, [sign*.070, 0., 0.])
            self._arm(side, sign, top, shift, feature[k:k+3])
        # Existing v006 rear / side strand controllers, cleared away from the
        # shoulder on raised-arm and inverted poses. No deform bone channels.
        sweep = min(86., 42. + max(0.,pitch)*.60 + 16.*in_flight_pose + lift*32.)
        for name in self.back:
            if name in self.basis:
                self._orient(name, _rotate(sweep, 0., -.76*gaze-.15*yaw))
        for name in self.sides:
            if name in self.basis:
                self._orient(name, _rotate(-15.-5.*in_flight_pose-.15*max(0.,pitch)))
        return self.pose

def media_channels(context, rig, request, frames, balance_context):
    """Return editable C94 channels and explicit observation/authoring notes."""
    from .batch import _quat_continuous_dict
    from .c94 import pose, switches
    meta = balance_context.verified_poses if balance_context else None
    if not meta or not meta.get('file'):
        native.fail('INVALID_REQUEST', 'Media authoring requires host-verified observations')
    path = Path(meta['file'])
    if not path.is_file() or sha(path) != meta['sha256']:
        native.fail('CONFLICT', 'Media observation file changed before composition')
    media = read(path)
    inp = request['input']
    if media.get('kind') != inp['kind'] or not frames:
        native.fail('CONFLICT', 'Input and media observation types differ')
    mapping = pose._detect_c94(rig)
    if not mapping or any(x < .999 for x in switches(rig, mapping).values()):
        native.fail('CONFLICT', 'Media authoring needs native C94 arms and legs in IK mode')
    scene = context.scene
    fps = Fraction(scene.render.fps) / Fraction(str(scene.render.fps_base))
    warnings = []
    start, end = frames[0], frames[-1]
    records = _observe(inp, media, start, end, fps, warnings)
    times = set(map(float, frames))
    times.update(f for f, _ in records if start <= f <= end)
    for fl in request.get('flights', ()):
        times.update(map(float, fl['flight_frames']))
    times.update(map(float, request.get('protected_frames', ())))
    ticks = np.array(sorted(times))
    features = _gesture(records, request, ticks, fps, warnings)
    legs, weights = _flight(ticks, features, request, fps, warnings)
    body = _Body(rig)
    samples = [body.sample(a, leg, w) for a, leg, w in zip(features, legs, weights)]
    channels = []
    for name, prop in samples[0]:
        dp = f'pose.bones["{name}"].{prop}'
        values = np.asarray([h[name, prop] for h in samples])
        if prop == 'rotation_euler':
            values = np.unwrap(values, axis=0)
        if not np.isfinite(values).all():
            native.fail('CONFLICT', f'Invalid media transform for {name}')
        # Static channels need only their endpoints, even for long clips.
        grid = ticks
        if len(ticks) > 2 and np.max(np.abs(values-values[0])) < 1.e-7:
            grid, values = ticks[[0,-1]], values[[0,-1]]
        if prop == 'rotation_quaternion':
            channels.extend(_quat_continuous_dict(dict(zip(grid, values)), list(map(float, grid)), dp))
        else:
            for i, col in enumerate(values.T):
                channels.append(dict(path=dp, index=i, interpolation='LINEAR',
                                     keys=[dict(frame=float(t), value=float(v)) for t, v in zip(grid, col)]))
    return channels, warnings

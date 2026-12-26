# SPDX-License-Identifier: GPL-3.0-or-later
"""Zero-fixture unit tests for balance core math and op=balance validation."""
from __future__ import annotations

import math
from pathlib import Path
import sys
import types

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Allow validating balance.api outside Blender where bpy is unavailable.
if "bpy" not in sys.modules:
    class _NativeError(Exception):
        def __init__(self, code, message, details=None):
            super().__init__(f"{code}: {message}")
            self.code = code
            self.details = details

    def _fail(code, message, details=None):
        raise _NativeError(code, message, details)

    _fake_bpy = types.ModuleType("bpy")
    sys.modules["bpy"] = _fake_bpy
    _fake_native = types.ModuleType("animation_curves_workflow_addon.native")
    _fake_native.fail = _fail
    sys.modules["animation_curves_workflow_addon.native"] = _fake_native

from animation_curves_workflow_addon.balance import api
from animation_curves_workflow_addon.balance.core.flight import ballistic, root_offsets
from animation_curves_workflow_addon.balance.core.landing_trend import annotate_landing
from animation_curves_workflow_addon.balance.core.loads import _linprog_numpy, assess_loads
from animation_curves_workflow_addon.balance.core.mass import segment_com
from animation_curves_workflow_addon.balance.core.spin import fit_spin
from animation_curves_workflow_addon.balance.core.support import evaluate_support
from animation_curves_workflow_addon.balance.core.trend import extrapolate


def _sample_endpoints(shift=(0.0, 0.0, 0.0), mirror_x=False, arm_lift=0.0):
    sx = -1.0 if mirror_x else 1.0
    dx, dy, dz = shift

    def p(x, y, z):
        return [sx * x + dx, y + dy, z + dz]

    return {
        "pelvis": {"head": p(0.0, 0.0, 0.90)},
        "spine": {"head": p(0.0, 0.0, 1.05)},
        "chest": {"head": p(0.0, 0.0, 1.22)},
        "neck": {"head": p(0.0, 0.0, 1.38)},
        "head": {"head": p(0.0, 0.0, 1.44), "tail": p(0.0, 0.0, 1.65)},
        "thigh.L": {"head": p(0.10, 0.0, 0.88)},
        "thigh.R": {"head": p(-0.10, 0.0, 0.88)},
        "shin.L": {"head": p(0.10, 0.0, 0.45)},
        "shin.R": {"head": p(-0.10, 0.0, 0.45)},
        "foot.L": {"head": p(0.10, 0.0, 0.08)},
        "foot.R": {"head": p(-0.10, 0.0, 0.08)},
        "heel.L": {"head": p(0.10, 0.04, 0.02)},
        "heel.R": {"head": p(-0.10, 0.04, 0.02)},
        "toe.L": {"head": p(0.10, -0.14, 0.02), "tail": p(0.10, -0.18, 0.02)},
        "toe.R": {"head": p(-0.10, -0.14, 0.02), "tail": p(-0.10, -0.18, 0.02)},
        "arm.L": {"head": p(0.18, 0.0, 1.34)},
        "arm.R": {"head": p(-0.18, 0.0, 1.34)},
        "forearm.L": {"head": p(0.24, -0.05, 1.08 + arm_lift)},
        "forearm.R": {"head": p(-0.24, -0.05, 1.08 + arm_lift)},
        "hand.L": {"head": p(0.26, -0.10, 0.82 + arm_lift)},
        "hand.R": {"head": p(-0.26, -0.10, 0.82 + arm_lift)},
        "middle.L": {"head": p(0.27, -0.12, 0.72 + arm_lift)},
        "middle.R": {"head": p(-0.27, -0.12, 0.72 + arm_lift)},
    }


def _quad_contacts():
    return [
        {
            "id": "foot.L",
            "point": [0.10, 0.0, 0.0],
            "normal": [0.0, 0.0, 1.0],
            "mu": 0.6,
            "patch": [
                [0.05, -0.10, 0.0],
                [0.15, -0.10, 0.0],
                [0.15, 0.10, 0.0],
                [0.05, 0.10, 0.0],
            ],
        },
        {
            "id": "foot.R",
            "point": [-0.10, 0.0, 0.0],
            "normal": [0.0, 0.0, 1.0],
            "mu": 0.6,
            "patch": [
                [-0.15, -0.10, 0.0],
                [-0.05, -0.10, 0.0],
                [-0.05, 0.10, 0.0],
                [-0.15, 0.10, 0.0],
            ],
        },
    ]


def test_numpy_simplex_and_loads():
    # Minimize 2*x + y s.t. x + y = 3, x >= 0, y >= 0 -> optimum at (0, 3), fun = 3.0
    res = _linprog_numpy(np.array([2.0, 1.0]), np.array([[1.0, 1.0]]), np.array([3.0]))
    assert res.success and abs(res.fun - 3.0) < 1e-8 and np.allclose(res.x, [0.0, 3.0], atol=1e-8)

    # Infeasible LP
    infeas = _linprog_numpy(np.array([1.0, 1.0]), np.array([[1.0, 1.0], [1.0, 1.0]]), np.array([1.0, 2.0]))
    assert not infeas.success and infeas.status == 2

    # Flat symmetric double stance -> static equilibrium feasible, each foot range [0, 1] or symmetric bounds
    loads = assess_loads([0.0, 0.0, 1.0], _quad_contacts(), gravity=(0.0, 0.0, -9.81))
    assert loads["status"] == "feasible"
    assert set(loads["normal_ranges_bw"]) == {"foot.L", "foot.R"}
    for key in ("foot.L", "foot.R"):
        lo, hi = loads["normal_ranges_bw"][key]
        assert lo >= -1e-6 and hi <= 1.0 + 1e-6 and lo <= hi

    # COM far outside support -> infeasible
    outside = assess_loads([0.8, 0.0, 1.0], _quad_contacts(), gravity=(0.0, 0.0, -9.81))
    assert outside["status"] == "infeasible"


def test_support_kinds_and_margins():
    contacts = _quad_contacts()
    inside = evaluate_support([0.0, 0.0, 1.0], contacts)
    assert inside["kind"] == "polygon" and inside["margin_m"] > 0.09

    outside = evaluate_support([0.30, 0.0, 1.0], contacts)
    assert outside["kind"] == "polygon" and abs(outside["margin_m"] + 0.15) < 1e-6

    # Point, line, and airborne return null margin
    pt = evaluate_support([0.0, 0.0, 1.0], [{"id": "p", "point": [0.0, 0.0, 0.0], "normal": [0.0, 0.0, 1.0]}])
    assert pt["kind"] == "point" and pt["margin_m"] is None

    line = evaluate_support(
        [0.0, 0.0, 1.0],
        [
            {"id": "a", "point": [-0.1, 0.0, 0.0], "normal": [0.0, 0.0, 1.0]},
            {"id": "b", "point": [0.1, 0.0, 0.0], "normal": [0.0, 0.0, 1.0]},
        ],
    )
    assert line["kind"] == "line" and line["margin_m"] is None

    air = evaluate_support([0.0, 0.0, 1.0], [])
    assert air["kind"] == "airborne" and air["margin_m"] is None


def test_xcom_single_pose_and_velocity():
    sup = evaluate_support([0.0, 0.0, 1.0], _quad_contacts())
    single = extrapolate([{"frame": 1, "seconds": 0.0, "com_world": [0.0, 0.0, 1.0], "support": sup}])
    assert single[0]["xcom"] is None and single[0]["status"] == "single_pose"

    rows = []
    for i in range(5):
        t = i / 24.0
        com = [0.0, -0.5 * t, 1.0]
        rows.append({"frame": i + 1, "seconds": t, "com_world": com, "support": evaluate_support(com, _quad_contacts())})
    out = extrapolate(rows)
    assert out[2]["status"] == "estimated" and out[2]["xcom"] is not None
    assert out[2]["xcom"][1] < rows[2]["com_world"][1]  # velocity extrapolated along -Y


def test_mass_invariance_and_payload_shift():
    base = segment_com(_sample_endpoints(), body_mass_kg=50.0)
    shifted = segment_com(_sample_endpoints(shift=(1.5, -2.0, 0.3)), body_mass_kg=50.0)
    assert np.allclose(np.array(shifted["com_world"]) - np.array(base["com_world"]), [1.5, -2.0, 0.3], atol=1e-9)

    mirrored = segment_com(_sample_endpoints(mirror_x=True), body_mass_kg=50.0)
    assert abs(mirrored["com_world"][0] + base["com_world"][0]) < 1e-9
    assert abs(mirrored["com_world"][1] - base["com_world"][1]) < 1e-9
    assert abs(mirrored["com_world"][2] - base["com_world"][2]) < 1e-9

    loaded = segment_com(
        _sample_endpoints(),
        body_mass_kg=50.0,
        props=[{
            "object": "Box",
            "mass_kg": 10.0,
            "center_local_m": [0.0, 0.0, 0.0],
            "matrix_world": [
                [1.0, 0.0, 0.0, 1.0],
                [0.0, 1.0, 0.0, 0.0],
                [0.0, 0.0, 1.0, 1.0],
                [0.0, 0.0, 0.0, 1.0],
            ],
        }],
    )
    assert loaded["com_world"][0] > base["com_world"][0] + 0.1


def test_flight_and_spin():
    secs = np.linspace(0.0, 0.5, 13)
    res_real = ballistic(secs, [0.0, 0.0, 1.0], [0.0, -1.0, 1.0], hover=0.0)
    res_hover = ballistic(secs, [0.0, 0.0, 1.0], [0.0, -1.0, 1.0], hover=0.6)
    c_real = np.asarray(res_real["com_world"])
    c_hover = np.asarray(res_hover["com_world"])
    assert np.allclose(c_real[0], c_hover[0], atol=1e-9)
    assert np.allclose(c_real[-1], c_hover[-1], atol=1e-9)
    assert np.max(c_hover[:, 2]) >= np.max(c_real[:, 2]) - 1e-9
    assert c_hover[3, 2] > c_real[3, 2]  # hover lifts shoulders relative to ballistic arc

    quats = np.tile(np.array([1.0, 0.0, 0.0, 0.0]), (len(secs), 1))
    offs = root_offsets(c_real, c_real, quats, np.zeros_like(c_real))
    assert np.allclose(offs, 0.0, atol=1e-9)

    eps = [_sample_endpoints(arm_lift=0.05 * math.sin(math.pi * i / 12.0)) for i in range(13)]
    spin = fit_spin(secs, eps, axis_world=(1.0, 0.0, 0.0), turns=1.0)
    assert spin["status"] == "solved", f"unexpected spin status: {spin['status']} ({spin.get('reason')})"
    assert len(spin["quaternions_wxyz"]) == 13
    assert np.allclose(np.linalg.norm(spin["quaternions_wxyz"], axis=1), 1.0, atol=1e-6)
    mom = np.asarray(spin["momentum_world"], dtype=float)
    assert mom.shape == (3,) and np.isfinite(mom).all() and np.linalg.norm(mom) > 0.0


def test_api_validate_request():
    req = {
        "op": "balance",
        "schema": api.SCHEMA,
        "command": "inspect",
        "target": {"object": "Rig", "rig": "C94", "base": {"action": "Walk", "slot": "OBSlot"}},
        "frames": [1, 24],
        "intent": "check double stance",
        "surfaces": ["Ground"],
    }
    assert api.validate_request(req) == req

    bad = dict(req, command="refine")
    try:
        api.validate_request(bad)
    except Exception:
        pass
    else:
        raise AssertionError("refine without output must fail")


def test_calibration_sole_map_line_ending_invariance():
    import hashlib
    import json

    bal_dir = Path(__file__).resolve().parents[1] / "animation_curves_workflow_addon" / "balance"
    cal_raw = (bal_dir / "calibration.json").read_bytes()
    cal_lf = cal_raw.replace(b"\r\n", b"\n")
    cal_crlf = cal_lf.replace(b"\n", b"\r\n")
    expected_lf = hashlib.sha256(cal_lf).hexdigest()
    expected_crlf = hashlib.sha256(cal_crlf).hexdigest()
    sole_map = json.loads((bal_dir / "sole-map.json").read_text(encoding="utf-8"))
    assert sole_map["calibration_sha256"] == expected_lf, "sole-map must store canonical LF calibration sha256"
    for variant in (cal_raw, cal_lf, cal_crlf):
        v_lf = variant.replace(b"\r\n", b"\n")
        v_crlf = v_lf.replace(b"\n", b"\r\n")
        hashes = {hashlib.sha256(b).hexdigest() for b in (variant, v_lf, v_crlf)}
        assert sole_map["calibration_sha256"] in hashes
        assert expected_crlf in hashes


def test_landing_is_a_forecast():
    # A late change of direction after the sample must not leak into velocity.
    hull = [[-.10, -.05, 0.], [.10, -.05, 0.], [.10, .05, 0.], [-.10, .05, 0.]]
    rows = [dict(frame=i, seconds=i/24, feet="R" if i < 3 else "LR",
                 com_world=[x, 0., 1.], support=dict(kind="polygon", hull_world=hull, margin_m=.01))
            for i, x in enumerate((0., .04, .08, .01))]
    report = annotate_landing(rows)
    cue = rows[2]["landing_trend"]
    assert report["events"][0]["before"] == 2 and cue["new_foot"] == "L"
    assert abs(cue["margin_m"] + .02) < 1e-6 and cue["observed_margin_m"] == .01
    rows[3]["break_before"] = True
    assert not annotate_landing(rows)["events"]
    assert rows[2]["landing_trend"]["margin_m"] is None
    assert not annotate_landing(rows[:1])["estimated"]


if __name__ == "__main__":
    test_numpy_simplex_and_loads()
    test_support_kinds_and_margins()
    test_xcom_single_pose_and_velocity()
    test_mass_invariance_and_payload_shift()
    test_flight_and_spin()
    test_api_validate_request()
    test_calibration_sole_map_line_ending_invariance()
    test_landing_is_a_forecast()
    print("test_balance_core: OK")

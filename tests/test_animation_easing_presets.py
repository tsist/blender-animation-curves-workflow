"""Numerical and file-format regressions for the pure Python easing profiles."""

from copy import deepcopy
import importlib.util
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[1] / "animation_curves_workflow_addon/easing_presets.py"
SPEC = importlib.util.spec_from_file_location("easing_presets", MODULE)
easing = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(easing)


def point(x, y, left=None, right=None):
    return {
        "co": [x, y],
        "left": [x, y] if left is None else list(left),
        "right": [x, y] if right is None else list(right),
    }


class ProfileTests(unittest.TestCase):
    def test_builtins_have_exact_endpoints_and_basic_presets_use_only_two_knots(self):
        self.assertEqual(list(easing.BUILTINS), [
            "linear", "ease_in", "ease_out", "ease_in_out", "quick_stop", "anticipate",
            "overshoot", "anticipate_overshoot", "spring", "bounce",
        ])
        for preset in easing.BUILTINS:
            with self.subTest(preset=preset):
                shape = easing.profile(preset)
                self.assertEqual(easing.sample(shape, 0), 0)
                self.assertEqual(easing.sample(shape, 1), 1)
                self.assertTrue(math.isfinite(easing.sample(shape, 0.3)))
                if preset in tuple(easing.BUILTINS)[:5]:
                    self.assertEqual(len(shape["points"]), 2)

        self.assertLess(easing.sample(easing.profile("ease_in"), 0.25), 0.25)
        self.assertGreater(easing.sample(easing.profile("ease_out"), 0.25), 0.25)
        self.assertGreater(easing.sample(easing.profile("quick_stop"), 0.25), 0.5)

    def test_reverse_and_strength_are_pointwise_transforms(self):
        shape = easing.profile("anticipate_overshoot")
        before = deepcopy(shape)
        reverse = easing.profile(shape, {"reverse": True})
        half = easing.profile(shape, {"strength": 0.5})
        identity = easing.profile(shape, {"strength": 0})
        for time in (0, 0.07, 0.25, 0.5, 0.8, 0.94, 1):
            self.assertAlmostEqual(easing.sample(reverse, time), 1 - easing.sample(shape, 1 - time))
            self.assertAlmostEqual(easing.sample(half, time), (time + easing.sample(shape, time)) / 2)
            self.assertAlmostEqual(easing.sample(identity, time), time)
        self.assertEqual(len(identity["points"]), 2)
        self.assertEqual(shape, before)

    def test_adjustable_effects_keep_exact_peak_and_contact_knots(self):
        amplitude = 0.3
        anticipation = easing.profile("anticipate", {"duration": 0.4, "amplitude": amplitude})
        overshoot = easing.profile("overshoot", {"duration": 0.4, "amplitude": amplitude})
        self.assertAlmostEqual(easing.sample(anticipation, 0.22), -amplitude)
        self.assertEqual(easing.sample(anticipation, 0.4), 0)
        self.assertEqual(easing.sample(overshoot, 0.6), 1)
        self.assertAlmostEqual(easing.sample(overshoot, 0.78), 1 + amplitude)

        spring = easing.profile("spring", {"amplitude": amplitude, "duration": 0.25, "count": 4})
        spring_knots = spring["points"][2:-1]
        self.assertEqual(len(spring_knots), 4)
        for index, knot in enumerate(spring_knots):
            time, value = knot["co"]
            self.assertAlmostEqual(time, 0.75 + 0.25 * (index + 0.5) / 4)
            self.assertAlmostEqual(value - 1, (-1) ** index * amplitude * 0.55 ** index)
            self.assertEqual(easing.sample(spring, time), value)

        bounce = easing.profile("bounce", {"amplitude": amplitude, "duration": 0.08, "count": 3})
        contacts = bounce["points"][1::2]
        self.assertEqual(len(contacts), 4)
        self.assertAlmostEqual(contacts[0]["co"][0], 0.92)
        for contact in contacts:
            self.assertEqual(easing.sample(bounce, contact["co"][0]), 1)
        for contact in contacts[1:-1]:
            self.assertLess(contact["left"][1], 1)
            self.assertLess(contact["right"][1], 1)
        for apex in bounce["points"][2:-1:2]:
            time, value = apex["co"]
            self.assertLess(value, 1)
            self.assertLess(value, easing.sample(bounce, time - 1e-4))
            self.assertLess(value, easing.sample(bounce, time + 1e-4))

    def test_controls_validate_bounds_without_changing_input(self):
        options = {"count": 32, "duration": 1, "start": 1, "end": 1}
        shape = easing.profile("bounce", options)
        self.assertEqual(len(shape["points"]), 66)
        self.assertEqual(options, {"count": 32, "duration": 1, "start": 1, "end": 1})
        self.assertEqual(len(easing.profile("spring", {"count": 0})["points"]), 2)
        self.assertEqual(len(easing.profile("anticipate", {"duration": 0})["points"]), 2)
        self.assertEqual(len(easing.profile("overshoot", {"amplitude": 0})["points"]), 2)
        for options in ({"strength": -1}, {"amplitude": math.nan}, {"duration": 1.1},
                        {"count": 1.5}, {"count": 33}, {"reverse": "false"},
                        {"start": True}, {"end": -0.1}, {"other": None}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                easing.profile("spring", options)

    def test_bezier_inverts_x_even_when_the_tangent_nearly_stalls(self):
        shape = {"points": [point(0, 0, right=(1, 1 / 3)), point(1, 1, left=(0, 2 / 3))]}
        time = 0.50000001
        expected = 0.5 + math.cbrt((time - 0.5) / 4)
        self.assertAlmostEqual(easing.sample(shape, time), expected, delta=1e-8)

        time = 0.125
        x_is_cubic = {"points": [point(0, 0, right=(0, 1 / 3)), point(1, 1, left=(0, 2 / 3))]}
        self.assertAlmostEqual(easing.sample(x_is_cubic, time), math.cbrt(time))

        fold = {"points": [point(0, 0, right=(1.2, 0.4)), point(1, 1, left=(-0.2, 0.8))]}
        with self.assertRaisesRegex(ValueError, "时间倒退"):
            easing.sample(fold, 0.5)
        for time in (-0.01, 1.01, math.inf):
            with self.assertRaises(ValueError):
                easing.sample(shape, time)

    def test_multisegment_capture_preserves_descending_values_and_subframes(self):
        points = [
            point(5, 40, right=(5.015625, 38)),
            point(5.03125, 32, left=(5.0234375, 36), right=(5.0625, 24)),
            point(5.125, 8, left=(5.09375, 16)),
        ]
        before = deepcopy(points)
        shape = easing.capture(points)
        self.assertEqual(shape["points"][1]["co"], [0.25, 0.25])
        self.assertEqual(shape["points"][1]["left"], [0.1875, 0.125])
        self.assertEqual(shape["points"][1]["right"], [0.5, 0.5])
        self.assertEqual(points, before)

        peak_time = shape["points"][1]["co"][0]
        self.assertEqual(8 + (20 - 8) * peak_time, 11)
        self.assertEqual(20 + (44 - 20) * peak_time, 26)

    def test_return_capture_uses_curve_excursion_not_handle_height(self):
        points = [point(2, 10, right=(3, 14)), point(6, 10, left=(5, 14))]
        shape = easing.capture(points)
        self.assertEqual(shape["value_mode"], "return")
        self.assertEqual(shape["source_amplitude"], 3)
        self.assertEqual(easing.sample(shape, 0), 0)
        self.assertEqual(easing.sample(shape, 0.5), 1)
        self.assertEqual(easing.sample(shape, 1), 0)
        reversed_shape = easing.profile(shape, {"reverse": True})
        self.assertEqual(reversed_shape["source_amplitude"], 3)
        self.assertAlmostEqual(easing.sample(reversed_shape, 0.3), easing.sample(shape, 0.7))
        muted = easing.profile(shape, {"strength": 0})
        self.assertEqual(easing.sample(muted, 0.5), 0)
        stationary = easing.capture([point(2, 10), point(6, 10)])
        self.assertNotIn("source_amplitude", stationary)
        self.assertEqual(easing.sample(stationary, 0.5), 0)

    def test_capture_rejects_duplicate_and_unordered_times(self):
        for frames in ((0, 0), (1, 0), (0, 0.5, 0.5, 1)):
            with self.subTest(frames=frames), self.assertRaises(ValueError):
                easing.capture([point(time, index) for index, time in enumerate(frames)])


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.current = {"version": 1, "presets": {
            "回稳": {"category": "回弹", "shape": easing.profile("spring")},
        }}
        self.incoming = {"version": 1, "presets": {
            "回稳": {"category": "自定义", "shape": easing.capture([
                point(2, 10, right=(3, 14)), point(6, 10, left=(5, 14)),
            ])},
        }}

    def test_library_persists_unicode_and_return_amplitude(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "曲线预设.json"
            self.assertEqual(easing.library_load(path), {"version": 1, "presets": {}})
            easing.library_save(path, self.incoming)
            self.assertIn("回稳", path.read_text(encoding="utf-8"))
            self.assertEqual(easing.library_load(path), self.incoming)

    def test_library_merge_protects_different_entries_and_copies_the_input(self):
        before = deepcopy(self.current)
        self.assertEqual(easing.library_merge(self.current, self.current), self.current)
        with self.assertRaisesRegex(ValueError, "已存在"):
            easing.library_merge(self.current, self.incoming)
        restored = easing.library_merge(self.current, self.incoming, replace=True)
        self.assertEqual(restored, self.incoming)
        self.assertEqual(self.current, before)
        restored["presets"]["回稳"]["shape"]["points"][0]["co"][1] = 99
        self.assertEqual(self.incoming["presets"]["回稳"]["shape"]["points"][0]["co"][1], 0)

    def test_library_validation_and_failed_replace_keep_original_bytes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "presets.json"
            easing.library_save(path, self.current)
            before = path.read_bytes()
            with self.assertRaises(ValueError):
                easing.library_save(path, {"version": 2, "presets": {}})
            with patch.object(easing.os, "replace", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    easing.library_save(path, self.incoming)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.iterdir()), [path])
            path.write_text('{"version":1,"presets":{},"presets":{}}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "重复字段"):
                easing.library_load(path)


if __name__ == "__main__":
    unittest.main()

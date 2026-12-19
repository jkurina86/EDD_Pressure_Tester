"""Offline tests for the requested motion and pressure, independent of devices."""

from dataclasses import FrozenInstanceError
import math
import unittest

from dut import BENCH_LIMIT_BAR, PSI_PER_BAR
from prawler_profile import PSI_PER_METER, Profile, timer_counts


class ProfileTests(unittest.TestCase):
    def test_bench_limit(self):
        self.assertEqual(BENCH_LIMIT_BAR, 28.5)
        depth = BENCH_LIMIT_BAR * PSI_PER_BAR / PSI_PER_METER
        self.assertEqual(Profile(0, depth, 1, 1).maximum, depth)
        with self.assertRaisesRegex(ValueError, r"28\.5 bar"):
            Profile(0, math.nextafter(depth, math.inf), 1, 1)

    def test_configured_limit_can_only_lower_bench_ceiling(self):
        self.assertEqual(Profile(0, 10, 1, 1, limit_bar=5).limit_bar, 5)
        with self.assertRaisesRegex(ValueError, "5 bar"):
            Profile(0, 60, 1, 1, limit_bar=5)
        for limit in (0, -1, math.nan, math.inf, BENCH_LIMIT_BAR + 1):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                Profile(0, 10, 1, 1, limit_bar=limit)

    def test_legacy_defaults_at_requested_speed(self):
        profile = Profile("0", "130", "0.40", "0.40")
        self.assertEqual(profile.iterations, 1)
        self.assertEqual(profile.duration, 650)
        self.assertAlmostEqual(profile.target_at(325), 187.2)
        self.assertEqual(profile.target_at(650), 0)
        with self.assertRaises(FrozenInstanceError):
            profile.maximum = 100

    def test_iteration_count_and_boundaries(self):
        profile = Profile(5, 15, 2, .5, iterations=" 03 ")
        self.assertEqual(profile.iterations, 3)
        self.assertEqual(profile.duration, 25)
        for elapsed, expected in [(-1, (1, 0)), (24.75, (1, 24.75)), (25, (2, 0)),
                                  (50.25, (3, .25)), (75, (3, 25)), (100, (3, 25))]:
            with self.subTest(elapsed=elapsed):
                self.assertEqual(profile.iteration_at(elapsed), expected)

    def test_continuous_cycles_preserve_boundary_and_overrun(self):
        profile = Profile(0, .1, 2, 2, iterations=None)
        self.assertEqual(profile.iteration_at(.3), (4, 0))
        iteration, elapsed = profile.iteration_at(1000.025)
        self.assertEqual(iteration, 10001)
        self.assertAlmostEqual(elapsed, .025)

    def test_invalid_iterations(self):
        for value in ("", " ", "0", "-1", "1.0", "1e1", "1_2", "abc",
                      0, -1, True, False, 1.5, math.inf, math.nan):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Iterations"):
                Profile(0, 10, 1, 1, iterations=value)

    def test_nonzero_minimum_asymmetric_rates_and_endpoints(self):
        profile = Profile(5, 15, 2, 0.5)
        self.assertEqual((profile.fall_seconds, profile.rise_seconds), (5, 20))
        samples = [
            (-3, 5, "Falling"), (0, 5, "Falling"), (1.25, 7.5, "Falling"),
            (5, 15, "Rising"), (6, 14.5, "Rising"), (24, 5.5, "Rising"),
            (25, 5, "Complete"), (150, 5, "Complete"),
        ]
        for elapsed, depth, phase in samples:
            with self.subTest(elapsed=elapsed):
                self.assertEqual(profile.phase_at(elapsed), phase)
                self.assertEqual(profile.depth_at(elapsed), depth)
                self.assertAlmostEqual(profile.target_at(elapsed), 1.44 * depth)

    def test_invalid_fields(self):
        for index in range(4):
            for invalid in ("", None, "x", math.inf, -math.inf, math.nan):
                args = [0, 10, 1, 1]
                args[index] = invalid
                with self.subTest(args=args), self.assertRaises(ValueError):
                    Profile(*args)
        for args in [(-1, 10, 1, 1), (2, 2, 1, 1), (2, 1, 1, 1),
                     (0, 10, 0, 1), (0, 10, 1, -1)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                Profile(*args)

    def test_unrepresentable_pressure_or_times(self):
        for args in [(0, 1.5e308, 10, 10), (0, 10, 1e-308, 1),
                     (0, 1, 1e-308, 1e-308), (0, 1, 1, 1e25),
                     (0, 1e-300, 1e100, 1)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                Profile(*args)

    def test_invalid_elapsed_time(self):
        profile = Profile(0, 10, 1, 1)
        for method in (profile.depth_at, profile.phase_at, profile.target_at, profile.iteration_at):
            with self.subTest(method=method), self.assertRaises(ValueError):
                method(math.nan)


class CalibrationTests(unittest.TestCase):
    def test_baseline_and_correction(self):
        self.assertEqual(timer_counts(187.2), 54115)
        self.assertEqual(timer_counts(187.2, -10), 54105)
        self.assertEqual(timer_counts(187.2, 1500), 55615)
        self.assertEqual(timer_counts(187.2, 1501), 54115)
        self.assertEqual(timer_counts(187.2, -1501), 54115)

    def test_zero_override_and_timer_saturation(self):
        self.assertEqual(timer_counts(0, -1500), 65535)
        self.assertEqual(timer_counts(0.288), 65535)
        self.assertEqual(timer_counts(1100), 0)

    def test_invalid_inputs(self):
        for args in [(-1, 0), (math.nan, 0), (1, math.inf), (1e308, 0)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                timer_counts(*args)


if __name__ == "__main__":
    unittest.main()

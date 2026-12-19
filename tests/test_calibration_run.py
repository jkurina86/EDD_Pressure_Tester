"""Offline calibration tests using monotonic timestamps and synthetic readings."""

import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from calibration_profile import CalibrationPlan, Station
from calibration_run import CalibrationRun
from dut import DUT, PSI_PER_BAR
from monitor import U3, Update
from readings import Reading


class CalibrationRunTests(unittest.TestCase):
    def setUp(self):
        self.plan = CalibrationPlan((Station(10, 1), Station(20, 1)), 200)
        self.run = CalibrationRun(self.plan)
        self.starts = (10.0, 15.0)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "calibration.csv"

    def add(self, device, at, value, *, cutoff=None):
        reading = Reading(value, "test") if value is not None else None
        update = Update(device, reading, at=at)
        self.run.accept(update, self.starts, cutoff=cutoff)

    def export(self, complete=True):
        self.run.export_csv(self.path, complete=complete)
        with self.path.open(encoding="utf-8", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_only_valid_pressure_polls_during_holds(self):
        self.run.accept(Update(DUT, Reading(1, "test"), at=10), ())
        for at in (9.999, 11, 14.99, 16, 16.5, float("nan")):
            self.add("PAROS", at, 20)
        self.add(U3, 10, 25)
        self.add("PAROS", 10, None)
        self.add("PAROS", 10, float("nan"))
        self.add(DUT, 10, float("inf"))
        self.assertFalse(self.run.has_data)
        self.add("PAROS", 10, 0)
        self.add(DUT, 10.0001, 0)
        self.add(DUT, 15.999, 1)
        self.assertEqual(self.run.counts, (1, 0))
        self.assertEqual(self.run.station_means, (0, None))
        self.assertIsNone(self.run.offset_bar)
        self.assertEqual(len(self.export()), 2)

    def test_first_valid_per_interval_and_late_replies(self):
        self.add("PAROS", 10.00125, 14.6978524)
        self.add("PAROS", 10.1, 99)
        self.add(DUT, 10.2, 1.1)  # Exact interval boundary.
        self.add("PAROS", 10.31, 15.2)
        self.add(DUT, 10.35, 9)
        self.add(DUT, 10.16, 1.01234567)  # Late reply for the first interval.
        self.add("PAROS", 10.18, 98)
        self.assertEqual(self.run.counts, (2, 0))
        self.assertEqual(self.run.pair_count, 2)
        first, second = self.export()
        self.assertEqual(first["PAROS hold time (ms)"], "1.25")
        self.assertEqual(float(first["DUT hold time (ms)"]), 160)
        self.assertEqual(float(first["PAROS (psi)"]), 14.6978524)
        self.assertEqual(float(first["Raw DUT (psi)"]), 1.01234567 * PSI_PER_BAR)
        self.assertEqual(float(second["DUT hold time (ms)"]), 200)
        self.assertEqual(float(second["Raw DUT (psi)"]), 1.1 * PSI_PER_BAR)

    def test_repeated_target_and_partial_interval_keep_plan_metadata(self):
        plan = CalibrationPlan((Station(10, 0.45), Station(10, 1.25)), 200)
        self.run = CalibrationRun(plan, dut_name='DUT, "A"')
        self.starts = (10, 10.45)
        for at in (10.449, 10.45):
            self.add("PAROS", at, 15)
            self.add(DUT, at, 1)
        self.assertEqual(self.run.counts, (1, 1))
        self.assertAlmostEqual(self.run.offset_bar, 15 / PSI_PER_BAR - 1)
        rows = self.export()
        self.assertEqual([row["DUT name"] for row in rows], ['DUT, "A"'] * 2)
        self.assertEqual([row["Requested hold (s)"] for row in rows], ["0.45", "1.25"])
        self.assertEqual([row["Requested interval (ms)"] for row in rows], ["200", "200"])
        self.assertEqual([row["Interval No."] for row in rows], ["3", "1"])

    def test_very_long_hold_uses_only_sampled_intervals(self):
        self.run = CalibrationRun(CalibrationPlan((Station(0, 1e305),), 1))
        self.starts = (10,)
        self.add(DUT, 10, 0)
        self.add("PAROS", 10, 0)
        self.assertEqual(self.run.offset_bar, 0)
        self.assertEqual(float(self.export()[0]["Corrected DUT (psi)"]), 0)

    def test_unpaired_polls_do_not_bridge_intervals_or_stations(self):
        self.add(DUT, 15, 2)
        self.add("PAROS", 10.999, 14)
        self.add(DUT, 10.2, 1)
        self.add("PAROS", 10.199, 16)
        self.assertEqual(self.run.pair_count, 0)
        self.assertTrue(self.run.has_data)
        rows = self.export()
        self.assertEqual([row["Measurement No."] for row in rows], ["1", "2", "3", "4"])
        self.assertEqual([row["Interval No."] for row in rows], ["1", "2", "5", "1"])
        self.assertEqual([row["Station"] for row in rows], ["1", "1", "1", "2"])
        self.assertEqual([float(row["Target (m)"]) for row in rows], [10, 10, 10, 20])
        self.assertEqual(rows[0]["DUT hold time (ms)"], "")
        self.assertEqual(rows[0]["Raw DUT (psi)"], "")
        self.assertEqual(rows[1]["PAROS hold time (ms)"], "")
        self.assertEqual(rows[1]["PAROS (psi)"], "")
        for row in rows:
            self.assertEqual(row["PAROS - raw DUT (psi)"], "")
            self.assertEqual(row["Proposed DUT offset (psi)"], "")

    def test_equal_weight_per_station_and_signed_correction(self):
        for at, paros_bar, dut_bar in ((10, 1, 1), (10.2, 1, 1.2), (15, 2, 2.3)):
            self.add("PAROS", at, paros_bar * PSI_PER_BAR)
            self.add(DUT, at, dut_bar)
        self.assertEqual(self.run.counts, (2, 1))
        self.assertAlmostEqual(self.run.station_means[0], -0.1)
        self.assertAlmostEqual(self.run.station_means[1], -0.3)
        self.assertAlmostEqual(self.run.offset_bar, -0.2)
        rows = self.export()
        self.assertEqual(rows, self.export())
        last = rows[-1]
        self.assertAlmostEqual(float(last["PAROS - raw DUT (psi)"]), -0.3 * PSI_PER_BAR)
        self.assertAlmostEqual(float(last["Proposed DUT offset (psi)"]), -0.2 * PSI_PER_BAR)
        self.assertAlmostEqual(float(last["Corrected DUT (psi)"]), 2.1 * PSI_PER_BAR)
        self.assertAlmostEqual(float(last["PAROS - corrected DUT (psi)"]), -0.1 * PSI_PER_BAR)
        self.assertEqual(last["Run complete"], "True")
        self.assertFalse(CalibrationRun(self.plan).has_data)

    def test_abort_excludes_vent_and_withholds_correction_even_with_pairs(self):
        for at in (10, 15, 15.4, 15.6):
            self.add(DUT, at, 1, cutoff=15.4)
            self.add("PAROS", at, 15, cutoff=15.4)
        self.assertEqual(self.run.counts, (1, 1))
        rows = self.export(complete=False)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["Run complete"], "False")
            self.assertAlmostEqual(float(row["PAROS - raw DUT (psi)"]), 15 - PSI_PER_BAR)
            self.assertEqual(row["Proposed DUT offset (psi)"], "")
            self.assertEqual(row["Corrected DUT (psi)"], "")
            self.assertEqual(row["PAROS - corrected DUT (psi)"], "")

    def test_empty_or_failed_export_preserves_existing_file(self):
        self.path.write_text("previous export")
        with self.assertRaises(ValueError):
            self.export()
        self.add(DUT, 10, 0)
        with patch.object(Path, "replace", side_effect=OSError("Locked")):
            with self.assertRaisesRegex(OSError, "Locked"):
                self.export()
        self.assertEqual(self.path.read_text(), "previous export")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()

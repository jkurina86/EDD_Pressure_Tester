"""Offline tests for Prawler feedback correction and per-run sensor traces."""

import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from devices import Reading
from dut import DUT, PSI_PER_BAR
from monitor import U3, Update
from prawler_profile import timer_counts
from prawler_run import PressureCommand, Recording


class PressureCommandTests(unittest.TestCase):
    def test_correction_uses_previous_target_and_new_measurement(self):
        command = PressureCommand()
        self.assertEqual(command.update(100, 0), timer_counts(100))
        # Two psi below the preceding target increases duty by ten counts.
        self.assertEqual(command.update(110, 98), timer_counts(110) - 10)
        self.assertEqual(command.previous_error, 2)
        self.assertEqual(command.previous_target, 110)
        # Three psi above the next target reverses the correction.
        self.assertEqual(command.update(100, 113), timer_counts(100) + 5)
        self.assertEqual(command.offset, 5)
        self.assertEqual(command.previous_error, -3)

    def test_inside_one_psi_only_positive_previous_error_reduces_offset(self):
        command = PressureCommand(previous_target=100)
        command.update(100, 96)
        self.assertEqual(command.offset, -20)
        command.update(100, 99)
        self.assertEqual(command.offset, -5)
        command.update(100, 104)
        self.assertEqual(command.offset, 15)
        command.update(100, 101)
        self.assertEqual(command.offset, 15)

    def test_offset_resets_beyond_either_limit(self):
        for sign in (-1, 1):
            with self.subTest(sign=sign):
                command = PressureCommand(previous_target=100, offset=1490 * sign)
                command.update(100, 100 + 2 * sign)
                self.assertEqual(command.offset, 1500 * sign)
                self.assertEqual(command.update(100, 100 + 2 * sign), timer_counts(100))
                self.assertEqual(command.offset, 0)

    def test_zero_target_forces_minimum_duty_despite_correction(self):
        command = PressureCommand(previous_target=100)
        self.assertEqual(command.update(0, 0), 65535)
        self.assertEqual(command.counts, 65535)
        self.assertEqual(command.offset, -500)


class RecordingTests(unittest.TestCase):
    def test_independent_sensor_times_and_gaps(self):
        record = Recording(100)
        record.accept(Update("PAROS", Reading(10, "test"), at=100))
        record.accept(Update(DUT, Reading(0.1, "test"), at=101))
        record.accept(Update("PAROS", None, "timeout", at=103))
        record.accept(Update("PAROS", Reading(11, "test"), at=105))
        self.assertEqual(list(record.samples["PAROS"]), [(100, 10), (103, None), (105, 11)])
        self.assertEqual(list(record.samples[DUT]), [(101, 0.1)])

    def test_only_pressure_samples_within_run_boundaries(self):
        record = Recording(100)
        record.accept(Update("PAROS", Reading(21, "test"), at=99))
        record.accept(Update(U3, Reading(25, "test"), at=102))
        record.finished = 106
        record.accept(Update(DUT, Reading(1, "test"), at=107))
        self.assertFalse(any(record.samples.values()))
        record.accept(Update(DUT, Reading(0, "test"), at=106))
        self.assertEqual(list(record.samples[DUT]), [(106, 0)])

    def test_truncation_is_per_sensor_and_per_run(self):
        record = Recording(0)
        trace = record.samples["PAROS"]
        for timestamp in range(trace.maxlen):
            record.accept(Update("PAROS", Reading(10, "test"), at=timestamp))
        self.assertFalse(record.truncated)
        record.accept(Update("PAROS", Reading(11, "test"), at=trace.maxlen))
        self.assertEqual(record.truncated, {"PAROS"})
        self.assertEqual(trace[0], (1, 10))
        self.assertEqual(trace[-1], (trace.maxlen, 11))
        next_run = Recording(10000)
        self.assertFalse(next_run.truncated)
        self.assertFalse(any(next_run.samples.values()))


class ExportTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "run.csv"
        self.record = Recording(0)
        self.addCleanup(self.record.close)

    def add(self, name, at, value):
        reading = Reading(value, "test") if value is not None else None
        self.record.accept(Update(name, reading, at=at))

    def export(self, unit):
        self.record.finished = 10000
        self.record.export_csv(self.path, unit)
        with self.path.open(encoding="utf-8", newline="") as stream:
            rows = csv.reader(stream)
            self.assertEqual(next(rows), ["Measurement No.", "PAROS Pressure", "DUT Pressure"])
            return [(int(n), float(p) if p else None, float(d) if d else None) for n, p, d in rows]

    def test_matching_non_reuse_gaps_and_unmatched_tails(self):
        self.add(DUT, .1, .5)
        self.add("PAROS", 1, 0)
        self.add(DUT, 1.25, 1)
        self.add("PAROS", 1.5, PSI_PER_BAR * 2)
        self.add(DUT, 1.8, 3)
        self.add("PAROS", 2, None)
        self.add("PAROS", 3, PSI_PER_BAR)
        self.add(DUT, 3.01, None)
        self.assertEqual(self.export("bar"), [
            (1, None, .5), (2, 0, 1), (3, 2, None), (4, None, 3), (5, 1, None)])

    def test_repeated_exports_keep_native_precision(self):
        self.add("PAROS", .18, 14.6978524)
        self.add(DUT, 0, .12345678)
        for unit, per_bar in (("psi", PSI_PER_BAR), ("bar", 1), ("kPa", 100), ("MPa", .1)):
            with self.subTest(unit=unit):
                [(n, p, d)] = self.export(unit)
                self.assertEqual(n, 1)
                self.assertAlmostEqual(p, 14.6978524 / PSI_PER_BAR * per_bar, places=11)
                self.assertAlmostEqual(d, .12345678 * per_bar, places=11)
        self.assertEqual(self.record.samples[DUT][0], (0, .12345678))

    def test_active_or_empty_recording_cannot_overwrite_file(self):
        self.path.write_text("old")
        self.add("PAROS", 1, None)
        self.assertFalse(self.record.has_data)
        with self.assertRaises(ValueError):
            self.record.export_csv(self.path, "psi")
        self.add(DUT, 2, 0)
        self.assertTrue(self.record.has_data)
        with self.assertRaises(ValueError):
            self.record.export_csv(self.path, "psi")
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(self.export("psi"), [(1, None, 0)])

    def test_full_history_export_survives_chart_rollover(self):
        length = self.record.samples[DUT].maxlen + 1800
        for i in range(length):
            self.add("PAROS", i, i)
            self.add(DUT, i + .03, i / 1000)
        self.assertEqual(self.record.truncated, {DUT, "PAROS"})
        self.assertEqual(len(self.record.samples[DUT]), length - 1800)
        for _ in range(2):
            rows = self.export("psi")
            self.assertEqual(len(rows), length)
            for i, (n, p, d) in enumerate(rows):
                self.assertEqual((n, p), (i + 1, i))
                self.assertAlmostEqual(d, i / 1000 * PSI_PER_BAR)

    @patch("prawler_run.TemporaryFile", side_effect=OSError("Disk full"))
    def test_archive_error_leaves_chart_and_existing_export_usable(self, _):
        self.path.write_text("previous export")
        length = self.record.samples["PAROS"].maxlen + 600
        for i in range(length):
            self.add("PAROS", i, i)
        self.assertEqual(self.record.samples["PAROS"][-1][1], length - 1)
        with self.assertRaisesRegex(OSError, "Disk full"):
            self.export("psi")
        self.assertIn("Disk full", self.record.archive_error)
        self.assertEqual(self.path.read_text(), "previous export")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()

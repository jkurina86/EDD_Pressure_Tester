"""DUT corrections apply to views and exports only. No device workers are started."""

from collections import deque
import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from devices.keller_dline import KELLER
from dut import DUT, PSI_PER_BAR
from monitor import Status, Update
from prawler import PrawlerTab
from prawler_run import Recording
from pump_control import PumpState, Reference
from readings import Reading
from widgets import axis


class RecordedOffsetTests(unittest.TestCase):
    def test_export_corrects_archived_and_unmatched_samples_once(self):
        run = Recording(0, dut_offset_bar=-0.12345678)
        self.addCleanup(run.close)
        run.samples[DUT] = deque(maxlen=1)
        run.accept(Update(DUT, Reading(0, "test"), at=1))
        run.accept(Update("PAROS", Reading(PSI_PER_BAR, "test"), at=2))
        run.accept(Update(DUT, Reading(1, "test"), at=3))
        run.finished = 4
        with TemporaryDirectory() as folder:
            path = Path(folder, "run.csv")
            for unit, factor in (("psi", PSI_PER_BAR), ("MPa", 0.1)):
                run.export_csv(path, unit)
                with path.open(encoding="utf-8", newline="") as stream:
                    _, first, second, third = csv.reader(stream)
                self.assertAlmostEqual(float(first[2]), -0.12345678 * factor, places=11)
                self.assertAlmostEqual(float(second[1]), factor)
                self.assertEqual(second[2], "")
                self.assertAlmostEqual(float(third[2]), 0.87654322 * factor, places=11)
        self.assertEqual(list(run.samples[DUT]), [(3, 1)])


class PrawlerOffsetTests(unittest.TestCase):
    def setUp(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            if "display" in str(exc).lower():
                self.skipTest(str(exc))
            raise
        root.withdraw()
        self.addCleanup(root.destroy)
        self.addCleanup(root.update_idletasks)
        self.controller = Mock(state=PumpState())
        self.controller.review.return_value = Reference(14.69, 0.4129, KELLER)
        self.statuses = {"PAROS": Status(), DUT: Status()}
        self.tab = PrawlerTab(root, self.statuses, Mock(), self.controller, dut=KELLER)

    def sample(self, device, value):
        update = Update(device, Reading(value, "test") if value is not None else None)
        self.statuses[device].accept(update)
        self.tab.accept(update)

    def test_live_correction_precedes_units_and_preserves_raw_trip(self):
        self.sample("PAROS", PSI_PER_BAR)
        self.sample(DUT, None)
        self.sample(DUT, KELLER.trip_bar)
        self.tab.set_dut_offset(-0.5)
        with patch.object(tk.Canvas, "winfo_width", return_value=500), \
                patch.object(tk.Canvas, "winfo_height", return_value=180), \
                patch("widgets.axis", wraps=axis) as scale:
            self.tab.unit.set("kPa")
            self.assertEqual([call.args[0] for call in scale.call_args_list], [[100], [2750]])
        paros, dut = self.tab.charts
        self.assertEqual(paros.readout["text"], "100.00 kPa")
        self.assertEqual(dut.readout["text"], "2750.00 kPa")
        self.assertIn("DUT offset -50.00 kPa", dut.caption["text"])
        self.assertIn("Raw 2800.00 kPa", dut.caption["text"])
        self.assertEqual(dut.badge["text"], "Trip threshold")
        self.assertEqual(self.statuses[DUT].history[-1][1], KELLER.trip_bar)
        self.tab.set_dut_offset(None)
        self.assertEqual(dut.readout["text"], "2800.00 kPa")
        self.assertNotIn("offset", dut.caption["text"])
        self.sample(DUT, None)
        self.tab.set_dut_offset(0.0)
        self.assertEqual(dut.readout["text"], "— kPa")
        self.assertIn("Corrected", dut.caption["text"])

    @patch("prawler.messagebox.askyesno", return_value=True)
    def test_run_keeps_starting_correction_after_recalibration(self, ask):
        changes = []
        self.tab.on_activity = lambda: changes.append(self.tab._active())
        self.tab.set_dut_offset(0.125)
        self.tab.unit.set("bar")
        self.controller.state = PumpState("Checking")
        self.tab._request_pump()
        self.assertIn("Raw DUT · KELLER 0.4129 bar", ask.call_args.args[1])
        self.controller.request.assert_called_once_with(
            self.tab.profile, reviewed=self.controller.review.return_value)
        self.sample("PAROS", PSI_PER_BAR)
        self.sample(DUT, 1)
        self.controller.state = PumpState("Complete")
        self.tab.tick(time.monotonic())
        self.assertEqual(changes, [True, False])
        self.tab.set_dut_offset(-0.25)
        self.assertEqual(self.tab.dut_chart.readout["text"], "1.1250 bar")
        self.tab.live.invoke()
        self.tab.unit.set("kPa")
        self.assertEqual(self.tab.dut_chart.readout["text"], "75.00 kPa")
        with TemporaryDirectory() as folder:
            path = Path(folder, "run.csv")
            with patch("prawler.filedialog.asksaveasfilename", return_value=str(path)) as save:
                self.tab._export()
                self.assertIn("DUT offset +12.50 kPa", save.call_args.kwargs["title"])
            with path.open(encoding="utf-8", newline="") as stream:
                header, row = csv.reader(stream)
            self.assertEqual(header, ["Measurement No.", "PAROS Pressure", "DUT Pressure"])
            self.assertEqual(list(map(float, row)), [1, 100, 112.5])
        self.assertEqual(self.tab.recording.samples[DUT][-1][1], 1)

    @patch("prawler.filedialog.asksaveasfilename")
    @patch("prawler.messagebox.askyesno")
    def test_external_activity_blocks_run_and_export(self, ask, save):
        self.tab.recording = Recording(0)
        self.sample(DUT, 1)
        self.tab.recording.finished = time.monotonic()
        self.tab.set_external_busy(True)
        self.assertEqual(self.tab.physical_start["state"], "disabled")
        self.assertEqual(self.tab.export["state"], "disabled")
        self.tab._request_pump()
        self.tab._export()
        self.controller.review.assert_not_called()
        ask.assert_not_called()
        save.assert_not_called()
        self.tab.set_external_busy(False)
        self.assertEqual(self.tab.physical_start["state"], "normal")
        self.assertEqual(self.tab.export["state"], "normal")

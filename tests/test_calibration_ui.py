"""Exercise Tk and the calibration workflow without starting a device session."""

import csv
from dataclasses import replace
import os
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
import time
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from calibration import parse_plan
from devices.keller_dline import KELLER
from dut import DUT, PSI_PER_BAR
from dut_offset import OffsetStore
from main import Dashboard
from monitor import U3, Update
from pump_control import PumpState, Reference
from readings import Reading
from tests import test_pump_control


class InputTests(unittest.TestCase):
    def test_full_table_accepts_decimals_and_any_order(self):
        rows = [(str(index / 2), "1.25") for index in reversed(range(10))]
        plan = parse_plan(rows, " 250 ")
        self.assertEqual(plan.interval_ms, 250)
        self.assertEqual(len(plan.stations), 10)
        self.assertEqual(plan.stations[0].meters, 4.5)
        self.assertEqual(plan.stations[-1].meters, 0)

    def test_empty_partial_gaps_and_invalid_interval(self):
        for rows in ([], [("", "")], [("2", "")], [("", "2")], [("", ""), ("1", "1")],
                     [("-1", "1")], [("1", "nan")], [("1", "0")]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                parse_plan(rows, "500")
        for ms in ("", "0", "-1", "0.1", "2e2"):
            with self.subTest(ms=ms), self.assertRaises(ValueError):
                parse_plan([("0", "2")], ms)

    def test_saved_values_are_specific_to_dut_setup(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder):
            store = OffsetStore(KELLER)
            store.save(-0.125)
            self.assertEqual(OffsetStore(KELLER).load(), -0.125)
            for dut in (None, replace(KELLER, calibration_id=None),
                        replace(KELLER, calibration_id="another"),
                        replace(KELLER, full_scale_bar=20)):
                self.assertIsNone(OffsetStore(dut).load())
            store.path.write_text("{", encoding="utf-8")
            self.assertIsNone(store.load())
            store.save(0)
            self.assertEqual(store.load(), 0)
            store.save(None)
            self.assertFalse(store.path.exists())


class CalibrationUITests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=self.folder.name))
        self.path = Path(self.folder.name) / "measurements.csv"
        self.choose = self.enterContext(patch("calibration.filedialog.asksaveasfilename",
                                               return_value=str(self.path)))
        self.confirm = self.enterContext(patch("calibration.messagebox.askyesno", return_value=True))
        self.error = self.enterContext(patch("calibration.messagebox.showerror"))
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            if "display" in str(exc).lower():
                self.skipTest(str(exc))
            raise
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.addCleanup(self.root.update_idletasks)
        self.root.after = Mock()
        self.controller = Mock(state=PumpState())
        self.controller.review.return_value = Reference(14.69, 0.4, KELLER)

    def open(self, dut=KELLER):
        sources = {"PAROS": Mock(), U3: Mock()}
        if dut:
            sources[DUT] = Mock()
        self.monitor = Mock(dut=dut, sources=sources, updates=SimpleQueue(),
                            controller=self.controller if dut else None)
        self.app = Dashboard(self.root, self.monitor)
        tab = self.app.calibration
        self.app.tabs.select(tab)
        self.assertEqual([self.app.tabs.tab(page, "text") for page in self.app.tabs.tabs()],
                         ["System Status", "Calibration Mode", "Prawler Mode"])
        self.assertEqual(len(tab.rows), 10)
        self.assertEqual(tab.start_button["state"], "disabled")
        for row, meters in zip(tab.rows, ("0", "10")):
            row[0].set(meters)
            row[1].set("2")
        tab.interval.set("250")
        return tab

    def begin(self, tab):
        self.controller.state = PumpState("Checking")
        tab.start_button.invoke()
        self.controller.request.assert_called_with(tab.plan, reviewed=self.controller.review.return_value)
        self.assertTrue(tab.active)
        self.assertTrue(all(field["state"] == "disabled" for field in tab.entries))
        self.assertFalse(self.path.exists())

    def pair(self, at, raw, difference):
        for device, value in ((DUT, raw), ("PAROS", (raw + difference) * PSI_PER_BAR)):
            self.monitor.updates.put(Update(device, Reading(value, "test"), at=at))

    def test_ten_stations_through_controller_vent_and_csv(self):
        bench = test_pump_control.ControlTests()
        bench.setUp()  # Memory-only LabJack, pressure channels and monotonic clock.
        self.controller = bench.control
        self.enterContext(patch("main.time.monotonic", side_effect=lambda: bench.now))
        tab = self.open()
        depths = (0, 1, 3, 5, 8, 8, 5, 3, 1, 0)
        for i, ((depth, seconds), meters) in enumerate(zip(tab.rows, depths)):
            depth.set(str(meters))
            seconds.set("0.5" if i % 2 else "1")
        tab.start_button.invoke()
        self.assertTrue(tab.active)
        phases = set()
        for _ in range(300):
            target = self.controller.state.target
            bench.tick(.25, paros=target, output=target, pa=target, display=False)
            phases.add(self.controller.state.phase)
            for key, (at, value) in self.controller.sensors.items():
                self.monitor.updates.put(Update(key, Reading(value, "fake"), at=at))
            self.app.tick()
            if not tab.active:
                break
        self.assertTrue({"Moving", "Holding", "Venting", "Complete"} <= phases)
        self.assertEqual(self.controller.state.phase, "Complete")
        bench.assert_off()
        self.error.assert_not_called()
        self.assertEqual(tab.run.counts, (4, 2) * 5)
        self.assertAlmostEqual(tab.proposed, 10 / PSI_PER_BAR - bench.dut_zero)
        with self.path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 30)
        for row in rows:
            self.assertEqual(float(row["Target (m)"]), depths[int(row["Station"]) - 1])
            self.assertAlmostEqual(float(row["PAROS - corrected DUT (psi)"]), 0)

    def test_auto_csv_and_additive_correction_across_modes(self):
        tab = self.open()
        self.begin(tab)
        self.assertEqual(self.confirm.call_args.kwargs["default"], "no")
        self.assertIn("Raw DUT", self.confirm.call_args.args[1])
        self.assertEqual(self.app.tabs.tab(0, "state"), "disabled")
        self.assertEqual(self.app.tabs.tab(self.app.prawler, "state"), "disabled")
        self.assertEqual(self.app.initialize_button["state"], "disabled")
        self.assertEqual(self.app.vent_button["state"], "disabled")
        self.app.prawler._request_pump()
        self.controller.request.assert_called_once()
        now = time.monotonic()
        starts = (now - 30, now - 3)
        self.controller.state = PumpState("Holding", station=2, hold_starts=starts, elapsed=1.5)
        self.pair(now - 30, 0.4, 0.5)
        self.pair(now - 29.7, 0.4, 0.5)
        self.pair(now - 12, 0.7, 0.2)  # Between holds.
        self.pair(now - 2.9, 1.4, 0.7)
        self.app.tick()
        self.assertEqual(tab.run.counts, (2, 1))
        self.assertIn("2 of 2", tab.phase["text"])
        self.assertEqual(tab.export_button["state"], "disabled")
        self.assertEqual(tab.apply_button["state"], "disabled")
        self.root.update_idletasks()
        self.assertLessEqual(self.root.winfo_reqheight(), self.root.minsize()[1])
        self.assertLessEqual(self.root.winfo_reqwidth(), self.root.minsize()[0])
        self.controller.state = PumpState("Complete", station=2, hold_starts=starts)
        self.app.tick()
        self.error.assert_not_called()
        self.assertAlmostEqual(tab.proposed, 0.6)
        self.assertIsNone(self.app.prawler.dut_offset_bar)
        with self.path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 3)
        self.assertAlmostEqual(float(rows[-1]["Corrected DUT (psi)"]), 2 * PSI_PER_BAR)
        self.assertEqual(self.app.tabs.tab(0, "state"), "normal")
        tab.apply_button.invoke()
        self.assertAlmostEqual(self.app.prawler.dut_offset_bar, 0.6)
        self.assertAlmostEqual(tab.store.load(), 0.6)
        self.assertEqual(self.app.cards[DUT].value["text"], "2.0000")
        self.assertIn("Raw 1.4000", self.app.cards[DUT].detail["text"])
        self.assertIn("Corrected", self.app.history.subtitle["text"])
        self.assertAlmostEqual(self.app.statuses[DUT].latest.reading.value, 1.4)
        self.assertAlmostEqual(self.app.history.dut_offset_bar, 0.6)
        self.assertEqual(self.app.prawler.physical_start["state"], "normal")
        self.app.tabs.select(self.app.prawler)
        self.controller.state = PumpState("Checking")
        self.app.prawler.physical_start.invoke()
        self.assertEqual(self.app.tabs.tab(tab, "state"), "disabled")
        self.assertEqual(tab.clear_button["state"], "disabled")
        self.assertAlmostEqual(self.app.prawler.recording.dut_offset_bar, 0.6)
        self.controller.state = PumpState("Stopped")
        self.app.tick()
        tab.clear_button.invoke()
        self.assertIsNone(self.app.prawler.dut_offset_bar)
        self.assertIsNone(tab.store.load())
        self.assertEqual(self.app.cards[DUT].value["text"], "1.4000")
        self.assertAlmostEqual(self.app.prawler.recording.dut_offset_bar, 0.6)

    def test_stopped_run_never_overwrites_and_can_export_partial(self):
        tab = self.open()
        self.begin(tab)
        self.path.write_text("existing", encoding="utf-8")
        self.controller.state = PumpState("Holding", station=1, hold_starts=(10,))
        self.pair(10.1, 1, 0.2)
        self.app.tick()
        tab.stop_button.invoke()
        self.controller.stop.assert_called_with("Stop pump")
        self.app._escape(object())
        self.controller.stop.assert_called_with("Esc")
        self.app.close()
        self.controller.stop.assert_called_with("window close")
        self.pair(10.5, 1, 0.2)
        self.controller.state = PumpState("Stopped", station=1, hold_starts=(10,), hold_cutoff=10.25)
        self.app.tick()
        self.assertEqual(self.path.read_text(encoding="utf-8"), "existing")
        self.assertIsNone(tab.proposed)
        self.assertEqual(tab.run.pair_count, 1)
        tab.export_button.invoke()
        with self.path.open(encoding="utf-8", newline="") as stream:
            row, = csv.DictReader(stream)
        self.assertEqual(row["Run complete"], "False")
        self.assertEqual(row["Proposed DUT offset (psi)"], "")

    def test_incomplete_pairs_and_csv_retry(self):
        tab = self.open()
        self.begin(tab)
        self.controller.state = PumpState("Complete", hold_starts=(10, 20))
        self.pair(10, 1, 0.2)
        with patch.object(tab.run, "export_csv", side_effect=PermissionError("in use")):
            self.app.tick()
        self.error.assert_called_once()
        self.assertIn("retry", tab.target["text"])
        self.assertFalse(self.path.exists())
        self.assertIsNone(tab.proposed)
        self.assertIn("2", tab.note["text"])
        tab.export_button.invoke()
        self.assertTrue(self.path.exists())

    def test_recalled_offset_requires_application_and_never_enters_calibration(self):
        OffsetStore(KELLER).save(0.25)
        tab = self.open()
        self.assertEqual(tab.proposed, 0.25)
        self.assertIsNone(self.app.prawler.dut_offset_bar)
        tab.apply_button.invoke()
        self.begin(tab)
        self.controller.state = PumpState("Complete", hold_starts=(10, 20))
        self.pair(10, 1, 0.2)
        self.pair(20, 2, 0.2)
        self.app.tick()
        self.assertAlmostEqual(tab.proposed, 0.2)
        self.assertEqual(self.app.prawler.dut_offset_bar, 0.25)
        tab.apply_button.invoke()
        self.assertAlmostEqual(self.app.prawler.dut_offset_bar, 0.2)

    def test_fault_no_new_offset_unlocks_tabs_and_reports_once(self):
        tab = self.open()
        self.begin(tab)
        self.controller.state = PumpState("Fault", error="sensor unavailable", hold_starts=(10, 20))
        self.pair(10, 1, 0.2)
        self.pair(20, 2, 0.2)
        self.app.tick()
        self.app.tick()
        self.error.assert_called_once()
        self.assertFalse(self.path.exists())
        self.assertIsNone(tab.proposed)
        self.assertEqual(self.app.tabs.tab(self.app.prawler, "state"), "normal")
        self.assertEqual(tab.apply_button["state"], "disabled")

    def test_no_dut_or_cancel_never_starts(self):
        tab = self.open(dut=None)
        tab.start_button.invoke()
        self.choose.assert_not_called()
        self.controller.request.assert_not_called()

    def test_cancel_file_dialog_decline_and_header_busy(self):
        tab = self.open()
        self.choose.return_value = ""
        tab.start_button.invoke()
        self.confirm.assert_not_called()
        self.choose.return_value = str(self.path)
        self.confirm.return_value = False
        tab.start_button.invoke()
        self.confirm.assert_called_once()
        self.app.prawler.set_header_action("Initialize")
        self.app._setup_header()
        self.assertEqual(tab.start_button["state"], "disabled")
        self.controller.request.assert_not_called()
        self.assertFalse(self.path.exists())

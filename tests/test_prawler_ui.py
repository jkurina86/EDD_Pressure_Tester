"""Exercise the hidden Tk dashboard without starting device workers."""

import csv
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from devices import Reading
from devices.keller_dline import KELLER
from dut import DUT, PSI_PER_BAR, DeviceUnderTest
from main import Dashboard
from monitor import U3, Update
from pump_control import PumpState, Reference
from widgets import axis


def visible_buttons(parent):
    for widget in parent.winfo_children():
        if isinstance(widget, tk.Button) and widget.winfo_manager():
            yield widget["text"]
        yield from visible_buttons(widget)


class PrawlerUITests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            if "display" in str(exc).lower():
                self.skipTest(str(exc))
            raise
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.addCleanup(self.root.update_idletasks)
        self.root.after = Mock()  # Advance the dashboard explicitly.
        self.controller = Mock(state=PumpState())

    def open_tab(self, controller, *, dut=KELLER):
        sources = {DUT: dut.connect} if dut is not None else {}
        sources.update({"PAROS": Mock(), U3: Mock()})
        if controller is not None:
            controller.review.return_value = Reference(14.69, 0.4129, dut)
        self.monitor = Mock(controller=controller, updates=SimpleQueue(), sources=sources, dut=dut)
        self.dashboard = Dashboard(self.root, self.monitor)
        tab = self.dashboard.prawler
        self.dashboard.tabs.select(tab)
        return tab

    def test_monitoring_keeps_the_editor_and_both_charts(self):
        tab = self.open_tab(None)
        self.assertEqual(len(tab.entries), 5)
        self.assertEqual(tab.profile.iterations, 1)
        self.assertFalse(tab.continuous.get())
        self.assertEqual(tab.export["state"], "disabled")
        self.assertEqual([chart.device for chart in tab.charts], ["PAROS", DUT])
        self.assertCountEqual(visible_buttons(tab), ["Last 60 s", "Last run", "Export CSV…"])
        self.assertEqual(tab.record["state"], "disabled")

    def test_without_dut_only_paros_is_charted(self):
        tab = self.open_tab(None, dut=None)
        self.assertEqual([chart.device for chart in tab.charts], ["PAROS"])
        self.assertNotIn(DUT, self.dashboard.cards)
        self.assertEqual(self.dashboard.history.device, "PAROS")
        self.assertEqual(self.dashboard.initialize_button["state"], "disabled")
        self.assertEqual(self.dashboard.vent_button["state"], "disabled")
        self.assertCountEqual(visible_buttons(tab), ["Last 60 s", "Last run", "Export CSV…"])

    @patch("main.messagebox.askyesno", return_value=True)
    def test_initialization_uses_the_displayed_reference(self, ask):
        tab = self.open_tab(self.controller)
        self.dashboard.initialize_button.invoke()
        self.assertIn("DUT · KELLER 0.4129 bar", ask.call_args.args[1])
        self.controller.initialize.assert_called_once_with(reviewed=self.controller.review.return_value)
        self.assertEqual(tab.physical_start["state"], "disabled")

    @patch("prawler.messagebox.askyesno", return_value=False)
    def test_keller_preview_and_confirmation_show_new_limits(self, ask):
        tab = self.open_tab(self.controller)
        tab.unit.set("bar")
        tab.values[1].set("200")  # 288 psi, above the old half-scale ceiling.
        self.assertEqual(tab.physical_start["state"], "normal")
        self.assertIn("Limit 28.5000 bar", tab.charts[1].caption["text"])
        tab.physical_start.invoke()
        prompt = ask.call_args.args[1]
        self.assertIn("Command limit 27.5000 bar", prompt)
        self.assertIn("Software trip 28.0000 bar", prompt)
        self.assertIn("28.5000 bar", prompt)
        self.assertIn("Vents only at the start and end", prompt)
        self.assertIn("Finish & vent", prompt)
        self.assertIn("immediate shutdown", prompt)
        self.controller.request.assert_not_called()

    @patch("prawler.messagebox.askyesno", return_value=False)
    def test_replacement_dut_sets_limits_and_display(self, ask):
        dut = DeviceUnderTest("Probe", Mock(), full_scale_bar=10, reference="Gauge")
        tab = self.open_tab(self.controller, dut=dut)
        self.assertIn("9.5 bar", tab.info["text"])
        self.assertEqual(tab.physical_start["state"], "disabled")
        tab.values[1].set("20")
        tab.unit.set("bar")
        tab.physical_start.invoke()
        prompt = ask.call_args.args[1]
        self.assertIn(dut.label, prompt)
        self.assertIn("Command limit 8.5000 bar", prompt)
        self.assertIn("Software trip 9.0000 bar", prompt)
        sample = Update(DUT, Reading(dut.trip_bar, "test"))
        self.monitor.updates.put(sample)
        self.dashboard.tick()
        chart = tab.charts[1]
        chart.show(self.dashboard.statuses[DUT], sample.at, None)
        self.assertIn("Gauge", chart.caption["text"])
        self.assertEqual(chart.badge["text"], "Trip threshold")

    @patch("prawler.messagebox.askyesno", return_value=False)
    def test_editing_and_declining_never_start_the_pump(self, ask):
        tab = self.open_tab(self.controller)
        self.assertCountEqual(visible_buttons(tab), ["Last 60 s", "Last run", "Run physical pump…", "Export CSV…"])
        tab.values[1].set("")
        self.assertEqual(tab.physical_start["state"], "disabled")
        tab.values[1].set("10")
        ask.assert_not_called()
        tab.physical_start.invoke()
        self.assertEqual(ask.call_args.kwargs["default"], "no")
        self.controller.request.assert_not_called()
        self.assertIsNone(tab.recording)

    @patch("prawler.messagebox.askyesno", return_value=False)
    def test_continuous_ignores_count_and_restores_it_when_unchecked(self, ask):
        tab = self.open_tab(self.controller)
        for invalid in ("", "-1", "0", "2.5"):
            tab.values[4].set(invalid)
            self.assertEqual(tab.physical_start["state"], "disabled")
        tab.continuous_check.invoke()
        self.assertIsNone(tab.profile.iterations)
        self.assertEqual(tab.entries[4]["state"], "disabled")
        tab.physical_start.invoke()
        self.assertIn("Continuous mode until Stop", ask.call_args.args[1])
        self.assertIn("between iterations", ask.call_args.args[1])
        tab.continuous_check.invoke()
        self.assertEqual(tab.entries[4]["state"], "normal")
        self.assertIsNone(tab.profile)
        tab.values[4].set("3")
        tab.physical_start.invoke()
        self.assertEqual(tab.profile.iterations, 3)
        self.assertIn("3 iterations", ask.call_args.args[1])
        self.assertIn("between iterations", ask.call_args.args[1])
        tab.values[0].set("10")
        tab.physical_start.invoke()
        self.assertIn("Vents only at the start and end", ask.call_args.args[1])
        self.controller.request.assert_not_called()

    @patch("prawler.messagebox.askyesno", return_value=True)
    def test_continuous_finish_uses_the_current_vent_and_keeps_recording(self, ask):
        tab = self.open_tab(self.controller)
        tab.continuous_check.invoke()
        tab.values[0].set("5")
        self.controller.state = PumpState("Checking")
        tab.physical_start.invoke()
        self.assertIn("Finish & vent", visible_buttons(tab))
        for phase in ("Checking", "Settling", "Retrying", "Powering"):
            self.controller.state = PumpState(phase)
            self.dashboard.tick()
            self.assertEqual(tab.finish["state"], "disabled")
            self.assertEqual(tab.stop["state"], "normal")
            tab.finish.invoke()
        self.controller.finish_run.assert_not_called()
        for state, text in (
                (PumpState("Venting", vent_stage="start"), "Venting before start"),
                (PumpState("Approaching", iteration=1), "Approaching 5 m"),
                (PumpState("Falling", iteration=1), "Iteration 1"),
                (PumpState("Rising", iteration=1), "Iteration 1"),
                (PumpState("Venting", vent_stage="between", iteration=1), "Venting after iteration 1")):
            self.controller.state = state
            self.dashboard.tick()
            tab._display()
            self.assertIn(text, tab.timing["text"])
            self.assertEqual(tab.finish["state"], "normal")
            self.assertEqual(tab.stop["state"], "normal")
        tab.finish.invoke()
        self.controller.finish_run.assert_called_once_with()
        self.assertEqual(tab.finish["state"], "disabled")
        self.controller.state = PumpState("Venting", vent_stage="end")
        self.dashboard.tick()
        tab._display()
        self.assertEqual(tab.timing["text"], "Final vent")
        self.assertTrue(tab._active())
        self.assertEqual(self.dashboard.vent_button["state"], "disabled")
        self.assertEqual(tab.stop["state"], "normal")
        self.controller.state = PumpState("Complete")
        self.dashboard.tick()
        self.assertFalse(tab._active())
        self.assertTrue(tab.run_view)
        self.assertFalse(tab.finish.winfo_manager())
        self.controller.stop.assert_not_called()
        self.controller.vent.assert_not_called()

    @patch("prawler.messagebox.askyesno", return_value=True)
    def test_stop_still_interrupts_the_final_vent(self, ask):
        tab = self.open_tab(self.controller)
        self.controller.state = PumpState("Checking")
        tab.physical_start.invoke()
        self.controller.state = PumpState("Rising")
        self.dashboard.tick()
        self.assertEqual(tab.finish["state"], "normal")
        self.controller.state = PumpState("Venting", vent_stage="end")
        tab.finish.invoke()  # The worker changed phase just before Tk refreshed.
        self.controller.finish_run.assert_not_called()
        self.dashboard.tick()
        self.assertEqual(tab.finish["state"], "disabled")
        tab.stop.invoke()
        self.controller.stop.assert_called_once_with("Stop pump")

    def test_both_live_values_and_chart_axes_share_selected_unit(self):
        tab = self.open_tab(self.controller)
        for name, value in (("PAROS", PSI_PER_BAR), (DUT, 1)):
            self.monitor.updates.put(Update(name, Reading(value, "test")))
        self.dashboard.tick()
        with patch.object(tk.Canvas, "winfo_width", return_value=500), \
                patch.object(tk.Canvas, "winfo_height", return_value=180), \
                patch("widgets.axis", wraps=axis) as scale:
            for unit, expected in (("bar", "1.0000"), ("psi", "14.50"),
                                   ("kPa", "100.00"), ("MPa", "0.10000")):
                scale.reset_mock()
                tab.unit.set(unit)
                self.assertEqual(scale.call_count, 2)
                for call in scale.call_args_list:
                    self.assertAlmostEqual(call.args[0][0], float(expected), places=2)
                for chart in tab.charts:
                    self.assertEqual(chart.readout["text"], f"{expected} {unit}")
                    self.assertIn(f"({unit})", chart.caption["text"])
        self.assertEqual(self.dashboard.statuses[DUT].latest.reading.value, 1)
        self.controller.request.assert_not_called()

    @patch("prawler.filedialog.asksaveasfilename")
    @patch("prawler.messagebox.askyesno", return_value=True)
    def test_stop_continuous_then_export_the_whole_run_in_selected_unit(self, ask, save):
        tab = self.open_tab(self.controller)
        tab.continuous_check.invoke()
        self.controller.state = PumpState("Checking")
        tab.physical_start.invoke()
        self.assertIsNone(self.controller.request.call_args.args[0].iterations)
        self.assertEqual(tab.continuous_check["state"], "disabled")
        self.root.update_idletasks()
        self.assertLessEqual(self.root.winfo_reqheight(), self.root.minsize()[1])
        self.assertLessEqual(self.root.winfo_reqwidth(), self.root.minsize()[0])
        self.assertTrue(tab.stop.winfo_manager())
        for iteration in (1, 2):
            self.controller.state = PumpState("Falling", elapsed=2, iteration=iteration)
            for name, value in (("PAROS", PSI_PER_BAR * iteration), (DUT, iteration)):
                self.monitor.updates.put(Update(name, Reading(value, "test")))
            self.dashboard.tick()
        tab.unit.set("kPa")
        self.assertIn("Iteration 2", tab.timing["text"])
        self.assertTrue(tab.run_view)
        self.assertEqual(tab.export["state"], "disabled")
        tab.export.invoke()
        save.assert_not_called()
        tab.stop.invoke()
        self.controller.stop.assert_called_once_with("Stop pump")
        self.controller.state = PumpState("Stopped", iteration=2)
        self.dashboard.tick()
        self.assertFalse(tab.run_view)
        self.assertEqual(tab.export["state"], "normal")
        save.return_value = ""
        tab.export.invoke()
        self.assertTrue(save.call_args.kwargs["initialfile"].endswith("_kPa.csv"))
        save.return_value = "unwritable.csv"
        with patch.object(tab.recording, "export_csv", side_effect=PermissionError("File in use")), \
                patch("prawler.messagebox.showerror") as error:
            tab.export.invoke()
            self.assertEqual(error.call_args.args[1], "File in use")
            self.assertEqual(tab.export["state"], "normal")
        with TemporaryDirectory() as directory:
            filename = Path(directory, "result.csv")
            save.return_value = str(filename)
            tab.export.invoke()
            with filename.open(newline="", encoding="utf-8") as f:
                header, *rows = csv.reader(f)
            self.assertEqual(header, ["Measurement No.", "PAROS Pressure", "DUT Pressure"])
            self.assertEqual([row[0] for row in rows], ["1", "2"])
            for index, row in enumerate(rows, 1):
                self.assertAlmostEqual(float(row[1]), 100 * index)
                self.assertAlmostEqual(float(row[2]), 100 * index)

    @patch("prawler.messagebox.askyesno", return_value=True)
    def test_pump_stop_and_recorded_measurements(self, ask):
        tab = self.open_tab(self.controller)
        self.controller.state = PumpState("Checking")
        tab.physical_start.invoke()
        ask.assert_called_once()
        self.assertIn("KELLER 5.99 psi", ask.call_args.args[1])
        self.controller.request.assert_called_once_with(tab.profile, reviewed=self.controller.review.return_value)
        self.assertFalse(tab.physical_start.winfo_manager())
        self.assertTrue(tab.stop.winfo_manager())
        self.assertTrue(all(entry["state"] == "disabled" for entry in tab.entries))
        self.controller.state = PumpState("Falling", elapsed=1, target=0.58, feedback=0.5)
        for name, value in (("PAROS", 15.19), (DUT, 0.14)):
            self.monitor.updates.put(Update(name, Reading(value, "test", temperature=20.0)))
        self.dashboard.tick()
        tab._display()
        self.assertEqual(tab.details[2]["text"], "0.50 psi")
        self.assertEqual(tab.record["text"], "This run")
        tab.stop.invoke()
        self.controller.stop.assert_called_with("Stop pump")
        tab._cancel_pump(event=object())
        self.controller.stop.assert_called_with("Esc")
        self.dashboard.close()
        self.controller.stop.assert_called_with("window close")
        self.controller.state = PumpState("Stopped")
        self.dashboard.tick()
        self.assertFalse(tab.run_view)
        self.assertTrue(tab.physical_start.winfo_manager())
        self.assertEqual(tab.record["text"], "Last run")
        tab.record.invoke()
        self.assertTrue(tab.run_view)
        self.assertEqual(tab.recording.samples["PAROS"][-1][1], 15.19)
        self.assertEqual(tab.recording.samples[DUT][-1][1], 0.14)

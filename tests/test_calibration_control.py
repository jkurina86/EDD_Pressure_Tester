"""Calibration plans, simulated U3 passes and in-memory polling only."""

from contextlib import nullcontext
from dataclasses import FrozenInstanceError
import math
from unittest import TestCase
from unittest.mock import Mock, patch

from calibration_profile import CalibrationPlan, Station
from devices.keller_dline import KELLER
from dut import DUT
from monitor import Monitor, U3
from prawler_profile import PSI_PER_METER, timer_counts
from pump_control import PumpState
from readings import Reading
from tests import test_pump_control


class PlanTests(TestCase):
    def test_immutable_ordered_stations_and_nominal_duration(self):
        stations = [Station(.8, .5), Station(.4, 1), Station(.4, 1.5)] + [Station(0, 1)] * 7
        plan = CalibrationPlan(stations, 1)
        stations.clear()
        self.assertEqual(len(plan.stations), 10)
        self.assertEqual((plan.maximum, plan.fall_rate, plan.rise_rate), (.8, .4, .4))
        self.assertAlmostEqual(plan.duration, 14)
        with self.assertRaises(FrozenInstanceError):
            plan.stations[0].meters = 100
        with self.assertRaises(FrozenInstanceError):
            plan.interval_ms = 20

    def test_invalid_fields(self):
        for invalid in (-1, math.nan, math.inf, -math.inf, "", None, True):
            with self.subTest(depth=invalid), self.assertRaises(ValueError):
                Station(invalid, 1)
            with self.subTest(hold=invalid), self.assertRaises(ValueError):
                Station(0, invalid)
        with self.assertRaises(ValueError):
            Station(0, 0)
        station = Station(0, .01)
        for stations in (None, (), (station,) * 11, (None,)):
            with self.subTest(stations=stations), self.assertRaises(ValueError):
                CalibrationPlan(stations, 10)
        for invalid in (0, -1, True, 1.5, math.nan, math.inf, "10", None):
            with self.subTest(interval=invalid), self.assertRaises(ValueError):
                CalibrationPlan((station,), invalid)


class CalibrationControlTests(TestCase):
    # Use the same fake clock, pressure sensors and memory-only LabJack as
    # the cycle tests, with independent expectations for calibration phases.
    setUp = test_pump_control.ControlTests.setUp
    tick = test_pump_control.ControlTests.tick
    assert_off = test_pump_control.ControlTests.assert_off

    def begin(self, *stations, interval=125):
        plan = CalibrationPlan(stations, interval)
        self.control.request(plan, reviewed=self.control.review(plan))
        self.assertEqual(self.control.state.pressure_interval, .5)
        for dt in (.1, .5, .75, .75):
            self.tick(dt)
        self.assertEqual(self.control.state.phase, "Moving")
        self.assertEqual(self.control.state.station, 1)
        self.assertTrue(self.control.state.active)

    def test_ordered_ramps_repeated_depth_and_single_automatic_vent(self):
        self.begin(*(Station(m, .5) for m in (.4, 0, 0, .2)))
        self.assertEqual(self.control.state.pressure_interval, .125)
        starts = ()
        for dt, phase, station, meters in (
                (.5, "Moving", 1, .2), (.5, "Holding", 1, .4),
                (.25, "Holding", 1, .4), (.5, "Moving", 2, .3),
                (.75, "Holding", 2, 0), (.5, "Holding", 3, 0),
                (.75, "Moving", 4, .1), (.25, "Holding", 4, .2)):
            self.tick(dt)
            state = self.control.state
            self.assertTrue(state.active)
            self.assertEqual((state.phase, state.station), (phase, station))
            self.assertAlmostEqual(state.target, meters * PSI_PER_METER)
            if phase == "Holding":
                if station > len(starts):
                    starts += (self.now,)
                self.assertAlmostEqual(state.elapsed, self.now - starts[-1])
            self.assertEqual(state.hold_starts, starts)
        self.tick(.5)
        self.assertEqual(self.control.state.phase, "Venting")
        self.assertEqual(self.control.state.pressure_interval, .5)
        self.assertEqual(self.ud.levels & 0x0D, 0x09)
        for _ in range(3):
            self.tick(.5)
        self.assertEqual(self.control.state.phase, "Complete")
        self.assertEqual(self.control.state.hold_starts, starts)
        self.assertIsNone(self.control.state.hold_cutoff)
        self.assertEqual(self.ud.events.count((2, 1)), 1)
        self.assert_off()

    def test_commands_use_existing_pressure_fit_and_zero_minimum(self):
        self.begin(Station(8, .5), Station(0, 1))
        for step in range(1, 41):
            psi = step * .2 * PSI_PER_METER
            self.tick(.5, paros=psi, output=psi, pa=psi)
        self.assertEqual(self.control.state.phase, "Holding")
        self.assertEqual(self.ud.counts, timer_counts(8 * PSI_PER_METER))
        self.assertLess(self.ud.counts, 65535)
        for step in range(40, -1, -1):
            psi = step * .2 * PSI_PER_METER
            self.tick(.5, paros=psi, output=psi, pa=psi)
        self.assertEqual(self.control.state.phase, "Holding")
        self.assertEqual(self.control.state.station, 2)
        self.assertEqual(self.ud.counts, 65535)
        self.assertEqual(self.ud.levels & 0x0D, 0x0D)

    def test_late_writes_cannot_skip_short_stations(self):
        self.begin(*(Station(0, .01) for _ in range(10)), interval=1000)
        self.assertEqual(self.control.state.pressure_interval, .5)
        for station in range(1, 11):
            self.tick(.25)
            state = self.control.state
            self.assertEqual((state.phase, state.station, state.elapsed), ("Holding", station, 0))
            self.assertEqual(state.hold_starts[-1], self.now)
        self.tick(.005)
        self.assertEqual(self.control.state.phase, "Holding")
        self.tick(.01)
        self.assertEqual(self.control.state.phase, "Venting")

    def test_slower_fractional_intervals_align_without_delaying_feedback(self):
        self.begin(Station(0, 2), interval=750)
        self.tick(.1)
        monitor = Monitor({})
        monitor.controller = self.control
        self.assertEqual(self.control.state.pressure_interval, .375)
        self.assertAlmostEqual(monitor._next_pressure_poll(self.now + .02), self.now + .375)
        self.assertAlmostEqual(monitor._next_pressure_poll(self.now + .38), self.now + .75)
        self.assertAlmostEqual(monitor._next_pressure_poll(self.now + 1.14), self.now + 1.5)
        self.control.command.update = Mock()
        for i in range(1, 13):
            self.tick(.125, fresh=i % 3 == 0)
        self.assertEqual(self.control.command.update.call_count, 3)

    def test_failed_write_never_starts_a_hold(self):
        self.begin(Station(0, 1))
        self.outputs.write = Mock(side_effect=OSError("USB failed"))
        self.tick()
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertEqual(self.control.state.hold_starts, ())
        self.assert_off()

    def test_maximum_checked_against_raw_dut_offset_before_output(self):
        plan = CalibrationPlan((Station(0, 1), Station(275, 1), Station(1, 1)), 250)
        self.control.request(plan, reviewed=self.control.review(plan))
        self.dut_zero = 1
        self.tick()
        self.assertIn("27.5 bar", self.control.state.error)
        self.assertFalse(self.ud.events)

    def test_stop_and_raw_trip_cut_off_data_immediately(self):
        for stop in (True, False):
            with self.subTest(stop=stop):
                self.setUp()
                self.begin(Station(0, 10))
                self.tick(.125)
                started = self.now
                self.now += .125
                if stop:
                    self.control.stop("Esc")
                else:
                    self.control.sensor(DUT, Reading(KELLER.trip_bar, "test"), self.now)
                self.assertEqual(self.control.state.hold_cutoff, self.now)
                self.tick(.125)
                state = self.control.state
                self.assertEqual(state.phase, "Stopped" if stop else "Fault")
                self.assertEqual(state.hold_starts, (started,))
                self.assertEqual(state.hold_cutoff, started + .125)
                self.assertEqual(state.elapsed, .125)
                self.assert_off()

    def test_fast_polls_cannot_accelerate_correction_or_replace_heartbeat(self):
        self.begin(Station(0, 5))
        self.control.command.update = Mock()
        for _ in range(8):
            self.tick(.125)
        self.assertEqual(self.control.command.update.call_count, 2)
        for _ in range(9):
            self.tick(.125, display=False)
        self.assertIn("heartbeat", self.control.state.error)
        self.assert_off()


class CalibrationPollingTests(TestCase):
    def setUp(self):
        sources = {device: Mock() for device in (U3, DUT, "PAROS")}
        self.monitor = Monitor(sources, pump_enabled=True, dut=KELLER)
        self.monitor.controller.state = PumpState("Holding", station=1, hold_starts=(10,),
                                                  pressure_interval=.125)

    def test_hold_wakes_both_readers_once(self):
        monitor = self.monitor
        wakes = []

        def wait(device, seconds):
            events = [monitor.wake[name] for name in ("PAROS", DUT)]
            wakes.append(tuple(event.is_set() for event in events))
            for event in events:
                event.clear()
            if len(wakes) >= 2:
                monitor.stopping.set()

        monitor._wait = wait
        monitor._poll(U3, lambda: nullcontext(lambda force: Reading(25, "test")))
        self.assertEqual(wakes, [(True, True), (False, False)])

    def test_independent_readers_align_to_hold_instead_of_drifting(self):
        monitor = self.monitor
        monitor._wait = Mock(side_effect=lambda *_: monitor.stopping.set())
        for device in (DUT, "PAROS"):
            monitor.stopping.clear()
            with patch("monitor.time.monotonic", side_effect=[10.02, 10.06]):
                monitor._poll(device, lambda: nullcontext(lambda: Reading(10, "test")))
            self.assertAlmostEqual(monitor._wait.call_args.args[1], .065)
            self.assertEqual(monitor.updates.get_nowait().at, 10.02)
            self.assertTrue(monitor.updates.empty())

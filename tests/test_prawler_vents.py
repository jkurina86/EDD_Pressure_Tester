"""Prawler vent transitions with a simulated clock, sensors and LabJack."""

from unittest import TestCase

from devices import Reading
from devices.keller_dline import KELLER
from dut import DUT
from prawler_profile import Profile, PSI_PER_METER
from tests import test_pump_control


class PrawlerVentTests(TestCase):
    setUp = test_pump_control.ControlTests.setUp
    tick = test_pump_control.ControlTests.tick
    begin = test_pump_control.ControlTests.begin
    assert_off = test_pump_control.ControlTests.assert_off

    def assert_venting(self, stage):
        state = self.control.state
        self.assertEqual((state.phase, state.vent_stage), ("Venting", stage))
        self.assertFalse(state.manual_vent)
        self.assertEqual(state.target, 0)
        self.assertEqual(self.ud.levels & 0x0D, 0x09)
        self.assertEqual(self.ud.counts, 65535)

    def between_iterations(self):
        self.profile = Profile(0, 1, 2, 2, iterations=None)
        self.begin()
        self.tick(.5)
        self.tick(.5)
        self.assert_venting("between")
        self.assertEqual(self.control.state.iteration, 1)

    def test_cutoff_applies_to_finite_and_continuous_runs(self):
        for iterations in (2, None):
            for minimum in (9.99, 10):
                with self.subTest(iterations=iterations, minimum=minimum):
                    self.setUp()
                    self.profile = Profile(minimum, minimum + 1, 2, 2, iterations=iterations)
                    self.assertEqual(self.profile.vent_between, minimum < 10)
                    self.begin()
                    # Reach or just pass the end of the approach and first cycle.
                    for _ in range(12):
                        self.tick(.5)
                    state = self.control.state
                    if minimum < 10:
                        self.assert_venting("between")
                        self.assertEqual(state.iteration, 1)
                    else:
                        self.assertEqual((state.phase, state.vent_stage, state.iteration),
                                         ("Falling", "", 2))
                        self.assertEqual(self.ud.levels & 0x0D, 0x0D)
                        self.tick(.5)
                        if iterations is None:
                            self.control.finish_run()
                        self.tick(.5)
                        self.assert_venting("end")
                        self.assertEqual(self.control.state.iteration, 2)

    def test_late_tick_cannot_skip_intermediate_vents(self):
        self.profile = Profile(0, .1, 2, 2, iterations=3)
        self.begin()
        for iteration, stage in enumerate(("between", "between", "end"), 1):
            self.tick(.5)  # Longer than all three nominal cycles combined.
            self.assert_venting(stage)
            self.assertEqual(self.control.state.iteration, iteration)
            for _ in range(3):
                self.tick(.5)
        self.assertEqual(self.control.state.phase, "Complete")
        self.assertEqual(self.ud.events.count((2, 1)), 3)
        self.assert_off()

    def test_exactly_ten_meters_still_vents_at_both_ends(self):
        self.profile = Profile(10, 11, 2, 2, iterations=2)
        self.begin()
        for _ in range(13):  # 5 s approach and 1.5 cycles.
            self.tick(.5)
            self.assertEqual(self.ud.levels & 0x0D, 0x0D)
        self.tick(.5)
        self.assert_venting("end")
        self.assertEqual(self.control.state.iteration, 2)
        for _ in range(3):
            self.tick(.5)
        self.assertEqual(self.control.state.phase, "Complete")
        self.assertEqual(self.ud.events.count((2, 1)), 1)
        self.assert_off()

    def test_new_approach_keeps_fresh_start_reference_and_resets_correction(self):
        self.profile = Profile(2, 3, 2, 2, iterations=3)
        self.dut_zero = .5  # Different from the idle reading and above 5 psi raw.
        self.begin()
        reference = self.control.reference
        self.assertEqual(reference.dut_bar, .5)
        for _ in range(3):
            self.tick(.5)
        self.assertLess(self.control.command.offset, 0)
        self.tick(.5)
        self.assert_venting("between")
        for _ in range(3):
            self.tick(.5, paros=2, output=2, pa=2)
        state = self.control.state
        self.assertEqual((state.phase, state.iteration, state.target), ("Approaching", 2, 0))
        self.assertIs(self.control.reference, reference)
        self.assertEqual(self.control.command.offset, 0)
        self.assertEqual(self.control.command.previous_error, 0)
        self.tick(.5)
        self.assertAlmostEqual(self.control.state.target, PSI_PER_METER)
        self.assertEqual(self.control.state.feedback, 0)

    def test_finish_during_motion_is_worker_driven_and_waits_for_all_pressures(self):
        self.profile = Profile(0, 20, 2, 2, iterations=None)
        self.begin()
        for _ in range(6):
            self.tick(.5)
        self.assertLess(self.ud.counts, 65535)
        before = self.ud.events.copy()
        self.control.finish_run()
        self.assertEqual(self.ud.events, before)
        self.tick(.5)
        self.assert_venting("end")
        # Each excursion interrupts the required full second near zero.
        for high in ({"paros": 5.1}, {"output": 5.1}, {"pa": 5.1}):
            self.tick(.5)
            self.tick(.5)
            self.tick(.5, **high)
            self.assert_venting("end")
        self.tick(.5)
        self.tick(.5)
        self.assert_venting("end")
        self.tick(.5)
        self.assertEqual(self.control.state.phase, "Complete")
        self.assertEqual(self.control.state.vent_stage, "")
        self.assertEqual(self.ud.events.count((2, 1)), 1)
        self.assert_off()

    def test_finish_during_startup_vent_never_connects_signal(self):
        self.control.request(Profile(10, 20, 2, 2, iterations=None))
        self.tick()
        self.tick(.5)
        self.tick(.7)
        self.tick(.7)
        self.assert_venting("start")
        self.control.finish_run()
        self.tick(.5)
        self.assert_venting("end")
        for _ in range(3):
            self.tick(.5)
        self.assertEqual(self.control.state.phase, "Complete")
        self.assertNotIn((2, 1), self.ud.events)
        self.assert_off()

    def test_finish_between_iterations_uses_current_vent_without_reconnecting(self):
        self.between_iterations()
        self.tick(.5)
        self.tick(.5)
        self.control.finish_run()
        self.tick(.5)
        self.assertEqual(self.control.state.phase, "Complete")
        self.assertEqual(self.control.state.iteration, 1)
        self.assertEqual(self.ud.events.count((2, 1)), 1)
        self.assert_off()

    def test_stop_overrides_pending_finish_without_waiting_for_vent(self):
        self.between_iterations()
        self.control.finish_run()
        self.control.stop("Esc")
        self.tick(pa=9)
        self.assertEqual(self.control.state.phase, "Stopped")
        self.assertEqual(self.control.state.stop_source, "Esc")
        self.assert_off()

    def test_finish_cannot_extend_intermediate_vent_timeout(self):
        self.between_iterations()
        for _ in range(29):
            self.tick(.5, pa=6)
        self.assert_venting("between")
        self.control.finish_run()
        self.tick(.5, pa=6)
        self.assertIn("Vent timeout", self.control.state.error)
        self.tick()
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertEqual(self.ud.events.count((2, 1)), 1)
        self.assert_off()

    def test_stale_samples_cannot_complete_vent_or_resume(self):
        self.between_iterations()
        self.tick(.5)
        for _ in range(4):
            self.tick(.5, fresh=False)
        self.assertIn("stale", self.control.state.error)
        self.tick()
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertEqual(self.ud.events.count((2, 1)), 1)
        self.assert_off()

    def test_stop_or_trip_during_relay_check_prevents_reconnection(self):
        for stop in (True, False):
            with self.subTest(stop=stop):
                self.setUp()
                self.between_iterations()
                self.tick(.5)
                self.tick(.5)
                original = self.outputs.verify

                def verify(connected):
                    original(connected)
                    if stop:
                        self.control.stop("Esc")
                    else:
                        self.control.sensor(DUT, Reading(KELLER.trip_bar, "fake"), self.now)

                self.outputs.verify = verify
                self.tick(.5)
                self.tick()
                self.assertEqual(self.control.state.phase, "Stopped" if stop else "Fault")
                self.assertEqual(self.control.state.vent_stage, "")
                self.assertEqual(self.ud.events.count((2, 1)), 1)
                self.assert_off()

    def test_new_pressure_during_relay_check_supersedes_low_sample(self):
        self.between_iterations()
        self.tick(.5)
        self.tick(.5)
        original = self.outputs.verify

        def verify(connected):
            original(connected)
            self.control.sensor("PAROS", Reading(17, "fake"), self.now)

        self.outputs.verify = verify
        self.tick(.5)
        self.assert_venting("between")
        self.assertEqual(self.ud.events.count((2, 1)), 1)
        self.outputs.verify = original
        self.tick(.5)
        self.tick(.5)
        self.assert_venting("between")
        self.tick(.5)
        self.assertEqual(self.control.state.phase, "Approaching")

    def test_brief_excursion_between_worker_passes_resets_the_vent_wait(self):
        self.between_iterations()
        self.tick(.5)
        self.tick(.5)
        self.now += .1
        self.control.sensor("PAROS", Reading(16, "fake"), self.now)
        self.tick(.4)  # Back down before the worker observes the high reading.
        self.tick(.5)
        self.assert_venting("between")
        self.tick(.5)
        self.assertEqual(self.control.state.phase, "Approaching")

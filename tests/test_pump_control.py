"""Drive the optional controller against a fake clock and memory-only U3."""

from unittest import TestCase
from unittest.mock import Mock

from devices import Reading
from devices.keller_dline import KELLER
from dut import DUT, PSI_PER_BAR, DeviceUnderTest
from labjack_io import Pin
from monitor import Monitor
from prawler_profile import Profile, pwm_floor
from pump_control import PumpControl, Reference
from tests.test_pump_io import FakeUD


class ControlTests(TestCase):
    def setUp(self):
        self.profile = Profile(0, 7, 2, 2)
        self.dut_zero = 0.1
        self.now = 100
        self.control = PumpControl(KELLER, lambda: self.now)
        self.ud = FakeUD()
        self.outputs = self.ud.outputs()
        self.tick()

    def tick(self, dt=0.1, paros=0, output=0, pa=0, volts=24, fresh=True, display=True,
             signal=0.0, usb_delay=0):
        self.now += dt
        if fresh:
            self.control.sensor("PAROS", Reading(paros + 10, "fake"), self.now)
            self.control.sensor(DUT, Reading(output / PSI_PER_BAR + self.dut_zero, "fake"), self.now)
        pins = [Pin("AIN", "", value=v) for v in (0, 20, 0, 0, 0, signal, pa, volts)]
        if display:
            self.control.heartbeat()
        self.control.service(self.outputs, Reading(25, "fake", firmware=1.46, pins=tuple(pins)),
                             self.now - usb_delay)

    def begin(self):
        connects = self.ud.events.count((2, 1))
        self.control.request(self.profile)
        self.tick(signal=10.01)
        self.assertEqual(self.control.state.phase, "Settling")
        self.assertEqual(self.ud.levels & 0b1101, 0)
        self.tick(.5)
        self.assertEqual(self.control.state.phase, "Powering")
        self.assertEqual(self.ud.levels & 4, 0)
        self.tick(.2)
        self.assertEqual(self.control.state.phase, "Powering")
        self.tick(.6)
        self.tick(.6)
        self.assertEqual((self.control.state.phase, self.control.state.vent_stage), ("Venting", "start"))
        self.assertEqual(self.ud.levels & 0x0D, 0x09)
        self.assertEqual(self.ud.counts, 65535)
        self.tick(.5)
        self.tick(.5)
        self.assertEqual(self.ud.events.count((2, 1)), connects)
        self.tick(.5)
        self.assertEqual(self.control.state.phase, "Approaching")
        self.assertEqual(self.ud.events.count((2, 1)), connects + 1)

    def assert_off(self):
        self.assertEqual(self.ud.levels & 0b1101, 0)
        self.assertEqual(self.ud.counts, 65535)
        self.assertFalse(self.control.state.active)

    def test_default_monitor_has_no_pump(self):
        self.assertIsNone(Monitor().controller)
        self.assertIsInstance(Monitor(dut=KELLER, pump_enabled=True).controller, PumpControl)
        self.assertFalse(self.ud.events)

    def test_replacement_dut_sets_worker_limits_even_for_external_profile(self):
        gauge = DeviceUnderTest("Probe", Mock(), 10, "Gauge")
        self.control = PumpControl(gauge, lambda: self.now)
        self.tick()
        # The controller must also enforce the limit outside the profile editor.
        with self.assertRaisesRegex(ValueError, "8.5 bar"):
            self.control.request(Profile(0, 90, 1, 1))
        self.assertFalse(self.ud.events)
        self.begin()
        self.assertAlmostEqual(self.control.reference.command_psi, 8.4 * PSI_PER_BAR)
        self.control.sensor(DUT, Reading(9, "fake"), self.now)
        self.tick()
        self.assertIn("Probe reached the 9 bar trip", self.control.state.error)
        self.assert_off()

    def test_dut_disconnect_latches_even_after_reconnection(self):
        self.begin()
        self.control.sensor(DUT, None, self.now)
        self.tick()
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertIn("DUT disconnected", self.control.state.error)
        self.assert_off()

    def begin_vent(self):
        # Residual pressure seen on the bench. FIO6 reads low with power off.
        self.tick(paros=5.44, output=5.45, pa=-4.24)
        paros, keller = self.control.review_vent()
        self.assertAlmostEqual(paros, 15.44)
        self.assertAlmostEqual(keller, .476, places=3)
        self.control.vent()
        self.tick(fresh=False)
        self.assertFalse(self.ud.events)
        self.tick(paros=5.44, output=5.45, pa=-4.24)
        self.assertEqual(self.control.state.phase, "Settling")
        self.assertFalse(self.ud.levels & 0x0D)
        self.tick(.51, paros=5.44, output=5.45, pa=-4.24)
        self.assertEqual(self.control.state.phase, "Venting")
        self.assertEqual(self.ud.levels & 0x0D, 0x09)
        self.assertAlmostEqual(self.control.state.feedback, 4.94)

    def assert_vent_off(self):
        self.assert_off()
        self.assertNotIn((2, 1), self.ud.events)
        self.assertFalse(any(ev[0] == "PWM" and ev[1] != 65535 for ev in self.ud.events))
        self.assertEqual(self.ud.events[-4:], [(2, 0), ("PWM", 65535), (0, 0), (3, 0)])

    def test_manual_vent_keller_warning_does_not_block_profile_review(self):
        self.begin_vent()
        for call in (self.control.initialize, self.control.vent, lambda: self.control.request(self.profile)):
            with self.assertRaises(ValueError):
                call()
        # Observed during the 15 s timeout with the original Python loop.
        samples = dict(paros=4.65, output=(.4129 - .1) * PSI_PER_BAR, pa=3.14)
        self.tick(.35, **samples)
        self.assertEqual(self.control.state.vent_trigger_psi, 3.14)
        self.tick(.99, **samples)
        self.assertEqual(self.control.state.phase, "Venting")
        self.tick(.01, **samples)
        self.assertEqual(self.control.state.phase, "Vent finished")
        self.assertAlmostEqual(self.control.state.elapsed, 1.35)
        self.assertEqual(self.control.state.vent_latest.outside_band, DUT)
        self.assert_vent_off()
        self.assertAlmostEqual(self.control.review(self.profile).dut_bar, .4129)

    def test_vent_first_fio6_sample_after_boot_then_quarter_second_polls(self):
        self.begin_vent()
        self.tick(.36, pa=-4.24, usb_delay=.02)  # acquired during startup
        self.assertIsNone(self.control.state.vent_trigger_psi)
        self.tick(.04, pa=5.01)
        self.tick(.24, pa=4)
        self.assertIsNone(self.control.state.vent_trigger_psi)
        self.tick(.011, pa=5)
        self.assertEqual(self.control.state.vent_trigger_psi, 5)
        self.tick(.5, pa=7)
        self.assertEqual(self.control.state.phase, "Venting")
        self.tick(.5, pa=7)
        self.assertEqual(self.control.state.phase, "Vent finished")
        self.assertEqual(self.control.state.vent_latest.outside_band, "FIO6")
        self.assert_vent_off()

    def test_transducer_samples_do_not_delay_or_reset_final_second(self):
        self.begin_vent()
        self.tick(.35, pa=0, fresh=False)
        self.assertEqual(self.control.state.vent_trigger_psi, 0)
        self.tick(.5, paros=5.6, output=5.45)
        self.tick(.5, paros=5.6, output=5.45)
        self.assertEqual(self.control.state.phase, "Vent finished")
        self.assertEqual(self.control.state.vent_latest.outside_band, "PAROS, DUT")
        self.assert_vent_off()

    def test_vent_above_five_waits_until_stop_or_safety_trip(self):
        self.begin_vent()
        for _ in range(32):
            self.tick(.5, pa=5.1)
        self.assertEqual(self.control.state.phase, "Venting")
        self.assertIsNone(self.control.state.vent_trigger_psi)
        self.assertEqual(self.ud.levels & 0x0D, 0x09)
        self.control.sensor(DUT, Reading(KELLER.trip_bar, "fake"), self.now)
        self.tick()
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertIn("trip", self.control.state.error)
        self.assert_vent_off()
        events = self.ud.events.copy()
        for call in (self.control.vent, self.control.review_vent):
            with self.assertRaisesRegex(ValueError, "fault latched"):
                call()
        self.assertEqual(self.ud.events, events)

    def test_vent_stop_keeps_last_enabled_readings_separate_from_idle(self):
        self.begin_vent()
        self.tick(.2, paros=5, output=5, pa=-4.24)
        self.assertIsNone(self.control.state.vent_latest)
        self.tick(.4, paros=4.99, output=(.4239 - .1) * PSI_PER_BAR, pa=4.5)
        self.assertEqual(self.control.state.vent_latest.outside_band, DUT)
        self.control.stop("Stop vent")
        self.tick(.1, paros=4.99, output=4.6, pa=-4.24)
        self.tick(.5)
        state = self.control.state
        self.assertEqual(state.phase, "Stopped")
        self.assertEqual(state.stop_source, "Stop vent")
        self.assertTrue(state.vent_enable_seen)
        self.assertAlmostEqual(state.elapsed, .7)
        self.assertAlmostEqual(state.vent_before.pa, -4.24)
        self.assertAlmostEqual(state.vent_latest.pa, 4.5)
        self.assertAlmostEqual(state.vent_latest.dut_bar, .4239)
        self.assertAlmostEqual(state.vent_latest.paros, 14.99)
        self.assert_vent_off()

    def test_early_vent_cancel_never_reuses_previous_power_check(self):
        self.begin_vent()
        self.tick(.6)
        self.control.stop()
        self.tick()
        prior = self.ud.events.copy()
        self.control.vent()
        self.control.stop("Esc")
        self.tick()
        state = self.control.state
        self.assertEqual(state.stop_source, "Esc")
        self.assertEqual(state.elapsed, 0)
        self.assertFalse(state.vent_enable_seen)
        self.assertIsNone(state.vent_before)
        self.assertIsNone(state.vent_latest)
        self.assertEqual(self.ud.events, prior)

    def test_vent_rejects_bad_sensors_before_preparation(self):
        for name, value in (("PAROS", float("nan")), ("PAROS", 425),
                            (DUT, -.01), (DUT, KELLER.trip_bar)):
            with self.subTest(name=name, value=value):
                self.setUp()
                self.control.review_vent()
                self.control.sensor(name, Reading(value, "fake"), self.now)
                with self.assertRaises(ValueError):
                    self.control.vent()
                self.assertFalse(self.ud.events)

    def test_vent_never_powers_with_bad_minimum_readback(self):
        for failure in ("signal", "count", "enable", "stop"):
            with self.subTest(failure=failure):
                self.setUp()
                self.control.vent()
                self.tick()
                if failure == "signal":
                    self.tick(.11, signal=1.01)
                    self.assertEqual(self.control.state.phase, "Retrying")
                elif failure == "count":
                    self.ud.counts = 65528
                elif failure == "enable":
                    self.ud.levels |= 4
                else:
                    self.control.stop()
                self.tick(.51, signal=.3 if failure == "signal" else 0)
                self.assertNotIn((0, 1), self.ud.events)
                self.assertNotIn((3, 1), self.ud.events)
                self.assert_vent_off()

    def test_vent_reuses_pwm_and_resets_only_above_one_volt(self):
        for voltage in (0, 1.0, 1.01):
            with self.subTest(voltage=voltage):
                self.setUp()
                self.control.initialize()
                self.tick()
                self.tick(.51)
                self.ud.eAddGoGet.reset_mock()
                self.control.vent()
                self.tick()
                self.assertEqual(self.ud.events[-1], ("PWM", 65535))
                self.tick(.09, signal=voltage)
                self.assertEqual(self.control.state.phase, "Settling")
                self.ud.eAddGoGet.assert_not_called()
                self.tick(.02, signal=voltage)
                self.assertEqual(self.ud.eAddGoGet.call_count, int(voltage > 1))
                if voltage > 1:
                    self.assertEqual(self.control.state.phase, "Retrying")
                    self.assertFalse(self.ud.levels & 0x0D)
                    self.tick(.51)
                if voltage == 1:
                    self.assertIn("FIO5", self.control.state.error)
                    self.assertNotIn((0, 1), self.ud.events)
                else:
                    self.assertEqual(self.control.state.phase, "Venting")
                    self.control.stop()
                    self.tick()
                self.assert_vent_off()

    def test_vent_aborts_and_shuts_down(self):
        for reason in ("Stop", "disconnect", "U3", "stale", "timer", "signal",
                       "PAROS rise", "DUT rise", "trip", "heartbeat", "supply"):
            with self.subTest(reason=reason):
                self.setUp()
                self.begin_vent()
                if reason == "Stop":
                    self.control.stop()
                elif reason == "disconnect":
                    self.control.sensor("PAROS", None, self.now)
                elif reason == "U3":
                    self.control.disconnect()
                elif reason == "timer":
                    self.ud.counts = 65534
                elif reason == "stale":
                    for _ in range(4):
                        self.tick(.5, fresh=False, pa=6)
                elif reason == "PAROS rise":
                    self.control.sensor("PAROS", Reading(16.6, "fake"), self.now + .01)
                elif reason == "DUT rise":
                    self.control.sensor(DUT, Reading(.6, "fake"), self.now + .01)
                elif reason == "trip":
                    self.control.sensor(DUT, Reading(KELLER.trip_bar, "fake"), self.now + .01)
                elif reason == "heartbeat":
                    self.tick(.7, display=False)
                    self.tick(.5, display=False)
                self.tick(signal=.3 if reason == "signal" else 0, volts=19 if reason == "supply" else 24)
                self.assertEqual(self.control.state.phase, "Stopped" if reason == "Stop" else "Fault")
                self.assert_vent_off()

    def test_failed_vent_power_off_never_reports_completion(self):
        self.begin_vent()
        self.ud.failed_writes.add((0, 0))
        for _ in range(3):
            self.tick(.5)
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertIn("shutdown unconfirmed", self.control.state.error)
        self.assertNotIn((2, 1), self.ud.events)
        self.assertEqual(self.ud.events[-1], (3, 0))

    def test_initialize_settles_without_ever_energizing(self):
        self.control.initialize()
        self.assertEqual(self.ud.events, [])
        self.tick(signal=10.01)
        self.assertEqual(self.ud.events[-1], ("PWM", 65535))
        self.assertEqual(self.ud.events[-2][-1], (2006, 0, 65535))
        self.ud.counts = 123  # No premature count check during settling.
        self.tick(.49, signal=10.01)
        self.tick(.02, signal=10.01, usb_delay=.05)
        self.assertEqual(self.control.state.phase, "Settling")
        self.ud.counts = 65535
        self.tick(.05, signal=.011)
        self.assertEqual(self.control.state.phase, "Initialized")
        self.assertAlmostEqual(self.control.state.zero_signal_v, .011)
        self.assertEqual(len(self.ud.events), 5)
        self.assert_off()
        for pin in (0, 2, 3):
            self.assertNotIn((pin, 1), self.ud.events)
        self.begin()  # A physical request always repeats the safety checks.

    def test_retry_once_and_wait_for_new_fio5_sample(self):
        self.control.initialize()
        self.tick()
        self.tick(.5, signal=.21)
        self.assertEqual(self.control.state.phase, "Retrying")
        self.assertEqual(self.ud.events.count(("PWM", 65535)), 2)
        self.tick(.49, signal=.06)
        self.assertEqual(self.control.state.phase, "Retrying")
        self.tick(.02, signal=.06)
        self.assertEqual(self.control.state.phase, "Initialized")
        self.assert_off()

    def test_high_or_invalid_signal_blocks_physical_start(self):
        for signal in (.2, 10.01, float("nan"), None):
            with self.subTest(signal=signal):
                self.setUp()
                self.control.request(self.profile)
                self.tick()
                self.tick(.5, signal=signal)
                if self.control.state.phase == "Retrying":
                    self.tick(.5, signal=signal)
                self.assertIn("FIO5", self.control.state.error)
                for pin in (0, 2, 3):
                    self.assertNotIn((pin, 1), self.ud.events)
                self.assert_off()

    def test_settling_honors_cancel_disconnect_and_pressure_trip(self):
        for event in ("Stop", "USB", "Pressure"):
            with self.subTest(event=event):
                self.setUp()
                self.control.initialize()
                self.tick()
                with self.assertRaises(ValueError):
                    self.control.request(self.profile)
                if event == "Stop":
                    self.control.stop()
                elif event == "USB":
                    self.control.disconnect()
                else:
                    self.control.sensor(DUT, Reading(KELLER.trip_bar, "fake"), self.now)
                self.tick()
                expected = "Stopped" if event == "Stop" else "Fault"
                self.assertEqual(self.control.state.phase, expected)
                self.assert_off()

    def test_low_fio5_cannot_mask_bad_timer(self):
        self.control.initialize()
        self.tick()
        self.ud.counts = 51512
        self.tick(.5)
        self.assertIn("51512, expected 65535", self.control.state.error)
        self.assert_off()

    def test_completed_setup_expires_on_usb_disconnect(self):
        self.control.initialize()
        self.tick()
        self.tick(.5)
        self.control.disconnect()
        self.assertEqual(self.control.state.phase, "Idle")
        self.assert_off()

    def test_initial_direction_failure_is_not_hidden_by_shutdown(self):
        # A real loss of output direction must still block PWM and power.
        original = self.ud.get

        def readback(kind, channel, count=0):
            if kind == "DIGITAL_BIT_DIR" and channel in (0, 2) and self.ud.events:
                return 0
            return original(kind, channel, count)

        self.outputs.get = readback
        self.control.request(self.profile)
        self.tick()
        error = self.control.state.error
        self.assertIn("Pump setup failed", error)
        self.assertIn("FIO0 read IN low", error)
        self.assertIn("FIO2 read IN low", error)
        self.assertIn("shutdown unconfirmed", error)
        self.assertIn("retry also failed", error)
        self.assertFalse(self.ud.eAddGoGet.called)
        self.assertTrue(all(value == 0 for pin, value in self.ud.events))
        before = self.ud.events.copy()
        with self.assertRaisesRegex(ValueError, "Pump fault latched"):
            self.control.request(Profile(0, 50, .4, .4))
        self.assertEqual(self.ud.events, before)

    def test_rejects_invalid_references_and_raw_keller_trip(self):
        for params in [(20, 0), (float("nan"), 0), (10, -1), (10, KELLER.trip_bar),
                       (10, float("inf")), (10, float("-inf")), (10, float("nan"))]:
            with self.subTest(params=params), self.assertRaises(ValueError):
                Reference(*params, KELLER)

    def test_stable_keller_offset_allows_initialization_and_cycle(self):
        for baseline in (.4129, 1.0, -.01):
            with self.subTest(baseline=baseline):
                self.setUp()
                self.dut_zero = baseline
                self.tick()
                self.control.initialize(reviewed=self.control.review())
                self.tick()
                self.tick(.5)
                self.assertEqual(self.control.state.phase, "Initialized")
                self.assert_off()
                self.begin()
                ref = self.control.reference
                self.assertEqual(ref.dut_bar, baseline)
                self.assertAlmostEqual(ref.pressure(DUT, baseline), 0)
                self.assertAlmostEqual(ref.command_psi, (KELLER.command_bar - max(baseline, 0)) * PSI_PER_BAR)
                self.assertAlmostEqual(ref.trip_psi, (KELLER.trip_bar - max(baseline, 0)) * PSI_PER_BAR)
                self.control.stop()
                self.tick()
                self.assert_off()

    def test_dut_change_over_five_during_confirmation_recomputes_headroom(self):
        reviewed = self.control.review(self.profile)
        self.tick(output=6)
        self.control.request(self.profile, reviewed=reviewed)
        self.tick(output=7)
        self.assertEqual(self.control.state.phase, "Settling")
        self.assertAlmostEqual(self.control.reference.command_psi, reviewed.command_psi - 7)
        self.control.stop()
        self.tick()
        self.assert_off()

    def test_dut_trip_after_confirmation_latches_before_preparation(self):
        self.control.request(self.profile)
        self.control.sensor(DUT, Reading(28.0, "fake"), self.now + .01)
        self.tick()
        self.assertIn("KELLER reached the 28 bar trip", self.control.state.error)
        self.assertFalse(self.ud.events)

    def test_keller_offset_preserves_command_headroom(self):
        self.dut_zero = 1.5
        self.tick()
        with self.assertRaisesRegex(ValueError, "27.5 bar"):
            self.control.request(Profile(0, 270, .4, .4))
        self.assertFalse(self.ud.events)

    def test_bound_after_keller_offset(self):
        ref = self.control.review(Profile(0, 275, .4, .4))
        self.assertAlmostEqual(ref.command_psi, (27.5 - .1) * PSI_PER_BAR)
        self.assertAlmostEqual(ref.trip_psi, (28 - .1) * PSI_PER_BAR)
        with self.assertRaisesRegex(ValueError, "27.5 bar"):
            self.control.request(Profile(0, 276, .4, .4))
        self.assertFalse(self.ud.events)

    def test_raw_keller_trip_before_offset(self):
        self.begin()
        self.control.sensor(DUT, Reading(28.5, "fake"), self.now)
        self.tick()  # A later low sample must not erase the trip.
        self.assertIn("28.5 bar", self.control.state.error)
        self.assert_off()

    def test_no_output_until_fresh_zero_and_valid_profile(self):
        for args in [(0, 280, 1, 1), (0, 5, 11, 1)]:
            with self.assertRaises(ValueError):
                self.control.request(Profile(*args))
        self.control.request(self.profile)
        self.tick(fresh=False)
        self.assertEqual(self.control.state.phase, "Checking")
        self.tick(paros=7)
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertFalse(self.ud.events)

    def test_run_feedback_and_completion(self):
        self.begin()
        for i in range(1, 91):
            target = self.profile.target_at(i / 10)
            self.tick(paros=target, output=target, pa=target)
            if i == 35:
                self.assertLess(self.ud.counts, 65535)
                self.assertAlmostEqual(self.control.state.target, 10.08)
            if i == 73:
                self.assertEqual(self.control.state.phase, "Venting")
                self.assertEqual(self.ud.levels & 5, 1)
                self.assertEqual(self.ud.counts, 65535)
        self.assertEqual(self.control.state.phase, "Complete")
        self.assert_off()

    def test_stop_and_disconnect(self):
        self.begin()
        self.control.stop()
        self.tick()
        self.assertEqual(self.control.state.phase, "Stopped")
        self.assert_off()
        self.begin()
        self.control.disconnect()
        self.assert_off()
        self.tick()
        with self.assertRaises(ValueError):
            self.control.request(self.profile)

    def test_two_shallow_iterations_vent_and_reapproach_minimum(self):
        self.profile = Profile(1, 2, 2, 1, iterations=2)
        self.begin()
        ref = self.control.reference
        for iteration in (1, 2):
            self.assertEqual(self.control.state.phase, "Approaching")
            self.assertEqual(self.control.state.target, 0)
            for phase, depth in [("Falling", 1), ("Rising", 2), ("Rising", 1.5)]:
                self.tick(.5)
                state = self.control.state
                self.assertEqual((state.iteration, state.phase), (iteration, phase))
                self.assertAlmostEqual(state.target, 1.44 * depth)
                self.assertIs(self.control.reference, ref)
                self.assertEqual(self.ud.levels & 0x0D, 0x0D)
            self.tick(.5)
            state = self.control.state
            self.assertEqual((state.iteration, state.phase, state.elapsed), (iteration, "Venting", 1.5))
            self.assertEqual(state.vent_stage, "between" if iteration == 1 else "end")
            self.assertEqual(self.ud.levels & 0x0D, 0x09)
            self.assertEqual(self.ud.counts, 65535)
            for _ in range(3):
                self.tick(.5)
        self.assertEqual(self.control.state.phase, "Complete")
        self.assertEqual(self.control.state.iteration, 2)
        self.assertEqual(self.ud.events.count((2, 1)), 2)
        self.assert_off()

    def test_deep_continuous_keeps_timing_until_stopped(self):
        self.profile = Profile(10, 11, 2, 2, iterations=None)
        self.begin()
        for _ in range(10):
            self.tick(.5)
        for _ in range(17):
            self.tick(.75)
        state = self.control.state
        self.assertEqual((state.iteration, state.phase, state.elapsed), (13, "Rising", .75))
        self.assertAlmostEqual(state.target, 10.5 * 1.44)
        self.assertEqual(self.ud.events.count((2, 1)), 1)
        self.control.stop("Stop pump")
        self.tick(.25)  # Stop wins at the next iteration boundary.
        self.assertEqual(self.control.state.phase, "Stopped")
        self.assertEqual(self.control.state.iteration, 13)
        self.assert_off()
        prior = self.ud.events.copy()
        self.tick()
        self.assertEqual(self.ud.events, prior)

    def test_continuous_trip_in_later_iteration_cannot_restart(self):
        self.profile = Profile(0, 1, 2, 2, iterations=None)
        self.begin()
        for i in (1, 2):
            self.tick(.5)
            self.tick(.5)
            self.assertEqual(self.control.state.vent_stage, "between")
            self.assertEqual(self.control.state.iteration, i)
            for _ in range(3):
                self.tick(.5)
        self.tick(.5)
        self.assertEqual(self.control.state.iteration, 3)
        self.control.sensor(DUT, Reading(KELLER.trip_bar, "fake"), self.now)
        self.tick(.5)
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertIn("trip", self.control.state.error)
        self.assert_off()
        with self.assertRaisesRegex(ValueError, "fault latched"):
            self.control.request(self.profile)

    def test_stale_reading_ends_run(self):
        self.profile = Profile(0, 7, 1, 1)
        self.begin()
        for _ in range(10):
            self.tick(.5, fresh=False)
        self.assertIn("stale", self.control.state.error)
        self.assert_off()

    def test_loss_of_display_heartbeat(self):
        self.begin()
        for _ in range(3):
            self.tick(.5, display=False)
        self.assertIn("heartbeat", self.control.state.error)
        self.assert_off()

    def test_hard_trips_precede_next_write(self):
        for changes in ({"volts": 0}, {"paros": 410}, {"output": 410},
                        {"pa": 410}, {"paros": 51}, {"paros": float("nan")}):
            with self.subTest(changes=changes):
                self.setUp()
                self.begin()
                self.tick(**changes)
                self.assertEqual(self.control.state.phase, "Fault")
                self.assert_off()

    def test_usb_shutdown_failure_is_reported(self):
        self.begin()
        self.outputs.shutdown = Mock(side_effect=OSError("USB unavailable"))
        self.control.stop()
        self.tick()
        self.assertIn("shutdown unconfirmed", self.control.state.error)
        self.assertEqual(self.control.state.phase, "Fault")

    def test_conservative_trip_and_fresh_feedback(self):
        self.begin()
        self.control.sensor(DUT, Reading(KELLER.trip_bar, "fake"), self.now)
        self.tick()
        self.assertIn("28 bar", self.control.state.error)
        self.assert_off()

    def test_nonzero_minimum_and_paros_feedback(self):
        self.profile = Profile(10, 11, 2, 1)
        self.begin()
        for _ in range(12):
            self.tick(.5)
        self.assertEqual(self.control.state.phase, "Rising")
        self.assertAlmostEqual(self.control.state.target, 10.5 * 1.44)
        self.assertLess(self.control.command.offset, 0)
        self.assertEqual(self.control.state.feedback, 0)
        self.assertGreaterEqual(self.ud.counts, pwm_floor((KELLER.command_bar - .1) * PSI_PER_BAR))

    def test_default_cycle_remains_bounded_even_with_correction(self):
        self.profile = Profile(0, 130, .4, .4)
        self.begin()
        for i in range(1, 1306):
            target = self.profile.target_at(i * .5)
            self.tick(.5, paros=max(0, target - 3), pa=target, output=target)
            self.assertGreaterEqual(self.ud.counts, pwm_floor((KELLER.command_bar - .1) * PSI_PER_BAR))
        self.assertEqual(self.control.state.phase, "Complete")
        self.assert_off()

    def test_high_range_cycle_crosses_former_limit_and_finishes(self):
        self.profile = Profile(0, 270, 2, 2)
        self.begin()
        for i in range(1, 545):
            target = self.profile.target_at(i * .5)
            self.tick(.5, paros=target, output=target, pa=target)
            if i == 270:
                self.assertAlmostEqual(self.control.state.target, 388.8)
                self.assertEqual(self.control.state.phase, "Rising")
        self.assertEqual(self.control.state.phase, "Complete")
        self.assert_off()

    def test_elevated_dut_and_fio6_wait_for_initial_vent_without_an_immediate_fault(self):
        self.control.request(self.profile)
        self.tick(pa=6)
        self.tick(.5, pa=6, output=6)
        self.assertEqual(self.control.state.phase, "Powering")
        self.tick(.1, pa=6, output=6)
        self.tick(.7, pa=6, output=6)
        self.assertNotIn((2, 1), self.ud.events)
        self.tick(.6, pa=6, output=6)
        self.assertEqual(self.control.state.vent_stage, "start")
        for _ in range(4):
            self.tick(.5, pa=6, output=6)
        self.assertEqual(self.control.state.phase, "Venting")
        self.assertNotIn((2, 1), self.ud.events)
        for _ in range(3):
            self.tick(.5)
        self.assertEqual(self.control.state.phase, "Approaching")
        self.tick(pa=6, output=6)
        self.assertEqual(self.control.state.phase, "Falling")
        self.control.stop()
        self.tick()
        self.assert_off()

    def test_paros_rise_after_power_identifies_source_and_blocks_connection(self):
        self.control.request(self.profile)
        self.tick()
        self.tick(.5)
        self.tick(paros=6, pa=7, output=8)
        self.assertEqual(self.control.state.phase, "Fault")
        self.assertIn("PAROS rose 6.00 psi", self.control.state.error)
        self.assertIn("FIO6 7.00 psi", self.control.state.error)
        self.assertIn("DUT · KELLER", self.control.state.error)
        self.assertNotIn((2, 1), self.ud.events)
        self.assert_off()

    def test_paros_update_during_readback_precedes_connection(self):
        self.control.request(self.profile)
        self.tick()
        self.tick(.5)
        self.tick(.7)
        original = self.outputs.verify

        def verify(connected):
            original(connected)
            self.control.sensor("PAROS", Reading(16, "fake"), self.now)

        self.outputs.verify = verify
        self.tick(.7)
        self.assertNotIn((2, 1), self.ud.events)
        self.tick(fresh=False)
        self.assertIn("PAROS rose", self.control.state.error)
        self.assert_off()

    def test_monitor_trip_remains_active_during_power_up(self):
        self.control.request(self.profile)
        self.tick()
        self.tick(.5)
        self.tick(.1, pa=410)
        self.assertIn("FIO6", self.control.state.error)
        self.assertNotIn((2, 1), self.ud.events)
        self.assert_off()

    def test_fio6_can_settle_but_must_track_before_signal_enable(self):
        self.control.request(self.profile)
        self.tick()
        self.tick(.5)
        self.tick(.7, pa=60)
        self.assertEqual(self.control.state.phase, "Powering")
        self.tick(.7, pa=60)
        self.assertIn("FIO6 differs", self.control.state.error)
        self.assertNotIn((2, 1), self.ud.events)
        self.assert_off()

    def test_stuck_vent_is_a_fault(self):
        self.begin()
        for _ in range(48):
            self.tick(.5, pa=7)
        self.assertIn("Vent timeout", self.control.state.error)
        self.assert_off()

    def test_pressure_disconnect_does_not_auto_resume(self):
        self.begin()
        self.control.sensor("PAROS", None, self.now)
        self.tick()
        self.assertIn("disconnected", self.control.state.error)
        self.assert_off()
        before = self.ud.events.copy()
        self.tick()
        self.assertEqual(self.ud.events, before)

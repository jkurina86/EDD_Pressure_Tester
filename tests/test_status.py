"""Offline checks. These tests never open a serial port or USB device."""

from contextlib import contextmanager
import unittest
from unittest.mock import Mock, call

from devices import Reading
from devices.keller_dline import KELLER, Adapter, decode
from dut import DUT, DeviceUnderTest
from labjack_io import (ANALOG_PINS, CHANNELS, PA_INTERVAL, SLOW_INTERVAL,
                        analog_reading, monitor_inputs, read_pins, sample_pins)
from main import axis, vent_report
from monitor import Monitor, STALE_SECONDS, Status, Update
from pump_control import PumpState, VentReadings
from system.paros import paros_number, paros_query


class VentReportTests(unittest.TestCase):
    def test_manual_bleed_does_not_rewrite_powered_result(self):
        state = PumpState("Vent finished", manual_vent=True, elapsed=1.4,
                          vent_enable_seen=True, vent_trigger_psi=3.46,
                          vent_before=VentReadings(14.54, .3937, -4.24),
                          vent_latest=VentReadings(14.54, .3909, 3.14))
        statuses = {name: Status() for name in ("PAROS", DUT)}
        for name, value in (("PAROS", 9.71), (DUT, .065)):
            statuses[name].accept(Update(name, Reading(value, "test"), at=10, clock="18:46:00"))
        report = vent_report(state, statuses, 11, KELLER)
        powered, snapshot = report.split("Latest samples when this report opened")
        self.assertIn(f"Outside the ±5 psi vent warning band while enabled — {KELLER.label}", powered)
        self.assertIn(f"{KELLER.label}   0.3937 → 0.3909 bar", powered)
        self.assertIn("3.46 psi", powered)
        self.assertIn(f"{KELLER.label}   0.0650 bar   ·   18:46:00", snapshot)
        self.assertIn("9.71 psi", snapshot)
        self.assertNotIn("Vent finished", report)

    def test_missing_or_stale_data_does_not_suggest_pressure_release(self):
        dut = DeviceUnderTest("Test gauge", Mock(), 10, "Gauge")
        state = PumpState("Vent finished", manual_vent=True)
        statuses = {"PAROS": Status(Update("PAROS", None, "Disconnected", at=1)),
                    DUT: Status(Update(DUT, Reading(.06, "test"), at=1))}
        report = vent_report(state, statuses, 1 + STALE_SECONDS, dut)
        self.assertIn("Pressure release unverified", report)
        self.assertIn("No complete set", report)
        self.assertIn("PAROS   Offline", report)
        self.assertIn("DUT · Test gauge   Stale", report)
        self.assertNotIn("KELLER", report)
        self.assertNotIn("0.0600", report)


class ProtocolTests(unittest.TestCase):
    def test_paros_sample_and_command(self):
        port = Mock()
        port.read_until.return_value = b"*0001+9.84000000\r\n"
        self.assertEqual(paros_number(paros_query(port, "P3")), 9.84)
        port.write.assert_called_once_with(b"*0100P3\r\n")

    def test_paros_rejects_corrupt_readings(self):
        port = Mock()
        for packet in (b"*0001+9", b"*0002+9\r\n", b"*0001NaN\r\n", b"*0001UN=1\r\n"):
            port.read_until.return_value = packet
            with self.subTest(packet=packet), self.assertRaises((TimeoutError, ValueError)):
                paros_number(paros_query(port, "P3"))

    def test_keller_recorded_sample(self):
        bar, temp = decode(bytes.fromhex("40 7c 5a cd"))
        self.assertAlmostEqual(bar, 0.11353, places=5)
        self.assertAlmostEqual(temp, 21.4)

    def test_keller_checks_calibration(self):
        adapter = Adapter(None)
        words = ["03bc", "6c7e", "5985", "0000", "0000", "41f0", "0000"]
        adapter.query = Mock(side_effect=map(bytes.fromhex, words))
        adapter.verify_sensor()
        words[2] = "5984"
        adapter.query = Mock(side_effect=map(bytes.fromhex, words))
        with self.assertRaises(ValueError):
            adapter.verify_sensor()

    def test_keller_restores_adapter_after_error(self):
        adapter = Adapter(None)
        adapter.transfer = Mock()
        adapter.request = Mock(side_effect=[b"\xfe\x00", b"\xfe\x01", b"\xfe\x00"])
        with self.assertRaises(TimeoutError), adapter.i2c():
            raise TimeoutError
        self.assertEqual(adapter.transfer.call_args_list, [call([1, 1, 0]), call([1, 0, 0])])

    def test_keller_preserves_enabled_adapter(self):
        adapter = Adapter(None)
        adapter.transfer = Mock()
        adapter.request = Mock(return_value=b"\xfe\x01")
        with adapter.i2c():
            with self.assertRaises(ValueError):
                adapter.query(0xFF)
        adapter.transfer.assert_not_called()

    def test_labjack_preserves_pin_modes(self):
        def get(kind, channel, count=0):
            if kind == "AIN":
                self.assertEqual(channel, 5)
                return 0.356
            return {"DIGITAL_BIT_DIR": channel == 0, "DIGITAL_BIT_STATE": channel == 2,
                    "COUNTER_ENABLE": 0, "ANALOG_ENABLE_BIT": channel == 5,
                    "TIMER_MODE": 0}[kind]

        config = {"NUMBER_TIMERS_ENABLED": 1, "TIMER_COUNTER_PIN_OFFSET": 4}
        pins = read_pins(get, config.__getitem__)
        self.assertEqual([p.raw for p in pins[:6]], ["OUT Low", "IN Low", "IN High", "IN Low",
                                                     "PWM16", "0.356 V"])


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.analog = set()
        self.outputs = 0
        self.config = {"NUMBER_TIMERS_ENABLED": 0, "TIMER_COUNTER_PIN_OFFSET": 4}
        self.writes = []
        self.reads = []

    def get(self, kind, pin, count=0):
        if kind == "AIN":
            self.assertIn(pin, self.analog)
            self.reads.append(pin)
            return 1.0
        return {"DIGITAL_BIT_DIR": bool(self.outputs & (1 << pin)), "DIGITAL_BIT_STATE": pin >= 2,
                "COUNTER_ENABLE": 0, "TIMER_MODE": 0,
                "ANALOG_ENABLE_BIT": pin in self.analog}[kind]

    def put(self, pin, enabled):
        self.writes.append((pin, enabled))
        if enabled:
            self.analog.add(pin)
        else:
            self.analog.remove(pin)

    def test_mode_map_and_conversions(self):
        self.assertEqual([c.mode for c in CHANNELS],
                         ["OUT", "AIN", "OUT", "OUT", "PWM16", "AIN", "AIN", "AIN"])
        self.assertEqual(ANALOG_PINS, (1, 5, 6, 7))
        self.assertEqual((PA_INTERVAL, SLOW_INTERVAL), (0.1, 1.0))
        for pin, voltage, expected in [(1, .245, "24.50 °C"), (5, 1, "5.29 V"),
                                       (6, .25, "125.58 psi"), (7, 2, "24.51 V")]:
            self.assertEqual(analog_reading(lambda *args: voltage, pin).scaled, expected)

    def test_status_uses_individual_pin_readback_only_for_digital_lines(self):
        self.analog = {1, 5, 6, 7}
        self.outputs = 0x0D
        self.config["NUMBER_TIMERS_ENABLED"] = 1

        def read(kind, pin, count=0):
            if "DIGITAL" in kind:
                self.assertIn(kind, ("DIGITAL_BIT_DIR", "DIGITAL_BIT_STATE"))
                self.assertIn(pin, (0, 2, 3))
                self.assertEqual(count, 0)
                return float(kind == "DIGITAL_BIT_DIR")
            return self.get(kind, pin, count)

        pins = read_pins(read, self.config.get)
        self.assertEqual([pins[i].raw for i in (0, 2, 3, 4)],
                         ["OUT Low", "OUT Low", "OUT Low", "PWM16"])

    def test_only_inputs_enabled_and_restored(self):
        with self.assertRaises(TimeoutError):
            with monitor_inputs(self.get, self.config.get, self.put):
                self.assertEqual(self.writes, [(i, True) for i in (1, 5, 6, 7)])
                pins = sample_pins(self.get, self.config.get, (), True)
                sample_pins(self.get, self.config.get, pins, False)
                self.assertEqual(self.reads, [1, 5, 6, 7, 6])
                raise TimeoutError()
        self.assertEqual(self.analog, set())

    def test_preserve_active_outputs_timers_and_existing_analog(self):
        self.outputs = 1 << 1
        self.config["NUMBER_TIMERS_ENABLED"] = 2
        self.analog.add(6)
        with monitor_inputs(self.get, self.config.get, self.put):
            self.assertEqual(self.analog, {6})
        self.assertEqual(self.writes, [])
        self.assertEqual(self.analog, {6})

    def test_close_cannot_reset_new_pwm_by_restoring_inputs(self):
        with monitor_inputs(self.get, self.config.get, self.put):
            self.config["NUMBER_TIMERS_ENABLED"] = 1
        self.assertEqual(self.analog, {1, 5, 6, 7})
        self.assertEqual(self.writes, [(i, True) for i in (1, 5, 6, 7)])

    def test_partial_configuration_rolls_back(self):
        def fail_on_six(pin, enabled):
            if pin == 6:
                raise OSError("Disconnected")
            self.put(pin, enabled)

        with self.assertRaises(OSError), monitor_inputs(self.get, self.config.get, fail_on_six):
            self.fail("Incomplete configuration was accepted")
        self.assertEqual(self.analog, set())

    def test_signal_voltage_scaling_independent_of_pwm_mode(self):
        self.analog.add(5)
        self.assertIn("Signal voltage", CHANNELS[5].name)

        def get(kind, pin, count=0):
            if kind == "AIN" and pin == 5:
                return 1.874
            return self.get(kind, pin, count)

        for timers, mode in [(0, "IN"), (1, "PWM16")]:
            self.config["NUMBER_TIMERS_ENABLED"] = timers
            pins = read_pins(get, self.config.get)
            self.assertEqual(pins[4].mode, mode)
            self.assertEqual((pins[5].raw, pins[5].scaled), ("1.874 V", "10.01 V"))
        self.assertEqual(analog_reading(lambda *args: 0.435, 5).scaled, "2.24 V")


class MonitorTests(unittest.TestCase):
    def test_stale_and_offline_samples(self):
        status = Status()
        self.assertEqual(status.state(0), "Connecting")
        status.accept(Update("test", Reading(2, "test"), at=1))
        self.assertEqual(status.state(2), "Online")
        self.assertEqual(status.state(1 + STALE_SECONDS), "Stale")
        status.accept(Update("test", None, "Disconnected", at=10))
        self.assertEqual(status.state(10), "Offline")
        self.assertEqual(status.history[-1], (10, None))

    def test_retry_and_close(self):
        sessions = []

        @contextmanager
        def connect():
            try:
                sessions.append("open")
                if len(sessions) == 1:
                    raise OSError("Unplugged")
                yield lambda: Reading(1, "test")
            finally:
                sessions.append("closed")

        monitor = Monitor({"test": connect})
        monitor.start()
        try:
            self.assertEqual(monitor.updates.get(timeout=2).error, "Unplugged")
            monitor.refresh()
            self.assertEqual(monitor.updates.get(timeout=2).reading.value, 1)
        finally:
            monitor.close()
        self.assertEqual(sessions, ["open", "closed"] * 2)

    def test_axis_contains_all_readings(self):
        for values in ([0], [0.093, 0.094], [0, 30], [-1, 15], [10, 1122]):
            base, step = axis(values, 0.025)
            self.assertLessEqual(base, min(values))
            self.assertGreaterEqual(base + 4 * step, max(values))


if __name__ == "__main__":
    unittest.main()

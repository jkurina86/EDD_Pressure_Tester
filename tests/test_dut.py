"""Check pressure device selection and sampling without opening hardware."""

from contextlib import contextmanager, nullcontext
from unittest import TestCase
from unittest.mock import Mock

from devices import Reading
from devices.keller_dline import KELLER, Adapter, connect
from dut import DUT, DeviceUnderTest
from monitor import Monitor, U3


class DeviceUnderTestTests(TestCase):
    def test_keller_driver_adapts_pressure_and_temperature(self):
        self.assertIs(KELLER.connect, connect)
        adapter = Adapter(None)
        adapter.i2c = Mock(return_value=nullcontext())
        adapter.query = Mock(return_value=bytes.fromhex("40 7c 5a cd"))
        sample = adapter.read()
        adapter.query.assert_called_once_with(0xAC)
        self.assertAlmostEqual(sample.value, .11353, places=5)
        self.assertAlmostEqual(sample.temperature, 21.4)
        self.assertEqual(sample.connection, "USB HID  /  I²C 0x40")

    def test_keller_limit_uses_95_percent_of_30_bar_span(self):
        self.assertEqual(KELLER.full_scale_bar, 30)
        self.assertEqual(KELLER.limit_bar, 0.95 * KELLER.full_scale_bar)
        self.assertEqual((KELLER.command_bar, KELLER.trip_bar, KELLER.limit_bar), (27.5, 28, 28.5))
        KELLER.check_pressure(15)
        KELLER.check_pressure(27.999)
        with self.assertRaisesRegex(ValueError, "28 bar trip"):
            KELLER.check_pressure(28)
        with self.assertRaisesRegex(ValueError, r"28\.5 bar limit"):
            KELLER.check_pressure(28.5)

    def test_replacement_driver_uses_same_channel_and_releases_connection(self):
        closed = Mock()

        @contextmanager
        def connect():
            try:
                yield lambda: Reading(1.25, "test port")
            finally:
                closed()

        probe = DeviceUnderTest("Probe", connect, 100, "Gauge")
        monitor = Monitor(dut=probe, pump_enabled=True)
        self.assertIs(monitor.controller.dut, probe)
        self.assertIs(monitor.sources[DUT], connect)
        self.assertEqual(probe.limit_bar, 28.5)
        # Poll only this in-memory source once. The real instrument threads stay idle.
        monitor._wait = lambda *_: monitor.stopping.set()
        monitor._poll(DUT, monitor.sources[DUT])
        update = monitor.updates.get_nowait()
        self.assertEqual((update.device, update.reading), (DUT, Reading(1.25, "test port")))
        self.assertEqual(monitor.controller.sensors[DUT][1], 1.25)
        closed.assert_called_once()

    def test_no_dut_omits_reader_and_controller(self):
        monitor = Monitor(dut=None, pump_enabled=True)
        self.assertEqual(set(monitor.sources), {"PAROS", U3})
        self.assertIsNone(monitor.controller)

    def test_insufficient_range_allows_monitoring_only(self):
        gauge = DeviceUnderTest("Low pressure", Mock(), 1, "Gauge")
        monitor = Monitor(dut=gauge, pump_enabled=True)
        self.assertIn(DUT, monitor.sources)
        self.assertIsNone(monitor.controller)

    def test_invalid_scale_rejected_before_open(self):
        connect = Mock()
        for span in (float("inf"), float("nan"), 0, -1):
            with self.subTest(span=span), self.assertRaises(ValueError):
                DeviceUnderTest("Probe", connect, span, "Gauge")
        connect.assert_not_called()

"""Offline tests with a memory-only stand-in for the UD driver."""

import ctypes as ct
import struct
import unittest
from unittest.mock import Mock, patch

from labjack_io import monitor_inputs
from pump_io import PumpOutputs


class FakeUD:
    def __init__(self):
        self.eAddGoGet = Mock(side_effect=self.batch)
        self.eGetPtr = Mock(side_effect=self.transfer)
        self.reply = None
        self.config_mode = None
        self.next_pwm_reads = []
        self.events = []
        self.config = dict(NUMBER_TIMERS_ENABLED=0, TIMER_COUNTER_PIN_OFFSET=4,
                           TIMER_CLOCK_BASE=2)
        self.analog = {1, 5, 6, 7}
        self.counters = set()
        self.directions = 0
        self.levels = 0b11111100
        self.counts = None
        self.mode = None
        self.batch_error = None
        self.failed_writes = set()

    @staticmethod
    def check(code):
        if code:
            raise OSError(f"Fake UD failure {code}")

    def get(self, name, pin, count=0):
        return {
            "DIGITAL_BIT_DIR": bool(self.directions & (1 << pin)),
            "DIGITAL_BIT_STATE": bool(self.levels & (1 << pin)),
            "ANALOG_ENABLE_BIT": pin in self.analog, "COUNTER_ENABLE": pin in self.counters,
            "TIMER_MODE": self.mode,
        }[name]

    def transfer(self, handle, operation, channel, length, buffer):
        size = ct.cast(length, ct.POINTER(ct.c_double))
        if operation == 100:
            # The only permitted raw request is FC03, two words at 7100.
            packet = buffer.raw
            assert channel == 0 and size[0] == len(packet) == 14
            assert packet[:2] == b"\0\0" and self.reply is None
            assert packet[4:] == bytes.fromhex("00 00 00 06 ff 03 1b bc 00 02")
            mode = self.mode if self.config_mode is None else self.config_mode
            counts = self.next_pwm_reads.pop(0) if self.next_pwm_reads else self.counts
            self.reply = (packet[2:4] + bytes.fromhex("00 00 00 07 ff 03 04")
                          + struct.pack(">HH", int(mode), int(counts)))
        elif operation == 101:
            assert channel == 0 and size[0] >= len(self.reply)
            size[0] = len(self.reply)
            buffer.raw = self.reply
            self.reply = None
        else:
            raise AssertionError(operation)
        return 0

    def batch(self, handle, n, kinds, channels, values, x1, requests, go, results):
        self.events.append(tuple(zip(kinds, channels, values, strict=True)))
        self.config.update(NUMBER_TIMERS_ENABLED=1, TIMER_COUNTER_PIN_OFFSET=4,
                           TIMER_CLOCK_BASE=2)
        self.mode, self.counts = values[-2:]
        if self.batch_error == "request":
            requests[-1] = 11
        if self.batch_error == "execute":
            ct.cast(go, ct.POINTER(ct.c_long))[0] = 12
        if self.batch_error == "result":
            results[-1] = 13
        return 14 if self.batch_error == "overall" else 0

    def ePutS(self, handle, operation, pin, value, unused):
        if operation == b"LJ_ioPUT_DIGITAL_BIT":
            event = (pin, value)
        elif operation == b"LJ_ioPUT_TIMER_VALUE" and pin == 0:
            event = ("PWM", value)
        else:
            raise AssertionError(operation)
        self.events.append(event)
        if event in self.failed_writes:
            return 9
        if event[0] == "PWM":
            self.counts = value
        else:
            self.directions |= 1 << pin
            self.levels = (self.levels & ~(1 << pin)) | (value << pin)
        return 0

    def outputs(self):
        return PumpOutputs(self, 17, self.check, self.get, self.config.__getitem__)


class PumpTests(unittest.TestCase):
    def test_configio_reset_recovery_only_on_explicit_prepare(self):
        ud = FakeUD()
        ud.config["NUMBER_TIMERS_ENABLED"] = 1
        ud.directions, ud.levels = 0x0D, 0xF0
        ud.mode, ud.counts = 10, 51512
        ud.analog.clear()

        def set_analog(pin, on):
            ud.mode = 10  # ConfigIO resets enabled timers
            (ud.analog.add if on else ud.analog.remove)(pin)

        with monitor_inputs(ud.get, ud.config.__getitem__, set_analog):
            self.assertEqual(ud.mode, 10)
            self.assertFalse(ud.events)
            pump = ud.outputs()
            pump.prepare()
            self.assertEqual((ud.mode, ud.counts), (0, 65535))
            self.assertEqual(ud.levels & 0x0D, 0)
            pump.shutdown()
        self.assertEqual((ud.mode, ud.counts), (0, 65535))
        self.assertEqual(ud.analog, {1, 5, 6, 7})

    def test_never_take_unrelated_timer_or_recover_with_unverified_enables(self):
        for mode, lines, clock, offset in [(10, 8, 2, 4), (10, 13, 6, 4),
                                           (10, 13, 2, 5), (1, 13, 2, 4)]:
            with self.subTest(mode=mode, lines=lines, clock=clock, offset=offset):
                ud = FakeUD()
                ud.config.update(NUMBER_TIMERS_ENABLED=1, TIMER_CLOCK_BASE=clock,
                                 TIMER_COUNTER_PIN_OFFSET=offset)
                ud.directions, ud.levels, ud.mode = lines, 0xF0, mode
                with self.assertRaises(OSError):
                    ud.outputs().prepare()
                self.assertFalse(ud.events)

    def test_setup_diagnostics_name_failed_field_and_both_values(self):
        for field, value, message in (("mode", 10, "mode (PWM16) read 10, expected 0"),
                                      ("counts", 123, "count read 123, expected 65535")):
            with self.subTest(field=field):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                setattr(ud, field, value)
                with self.assertRaises(OSError) as failure:
                    pump.power()
                self.assertIn(message, str(failure.exception))
                self.assertNotIn((0, 1), ud.events)

    def test_bench_readback_conflicting_port_mask_does_not_trip_startup(self):
        ud = FakeUD()
        ud.directions = 0x0D
        ud.levels = 0xF0
        pump = ud.outputs()
        calls = []

        def bench_get(kind, pin, count=0):
            calls.append(kind)
            if kind == "DIGITAL_PORT_DIR":
                return 8.0  # U3-LV 1.46 reported 8 for width 8, not 13.
            if kind == "DIGITAL_PORT_STATE":
                return float(ud.levels)
            return ud.get(kind, pin, count)

        pump.get = bench_get
        pump.prepare()
        pump.shutdown()
        self.assertNotIn("DIGITAL_PORT_DIR", calls)
        self.assertEqual(ud.counts, 65535)
        self.assertEqual(ud.levels & 0x0D, 0)

    def test_invalid_bit_readbacks_block_setup(self):
        for query in ("DIGITAL_BIT_DIR", "DIGITAL_BIT_STATE"):
            for bad in (-1, 2, float("nan")):
                with self.subTest(query=query, bad=bad):
                    ud = FakeUD()
                    pump = ud.outputs()

                    def invalid(kind, pin, count=0):
                        if kind == query and pin == 2 and ud.events:
                            return bad
                        return ud.get(kind, pin, count)

                    pump.get = invalid
                    with self.assertRaisesRegex(OSError, "Invalid FIO2"):
                        pump.prepare()
                    self.assertFalse(ud.eAddGoGet.called)
                    self.assertTrue(all(v == 0 for _, v in ud.events))

    def test_no_implicit_actuation_and_zero_batch_then_standalone_write(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.shutdown()
        self.assertEqual(ud.events, [])
        pump.prepare()
        self.assertEqual(ud.events, [
            (2, 0), (0, 0), (3, 0),
            ((1000, 1003, 4), (1000, 1001, 22), (1000, 1000, 1),
             (2004, 0, 0), (2006, 0, 65535)),
            ("PWM", 65535),
        ])
        pump.verify_prepared()
        pump.power()
        pump.verify(connected=False)
        pump.connect()
        pump.verify(connected=True)
        pump.write(61000)
        pump.shutdown()
        pump.shutdown()
        self.assertEqual(ud.events[5:], [
            (3, 1), (0, 1), (2, 1), ("PWM", 61000),
            (2, 0), ("PWM", 65535), (0, 0), (3, 0),
        ])
        self.assertEqual(ud.directions, 0b1101)
        self.assertFalse(ud.levels & ud.directions)
        pump.prepare()  # The same owner may reuse its verified idle timer.
        pump.shutdown()

    def test_manual_initialization_defers_count_and_finishes_without_writing(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.prepare()
        initial = ud.events.copy()
        ud.eGetPtr.assert_not_called()
        pump.verify_prepared()
        pump.finish_initialization()
        self.assertEqual(ud.eGetPtr.call_count, 4)
        pump.shutdown()
        with self.assertRaises(RuntimeError):
            pump.power()
        self.assertEqual(ud.events, initial)
        self.assertEqual(ud.counts, 65535)
        self.assertEqual(ud.directions, 0x0D)
        self.assertFalse(ud.levels & 0x0D)
        pump.prepare()
        pump.finish_initialization()

    def test_live_timer_samples_are_not_pwm_config(self):
        ud = FakeUD()
        pump = ud.outputs()
        samples = iter((34405, 17846, 34447))

        def bench_get(kind, pin):
            return next(samples) if kind == "TIMER" else ud.get(kind, pin)

        pump.get = bench_get
        pump.prepare()
        pump.verify_prepared()
        pump.finish_initialization()
        self.assertEqual(next(samples), 34405)
        self.assertEqual(ud.levels & 0x0D, 0)

    def test_reopened_driver_mode_10_cannot_hide_foreign_pwm(self):
        for mode, counts in [(0, 65535), (0, 61000), (1, 65535)]:
            with self.subTest(mode=mode, counts=counts):
                ud = FakeUD()
                ud.directions, ud.levels = 0x0D, 0xF0
                ud.config["NUMBER_TIMERS_ENABLED"] = 1
                ud.mode, ud.config_mode, ud.counts = 10, mode, counts
                pump = ud.outputs()
                if (mode, counts) == (0, 65535):
                    pump.prepare()
                    pump.finish_initialization()
                    self.assertEqual(ud.levels & 0x0D, 0)
                else:
                    with self.assertRaisesRegex(OSError, "Timer 0"):
                        pump.prepare()
                    self.assertFalse(ud.events)

    def test_timer_config_fault_blocks_enables(self):
        for fault in ("mode", "transaction", "unit", "function", "bytes", "short",
                      "oversize", "send", "receive", "short write"):
            with self.subTest(fault=fault):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                pump.verify_prepared()

                def corrupt(handle, op, channel, length, buffer):
                    if op == 100 and fault in ("send", "short write"):
                        ct.cast(length, ct.POINTER(ct.c_double))[0] = 13
                        return 9 if fault == "send" else 0
                    if op == 101:
                        if fault == "short":
                            ud.reply = ud.reply[:-1]
                        elif fault == "oversize":
                            ud.reply += b"\x00"
                        else:
                            data = bytearray(ud.reply)
                            for name, index in (("mode", 10), ("transaction", 1), ("unit", 6),
                                                ("function", 7), ("bytes", 8)):
                                if fault == name:
                                    data[index] ^= 1
                            ud.reply = bytes(data)
                    ud.transfer(handle, op, channel, length, buffer)
                    return 9 if op == 101 and fault == "receive" else 0

                ud.eGetPtr.side_effect = corrupt
                with self.assertRaisesRegex(OSError, "shutdown unconfirmed"):
                    pump.power()
                self.assertEqual(ud.levels & 0x0D, 0)
                self.assertNotIn((3, 1), ud.events)
                self.assertNotIn((0, 1), ud.events)

    def test_one_retry_per_preparation_keeps_enables_low(self):
        ud = FakeUD()
        pump = ud.outputs()
        for _ in range(2):
            pump.prepare()
            start = len(ud.events)
            ud.counts = 123
            pump.retry_zero()
            pump.verify_prepared()
            pump.finish_initialization()
            self.assertEqual(ud.events[start:], [("PWM", 65535)])
            self.assertEqual(ud.counts, 65535)
            self.assertFalse(ud.levels & 0x0D)

    def test_second_retry_fails_and_shuts_down(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.prepare()
        pump.retry_zero()
        start = len(ud.events)
        with self.assertRaisesRegex(RuntimeError, "retry already used"):
            pump.retry_zero()
        self.assertEqual(ud.events[start:], [(2, 0), ("PWM", 65535), (0, 0), (3, 0)])

    def test_prepared_calls_require_prepare(self):
        ud = FakeUD()
        pump = ud.outputs()
        for call in (pump.retry_zero, pump.verify_prepared, pump.finish_initialization):
            with self.subTest(method=call.__name__), self.assertRaises(RuntimeError):
                call()
        self.assertEqual(ud.events, [])

    def test_retry_checks_assignment_and_low_lines_before_write(self):
        for problem in ("mode", "configured mode", "offset", "level"):
            with self.subTest(problem=problem):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                if problem == "mode":
                    ud.mode = 10
                elif problem == "configured mode":
                    ud.config_mode = 1
                elif problem == "offset":
                    ud.config["TIMER_COUNTER_PIN_OFFSET"] = 5
                else:
                    ud.levels |= 1 << 2
                start = len(ud.events)
                with self.assertRaises(OSError):
                    pump.retry_zero()
                self.assertEqual(ud.events[start], (2, 0))  # shutdown before any PWM
                if problem != "level":
                    self.assertNotIn(("PWM", 65535), ud.events[start:])
                self.assertFalse(ud.levels & 0x0D)

    def test_manual_checks_recheck_count_and_report_changed_values(self):
        for action in ("verify_prepared", "finish_initialization", "power"):
            with self.subTest(action=action):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                pump.verify_prepared()
                ud.counts = 321
                with self.assertRaisesRegex(OSError, "Timer 0 count read 321, expected 65535"):
                    getattr(pump, action)()
                self.assertNotIn((3, 1), ud.events)
                self.assertEqual(ud.counts, 65535)
                self.assertFalse(ud.levels & 0x0D)

    def test_standalone_write_error_shuts_down_during_prepare_or_retry(self):
        for action in ("prepare", "retry_zero"):
            with self.subTest(action=action):
                ud = FakeUD()
                pump = ud.outputs()
                if action == "retry_zero":
                    pump.prepare()
                ud.failed_writes.add(("PWM", 65535))
                with self.assertRaisesRegex(OSError, "Fake UD failure 9"):
                    getattr(pump, action)()
                self.assertEqual(ud.events[-4:], [(2, 0), ("PWM", 65535), (0, 0), (3, 0)])
                self.assertFalse(ud.levels & 0x0D)

    def test_enable_fault_immediately_after_standalone_write_stops_setup(self):
        for action in ("prepare", "retry_zero"):
            with self.subTest(action=action):
                ud = FakeUD()
                pump = ud.outputs()
                if action == "retry_zero":
                    pump.prepare()
                write = ud.ePutS

                def unexpected_enable(*args):
                    status = write(*args)
                    if ud.events[-1] == ("PWM", 65535):
                        ud.levels |= 1 << 3
                    return status

                ud.ePutS = unexpected_enable
                with self.assertRaisesRegex(OSError, "FIO3 read OUT high, expected OUT low"):
                    getattr(pump, action)()
                self.assertFalse(ud.levels & 0x0D)

    def test_refuses_foreign_resources_without_writing(self):
        for conflict in ("counter", "timer", "analog", "enable", "FIO4", "monitor"):
            with self.subTest(conflict=conflict):
                ud = FakeUD()
                if conflict == "counter":
                    ud.counters.add(1)
                elif conflict == "timer":
                    ud.config.update(NUMBER_TIMERS_ENABLED=1, TIMER_COUNTER_PIN_OFFSET=8)
                elif conflict == "analog":
                    ud.analog.add(0)
                elif conflict == "enable":
                    ud.directions |= 1 << 2
                elif conflict == "FIO4":
                    ud.directions |= 1 << 4
                else:
                    ud.analog.remove(6)
                pump = ud.outputs()
                with self.assertRaises(OSError):
                    pump.prepare()
                pump.shutdown()
                self.assertEqual(ud.events, [])

    def test_new_session_only_reuses_minimum_timer_with_enables_low(self):
        ud = FakeUD()
        first = ud.outputs()
        first.prepare()
        first.shutdown()
        second = ud.outputs()
        second.prepare()
        second.shutdown()
        ud.counts = 55000
        prior = ud.events.copy()
        with self.assertRaises(OSError):
            ud.outputs().prepare()
        self.assertEqual(ud.events, prior)

    def test_vent_keeps_power_but_disconnects_command(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.prepare()
        pump.power()
        pump.connect()
        pump.write(61000)
        pump.vent()
        self.assertEqual(ud.events[-2:], [(2, 0), ("PWM", 65535)])
        self.assertEqual(ud.levels & 0b1101, 0b1001)
        pump.verify(connected=False)
        pump.shutdown()
        self.assertFalse(ud.levels & ud.directions)

    def test_failed_vent_still_attempts_shutdown(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.prepare()
        pump.power()
        pump.connect()
        ud.failed_writes.add((2, 0))
        with self.assertRaisesRegex(OSError, "shutdown unconfirmed"):
            pump.vent()
        self.assertEqual(ud.events[-3:], [("PWM", 65535), (0, 0), (3, 0)])

    def test_all_driver_error_sources_block_power(self):
        for failure in ("request", "execute", "result", "overall"):
            with self.subTest(failure=failure):
                ud = FakeUD()
                ud.batch_error = failure
                pump = ud.outputs()
                with self.assertRaisesRegex(OSError, "Fake UD"):
                    pump.prepare()
                with self.assertRaises(RuntimeError):
                    pump.power()
                self.assertEqual(ud.events[-4:], [(2, 0), ("PWM", 65535), (0, 0), (3, 0)])
                self.assertNotIn((0, 1), ud.events)

    def test_power_and_connection_require_order_and_readback(self):
        ud = FakeUD()
        pump = ud.outputs()
        with self.assertRaises(RuntimeError):
            pump.power()
        pump.prepare()
        with self.assertRaises(RuntimeError):
            pump.connect()
        pump.prepare()
        pump.power()
        ud.levels &= ~(1 << 3)
        with self.assertRaises(OSError):
            pump.connect()
        self.assertNotIn((2, 1), ud.events)
        self.assertFalse(ud.levels & ud.directions)

    def test_rejects_invalid_counts_and_shuts_down(self):
        for invalid in (True, False, 0, -1, 65536, 1.0, "1", None):
            with self.subTest(counts=invalid):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                pump.power()
                pump.connect()
                with self.assertRaises(ValueError):
                    pump.write(invalid)
                self.assertEqual(ud.events[8:], [(2, 0), ("PWM", 65535), (0, 0), (3, 0)])

    def test_previous_pwm_read_back_once_during_a_change(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.prepare()
        pump.power()
        pump.connect()
        for previous, target in ((65528, 65525), (65525, 65528)):
            pump.write(previous)
            start = len(ud.events)
            # Pre-write check, immediate U3 reply, then a fresh register read.
            ud.next_pwm_reads = [previous, previous, target]
            with patch("pump_io.perf_counter", side_effect=[0, .0005, .002, .003]), \
                    patch("pump_io.sleep") as wait:
                pump.write(target)
            wait.assert_called_once_with(.0015)
            self.assertEqual(ud.next_pwm_reads, [])
            self.assertEqual(ud.events[start:], [("PWM", target)])
            pump.verify(connected=True)
        pump.shutdown()

    def test_only_previous_verified_count_gets_one_recheck(self):
        for first, second in ((65524, None), (65526, None), (65528, 65528), (65528, 65526)):
            with self.subTest(first=first, second=second):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                pump.power()
                pump.connect()
                pump.write(65528)
                start = len(ud.events)
                ud.next_pwm_reads = [65528, first]
                if second is not None:
                    ud.next_pwm_reads.append(second)
                with patch("pump_io.perf_counter", return_value=0), patch("pump_io.sleep") as wait:
                    with self.assertRaisesRegex(OSError, f"count read {second or first}, expected 65525"):
                        pump.write(65525)
                self.assertEqual(wait.call_count, int(second is not None))
                self.assertEqual(ud.events[start:], [
                    ("PWM", 65525), (2, 0), ("PWM", 65535), (0, 0), (3, 0),
                ])
                self.assertFalse(ud.levels & ud.directions)

    def test_pwm_recheck_deadline_before_and_after_usb_read(self):
        for times in ([0, .0005, .012, .012], [0, .0005, .002, .012]):
            with self.subTest(times=times):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                pump.power()
                pump.connect()
                pump.write(65528)
                ud.next_pwm_reads = [65528, 65528]  # Next fresh read would match.
                with patch("pump_io.perf_counter", side_effect=times), patch("pump_io.sleep"):
                    with self.assertRaisesRegex(TimeoutError, "recheck timed out"):
                        pump.write(65525)
                self.assertFalse(ud.levels & ud.directions)
                self.assertEqual(ud.counts, 65535)

    def test_bad_recheck_packet_cannot_confirm_duty(self):
        for failure in ("mode", "transaction", "USB"):
            with self.subTest(failure=failure):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                pump.power()
                pump.connect()
                pump.write(65528)
                ud.next_pwm_reads = [65528, 65528]
                reads = 0

                def bad_recheck(handle, operation, channel, length, buffer):
                    nonlocal reads
                    if operation == 101 and ud.counts == 65525:
                        reads += 1
                        if reads == 2:
                            if failure == "USB":
                                ud.reply = None
                                return 9
                            index = 10 if failure == "mode" else 1
                            packet = bytearray(ud.reply)
                            packet[index] ^= 1
                            ud.reply = bytes(packet)
                    return ud.transfer(handle, operation, channel, length, buffer)

                ud.eGetPtr.side_effect = bad_recheck
                with patch("pump_io.perf_counter", return_value=0), patch("pump_io.sleep"):
                    with self.assertRaisesRegex(OSError, "configured mode|stale|Fake UD"):
                        pump.write(65525)
                self.assertEqual(ud.events.count(("PWM", 65525)), 1)
                self.assertFalse(ud.levels & ud.directions)
                self.assertEqual(ud.counts, 65535)

    def test_stale_config_after_write_disconnects_and_requests_minimum(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.prepare()
        pump.power()
        pump.connect()

        def frozen_value(handle, operation, channel, length, buffer):
            if operation == 101:
                ud.reply = ud.reply[:-2] + b"\xff\xff"
            return ud.transfer(handle, operation, channel, length, buffer)

        ud.eGetPtr.side_effect = frozen_value
        with patch("pump_io.perf_counter", return_value=0), patch("pump_io.sleep"):
            with self.assertRaisesRegex(OSError, "count read 65535, expected 61000"):
                pump.write(61000)
        self.assertEqual(ud.events[-5:], [
            ("PWM", 61000), (2, 0), ("PWM", 65535), (0, 0), (3, 0),
        ])
        self.assertFalse(ud.levels & ud.directions)

    def test_changed_timer_readback_blocks_next_command(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.prepare()
        pump.power()
        pump.connect()
        ud.counts = 32100
        with self.assertRaises(OSError):
            pump.write(51000)
        self.assertNotIn(("PWM", 51000), ud.events)
        self.assertEqual(ud.counts, 65535)
        self.assertFalse(ud.levels & ud.directions)

    def test_lost_timer_or_monitor_prevents_enable(self):
        for failure in ("clock", "mode", "FIO4", "FIO7"):
            with self.subTest(failure=failure):
                ud = FakeUD()
                pump = ud.outputs()
                pump.prepare()
                if failure == "clock":
                    ud.config["TIMER_CLOCK_BASE"] = 6
                elif failure == "mode":
                    ud.mode = 1
                elif failure == "FIO4":
                    ud.analog.add(4)
                else:
                    ud.analog.remove(7)
                with self.assertRaises(OSError):
                    pump.power()
                self.assertNotIn((3, 1), ud.events)
                self.assertNotIn((0, 1), ud.events)
                self.assertFalse(ud.levels & ud.directions)

    def test_failed_shutdown_attempts_all_steps_and_can_retry(self):
        ud = FakeUD()
        pump = ud.outputs()
        pump.prepare()
        pump.power()
        pump.connect()
        pump.write(51000)
        ud.failed_writes = {(2, 0), ("PWM", 65535), (0, 0)}
        with self.assertRaisesRegex(OSError, "signal off.*minimum PWM.*power off.*readback"):
            pump.shutdown()
        self.assertEqual(ud.events[-4:], [(2, 0), ("PWM", 65535), (0, 0), (3, 0)])
        ud.failed_writes.clear()
        pump.shutdown()
        self.assertEqual(ud.counts, 65535)
        self.assertFalse(ud.levels & ud.directions)


if __name__ == "__main__":
    unittest.main()

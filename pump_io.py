"""Output adapter for the test.ctl wiring.

The caller owns a verified U3-LV handle, its input monitor, interlocks, pressure
limits and timing. Use exclusively on that handle's owner thread. No discovery,
opening, registration or output change occurs on import or construction.
Digital readback cannot prove isolation, valve position or depressurization.
"""

from contextlib import contextmanager
import ctypes as ct
import struct
from time import perf_counter, sleep

from labjack_io import is_high, is_output, pin_modes, reset_timer_on_fio4


_POWER, _SIGNAL, _DOG = 0, 2, 3
_POWERED = (1 << _POWER) | (1 << _DOG)
_ENABLES = _POWERED | (1 << _SIGNAL)
_ZERO = 65535  # Minimum high time, one count per 65536
# PWM16 at 48 MHz has a 1.365 ms period. Allow one fresh read past a
# rollover, within a small fraction of the 100 ms control interval.
# https://support.labjack.com/docs/2-9-1-1-pwm-output-16-bit-mode-0-u3-datasheet
_RECHECK_AFTER = 0.002
_RECHECK_LIMIT = 0.010
_MODES = ("OUT", "AIN", "OUT", "OUT", "PWM16", "AIN", "AIN", "AIN")

# LabJackUD.h 3.53 constants. SETUP_PWM batches all five operations together.
# https://support.labjack.com/docs/4-1-6-timers-counters-u3-datasheet
_PUT_CONFIG, _PUT_TIMER_MODE, _PUT_TIMER_VALUE = 1000, 2004, 2006
_RAW_OUT, _RAW_IN = 100, 101
_TIMER_SETUP = (
    (_PUT_CONFIG, 1003, 4),    # TIMER_COUNTER_PIN_OFFSET, FIO4
    (_PUT_CONFIG, 1001, 22),   # TIMER_CLOCK_BASE, 48 MHz (U3 LJ_tcSYS)
    (_PUT_CONFIG, 1000, 1),    # NUMBER_TIMERS_ENABLED
    (_PUT_TIMER_MODE, 0, 0),   # PWM16
    (_PUT_TIMER_VALUE, 0, _ZERO),
)


class PumpOutputs:
    def __init__(self, ud, handle, check, get, config):
        self.ud, self.handle, self.check = ud, handle, check
        self.get, self.config = get, config
        self._stage = "idle"
        self._timer = False
        self._counts = _ZERO
        self._retried_zero = False
        self._transaction = 0

    def _bit(self, pin, enabled):
        self.check(self.ud.ePutS(self.handle, b"LJ_ioPUT_DIGITAL_BIT", pin, int(enabled), 0))

    def _set_counts(self, counts):
        self.check(self.ud.ePutS(self.handle, b"LJ_ioPUT_TIMER_VALUE", 0, counts, 0))
        self._counts = counts

    def _configure_timer(self):
        # eAddGoGet performs one request group and returns per-request errors.
        # Driver errors can leave partial changes. Keep the signal disconnected.
        batch = self.ud.eAddGoGet
        number, value = ct.c_long, ct.c_double
        ptr = ct.POINTER(number)
        batch.argtypes = [number, number, ptr, ptr, ct.POINTER(value), ptr, ptr, ptr, ptr]
        batch.restype = number
        n = len(_TIMER_SETUP)
        longs = number * n
        kinds, channels, values = zip(*_TIMER_SETUP)
        requests, go, results = longs(), number(), longs()
        self._timer = True  # Include an uncertain submission in shutdown.
        code = batch(self.handle, n, longs(*kinds), longs(*channels), (value * n)(*values),
                     longs(), requests, ct.byref(go), results)
        for error in (*requests, go.value, *results, code):
            self.check(error)
        self._counts = _ZERO

    def _check_lines(self, levels):
        problems = []
        for pin in (_POWER, _SIGNAL, _DOG):
            output = is_output(self.get, pin)
            high = is_high(self.get, pin)
            wanted = bool(levels & (1 << pin))
            if not output or high != wanted:
                mode = "OUT" if output else "IN"
                level = "high" if high else "low"
                expected = "high" if wanted else "low"
                problems.append(f"FIO{pin} read {mode} {level}, expected OUT {expected}")
        if problems:
            raise OSError(". ".join(problems))

    def _verify_timer_assignment(self):
        self._expect("enabled timer count", self.config("NUMBER_TIMERS_ENABLED"), 1)
        self._expect("timer pin offset", self.config("TIMER_COUNTER_PIN_OFFSET"), 4)
        self._expect("FIO4 analog enable", self.get("ANALOG_ENABLE_BIT", 4), 0)
        self._expect("Timer 0 mode (PWM16)", self.get("TIMER_MODE", 0), 0)

    def _verify_configuration(self, levels):
        self._check_lines(levels)
        self._verify_timer_assignment()
        self._expect("48 MHz clock base", self.config("TIMER_CLOCK_BASE"), 2)
        for pin, mode in enumerate(pin_modes(self.get, self.config)):
            self._expect(f"FIO{pin} mode", mode, _MODES[pin])

    def _verify(self, levels):
        self._verify_configuration(levels)
        self._verify_count()

    @staticmethod
    def _expect(field, actual, expected):
        if actual != expected:
            raise OSError(f"U3 {field} read {actual}, expected {expected}")

    def _timer_config(self):
        """Read Timer 0 mode and value on the existing, single-owner USB handle."""
        # GET_TIMER varied even in PWM16 on U3-LV firmware 1.46. Read the two
        # configuration words as LabJackPython's U3.exportConfig does instead.
        # https://support.labjack.com/docs/ud-modbus-old-deprecated
        transfer = self.ud.eGetPtr
        transfer.argtypes = [ct.c_long, ct.c_long, ct.c_long, ct.POINTER(ct.c_double),
                             ct.c_void_p]
        transfer.restype = ct.c_long
        self._transaction = (self._transaction + 1) & 0xffff
        # Two USB prefix bytes, Modbus TCP header, FC03 (read only), 7100–7101.
        request = struct.pack(">2xHHHBBHH", self._transaction, 0, 6, 0xff, 3, 7100, 2)
        outgoing = ct.create_string_buffer(request, len(request))
        size = ct.c_double(len(request))
        self.check(transfer(self.handle, _RAW_OUT, 0, ct.byref(size), outgoing))
        self._expect("Timer 0 request length", size.value, len(request))

        reply = ct.create_string_buffer(64)
        size = ct.c_double(len(reply))
        self.check(transfer(self.handle, _RAW_IN, 0, ct.byref(size), reply))
        # Reject a stale transaction, exception reply or partial payload.
        header = struct.pack(">HHHBBB", self._transaction, 0, 7, 0xff, 3, 4)
        self._expect("Timer 0 reply length", size.value, len(header) + 4)
        if reply.raw[:len(header)] != header:
            raise OSError("Invalid or stale U3 Timer 0 configuration reply")
        return struct.unpack_from(">HH", reply, len(header))

    def _configured_pwm(self):
        mode, counts = self._timer_config()
        self._expect("Timer 0 configured mode (PWM16)", mode, 0)
        return counts

    def _verify_count(self):
        self._expect("Timer 0 count", self._configured_pwm(), self._counts)

    def _verify_update(self, previous):
        """Only a just-written command can briefly read as its verified predecessor."""
        written = perf_counter()
        actual = self._configured_pwm()
        context = f"after PWM write from {previous}"
        if actual == previous and previous != self._counts:
            # A first reply can precede the next PWM rollover. Never resend
            # the command or accept a near match. Both replies must be PWM16.
            remaining = _RECHECK_AFTER - (perf_counter() - written)
            if remaining > 0:
                sleep(remaining)
            deadline = written + _RECHECK_LIMIT
            if perf_counter() < deadline:
                actual = self._configured_pwm()
            if perf_counter() >= deadline:
                raise TimeoutError(f"U3 Timer 0 recheck timed out ({previous} to {self._counts})")
            context = f"after rechecking previous PWM {previous}"
        if actual != self._counts:
            raise OSError(f"U3 Timer 0 count read {actual}, expected {self._counts} ({context})")

    @contextmanager
    def _guard(self, expected):
        try:
            if self._stage != expected:
                raise RuntimeError(f"Expected pump {expected}, found {self._stage}")
            yield
        except Exception as original:
            stage = self._stage
            try:
                self.shutdown()
            except Exception as shutdown:
                # Preserve the initiating failure even when cleanup fails.
                task = "setup" if stage in ("idle", "preparing", "prepared") else "control"
                raise OSError(f"Pump {task} failed ({stage}). {original}\n{shutdown}") from original
            raise

    def prepare(self, *, manual_vent=False):
        """Set minimum duty with enables low. The caller times the settling interval."""
        with self._guard("idle"):
            # Refuse ownership of an unrelated output, timer or counter.
            modes = pin_modes(self.get, self.config)
            for pin in (_POWER, _SIGNAL, _DOG):
                off = modes[pin] == "OUT" and not is_high(self.get, pin)
                if modes[pin] != "IN" and not off:
                    raise OSError(f"FIO{pin} already in use")
            if any(modes[p] != "AIN" for p in (1, 5, 6, 7)):
                raise OSError("Pump requires configured monitoring inputs")
            if any(self.get("COUNTER_ENABLE", n) for n in (0, 1)):
                raise OSError("U3 counters already in use")
            # A previous session may leave verified minimum PWM, or ConfigIO
            # may have reset the same timer to system time (mode 10). Only an
            # explicit prepare can initialize it again with all enables low.
            if self._timer or modes == _MODES:
                self._verify(0)
                self._timer = True
            elif self.config("NUMBER_TIMERS_ENABLED") or modes[4] != "IN":
                if not reset_timer_on_fio4(self.get, self.config, modes):
                    raise OSError("FIO4 or U3 timers already in use")
                # A fresh UD handle can report mode 10 for a retained PWM.
                # Don't overwrite a different timer or a non-minimum command.
                mode, counts = self._timer_config()
                if mode != 10:
                    self._expect("Timer 0 configured mode (PWM16)", mode, 0)
                    self._expect("Timer 0 count", counts, _ZERO)

            self._stage = "preparing"
            for pin in (_SIGNAL, _POWER, _DOG):
                self._bit(pin, False)
            self._check_lines(0)
            # VENT calls setPressure(0,2) on an already configured timer.
            # Bootstrap an unconfigured or reset timer with enables low.
            if not manual_vent or not self._timer:
                self._configure_timer()
            self._set_counts(_ZERO)
            self._check_lines(0)
            self._retried_zero = False
            self._stage = "prepared"

    def retry_zero(self, *, reset_timer=False):
        """Repeat minimum duty or run VENT's SETUP_PWM recovery, once per attempt."""
        with self._guard("prepared"):
            if self._retried_zero:
                raise RuntimeError("Minimum PWM retry already used")
            self._verify_configuration(0)
            self._configured_pwm()  # Never overwrite a different mode.
            if reset_timer:
                self._configure_timer()
            else:
                self._set_counts(_ZERO)
            self._check_lines(0)
            self._retried_zero = True

    def verify_prepared(self):
        """Confirm minimum duty and all enables low after settling."""
        with self._guard("prepared"):
            self._verify(0)

    def finish_initialization(self):
        """Conclude manual initialization with verified PWM and enables left low."""
        with self._guard("prepared"):
            self._verify(0)
            self._stage = "idle"

    def power(self):
        with self._guard("prepared"):
            self._verify(0)
            self._bit(_DOG, True)
            self._check_lines(1 << _DOG)
            self._bit(_POWER, True)
            self._verify(_POWERED)
            self._stage = "powered"

    def connect(self):
        with self._guard("powered"):
            self._verify(_POWERED)
            self._bit(_SIGNAL, True)
            self._verify(_ENABLES)
            self._stage = "connected"

    def verify(self, connected: bool):
        with self._guard("connected" if connected else "powered"):
            self._verify(_ENABLES if connected else _POWERED)

    def write(self, counts):
        with self._guard("connected"):
            if type(counts) is not int or not 1 <= counts <= _ZERO:
                raise ValueError("PWM count must be an integer from 1 to 65535")
            self._verify(_ENABLES)
            previous = self._counts
            self._set_counts(counts)
            self._verify_update(previous)

    def vent(self):
        """Disconnect command and request minimum duty while still powered."""
        with self._guard("connected"):
            self._bit(_SIGNAL, False)
            self._set_counts(_ZERO)
            self._verify(_POWERED)
            self._stage = "powered"

    def shutdown(self):
        """Request isolation and minimum PWM. Leave all three enables driven low."""
        if self._stage == "idle":
            return
        self._stage = "stopping"
        errors = []

        def attempt(action, fn, *args):
            try:
                fn(*args)
            except Exception as exc:
                errors.append(f"{action} ({exc})")

        def zero_timer():
            self._verify_timer_assignment()
            self._configured_pwm()
            self._set_counts(_ZERO)

        attempt("signal off", self._bit, _SIGNAL, False)
        if self._timer:
            attempt("minimum PWM", zero_timer)
        attempt("power off", self._bit, _POWER, False)
        attempt("watchdog off", self._bit, _DOG, False)
        attempt("readback", self._verify if self._timer else self._check_lines, 0)
        if errors:
            raise OSError("Pump shutdown unconfirmed. " + ", ".join(errors))
        self._stage = "idle"

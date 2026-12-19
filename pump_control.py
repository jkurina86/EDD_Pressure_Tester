"""Operator-requested initialization, venting and pressure cycles on the U3 worker."""

from dataclasses import dataclass, replace
import math
from threading import Lock
import time

from calibration_profile import CalibrationPlan
from dut import DUT, MARGIN_BAR, PSI_PER_BAR, DeviceUnderTest
from labjack_io import ATMOSPHERE_PSI
from prawler_profile import PSI_PER_METER, Profile, pwm_floor, timer_counts
from prawler_run import PressureCommand


PRESSURE_CHANNELS = ("PAROS", DUT)
FEEDBACK_MS = 500
FEEDBACK_SECONDS = FEEDBACK_MS / 1000
STALE_SECONDS = 2
# Limit target travel per feedback timeout to the command-to-trip margin.
MAX_RATE = MARGIN_BAR * PSI_PER_BAR / PSI_PER_METER / STALE_SECONDS
ZERO_BAND = 5.0  # VENT threshold, psi
PAROS_START_BAND = 5.0  # PAROS feedback only, in psi.
MIN_MONITOR_PSI = -5.0  # Existing lower bound for the scaled PA monitor.
TRACKING_BAND = 50.0  # CLASS_SETTINGS.kMAXPRESSDIFF, psi
SETTLE_SECONDS = 0.5  # SETUP_LJ, after each explicit 65535 write
ZERO_SIGNAL_V = 0.2  # Scaled FIO5 threshold in SETUP_LJ
VENT_ZERO_SECONDS = 0.1  # CLASS_LJ_PA.setPressure(0,2)
VENT_RESET_V = 1.0       # VENT line 36, scaled FIO5
VENT_BOOT_SECONDS = 0.35
VENT_POLL_SECONDS = 0.25
VENT_HOLD_SECONDS = 1.0
PROFILE_VENT_TIMEOUT = 15.0
VENT_RISE_PSI = 1.0  # Abort if either transducer rises above its lowest vent reading by more.


def check_paros_start(value):
    if not abs(value - ATMOSPHERE_PSI) <= PAROS_START_BAND:
        raise ValueError(f"PAROS outside the starting band around {ATMOSPHERE_PSI:g} psi.")


@dataclass(frozen=True)
class Reference:
    """Fresh readings at the operator-confirmed, depressurized surface."""

    paros: float
    dut_bar: float
    dut: DeviceUnderTest

    def __post_init__(self):
        check_paros_start(self.paros)
        self.dut.check_pressure(self.dut_bar)

    @property
    def reserved_bar(self):
        # A negative sensor offset must never increase the allowable pressure.
        return max(0.0, self.dut_bar)

    @property
    def command_psi(self):
        return (self.dut.command_bar - self.reserved_bar) * PSI_PER_BAR

    @property
    def trip_psi(self):
        return (self.dut.trip_bar - self.reserved_bar) * PSI_PER_BAR

    def validate(self, profile):
        if self.command_psi <= 0:
            raise ValueError(f"{self.dut.name} is at or above the {self.dut.command_bar:g} bar command limit.")
        if profile.maximum > self.command_psi / PSI_PER_METER:
            raise ValueError(f"Pump maximum is {self.command_psi / PSI_PER_METER:.2f} m "
                             f"at this starting pressure ({self.dut.command_bar:g} bar including offset).")
        if max(profile.fall_rate, profile.rise_rate) > MAX_RATE:
            raise ValueError(f"Pump rates must be at most {math.floor(MAX_RATE*100)/100:g} m/s.")

    def pressure(self, name, value):
        if name == "PAROS":
            psi = value - self.paros
            if psi < -PAROS_START_BAND:
                raise ValueError(f"PAROS fell {abs(psi):.2f} psi below its reference.")
        elif name == DUT:
            self.dut.check_pressure(value)
            psi = (value - self.dut_bar) * PSI_PER_BAR
        else:
            raise ValueError(f"Unknown pressure channel {name}.")
        if not psi < self.trip_psi:
            raise ValueError(f"{name} outside the pressure limits.")
        return psi


@dataclass(frozen=True)
class VentReadings:
    """One set of measurements, retaining transducers' original units."""

    paros: float
    dut_bar: float
    pa: float

    @property
    def outside_band(self):
        readings = (("PAROS", self.paros - ATMOSPHERE_PSI),
                    (DUT, self.dut_bar * PSI_PER_BAR), ("FIO6", self.pa))
        return ", ".join(name for name, psi in readings if abs(psi) > ZERO_BAND)


@dataclass(frozen=True)
class PumpState:
    phase: str = "Idle"
    elapsed: float = 0.0
    target: float = 0.0
    feedback: float | None = None
    error: str = ""
    zero_signal_v: float | None = None
    manual_vent: bool = False
    vent_before: VentReadings | None = None
    vent_latest: VentReadings | None = None
    vent_enable_seen: bool = False
    vent_deadline: float | None = None
    vent_trigger_psi: float | None = None
    stop_source: str = ""
    iteration: int = 1
    station: int = 0
    hold_starts: tuple[float, ...] = ()
    hold_cutoff: float | None = None
    pressure_interval: float = FEEDBACK_SECONDS
    vent_stage: str = ""  # Prawler only: start, between, end.

    @property
    def can_finish_run(self):
        return (self.phase in ("Approaching", "Falling", "Rising") or
                (self.phase == "Venting" and self.vent_stage in ("start", "between")))

    @property
    def active(self):
        return self.phase in ("Checking", "Settling", "Retrying", "Powering",
                              "Approaching", "Falling", "Rising", "Moving", "Holding", "Venting")


class PumpControl:
    """Only the device worker can perform output I/O.

    Stops and sensor errors are latched. A reconnect cannot restart a cycle.
    The lock protects handoffs only and is never held over a driver call.
    """

    def __init__(self, dut: DeviceUnderTest, clock=time.monotonic):
        self.dut = dut
        # Standalone venting can begin with trapped pressure. Never tare it away.
        self.vent_reference = Reference(ATMOSPHERE_PSI, 0.0, dut)
        self.clock = clock
        self.lock = Lock()
        self.state = PumpState()
        self.sensors = {}
        self.outputs = None
        self.cancel = None
        self.finish_requested = False
        self.available = False
        self.reference = None

    def heartbeat(self):
        self.ui_at = self.clock()

    def _end_hold(self):
        # Under the lock. Expose the cutoff immediately so readings during
        # shutdown cannot become calibration measurements.
        if self.state.hold_starts and self.state.hold_cutoff is None:
            self.state = replace(self.state, hold_cutoff=self.clock())

    def _cancel(self, reason):
        self._end_hold()
        self.cancel = reason

    def _vent_pressure(self, name, value):
        if name == DUT and value < 0:
            raise ValueError(f"{self.dut.name} below the manual vent range.")
        return self.vent_reference.pressure(name, value)

    def sensor(self, name, reading, acquired):
        with self.lock:
            if reading is None:
                self.sensors.pop(name, None)
                if self.state.active:
                    self._cancel(f"{name} disconnected")
                return
            value = reading.value
            self.sensors[name] = acquired, value
            # Latch even a short excursion between two U3 worker passes.
            if self.state.active:
                try:
                    if self.state.manual_vent:
                        pressure = self._vent_pressure(name, value)
                        if acquired > self.requested:
                            # Track every measurement, including excursions between U3 ticks.
                            low = self.vent_minima[name]
                            if pressure > low + VENT_RISE_PSI:
                                raise ValueError(f"{name} pressure rose during venting.")
                            self.vent_minima[name] = min(low, pressure)
                    elif self.reference:
                        pressure = self.reference.pressure(name, value)
                        # Even a brief excursion between U3 passes interrupts
                        # the one-second wait before a profile can resume.
                        if self.state.phase == "Venting" and abs(pressure) > ZERO_BAND:
                            self.low_since = None
                    elif name == "PAROS":
                        check_paros_start(value)
                    else:
                        self.dut.check_pressure(value)
                except ValueError as exc:
                    self._cancel(str(exc))

    def _review(self, profile, *, vent=False):
        if self.state.phase == "Fault":
            raise ValueError(f"Pump fault latched. {self.state.error}\n"
                             "Check the bench and restart the app before another run.")
        now = self.clock()
        if not self.available or self.state.active or now - self.last_tick > 1:
            raise ValueError("LabJack unavailable or pump already running.")
        for name in PRESSURE_CHANNELS:
            if name not in self.sensors or not 0 <= now - self.sensors[name][0] < 4:
                raise ValueError(f"{name} unavailable or stale.")
        if vent:
            for name in PRESSURE_CHANNELS:
                self._vent_pressure(name, self.sensors[name][1])
            return self.vent_reference
        ref = Reference(self.sensors["PAROS"][1], self.sensors[DUT][1], self.dut)
        if profile is not None:
            ref.validate(profile)
        return ref

    def review(self, profile=None):
        with self.lock:
            return self._review(profile)

    def initialize(self, *, reviewed=None):
        """Check the minimum command only. No pressure profile or enable-high step."""
        self._start(None, reviewed=reviewed)

    def review_vent(self):
        """Raw readings for the operator prompt. Repeat the checks on confirmation."""
        with self.lock:
            self._review(None, vent=True)
            return self.sensors["PAROS"][1], self.sensors[DUT][1]

    def vent(self):
        """Request powered venting only, with the command relay held open."""
        self._start(None, vent=True)

    def request(self, profile, *, reviewed=None):
        if profile is None:
            raise ValueError("A physical run requires a profile.")
        self._start(profile, reviewed=reviewed)

    def _start(self, profile, *, vent=False, reviewed=None):
        with self.lock:
            self._review(profile, vent=vent)
            if reviewed is not None and reviewed.dut is not self.dut:
                raise ValueError("The reviewed DUT differs from the configured device.")
            self.profile = profile
            self.cancel = None
            self.finish_requested = False
            self.stop_source = ""
            self.reference = self.vent_reference if vent else None
            self.heartbeat()
            self.requested = self.ui_at
            if vent:
                self.vent_minima = {name: self._vent_pressure(name, self.sensors[name][1])
                                    for name in PRESSURE_CHANNELS}
            self.command = PressureCommand()
            self.state = PumpState("Checking", manual_vent=vent)

    def finish_run(self):
        """End Prawler via its normal powered vent. Only the U3 worker changes outputs."""
        with self.lock:
            if self.state.can_finish_run and not self.cancel:
                self.finish_requested = True

    def stop(self, source="Stop"):
        with self.lock:
            if self.state.active and not self.cancel:
                self._cancel("Stop")
                self.stop_source = source

    def _finish(self, phase, error=""):
        elapsed = self.state.elapsed
        if self.state.vent_enable_seen:
            elapsed = self.clock() - self.vent_started
        if self.state.hold_starts and phase in ("Stopped", "Fault"):
            with self.lock:
                self._end_hold()
                if self.state.phase == "Holding":
                    elapsed = self.state.hold_cutoff - self.state.hold_starts[-1]
        outputs, self.outputs = self.outputs, None
        if outputs is not None:
            try:
                outputs.shutdown()
            except Exception as exc:
                phase = "Fault"
                if error and str(exc) and error.endswith(str(exc)):
                    error += "\nShutdown retry also failed."
                else:
                    error = f"{error}\nOutput shutdown unconfirmed. {exc}".strip()
        with self.lock:
            if self.cancel and self.cancel != "Stop" and not error:
                phase, error = "Fault", self.cancel
            elif self.cancel == "Stop" and phase in ("Initialized", "Vent finished", "Complete"):
                phase = "Stopped"
            self.state = replace(self.state, phase=phase, error=error, target=0,
                                 elapsed=elapsed, stop_source=self.stop_source, vent_deadline=None,
                                 pressure_interval=FEEDBACK_SECONDS, vent_stage="")

    def disconnect(self):
        with self.lock:
            self.available = False
            if self.state.phase in ("Initialized", "Vent finished"):
                self.state = PumpState()
        if self.state.active:
            self._finish("Fault", "LabJack session ended during pump setup or operation.")

    def service(self, adapter, u3, acquired):
        """One worker pass, including startup, independent of Tk scheduling."""
        with self.lock:
            now = self.clock()
            self.available = True
            if not self.state.active:
                self.last_tick = now
                return
            sensors, cancel = self.sensors.copy(), self.cancel
        if cancel:
            self._finish("Stopped" if cancel == "Stop" else "Fault",
                         "" if cancel == "Stop" else cancel)
            return
        try:
            if max(now - self.last_tick, now - acquired, now - self.ui_at) > 1:
                raise ValueError("Controller or display heartbeat lost.")
            self.last_tick = now
            if acquired <= self.requested:
                return  # An idle U3 read was already in flight when Start was pressed.
            for name in PRESSURE_CHANNELS:
                limit = 4 if self.state.phase == "Checking" else STALE_SECONDS
                if name not in sensors or not 0 <= now - sensors[name][0] < limit:
                    raise ValueError(f"{name} unavailable or stale.")
            self._advance(adapter, u3, sensors, now, acquired)
        except Exception as exc:
            self._finish("Fault", str(exc) or type(exc).__name__)

    def _advance(self, adapter, u3, sensors, now, acquired):
        state, p = self.state, self.profile
        temperature, pa, supply = (u3.pins[pin].value for pin in (1, 6, 7))
        if not 20 <= supply <= 28 or not math.isfinite(temperature) or temperature > 60:
            raise ValueError("U3 supply or temperature out of range.")
        sample_time, raw = sensors["PAROS"]
        dut_time, dut_bar = sensors[DUT]
        oldest = min(sample_time, dut_time)

        if state.phase == "Checking":
            if u3.firmware is None or not u3.firmware >= 1.44:
                raise ValueError("U3 firmware 1.44 or newer required for PWM readback.")
            if not MIN_MONITOR_PSI <= pa < self.vent_reference.trip_psi:
                raise ValueError(f"FIO6 PA monitor outside pressure limits ({pa:.2f} psi).")
            if now - self.requested > 10:
                raise ValueError("Timed out waiting for fresh pressure readings.")
            if oldest <= self.requested or now - oldest >= STALE_SECONDS:
                return
            ref = self.vent_reference if state.manual_vent else Reference(raw, dut_bar, self.dut)
            if p is not None:
                ref.validate(p)
            if pa >= ref.trip_psi:
                raise ValueError(f"FIO6 PA monitor reached the {ref.trip_psi:.2f} psi trip ({pa:.2f} psi).")
            self.reference = ref
            self.outputs = adapter
            adapter.prepare(manual_vent=state.manual_vent)
            self.zero_written = self.clock()
            deadline = self.zero_written + VENT_ZERO_SECONDS if state.manual_vent else None
            self.state = replace(state, phase="Settling", feedback=raw - ref.paros,
                                 vent_deadline=deadline)
            return

        ref = self.reference
        feedback = ref.pressure("PAROS", raw)
        output = ref.pressure(DUT, dut_bar)
        if not MIN_MONITOR_PSI <= pa < ref.trip_psi:
            raise ValueError(f"FIO6 PA monitor outside pressure limits ({pa:.2f} psi).")
        pressures = (feedback, output, pa)
        # Continue to check for unexpected PAROS rises through the startup vent.
        before_signal = state.phase in ("Settling", "Retrying", "Powering") or state.vent_stage == "start"
        if (not state.manual_vent and before_signal
                and feedback > PAROS_START_BAND):
            raise ValueError(f"PAROS rose {feedback:.2f} psi before the signal was enabled "
                             f"({ref.paros:.2f} to {raw:.2f} psi).\n"
                             f"{self.dut.label} {ref.dut_bar:.4f} to {dut_bar:.4f} bar. "
                             f"FIO6 {pa:.2f} psi.")
        if state.phase in ("Settling", "Retrying"):
            if now - self.requested > 10:
                raise ValueError("Timed out waiting for fresh readings during PWM initialization.")
            # Use acquisition time, not the time the USB request finished.
            # Keep the worker checking trips and cancellation during both waits.
            if state.manual_vent:
                if acquired < state.vent_deadline:
                    return
            elif acquired < self.zero_written + SETTLE_SECONDS or oldest <= self.zero_written:
                return
            signal = u3.pins[5].value
            if signal is None or not math.isfinite(signal):
                raise ValueError("Missing or invalid FIO5 signal voltage.")
            reset_threshold = VENT_RESET_V if state.manual_vent else ZERO_SIGNAL_V
            if signal > reset_threshold and state.phase == "Settling":
                adapter.retry_zero(reset_timer=state.manual_vent)
                self.zero_written = self.clock()
                deadline = self.zero_written + SETTLE_SECONDS if state.manual_vent else None
                self.state = replace(state, phase="Retrying", feedback=feedback,
                                     vent_deadline=deadline)
                return
            # FIO5 supplements (and cannot override) timer and enable readback.
            if abs(signal) >= ZERO_SIGNAL_V:
                raise ValueError(f"FIO5 read {signal:.4f} V at minimum PWM. "
                                 f"Expected a signal within ±{ZERO_SIGNAL_V:g} V of zero.")
            if p is None and not state.manual_vent:
                adapter.finish_initialization()
                self.outputs = None
                self.state = replace(state, zero_signal_v=signal, feedback=feedback)
                self._finish("Initialized")
                return
            if state.manual_vent:
                state = replace(state, vent_before=VentReadings(raw, dut_bar, pa))
                self.state = state
            adapter.verify_prepared()
            if self.cancel:
                return
            checked = self.clock()
            if max(checked - self.ui_at, checked - acquired) > 1 or checked - oldest >= STALE_SECONDS:
                raise ValueError("Stale readings or heartbeat before power on.")
            adapter.power()
            self.powered = self.clock()
            if state.manual_vent:
                # VENT powers the controller while the signal relay stays open.
                # Never enter the profile's Powering -> connect() transition.
                self.vent_started = self.powered
                self.state = replace(state, phase="Venting", feedback=feedback,
                                     zero_signal_v=signal, vent_enable_seen=True,
                                     vent_deadline=self.powered + VENT_BOOT_SECONDS)
                return
            self.state = PumpState("Powering", feedback=feedback, zero_signal_v=signal)
            return
        if state.phase == "Powering":
            adapter.verify(connected=False)
            if now - self.powered > 10:
                raise ValueError("Timed out waiting for fresh samples after power on.")
            # Let the powered monitor settle before comparing it with the
            # initial zero target. Hard trips apply even during this delay.
            if acquired < self.powered + 1.35 or oldest <= self.powered + 0.35:
                return
            if not self._ready_to_connect(sensors, acquired, oldest):
                return
            self._check_tracking(pressures, 0)
            if isinstance(p, Profile):
                # Already in the vent configuration: power and watchdog on,
                # signal open, PWM at 65535. Never connect just to disconnect.
                self._begin_profile_vent(replace(state, phase="Venting", vent_stage="start",
                                                 feedback=feedback))
                return
            adapter.connect()
            self.started = self.clock()
            self.sample_time = sample_time
            # Subdivide slower calibration intervals evenly to poll at the
            # measurement boundaries while keeping at least 2 Hz feedback.
            polls = (p.interval_ms + FEEDBACK_MS - 1) // FEEDBACK_MS
            self.next_correction = self.started + FEEDBACK_SECONDS
            self.state = PumpState("Moving", feedback=feedback, station=1,
                                   pressure_interval=p.interval_ms / (1000 * polls))
            return

        if state.phase == "Venting":
            adapter.verify(connected=False)
            if state.manual_vent:
                self._manual_vent(u3.pins[5].value, VentReadings(raw, dut_bar, pa),
                                  now, acquired, oldest)
                return
            # Finish during an existing vent uses the same wait and deadline.
            if self.finish_requested:
                state = replace(state, vent_stage="end")
            self.state = replace(state, feedback=feedback)
            if now - self.vent_started >= PROFILE_VENT_TIMEOUT:
                raise ValueError("Vent timeout. Pressure may remain.")
            if not self._vent_settled(pressures, sensors, now, acquired, oldest):
                return
            if state.vent_stage not in ("start", "between"):
                self._finish("Complete")
                return
            if not self._ready_to_connect(sensors, acquired, oldest):
                return
            adapter.connect()
            self.started = self.clock()
            self.sample_time = sample_time
            self.command = PressureCommand()
            iteration = state.iteration + 1 if state.vent_stage == "between" else 1
            self.state = PumpState("Approaching", feedback=feedback, iteration=iteration)
            return

        adapter.verify(connected=True)
        self._check_tracking(pressures, state.target)
        calibration = isinstance(p, CalibrationPlan)
        next_state = (self._calibration_target(now, feedback) if calibration
                      else self._cycle_target(now, feedback))
        if next_state.phase == "Venting":
            adapter.vent()
            self._begin_profile_vent(next_state)
            return
        target = next_state.target
        # Integrate only fresh PAROS feedback. Faster calibration sampling
        # must not increase the gain of the existing half-second correction.
        correction_due = not calibration or now >= self.next_correction
        if sample_time > self.sample_time and correction_due:
            self.command.previous_target = state.target
            self.command.update(target, feedback)
            self.sample_time = sample_time
            if calibration:
                self.next_correction = now + FEEDBACK_SECONDS
        if target > ref.command_psi:
            raise ValueError("Target outside the pump range.")
        # Bound the command AFTER correction. Lower counts increase duty.
        counts = max(timer_counts(target, self.command.offset), pwm_floor(ref.command_psi))
        if self.cancel is None and not self.finish_requested:
            adapter.write(counts)
            if next_state.phase == "Holding" and next_state.station > len(state.hold_starts):
                # Start a full hold only after the target write succeeds. A
                # late worker pass must never shorten or skip a station.
                next_state = replace(next_state, hold_starts=state.hold_starts + (self.clock(),))
            with self.lock:
                if self.cancel is None:
                    self.state = next_state

    def _ready_to_connect(self, sensors, acquired, oldest):
        # A newer sample, Stop or Finish may have arrived during U3 readback.
        # Never enable the signal using the superseded snapshot.
        with self.lock:
            if self.cancel or self.finish_requested or self.sensors != sensors:
                return False
        checked = self.clock()
        if max(checked - self.ui_at, checked - acquired) > 1 or checked - oldest >= STALE_SECONDS:
            raise ValueError("Stale readings or heartbeat before signal enable.")
        return True

    def _begin_profile_vent(self, state):
        with self.lock:
            self.vent_started, self.low_since = self.clock(), None
            self.state = state

    def _vent_settled(self, pressures, sensors, now, acquired, oldest):
        with self.lock:
            if max(map(abs, pressures)) > ZERO_BAND or min(oldest, acquired) <= self.vent_started:
                self.low_since = None
                return False
            if self.cancel or self.sensors != sensors:
                return False
            if self.low_since is None:
                self.low_since = now
            return now - self.low_since >= VENT_HOLD_SECONDS and oldest > self.low_since

    def _cycle_target(self, now, feedback):
        if self.finish_requested:
            return replace(self.state, phase="Venting", vent_stage="end", feedback=feedback, target=0)
        p = self.profile
        motion = now - self.started
        lead = p.minimum / p.fall_rate
        if p.vent_between:
            # This clock starts at each reconnection. Even a late tick must
            # reach the vent before the next iteration can begin.
            iteration = self.state.iteration
            elapsed = max(0.0, motion - lead)
            if math.isclose(elapsed, p.duration, rel_tol=1e-12):
                elapsed = p.duration
        else:
            iteration, elapsed = p.iteration_at(motion - lead)
        if elapsed >= p.duration:
            more = p.iterations is None or iteration < p.iterations
            return PumpState("Venting", p.duration, 0, feedback, iteration=iteration,
                             vent_stage="between" if more else "end")
        if motion < lead:
            target, phase = motion * p.fall_rate * PSI_PER_METER, "Approaching"
        else:
            target, phase = p.target_at(elapsed), p.phase_at(elapsed)
        return PumpState(phase, elapsed, target, feedback, iteration=iteration)

    def _calibration_target(self, now, feedback):
        state, plan = self.state, self.profile
        index = len(state.hold_starts)
        moving_since = self.started
        if index:
            last_start = state.hold_starts[-1]
            hold = plan.stations[index - 1].hold_seconds
            moving_since = last_start + hold
            if now < moving_since:
                return replace(state, elapsed=now - last_start, feedback=feedback)
            if index == len(plan.stations):
                return replace(state, phase="Venting", elapsed=hold, feedback=feedback, target=0,
                               pressure_interval=FEEDBACK_SECONDS)
        elapsed = now - moving_since
        target, reached = plan.ramp(index, elapsed)
        return replace(state, phase="Holding" if reached else "Moving", station=index + 1,
                       elapsed=0 if reached else elapsed, target=target, feedback=feedback)

    def _check_tracking(self, pressures, target):
        for name, value in zip(("PAROS", self.dut.label, "FIO6"), pressures):
            if abs(value - target) > TRACKING_BAND:
                raise ValueError(f"{name} differs from the {target:.2f} psi target by "
                                 f"{value - target:+.2f} psi (limit {TRACKING_BAND:g} psi).")

    def _manual_vent(self, signal, readings, now, acquired, oldest):
        """VENT lines 45–82. The worker continues checking trips between polls."""
        if signal is None or not abs(signal) < ZERO_SIGNAL_V:
            raise ValueError("FIO5 outside minimum PWM limits during venting.")
        state = self.state
        latest = state.vent_latest
        if min(acquired, oldest) >= self.vent_started + VENT_BOOT_SECONDS:
            latest = readings
        self.state = replace(state, elapsed=now - self.vent_started, vent_latest=latest,
                             feedback=readings.paros - ATMOSPHERE_PSI)

        if state.vent_trigger_psi is not None:
            # Once the while loop exits, delay(1) runs exactly once.
            if now >= state.vent_deadline:
                self._finish("Vent finished")
        elif acquired >= state.vent_deadline:
            # Only the scaled FIO6 sample governs the legacy loop. Never
            # reuse an off-state sample or wait on the slower transducers.
            if readings.pa > ZERO_BAND:
                self.state = replace(self.state, vent_deadline=now + VENT_POLL_SECONDS)
            else:
                self.state = replace(self.state, vent_trigger_psi=readings.pa,
                                     vent_deadline=now + VENT_HOLD_SECONDS)

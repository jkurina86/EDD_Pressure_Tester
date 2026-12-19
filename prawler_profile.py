"""Prawler depth cycles and the saved DAQFactory pressure calibration.

These calculations have no device access. They do not establish safe hardware
limits or the pressure reference of either transducer.
"""

from dataclasses import dataclass, field
import math

from dut import BENCH_LIMIT_BAR, PSI_PER_BAR


PSI_PER_METER = 1.44  # CLASS_SETTINGS.kPSIPERMETER in test.ctl
VENT_BELOW_METERS = 10.0


def _number(value, label):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label} must be a number.") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number.")
    return number


@dataclass(frozen=True)
class Profile:
    """One fall and rise per iteration. None repeats until stopped."""

    minimum: float
    maximum: float
    fall_rate: float
    rise_rate: float
    limit_bar: float = field(default=BENCH_LIMIT_BAR, kw_only=True)
    iterations: int | None = field(default=1, kw_only=True)

    def __post_init__(self):
        # Freeze the settings and the selected device's limit together.
        for name in ("minimum", "maximum", "fall_rate", "rise_rate", "limit_bar"):
            label = name.replace("_", " ").capitalize()
            object.__setattr__(self, name, _number(getattr(self, name), label))
        if self.iterations is not None:
            count = self.iterations
            if isinstance(count, str) and count.strip().isdecimal():
                count = int(count)
            if type(count) is not int or count < 1:
                raise ValueError("Iterations must be a positive whole number.")
            object.__setattr__(self, "iterations", count)
        if self.minimum < 0:
            raise ValueError("Minimum depth must be zero or greater.")
        if self.maximum <= self.minimum:
            raise ValueError("Maximum depth must be greater than minimum depth.")
        if self.fall_rate <= 0 or self.rise_rate <= 0:
            raise ValueError("Fall and rise rates must both be greater than zero.")
        if not 0 < self.limit_bar <= BENCH_LIMIT_BAR:
            raise ValueError(f"Profile limit must be positive and at most {BENCH_LIMIT_BAR:g} bar.")
        limit_psi = self.limit_bar * PSI_PER_BAR
        if self.maximum > limit_psi / PSI_PER_METER:
            raise ValueError(f"Maximum depth exceeds the {self.limit_bar:g} bar profile limit "
                             f"({limit_psi / PSI_PER_METER:.2f} m nominal).")
        # A very short leg can disappear when added to a much longer one.
        if not (math.isfinite(self.duration) and 0 < self.fall_seconds < self.duration
                and 0 < self.rise_seconds < self.duration):
            raise ValueError("Adjust the depths or rates so both travel times are representable.")

    @property
    def vent_between(self):
        return self.minimum < VENT_BELOW_METERS and self.iterations != 1

    @property
    def fall_seconds(self) -> float:
        return (self.maximum - self.minimum) / self.fall_rate

    @property
    def rise_seconds(self) -> float:
        return (self.maximum - self.minimum) / self.rise_rate

    @property
    def duration(self) -> float:
        return self.fall_seconds + self.rise_seconds

    def iteration_at(self, elapsed: float) -> tuple[int, float]:
        """One-based cycle and local seconds since completing the initial approach."""
        # Always reference the original start so late ticks carry into the next
        # cycle instead of adding a delay at every turnaround.
        elapsed = max(0.0, _number(elapsed, "Elapsed time"))
        completed, local = divmod(elapsed, self.duration)
        # Decimal periods can leave a remainder just below a whole cycle.
        if math.isclose(local, self.duration, rel_tol=1e-12):
            completed += 1
            local = 0.0
        if self.iterations is not None and completed >= self.iterations:
            return self.iterations, self.duration
        return int(completed) + 1, local

    def phase_at(self, elapsed: float) -> str:
        elapsed = _number(elapsed, "Elapsed time")
        if elapsed < self.fall_seconds:
            return "Falling"
        if elapsed < self.duration:
            return "Rising"
        return "Complete"

    def depth_at(self, elapsed: float) -> float:
        # Use elapsed time directly so delayed GUI updates don't slow the profile.
        elapsed = _number(elapsed, "Elapsed time")
        if elapsed <= 0 or elapsed >= self.duration:
            return self.minimum
        if elapsed < self.fall_seconds:
            return min(self.maximum, self.minimum + self.fall_rate * elapsed)
        return max(self.minimum, self.maximum - self.rise_rate * (elapsed - self.fall_seconds))

    def target_at(self, elapsed: float) -> float:
        return self.depth_at(elapsed) * PSI_PER_METER


def pwm_floor(limit_psi):
    """Lowest permissible count for a pressure bound under the saved fit."""
    return min(65535, math.ceil(65957 - 63.26 * limit_psi))


def timer_counts(target_psi: float, offset: float = 0) -> int:
    """Apply CLASS_LJ_PA lines 79–95, rounding to the nearest PWM16 count.

    Offset is the caller's accumulated correction in counts. The timer counts
    low time, so a lower count corresponds to more high time.
    """
    target_psi = _number(target_psi, "Target pressure")
    offset = _number(offset, "PWM offset")
    if target_psi < 0:
        raise ValueError("Target pressure must be zero or greater.")
    if target_psi == 0:
        return 65535
    if abs(offset) > 1500:
        offset = 0
    counts = 65957 - 63.26 * target_psi + offset
    if not math.isfinite(counts):
        raise ValueError("Target pressure is too large to convert to a timer count.")
    return round(max(0, min(65535, counts)))

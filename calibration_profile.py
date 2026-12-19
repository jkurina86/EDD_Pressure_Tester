"""Ordered calibration stations, independent of the pump and display."""

from dataclasses import dataclass
import math

from prawler_profile import PSI_PER_METER, _number


MAX_STATIONS = 10
RAMP_RATE = 0.4  # m/s in either direction, matching the default Prawler rates.


@dataclass(frozen=True)
class Station:
    meters: float
    hold_seconds: float

    def __post_init__(self):
        if isinstance(self.meters, bool) or isinstance(self.hold_seconds, bool):
            raise ValueError("Depth and hold time must be numbers.")
        object.__setattr__(self, "meters", _number(self.meters, "Depth"))
        object.__setattr__(self, "hold_seconds", _number(self.hold_seconds, "Hold time"))
        if self.meters < 0:
            raise ValueError("Depth must be zero or greater.")
        if self.hold_seconds <= 0:
            raise ValueError("Hold time must be greater than zero.")


@dataclass(frozen=True)
class CalibrationPlan:
    stations: tuple[Station, ...]
    interval_ms: int

    fall_rate = rise_rate = RAMP_RATE

    def __post_init__(self):
        try:
            object.__setattr__(self, "stations", tuple(self.stations))
        except TypeError:
            raise ValueError("Enter the calibration stations in order.") from None
        if not 1 <= len(self.stations) <= MAX_STATIONS:
            raise ValueError(f"Enter between 1 and {MAX_STATIONS} stations.")
        if not all(isinstance(station, Station) for station in self.stations):
            raise ValueError("Each station needs a depth and hold time.")
        if type(self.interval_ms) is not int or self.interval_ms <= 0:
            raise ValueError("Measurement interval must be a positive whole number of milliseconds.")
        if not math.isfinite(self.duration):
            raise ValueError("Calibration duration is too large.")

    @property
    def maximum(self):
        return max(station.meters for station in self.stations)

    def _origin(self, index):
        return self.stations[index - 1].meters if index else 0.0

    @property
    def duration(self):
        """Nominal seconds from the surface through the last hold, excluding venting."""
        return sum(abs(station.meters - self._origin(i)) / RAMP_RATE + station.hold_seconds
                   for i, station in enumerate(self.stations))

    def ramp(self, index, elapsed):
        """Return target psi and whether the ramp has reached this station."""
        origin = self._origin(index)
        destination = self.stations[index].meters
        distance = elapsed * RAMP_RATE
        if distance >= abs(destination - origin):
            return destination * PSI_PER_METER, True
        depth = origin + math.copysign(distance, destination - origin)
        return depth * PSI_PER_METER, False

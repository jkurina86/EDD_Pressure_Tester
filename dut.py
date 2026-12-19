"""Pressure device under test. Drivers expose output pressure in bar."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
import math
from typing import Callable

from readings import Reading

DUT = "DUT"  # Stable channel key across drivers, charts and recordings.
PSI_PER_BAR = 14.5037738
FULL_SCALE_FRACTION = 0.95
# Operator-selected software cap. A different DUT cannot raise it automatically.
# The pressure rating of the assembled rig is independent of this setting.
BENCH_LIMIT_BAR = 28.5
MARGIN_BAR = 0.5


@dataclass(frozen=True)
class DeviceUnderTest:
    """One pressure instrument and its connection factory, fixed for a session.

    A connection yields a zero-argument read function. Each Reading contains
    pressure in bar, a connection description and optional temperature in °C.
    """

    name: str
    connect: Callable[[], AbstractContextManager[Callable[[], Reading]]]
    full_scale_bar: float
    reference: str
    valid_pressure: Callable[[float], bool] | None = None
    calibration_id: str | None = None  # Stable setup identifier for recalling an offset.

    def __post_init__(self):
        if not self.name.strip() or not callable(self.connect):
            raise ValueError("A DUT needs a name and a connection factory.")
        if not math.isfinite(self.full_scale_bar) or self.full_scale_bar <= 0:
            raise ValueError("DUT full scale must be positive and finite.")

    @property
    def label(self):
        return f"DUT · {self.name}"

    @property
    def limit_bar(self):
        # A wider-range replacement must never raise the bench ceiling.
        return min(BENCH_LIMIT_BAR, self.full_scale_bar * FULL_SCALE_FRACTION)

    @property
    def trip_bar(self):
        return self.limit_bar - MARGIN_BAR

    @property
    def command_bar(self):
        return self.trip_bar - MARGIN_BAR

    def check_pressure(self, value):
        """Check unadjusted samples before applying any surface offset."""
        if not math.isfinite(value) or (self.valid_pressure and not self.valid_pressure(value)):
            raise ValueError(f"Invalid {self.name} pressure reading.")
        if value >= self.limit_bar:
            raise ValueError(f"{self.name} reached the {self.limit_bar:g} bar limit.")
        if value >= self.trip_bar:
            raise ValueError(f"{self.name} reached the {self.trip_bar:g} bar trip.")

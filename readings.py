"""Shared reading format for system instruments and devices under test."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from labjack_io import Pin


@dataclass(frozen=True)
class Reading:
    value: float  # DUT bar, PAROS psi or U3 internal degrees Celsius
    connection: str
    temperature: float | None = None
    firmware: float | None = None
    pins: tuple["Pin", ...] = ()

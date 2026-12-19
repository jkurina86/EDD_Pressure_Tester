"""Presentation and CSV units. Device readings keep their native units."""

from dut import PSI_PER_BAR


UNITS_PER_BAR = {"psi": PSI_PER_BAR, "bar": 1.0, "kPa": 100.0, "MPa": 0.1}
DECIMALS = {"psi": 2, "bar": 4, "kPa": 2, "MPa": 5}
MINIMUM_TICK = {"psi": 0.25, "bar": 0.025, "kPa": 2.5, "MPa": 0.0025}


def convert_pressure(value, from_unit, to_unit):
    return value * (UNITS_PER_BAR[to_unit] / UNITS_PER_BAR[from_unit])


def pressure_text(value, from_unit, to_unit):
    if value is None:
        return f"— {to_unit}"
    amount = convert_pressure(value, from_unit, to_unit)
    return f"{amount:.{DECIMALS[to_unit]}f} {to_unit}"

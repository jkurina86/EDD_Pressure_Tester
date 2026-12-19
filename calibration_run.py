"""Hold-only measurements and additive DUT correction for one calibration."""

from bisect import bisect_right
import csv
from dataclasses import dataclass
import math
from pathlib import Path
from tempfile import NamedTemporaryFile

from calibration_profile import CalibrationPlan
from dut import DUT, PSI_PER_BAR


@dataclass(slots=True)
class _Measurement:
    paros_ms: float | None = None
    paros_psi: float | None = None
    dut_ms: float | None = None
    dut_psi: float | None = None

    @property
    def difference_psi(self):
        if self.paros_psi is None or self.dut_psi is None:
            return None
        return self.paros_psi - self.dut_psi


class CalibrationRun:
    def __init__(self, plan: CalibrationPlan, *, dut_name=""):
        self.plan = plan
        self.dut_name = dut_name
        # Only allocate intervals where at least one sensor actually reported.
        self._rows: dict[tuple[int, int], _Measurement] = {}
        self._counts = [0] * len(plan.stations)
        self._sums_bar = [0.0] * len(plan.stations)

    def accept(self, update, hold_starts, *, cutoff=None):
        """Keep each sensor's first valid poll per interval, even for late replies."""
        if (update.device not in ("PAROS", DUT) or update.reading is None
                or update.error or not math.isfinite(update.reading.value)
                or not math.isfinite(update.at)
                or (cutoff is not None and update.at >= cutoff)):
            return
        station = bisect_right(hold_starts, update.at) - 1
        if station < 0:
            return
        # Use integer clock ticks so e.g. 10.2 - 10.0 falls in the 200 ms
        # interval despite floating point cancellation.
        elapsed_ns = round((update.at - hold_starts[station]) * 1_000_000_000)
        if elapsed_ns / 1_000_000_000 >= self.plan.stations[station].hold_seconds:
            return
        interval = elapsed_ns // (self.plan.interval_ms * 1_000_000)
        row = self._rows.setdefault((station, interval), _Measurement())
        if update.device == "PAROS":
            if row.paros_psi is not None:
                return
            row.paros_ms = elapsed_ns / 1_000_000
            row.paros_psi = update.reading.value
        else:
            if row.dut_psi is not None:
                return
            row.dut_ms = elapsed_ns / 1_000_000
            row.dut_psi = update.reading.value * PSI_PER_BAR
        # A pair becomes complete exactly once. Keep periodic UI reads cheap.
        difference = row.difference_psi
        if difference is not None:
            self._counts[station] += 1
            self._sums_bar[station] += difference / PSI_PER_BAR

    @property
    def has_data(self):
        return bool(self._rows)

    @property
    def counts(self):
        return tuple(self._counts)

    @property
    def pair_count(self):
        return sum(self._counts)

    @property
    def station_means(self):
        """Mean PAROS minus raw DUT in bar, in plan order."""
        return tuple(total / n if n else None
                     for total, n in zip(self._sums_bar, self._counts))

    @property
    def offset_bar(self):
        """Give every station equal influence regardless of hold duration."""
        means = self.station_means
        if None in means:
            return None
        return math.fsum(means) / len(means)

    def export_csv(self, path, *, complete: bool):
        """Export interrupted runs too, but only propose a correction on success."""
        if not self.has_data:
            raise ValueError("No calibration measurements to export.")
        offset = self.offset_bar if complete else None
        offset_psi = offset * PSI_PER_BAR if offset is not None else None
        path = Path(path)
        temp = NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, delete=False)
        try:
            with temp:
                writer = csv.writer(temp)
                writer.writerow((
                    "Measurement No.", "DUT name", "Station", "Target (m)",
                    "Requested hold (s)", "Requested interval (ms)", "Interval No.",
                    "PAROS hold time (ms)", "DUT hold time (ms)", "PAROS (psi)",
                    "Raw DUT (psi)", "PAROS - raw DUT (psi)", "Proposed DUT offset (psi)",
                    "Corrected DUT (psi)", "PAROS - corrected DUT (psi)", "Run complete",
                ))
                for number, key in enumerate(sorted(self._rows), 1):
                    index, interval = key
                    station = self.plan.stations[index]
                    row = self._rows[key]
                    corrected = residual = None
                    if offset_psi is not None and row.dut_psi is not None:
                        corrected = row.dut_psi + offset_psi
                        if row.paros_psi is not None:
                            residual = row.paros_psi - corrected
                    writer.writerow((
                        number, self.dut_name, index + 1, station.meters,
                        station.hold_seconds, self.plan.interval_ms, interval + 1,
                        row.paros_ms, row.dut_ms, row.paros_psi, row.dut_psi,
                        row.difference_psi, offset_psi, corrected, residual, complete,
                    ))
            Path(temp.name).replace(path)
        finally:
            Path(temp.name).unlink(missing_ok=True)

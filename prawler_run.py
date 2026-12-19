"""Pressure command correction and sensor traces for a Prawler run."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import dataclass, field
from pathlib import Path
from struct import Struct
from tempfile import NamedTemporaryFile, TemporaryFile

from dut import DUT
from prawler_profile import timer_counts
from pressure_units import UNITS_PER_BAR, convert_pressure


@dataclass
class PressureCommand:
    """Saved DAQFactory calibration and correction, without any device access."""

    counts: int = 65535
    previous_target: float = 0.0
    previous_error: float = 0.0
    offset: float = 0.0

    def update(self, target, measured):
        # CLASS_LJ_PA compares the preceding target with the newest reading.
        error = self.previous_target - measured
        if abs(error) > 1:
            self.offset -= 5 * error
        elif self.previous_error > 1:
            self.offset /= abs(self.previous_error)
        if abs(self.offset) > 1500:
            self.offset = 0.0
        self.counts = timer_counts(target, self.offset)
        self.previous_target = target
        self.previous_error = error
        return self.counts


_SAMPLE = Struct("<dd")  # Monotonic seconds and native pressure, full precision.
_BATCH_BYTES = 8192
_WRITER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pressure-archive")
_PAIR_SECONDS = 0.25  # Half the in-run poll interval.


class _Overflow:
    """Save samples evicted from one chart in bounded batches outside Tk."""

    def __init__(self):
        self.buffer = bytearray()
        self.file = None
        self.pending = None
        self.error = ""

    def save(self, at, value):
        if value is None or self.error:
            return
        self.buffer.extend(_SAMPLE.pack(at, value))
        if len(self.buffer) < _BATCH_BYTES:
            return
        # Coalesce a burst while a write is pending, without queuing unlimited work.
        if self.pending and not self.pending.done():
            if len(self.buffer) >= 1024 * 1024:
                self.error = "Temporary storage cannot keep up with measurements."
            return
        try:
            self.pending = _WRITER.submit(self._write, self.buffer)
            self.buffer = bytearray()
        except RuntimeError as exc:
            self.error = str(exc)

    def _write(self, chunk):
        try:
            if self.file is None:
                self.file = TemporaryFile(mode="a+b")
            self.file.write(chunk)
            self.file.flush()
        except OSError as exc:
            self.error = f"Could not store earlier measurements. {exc}"

    def __iter__(self):
        if self.pending:
            try:
                self.pending.result(timeout=3)
            except TimeoutError:
                raise OSError("Waiting for temporary storage. Try exporting again.") from None
        if self.error:
            raise OSError(self.error)
        if self.file:
            self.file.seek(0)
            while chunk := self.file.read(_BATCH_BYTES):
                yield from _SAMPLE.iter_unpack(chunk)
        yield from _SAMPLE.iter_unpack(self.buffer)

    def close(self):
        if self.pending:
            self.pending.add_done_callback(lambda _: self.file and self.file.close())
            self.pending = None


def _pairs(paros, dut):
    """Merge the two timestamp-ordered traces without reusing a reading."""
    p, d = next(paros, None), next(dut, None)
    while p or d:
        if d is None or (p and p[0] < d[0] - _PAIR_SECONDS):
            yield p[1], None
            p = next(paros, None)
        elif p is None or d[0] < p[0] - _PAIR_SECONDS:
            yield None, d[1]
            d = next(dut, None)
        else:
            yield p[1], d[1]
            p, d = next(paros, None), next(dut, None)


@dataclass
class Recording:
    """Retain raw samples and the DUT correction selected at the start of the run."""

    started: float
    dut_offset_bar: float | None = None
    finished: float | None = field(default=None, init=False)
    # Both traces use the original timestamps, independent of the 60 s live view.
    samples: dict = field(default_factory=lambda: {
        name: deque(maxlen=7200) for name in ("PAROS", DUT)
    }, init=False)
    truncated: set = field(default_factory=set, init=False)
    has_data: bool = field(default=False, init=False)
    _overflow: dict = field(default_factory=dict, init=False)

    def accept(self, update):
        if update.device not in self.samples or update.at < self.started:
            return
        if self.finished is not None and update.at > self.finished:
            return
        samples = self.samples[update.device]
        if len(samples) == samples.maxlen:
            self.truncated.add(update.device)
            if update.device not in self._overflow:
                self._overflow[update.device] = _Overflow()
            self._overflow[update.device].save(*samples[0])
        value = update.reading.value if update.reading else None
        if value is not None:
            self.has_data = True
        samples.append((update.at, value))

    @property
    def archive_error(self):
        return next((history.error for history in self._overflow.values() if history.error), "")

    def _measurements(self, device):
        yield from self._overflow.get(device, ())
        yield from (point for point in self.samples[device] if point[1] is not None)

    def export_csv(self, path, unit):
        """Replace the destination only after writing a complete run successfully."""
        if self.finished is None or not self.has_data:
            raise ValueError("Stop the run and check that measurements are available.")
        if unit not in UNITS_PER_BAR:
            raise ValueError(f"Unknown pressure unit {unit}.")
        path = Path(path)
        rows = _pairs(self._measurements("PAROS"), self._measurements(DUT))
        offset = self.dut_offset_bar or 0.0
        temp = NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, delete=False)
        try:
            with temp:
                writer = csv.writer(temp)
                writer.writerow(("Measurement No.", "PAROS Pressure", "DUT Pressure"))
                for number, (paros, dut) in enumerate(rows, 1):
                    writer.writerow((number,
                                     convert_pressure(paros, "psi", unit) if paros is not None else "",
                                     convert_pressure(dut + offset, "bar", unit) if dut is not None else ""))
            Path(temp.name).replace(path)
        finally:
            Path(temp.name).unlink(missing_ok=True)

    def close(self):
        for history in self._overflow.values():
            history.close()

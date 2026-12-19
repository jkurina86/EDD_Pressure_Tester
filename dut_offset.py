"""Recall an explicitly applied offset for review on the next launch."""

import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote


class OffsetStore:
    def __init__(self, dut):
        self.path = None
        if dut is not None and dut.calibration_id:
            base = Path(os.getenv("LOCALAPPDATA") or Path.home())
            key = quote(dut.calibration_id, safe="")
            self.path = base / "EDD Pressure Tester" / f"offset-{key}.json"
            self.identity = [dut.calibration_id, dut.name, dut.full_scale_bar, dut.reference]

    def load(self):
        if self.path is None:
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data["device"] == self.identity:
                value = float(data["offset_bar"])
                if math.isfinite(value):
                    return value
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass  # No usable saved correction. The raw measurements remain available.
        return None

    def save(self, offset_bar):
        if self.path is None:
            return
        if offset_bar is None:
            self.path.unlink(missing_ok=True)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, delete=False)
        try:
            with temp:
                json.dump({"device": self.identity, "offset_bar": offset_bar}, temp, allow_nan=False)
            Path(temp.name).replace(self.path)
        finally:
            Path(temp.name).unlink(missing_ok=True)

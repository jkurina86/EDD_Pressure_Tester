"""Independent instrument sessions. Tk only consumes completed samples."""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
import math
from queue import SimpleQueue
from threading import Event, Thread
import time

from dut import DUT, DeviceUnderTest
from labjack_io import PA_INTERVAL
from readings import Reading
from system import labjack_u3, paros

U3 = "LabJack U3-LV"
POLL_SECONDS = 2
RETRY_SECONDS = 5
STALE_SECONDS = 6
HISTORY_SECONDS = 60


@dataclass(frozen=True)
class Update:
    device: str
    reading: Reading | None
    error: str = ""
    at: float = field(default_factory=time.monotonic)
    clock: str = field(default_factory=lambda: datetime.now().strftime("%H:%M:%S"))


@dataclass
class Status:
    latest: Update | None = None
    history: deque = field(default_factory=lambda: deque(maxlen=600))

    def accept(self, update):
        self.latest = update
        self.history.append((update.at, update.reading.value if update.reading else None))

    def state(self, now):
        if self.latest is None:
            return "Connecting"
        if self.latest.reading is None:
            return "Offline"
        if now - self.latest.at >= STALE_SECONDS:
            return "Stale"
        return "Online"


class Monitor:
    def __init__(self, sources=None, *, pump_enabled=False, dut: DeviceUnderTest | None = None):
        self.dut = dut
        if sources is None:
            sources = {DUT: dut.connect} if dut is not None else {}
            sources.update({"PAROS": paros.connect, U3: labjack_u3.connect})
        self.controller = None
        # Monitoring is still useful with no DUT or too little pressure range
        # for the command and shutdown margins. Never infer removal on error.
        if pump_enabled and dut is not None and dut.command_bar > 0:
            from pump_control import PumpControl
            self.controller = PumpControl(dut)
            if sources[U3] is labjack_u3.connect:
                sources = {**sources, U3: partial(labjack_u3.connect, self.controller)}
        self.sources = sources
        self.updates = SimpleQueue()
        self.stopping = Event()
        self.wake = {name: Event() for name in sources}
        self.threads = [Thread(name=name, target=self._poll, args=(name, connect))
                        for name, connect in sources.items()]

    def start(self):
        for thread in self.threads:
            thread.start()

    def refresh(self):
        for event in self.wake.values():
            event.set()

    def close(self):
        if self.controller is not None:
            self.controller.stop()
        self.stopping.set()
        self.refresh()
        for thread in self.threads:
            thread.join()

    def _wait(self, device, seconds):
        manual = self.wake[device].wait(seconds)
        self.wake[device].clear()
        return manual

    def _next_pressure_poll(self, started):
        state = self.controller.state
        if not state.active:
            return started + POLL_SECONDS
        interval = state.pressure_interval
        if state.phase != "Holding" or started < state.hold_starts[-1]:
            return started + interval
        # Use the hold clock so late polls don't accumulate drift. Each
        # pass still represents just one actual driver read.
        origin = state.hold_starts[-1]
        slot = math.floor((started - origin) / interval) + 1
        next_poll = origin + slot * interval
        if next_poll <= started:
            next_poll += interval
        return next_poll

    def _poll(self, device, connect):
        period = PA_INTERVAL if device == U3 else POLL_SECONDS
        while not self.stopping.is_set():
            try:
                with connect() as read:
                    manual = False
                    holds = ()
                    while not self.stopping.is_set():
                        started = time.monotonic()
                        result = read(force=manual) if device == U3 else read()
                        if device == DUT and not math.isfinite(result.value):
                            raise ValueError("Invalid DUT pressure reading.")
                        if self.controller is not None and device != U3:
                            self.controller.sensor(device, result, started)
                        # Pair pressure samples by poll time, independent of driver
                        # response latency. This also excludes pre-run reads in flight.
                        self.updates.put(Update(device, result, at=started))
                        next_poll = started + period
                        if self.controller and device == U3:
                            state = self.controller.state
                            if state.hold_starts != holds:
                                holds = state.hold_starts
                                if state.phase == "Holding":
                                    # Wake both independent readers after a successful
                                    # station write, including repeated depths.
                                    for name in ("PAROS", DUT):
                                        self.wake[name].set()
                            deadline = state.vent_deadline
                            if deadline is not None:
                                next_poll = min(next_poll, deadline)
                        elif self.controller:
                            next_poll = self._next_pressure_poll(started)
                        manual = self._wait(device, max(0, next_poll - time.monotonic()))
            except Exception as exc:
                if self.controller is not None and device != U3:
                    self.controller.sensor(device, None, time.monotonic())
                # Serial, USB and HID expose different exception types. A failed
                # session must release its handle and leave the other readers live.
                self.updates.put(Update(device, None, str(exc) or type(exc).__name__))
                if not self.stopping.is_set():
                    self._wait(device, RETRY_SECONDS)

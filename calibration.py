"""Tk editor, live comparison and results for a station calibration."""

from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from calibration_profile import CalibrationPlan, MAX_STATIONS, RAMP_RATE, Station
from calibration_run import CalibrationRun
from dut import DUT, PSI_PER_BAR
from dut_offset import OffsetStore
from prawler_profile import PSI_PER_METER
from widgets import (BG, WHITE, RULE, NAVY, INK, MUTED, TEAL, BLUE, STATES,
                     button, duration_text, label, panel)


ERROR = STATES["Offline"][0]


def parse_plan(rows, interval):
    stations = []
    for i, (meters, seconds) in enumerate(rows, 1):
        if not meters.strip() and not seconds.strip():
            continue
        if len(stations) != i - 1:
            raise ValueError("Fill stations in order. Leave unused rows at the end.")
        if not meters.strip() or not seconds.strip():
            raise ValueError(f"Enter both depth and hold time for station {i}.")
        try:
            stations.append(Station(meters, seconds))
        except ValueError as exc:
            raise ValueError(f"Station {i} · {exc}") from None
    if not stations:
        raise ValueError("Enter a depth and hold time for the first station.")
    if not interval.strip().isdecimal():
        raise ValueError("Enter a whole number of milliseconds.")
    return CalibrationPlan(tuple(stations), int(interval))


def entry(parent, var, width=9):
    return tk.Entry(parent, textvariable=var, width=width, justify="center",
                    font=("Segoe UI", -15), bg=BG, fg=INK, bd=0, relief="flat",
                    disabledbackground=BG, disabledforeground=MUTED,
                    highlightthickness=1, highlightcolor=BLUE, highlightbackground=RULE)


class CalibrationTab(tk.Frame):
    def __init__(self, parent, statuses, monitor, on_activity, set_offset, show_fault):
        super().__init__(parent, bg=BG, padx=22, pady=16)
        self.statuses = statuses
        self.monitor = monitor
        self.dut = monitor.dut
        self.controller = monitor.controller if self.dut is not None else None
        self.on_activity = on_activity
        self.set_offset = set_offset
        self.show_fault = show_fault
        self.active = self.external_busy = self.complete = False
        self.plan = self.run = self.destination = None
        self.table_state = None
        self.store = OffsetStore(self.dut)
        self.applied = None
        self.proposed = self.store.load()
        self.columnconfigure(0, weight=1)
        self.columnconfigure(1, weight=2)
        self.rowconfigure(0, weight=1)
        self._editor()
        self._comparison()
        self._edit()
        self._results()

    def _editor(self):
        outer = panel(self)
        outer.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        tk.Frame(outer, height=3, bg=TEAL).pack(fill="x")
        box = tk.Frame(outer, bg=WHITE, padx=16, pady=12)
        box.pack(fill="both", expand=True)
        header = tk.Frame(box, bg=WHITE)
        header.pack(fill="x")
        label(header, "Stations", 19, bold=True).pack(side="left")
        label(header, f"Ramp {RAMP_RATE:.2f} m/s   ·   {PSI_PER_METER:g} psi/m", 13, MUTED).pack(side="right")
        table = tk.Frame(box, bg=WHITE)
        table.pack(fill="both", expand=True, pady=(10, 6))
        table.columnconfigure((1, 2), weight=1, uniform="field")
        for i, text in enumerate(("#", "Depth (m)", "Hold (s)", "Pairs", "Mean Δ (psi)")):
            label(table, text, 13, MUTED, True).grid(row=0, column=i, padx=6, pady=(0, 3))
        self.rows, self.entries, self.cells = [], [], []
        for index in range(1, MAX_STATIONS + 1):
            table.rowconfigure(index, weight=1)
            number = label(table, f"{index:02}", 13, MUTED, True, width=3)
            number.grid(row=index, column=0, sticky="ew", padx=(0, 4), ipady=3)
            values = (tk.StringVar(self), tk.StringVar(self))
            self.rows.append(values)
            for col, var in enumerate(values, 1):
                field = entry(table, var)
                field.grid(row=index, column=col, sticky="ew", ipady=2, padx=4, pady=2)
                self.entries.append(field)
            count = label(table, "—", 13, MUTED, width=7)
            count.grid(row=index, column=3)
            difference = label(table, "—", 14, TEAL, True, width=10, anchor="e")
            difference.grid(row=index, column=4, padx=(0, 6))
            self.cells.append((number, count, difference))

        timing = tk.Frame(box, bg=WHITE)
        timing.pack(fill="x", pady=(5, 0))
        label(timing, "Measurement interval (ms)", 14, bold=True).pack(side="left")
        self.interval = tk.StringVar(self, value="500")
        field = entry(timing, self.interval)
        field.pack(side="right", ipady=3)
        self.entries.append(field)
        self.hint = label(box, size=13, color=MUTED, height=2, wraplength=380, anchor="w", justify="left")
        self.hint.pack(fill="x", pady=(6, 5))
        self.start_button = button(box, "Start calibration…", self._request, "#913225", WHITE, "#75261b")
        self.start_button.config(disabledforeground="#e6ecf1")
        self.stop_button = button(box, "Stop pump  (Esc)", self.stop, "#913225", WHITE, "#75261b")
        for values in self.rows:
            for var in values:
                var.trace_add("write", self._edit)
        self.interval.trace_add("write", self._edit)

    def _comparison(self):
        right = tk.Frame(self, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")
        live = panel(right)
        live.pack(fill="x", pady=(0, 12))
        live.columnconfigure((0, 1), weight=1, uniform="reading")
        self.phase = label(live, "Ready", 16, NAVY, True, anchor="w")
        self.phase.grid(row=0, column=0, columnspan=2, sticky="ew", padx=16, pady=(12, 0))
        self.progress = ttk.Progressbar(live, mode="determinate")
        self.progress.grid(row=1, column=0, columnspan=2, sticky="ew", padx=16, pady=(8, 9))
        self.readings = {}
        for i, key in enumerate(("PAROS", DUT)):
            caption = "PAROS reference" if key == "PAROS" else "Raw DUT"
            if key == DUT and self.dut:
                caption += f" · {self.dut.name}"
            label(live, caption, 13, MUTED, True).grid(row=2, column=i, sticky="w", padx=16)
            value = label(live, "— psi", 25, BLUE if i == 0 else TEAL, True)
            value.grid(row=3, column=i, sticky="w", padx=16, pady=(0, 9))
            self.readings[key] = value
        self.target = label(live, "Only station holds are recorded.", 13, MUTED, anchor="w")
        self.target.grid(row=4, column=0, columnspan=2, sticky="ew", padx=16, pady=(0, 12))

        results = panel(right)
        results.pack(fill="both", expand=True)
        box = tk.Frame(results, bg=WHITE, padx=16, pady=12)
        box.pack(fill="both", expand=True)
        top = tk.Frame(box, bg=WHITE)
        top.pack(fill="x")
        label(top, "PAROS − raw DUT", 17, bold=True).pack(side="left")
        self.export_button = button(top, "Export CSV…", self._export, BLUE, WHITE, "#2054a6")
        self.export_button.config(disabledforeground="#cad9ef")
        self.export_button.pack(side="right")
        self.pairs = label(box, "Mean difference by station (psi)", 13, MUTED, anchor="w")
        self.pairs.pack(fill="x", pady=(3, 0))
        self.graph = tk.Canvas(box, bg=WHITE, height=84, width=370, highlightthickness=0)
        self.graph.pack(fill="both", expand=True, pady=6)
        self.graph.bind("<Configure>", self._plot)
        tk.Frame(box, height=1, bg=RULE).pack(fill="x")
        self.result_title = label(box, "Proposed DUT offset", 13, MUTED, True)
        self.result_title.pack(anchor="w", pady=(8, 0))
        self.result = label(box, size=21, color=TEAL, bold=True)
        self.result.pack(anchor="w")
        self.note = label(box, size=13, color=MUTED, anchor="w", justify="left", height=2, wraplength=390)
        self.note.pack(fill="x", pady=(3, 7))
        actions = tk.Frame(box, bg=WHITE)
        actions.pack(fill="x")
        self.apply_button = button(actions, "Apply offset", self._apply, TEAL, WHITE, "#056962")
        self.apply_button.config(disabledforeground="#c7e1de")
        self.apply_button.pack(side="left")
        self.clear_button = button(actions, "Clear offset", self._clear, BG, INK, RULE)
        self.clear_button.pack(side="left", padx=8)
        self.applied_label = label(actions, size=13, color=MUTED, bold=True)
        self.applied_label.pack(side="right")

    def _edit(self, *_):
        if self.active:
            return
        try:
            rows = [(m.get(), s.get()) for m, s in self.rows]
            plan = parse_plan(rows, self.interval.get())
            if self.dut and plan.maximum > self.dut.command_bar * PSI_PER_BAR / PSI_PER_METER:
                raise ValueError(f"Depth exceeds the {self.dut.command_bar:g} bar command limit.")
        except ValueError as exc:
            self.plan = None
            self.hint.config(text=str(exc), fg=ERROR if any(m or s for m, s in rows) else MUTED)
        else:
            self.plan = plan
            self.hint.config(text=f"Peak {plan.maximum * PSI_PER_METER:.2f} psi above start"
                             f"   ·   {duration_text(plan.duration)} before venting\n"
                             "Sampling speed depends on both sensors.", fg=MUTED)
        self._controls()
        self._table()

    def set_external_busy(self, busy):
        if self.external_busy != busy:
            self.external_busy = busy
            self._controls()

    def _controls(self):
        locked = self.active or self.external_busy
        for field in self.entries:
            field.config(state="disabled" if locked else "normal")
        if self.active:
            self.start_button.pack_forget()
            self.stop_button.pack(fill="x")
            self.stop_button.focus_set()
        else:
            self.stop_button.pack_forget()
            enabled = self.controller is not None and not locked and self.plan is not None
            title = "Start calibration…" if self.controller else "Monitoring only · Pump disabled"
            if self.dut is None:
                title = "Select a DUT to calibrate"
            self.start_button.config(text=title, state="normal" if enabled else "disabled",
                                     bg="#913225" if enabled else MUTED)
            self.start_button.pack(fill="x")
        for control, available in (
                (self.apply_button, self.proposed is not None and self.proposed != self.applied),
                (self.clear_button, self.applied is not None or (self.run is None and self.proposed is not None)),
                (self.export_button, self.run is not None and self.run.has_data)):
            control.config(state="normal" if available and not locked else "disabled")

    def _choose_file(self):
        return filedialog.asksaveasfilename(
            parent=self.winfo_toplevel(), title="Save calibration measurements",
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")],
            initialfile=f"calibration_{datetime.now():%Y%m%d_%H%M%S}.csv")

    def _request(self):
        if self.active or self.external_busy or not self.controller or self.plan is None:
            return
        if self.controller.state.phase == "Fault":
            self.show_fault()
            return
        plan = self.plan
        filename = self._choose_file()
        if not filename:
            return
        try:
            ref = self.controller.review(plan)
            peak = plan.maximum * PSI_PER_METER
            predicted = ref.dut_bar + peak / PSI_PER_BAR
            count = len(plan.stations)
            stations = "1 station" if count == 1 else f"{count} stations"
            if not messagebox.askyesno(
                    "Start physical calibration?",
                    "This powers the Proportion-Air controller and runs the stations in order.\n\n"
                    f"PAROS {ref.paros:.2f} psi    ·    Raw {self.dut.label} {ref.dut_bar:.4f} bar\n"
                    f"{stations} at {RAMP_RATE:g} m/s    ·    {plan.interval_ms} ms interval\n"
                    f"Peak {plan.maximum:g} m ({peak:.2f} psi above start), about {predicted:.4f} bar on the DUT\n"
                    f"Command limit {self.dut.command_bar:g} bar    ·    Software trip {self.dut.trip_bar:g} bar\n"
                    f"Approx. {duration_text(plan.duration)} before automatic venting\n\n"
                    "Start only if the system is depressurized and independent protection "
                    f"limits pressure to the rig rating and at most {self.dut.limit_bar:g} bar on the DUT. "
                    "Remain at the bench. Stop or Esc interrupts the run and can leave pressure.\n\n"
                    "Start calibration?", parent=self, default="no", icon="warning"):
                return
            run = CalibrationRun(plan, dut_name=self.dut.name)
            self.controller.request(plan, reviewed=ref)
        except ValueError as exc:
            messagebox.showerror("Cannot start calibration", str(exc), parent=self)
            return
        self.run, self.destination = run, Path(filename)
        self.active, self.complete, self.proposed = True, False, None
        self.on_activity()
        self._controls()
        self._results()
        self._display(self.controller.state)
        self.monitor.refresh()

    def stop(self, event=None):
        if self.active:
            self.controller.stop("Esc" if event is not None else "Stop pump")

    def accept(self, update):
        if self.active:
            state = self.controller.state
            self.run.accept(update, state.hold_starts, cutoff=state.hold_cutoff)

    def tick(self, now):
        if self.active:
            state = self.controller.state
            if state.active:
                self._display(state)
            else:
                self._finish(state)
        if self.winfo_ismapped() or self.active:
            for key, text in self.readings.items():
                status = self.statuses.get(key)
                if status and status.state(now) == "Online":
                    value = status.latest.reading.value
                    if key == DUT:
                        value *= PSI_PER_BAR
                    text.config(text=f"{value:.3f} psi")
                else:
                    text.config(text="— psi")

    def _finish(self, state):
        self.active = False
        self.complete = state.phase == "Complete"
        self.proposed = self.run.offset_bar if self.complete else None
        self._display(state)
        self._results()
        self._controls()
        self.on_activity()
        if self.complete:
            if self.run.has_data:
                self._save(self.destination)
            else:
                self.target.config(text="No samples to save. Check the hold times and interval.", fg=ERROR)
        elif state.error:
            self.show_fault()

    def _save(self, path):
        try:
            self.run.export_csv(path, complete=self.complete)
        except (OSError, ValueError) as exc:
            self.target.config(text="CSV save failed. Use Export CSV to retry.", fg=ERROR)
            messagebox.showerror("Could not save calibration CSV",
                                 f"{exc}\n\nUse Export CSV to retry before starting another run.",
                                 parent=self)
        else:
            saved = f"Saved {Path(path).name}" if self.complete else "Partial CSV saved. Check remaining pressure."
            self.target.config(text=saved[:60], fg=TEAL if self.complete else ERROR)

    def _export(self):
        if self.active or self.external_busy or not self.run or not self.run.has_data:
            return
        filename = self._choose_file()
        if filename:
            self._save(filename)

    def _apply(self):
        if not self.active and not self.external_busy and self.proposed is not None:
            self._change_offset(self.proposed)

    def _clear(self):
        if not self.active and not self.external_busy:
            if self.run is None:
                self.proposed = None
            self._change_offset(None)

    def _change_offset(self, value):
        self.set_offset(value)
        self.applied = value
        self._controls()
        self._results()
        try:
            self.store.save(value)
        except OSError as exc:
            messagebox.showwarning("Offset changed for this session",
                                   f"Could not update the saved offset.\n\n{exc}", parent=self)

    def _results(self):
        recalled = self.run is None and self.proposed is not None
        self.result_title.config(text="Saved DUT offset" if recalled else "Proposed DUT offset")
        result = "—"
        if self.proposed is not None:
            result = f"{self.proposed * PSI_PER_BAR:+.4f} psi   ·   {self.proposed:+.6f} bar"
            note = ("Confirm this is the same DUT before applying the saved value." if recalled else
                    "Each station has equal weight. Apply to System Status and future Prawler runs.")
        elif self.complete:
            missing = [str(i + 1) for i, count in enumerate(self.run.counts) if not count]
            where = "station" if len(missing) == 1 else "stations"
            note = f"No pairs at {where} {', '.join(missing)}. Try longer holds or a longer interval."
        elif self.run and not self.active:
            note = "Run interrupted. Export any partial measurements before starting a new run."
        else:
            note = "The offset aligns raw DUT readings with PAROS. It can include a difference in pressure references."
        self.result.config(text=result)
        self.note.config(text=note)
        applied = "Raw readings" if self.applied is None else f"Active {self.applied * PSI_PER_BAR:+.4f} psi"
        self.applied_label.config(text=applied, fg=MUTED if self.applied is None else TEAL)
        self._plot()

    def _table(self, current=0):
        same = self.run and self.run.plan == self.plan
        counts = self.run.counts if same else ()
        # Leave the Tk table and graph alone between measurements.
        key = (self.run, current, counts)
        if key == self.table_state:
            return
        self.table_state = key
        means = self.run.station_means if same else ()
        for i, (number, count, difference) in enumerate(self.cells):
            selected = current == i + 1
            number.config(bg=TEAL if selected else WHITE, fg=WHITE if selected else MUTED)
            count.config(text=str(counts[i]) if i < len(counts) else "—")
            delta = means[i] if i < len(means) else None
            difference.config(text=f"{delta * PSI_PER_BAR:+.4f}" if delta is not None else "—")
        if self.run:
            scope = "" if same else "Last run   ·   "
            self.pairs.config(text=f"{scope}{self.run.pair_count:,} pairs   ·   Mean difference by station (psi)")
            self._plot()

    def _display(self, state):
        plan = self.run.plan
        count = len(plan.stations)
        phase = state.phase
        current = state.station if phase in ("Moving", "Holding") else 0
        title = phase
        detail = "Preparing the pressure controller"
        done = len(state.hold_starts)
        if current:
            station = plan.stations[current - 1]
            title = f"Station {current} of {count}   ·   {phase}"
            detail = f"Station {station.meters:g} m   ·   Command {state.target:.2f} psi above start"
            if phase == "Holding":
                title += f"   {state.elapsed:.1f} / {station.hold_seconds:g} s"
                done = current - 1 + min(1, state.elapsed / station.hold_seconds)
        elif phase == "Venting":
            detail = "Waiting for pressure to fall"
        elif phase in ("Stopped", "Fault"):
            detail = "Check remaining pressure and isolation."
        self.phase.config(text=title, fg=ERROR if phase in ("Stopped", "Fault") else NAVY)
        self.target.config(text=detail, fg=MUTED)
        self.progress.config(value=done, maximum=count)
        self._table(current)

    def _plot(self, event=None):
        canvas = self.graph
        canvas.delete("all")
        w, h = canvas.winfo_width(), canvas.winfo_height()
        if w < 160 or h < 58:
            return
        means = self.run.station_means if self.run else ()
        points = [(i, v * PSI_PER_BAR) for i, v in enumerate(means) if v is not None]
        if not points:
            canvas.create_text(w / 2, h / 2, text="Waiting for paired measurements",
                               fill=MUTED, font=("Segoe UI", -13))
            return
        low, high = min(v for _, v in points), max(v for _, v in points)
        pad = max(0.002, (high - low) * 0.15)
        low, high = low - pad, high + pad

        def x(i):
            return 72 + (w - 84) * (i + 0.5) / len(means)

        def y(value):
            return 10 + (h - 34) * (high - value) / (high - low)

        font = ("Segoe UI", -12)
        for value in (low, (low + high) / 2, high):
            canvas.create_line(72, y(value), w - 8, y(value), fill=RULE)
            canvas.create_text(65, y(value), text=f"{value:+.3f}", anchor="e", font=font, fill=MUTED)
        for i in range(len(means)):
            canvas.create_text(x(i), h - 9, text=str(i + 1), font=font, fill=MUTED)
        if self.proposed is not None:
            at = y(self.proposed * PSI_PER_BAR)
            canvas.create_line(72, at, w - 8, at, dash=(5, 3), fill=BLUE, width=2)
        for i, value in points:
            cx, cy = x(i), y(value)
            canvas.create_oval(cx - 5, cy - 5, cx + 5, cy + 5, fill=TEAL, outline=WHITE)

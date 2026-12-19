"""Prawler profile editor with separate measured pressure traces."""

from datetime import datetime
import math
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from dut import BENCH_LIMIT_BAR, DUT, PSI_PER_BAR
from pressure_units import DECIMALS, UNITS_PER_BAR, convert_pressure, pressure_text
from prawler_profile import PSI_PER_METER, Profile
from prawler_run import Recording
from widgets import (BG, WHITE, INK, NAVY, RULE, MUTED, BLUE, VIOLET,
                     METRICS, STATES, button, draw_history, duration_text, label, panel)


def offset_text(offset_bar, unit):
    if offset_bar is None:
        return "Raw DUT"
    offset = convert_pressure(offset_bar, "bar", unit)
    return f"DUT offset {offset:+.{DECIMALS[unit]}f} {unit}"


class Measurement:
    def __init__(self, parent, row, redraw, *, dut=None):
        self.dut = dut
        self.offset_bar = None
        self.device = DUT if dut is not None else "PAROS"
        _, self.native, _, self.accent = METRICS[self.device]
        parent.rowconfigure(row, weight=1, uniform="sensor")
        box = panel(parent)
        box.grid(row=row, column=0, sticky="nsew", pady=(0 if row == 1 else 12, 0))
        tk.Frame(box, bg=self.accent, height=3).pack(fill="x")
        header = tk.Frame(box, bg=WHITE)
        header.pack(fill="x", padx=16, pady=(10, 0))
        title = dut.label if dut is not None else self.device
        label(header, title, 17, bold=True).pack(side="left")
        self.badge = label(header, size=12, bold=True)
        self.badge.pack(side="left", padx=10, ipady=2, ipadx=7)
        self.readout = label(header, size=21, color=self.accent, bold=True)
        self.readout.pack(side="right")
        self.caption = label(box, size=13, color=MUTED)
        self.caption.pack(anchor="w", padx=16)
        self.graph = tk.Canvas(box, bg=WHITE, highlightthickness=0, width=250, height=95)
        self.graph.pack(fill="both", expand=True, padx=10, pady=(3, 8))
        self.graph.bind("<Configure>", redraw)

    def set_unit(self, unit):
        self.unit = unit
        if self.dut is None:
            self.description = f"Feedback pressure ({unit})   ·   Unadjusted PAROS reading"
        else:
            limit = pressure_text(self.dut.limit_bar, "bar", unit)
            self.description = f"Output pressure ({unit})   ·   {self.dut.reference}   ·   Limit {limit}"
        self.caption.config(text=self.description)

    def show(self, status, now, run):
        state = status.state(now)
        latest = status.latest
        value = latest.reading.value if state == "Online" else None
        offset_bar = self.offset_bar
        if self.dut is not None and run is not None:
            offset_bar = run.dut_offset_bar
        offset = offset_bar or 0.0
        caption = self.description
        recent = None
        if run is None:
            draw_history(self.graph, self.device, status.history, now, state, unit=self.unit, offset=offset)
        else:
            points = run.samples[self.device]
            if self.device in run.truncated:
                recent = f"From {duration_text(points[0][0] - run.started)}"
                caption = f"Recent {len(points):,} samples ({self.unit})   ·   {recent}"
            end = run.finished if run.finished is not None else now
            if run.finished is not None:
                state = "Recorded"
            value = points[-1][1] if points and state in ("Recorded", "Online") else None
            # Keep both axes aligned as older points leave the rolling traces.
            first = min((run.samples[key][0][0] for key in run.truncated), default=run.started)
            end = max(end, run.started + 4)
            draw_history(self.graph, self.device, points, end, state,
                         max(4, end - first), origin=run.started, unit=self.unit, offset=offset)
        fg, bg = STATES.get(state, (MUTED, BG))
        # A calibration must never mask a raw limit or trip warning.
        if self.dut is not None and value is not None:
            at_limit = value >= self.dut.limit_bar
            if at_limit or (self.dut.command_bar > 0 and value >= self.dut.trip_bar):
                state = "At or above limit" if at_limit else "Trip threshold"
                if run is not None and run.finished is not None:
                    state = "Recorded high"
                fg, bg = STATES["Offline"]
        if offset_bar is not None:
            raw = pressure_text(value, self.native, self.unit)
            limit = "Limit " + pressure_text(self.dut.limit_bar, "bar", self.unit)
            caption = (f"Corrected ({self.unit})  ·  {offset_text(offset_bar, self.unit)}"
                       f"  ·  Raw {raw}  ·  {recent or limit}")
            if value is not None:
                value += offset
        self.caption.config(text=caption)
        self.badge.config(text=state, fg=fg, bg=bg)
        self.readout.config(text=pressure_text(value, self.native, self.unit))


class PrawlerTab(tk.Frame):
    def __init__(self, parent, statuses, refresh, controller=None, *, dut):
        super().__init__(parent, bg=BG, padx=22, pady=16)
        self.statuses = statuses
        self.refresh = refresh
        self.dut = dut
        self.controller = controller if dut is not None else None
        self.header_action = None
        self.on_activity = None
        self.external_busy = False
        self.recording = None
        self.progress = None
        self.profile = None
        self.run_view = False
        self.next_draw = 0
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)

        editor = panel(self)
        editor.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        tk.Frame(editor, height=3, bg=VIOLET).pack(fill="x")
        box = tk.Frame(editor, bg=WHITE, padx=18, pady=11)
        box.pack(fill="both", expand=True)
        header = tk.Frame(box, bg=WHITE)
        header.pack(fill="x")
        label(header, "Depth profile", 19, bold=True).pack(side="left")
        self.phase = label(header, size=13, color=VIOLET, bold=True)
        self.phase.pack(side="right", padx=(6, 0))
        fields = tk.Frame(box, bg=WHITE)
        fields.pack(fill="x", pady=(10, 0))
        fields.columnconfigure((0, 1), weight=1, uniform="field")
        self.entries = []
        self.values = []
        for i, (title, default) in enumerate((
                ("Minimum (m)", "0"), ("Maximum (m)", "130"),
                ("Fall rate (m/s)", "0.40"), ("Rise rate (m/s)", "0.40"),
                ("Iterations", "1"))):
            row, col = divmod(i, 2)
            pad = (0, 6) if col == 0 else (6, 0)
            label(fields, title, 13, MUTED, True).grid(
                row=row * 2, column=col, sticky="w", padx=pad)
            border = tk.Frame(fields, bg=BG, highlightbackground="#cbd6df", highlightthickness=1)
            border.grid(row=row * 2 + 1, column=col, sticky="ew", padx=pad, pady=(3, 8))
            var = tk.StringVar(self, value=default)
            entry = tk.Entry(border, textvariable=var, font=("Segoe UI", -16), width=13,
                             bg=BG, fg=INK, relief="flat", bd=0, disabledbackground=BG,
                             disabledforeground=MUTED, highlightthickness=0)
            entry.pack(fill="x", padx=8, pady=5)
            entry.bind("<FocusIn>", lambda e: e.widget.master.configure(highlightbackground=BLUE))
            entry.bind("<FocusOut>", lambda e: e.widget.master.configure(highlightbackground="#cbd6df"))
            self.entries.append(entry)
            self.values.append(var)
        self.continuous = tk.BooleanVar(self)
        self.continuous_check = tk.Checkbutton(
            fields, text="Continuous mode", variable=self.continuous, bg=WHITE,
            fg=INK, activebackground=WHITE, activeforeground=INK, selectcolor=WHITE,
            font=("Segoe UI", -13, "bold"), cursor="hand2", bd=0, highlightthickness=0)
        self.continuous_check.grid(row=5, column=1, sticky="w", padx=(5, 0), pady=(3, 8))
        self.info = label(box, size=13, color=MUTED, anchor="w", justify="left",
                          wraplength=306, height=2)
        self.info.pack(fill="x")
        self.preview = tk.Canvas(box, bg=WHITE, width=308, height=62, highlightthickness=0)
        self.preview.pack(fill="both", expand=True, pady=(4, 7))
        self.preview.bind("<Configure>", lambda e: self._preview())

        self.timing = label(box, size=13, color=MUTED, anchor="w")
        self.timing.pack(fill="x", pady=(0, 8))
        tk.Frame(box, height=1, bg=RULE).pack(fill="x")
        self.details = []
        for title in ("Profile depth", "Target pressure", "PAROS above zero"):
            line = tk.Frame(box, bg=WHITE)
            line.pack(fill="x", pady=(6, 0))
            caption = label(line, title, 14, MUTED)
            caption.pack(side="left")
            detail = label(line, size=15, bold=True)
            detail.pack(side="right")
            self.details.append(detail)
        self.pressure_label = caption
        if self.controller is None:
            label(box, "Monitoring only   ·   Pump output disabled", 13, VIOLET, True).pack(
                anchor="w", pady=(13, 0))
        else:
            actions = tk.Frame(box, bg=WHITE)
            actions.pack(fill="x", pady=(13, 0))
            self.physical_start = button(actions, "Run physical pump…", self._request_pump,
                                         "#913225", WHITE, "#75261b")
            self.finish = button(actions, "Finish & vent", self._request_finish, "#ffdb99", NAVY, "#ffe9bd")
            self.stop = button(actions, "Stop pump  (Esc)", self._cancel_pump, "#913225", WHITE, "#75261b")

        right = tk.Frame(self, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        toolbar = tk.Frame(right, bg=BG)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        label(toolbar, "Pressure", 18, bold=True).pack(side="left")
        self.unit = tk.StringVar(self, value="psi")
        self.units = ttk.Combobox(toolbar, state="readonly", width=6, textvariable=self.unit,
                                  values=tuple(UNITS_PER_BAR), font=("Segoe UI", -14))
        self.units.pack(side="left", padx=(10, 5))
        self.export = button(toolbar, "Export CSV…", self._export, BLUE, WHITE, "#2054a6")
        self.export.pack(side="right", padx=(10, 0))
        self.export.config(state="disabled", disabledforeground="#cad9ef")
        self.archive_warning = label(right, size=13, color=STATES["Offline"][0], wraplength=460)
        self.record = button(toolbar, "This run", lambda: self._scope(True), WHITE, INK, RULE)
        self.record.pack(side="right")
        self.live = button(toolbar, "Last 60 s", lambda: self._scope(False), WHITE, INK, RULE)
        self.live.pack(side="right", padx=(0, 5))
        self.charts = [Measurement(right, 1, self._redraw)]
        self.dut_chart = None
        if dut is not None:
            self.dut_chart = Measurement(right, 2, self._redraw, dut=dut)
            self.charts.append(self.dut_chart)
        for var in (*self.values, self.continuous):
            var.trace_add("write", self._edit)
        self.unit.trace_add("write", self._unit_changed)
        for chart in self.charts:
            chart.set_unit(self.unit.get())
        self._edit()

    @property
    def dut_offset_bar(self):
        return self.dut_chart.offset_bar if self.dut_chart else None

    def set_dut_offset(self, offset_bar: float | None):
        """Set the correction for live readings and future runs. None selects raw values."""
        if self.dut_chart is None:
            return
        if offset_bar is not None and not math.isfinite(offset_bar):
            raise ValueError("The DUT offset must be finite.")
        self.dut_chart.offset_bar = offset_bar
        self.dut_chart.show(self.statuses[DUT], time.monotonic(), self.recording if self.run_view else None)

    def _edit(self, *_):
        if self._active():
            return
        self.progress = None
        self._scope(False)
        try:
            limit = self.dut.limit_bar if self.dut is not None else BENCH_LIMIT_BAR
            iterations = None if self.continuous.get() else self.values[4].get()
            self.profile = Profile(*(v.get() for v in self.values[:4]),
                                   iterations=iterations, limit_bar=limit)
        except ValueError as exc:
            self.profile = None
            self.info.config(text=str(exc), fg=STATES["Offline"][0])
        else:
            self._profile_info()
        self._controls()
        self._display()

    def _profile_info(self):
        p, unit = self.profile, self.unit.get()
        peak = pressure_text(p.maximum * PSI_PER_METER, "psi", unit)
        per_meter = convert_pressure(PSI_PER_METER, "psi", unit)
        self.info.config(text=f"Fall {duration_text(p.fall_seconds)}    ·    Rise {duration_text(p.rise_seconds)}"
                         f"\nPeak {peak}    ·    {per_meter:.4g} {unit}/m", fg=MUTED)

    def _unit_changed(self, *_):
        if self.profile:
            self._profile_info()
        self._display()
        now = time.monotonic()
        for chart in self.charts:
            chart.set_unit(self.unit.get())
            chart.show(self.statuses[chart.device], now, self.recording if self.run_view else None)

    def _scope(self, record):
        self.run_view = record and self.recording is not None
        for control, selected in ((self.live, not self.run_view), (self.record, self.run_view)):
            control.config(bg=NAVY if selected else WHITE, fg=WHITE if selected else INK)
        self.record.config(state="normal" if self.recording and self.header_action != "Vent" else "disabled",
                           text="This run" if self._active() else "Last run")
        self._redraw()

    def _redraw(self, event=None):
        self.next_draw = 0

    def _active(self):
        return self.recording is not None and self.recording.finished is None

    def _faulted(self):
        return self.controller is not None and self.controller.state.phase == "Fault"

    def _show_fault(self):
        messagebox.showerror(
            "Pump fault latched",
            self.controller.state.error + "\n\nPressure and isolation are unverified. "
            "Check the equipment before restarting. Reopening the app clears the "
            "software latch only.",
            parent=self.winfo_toplevel())

    def set_header_action(self, action):
        self.header_action = action
        self.progress = None
        if action == "Vent":
            self._scope(False)
        elif action is None:
            self._scope(self.run_view)
        self._controls()
        self._display()

    def set_external_busy(self, busy):
        if busy != self.external_busy:
            self.external_busy = busy
            self._controls()
            self._display()

    def _controls(self):
        active = self._active()
        locked = active or bool(self.header_action) or self.external_busy
        self.continuous_check.config(state="disabled" if locked else "normal")
        for entry in self.entries:
            disabled = locked or (entry is self.entries[4] and self.continuous.get())
            entry.config(state="disabled" if disabled else "normal")
        self._export_state()
        if self.controller is None:
            return
        if active:
            self.physical_start.pack_forget()
            self.finish.pack(side="left", fill="x", expand=True, padx=(0, 8))
            self.stop.pack(side="right", fill="x", expand=True)
            self.stop.focus_set()
        else:
            self.finish.pack_forget()
            self.stop.pack_forget()
            fault = self._faulted()
            enabled = not self.external_busy and (fault or (self.profile is not None and not self.header_action))
            self.physical_start.config(text="Pump fault latched  ·  Details…" if fault else "Run physical pump…",
                                       state="normal" if enabled else "disabled")
            self.physical_start.pack(fill="x")

    def _request_pump(self):
        if self.controller is None or self._active() or self.header_action or self.external_busy:
            return
        if self._faulted():
            self._show_fault()
            return
        profile = self.profile
        if profile is None:
            return
        try:
            reference = self.controller.review(profile)
            peak = profile.maximum * PSI_PER_METER
            dut = self.dut
            unit = self.unit.get()
            repeat = ("Continuous mode until Stop pump, Finish & vent or a fault" if profile.iterations is None
                      else f"{profile.iterations} iteration" + ("s" if profile.iterations != 1 else ""))
            vents = ("Vents at the start, between iterations and at the end." if profile.vent_between
                     else "Vents only at the start and end of the run.")
            predicted = reference.dut_bar + peak / PSI_PER_BAR
            command = pressure_text(dut.command_bar, "bar", unit)
            trip = pressure_text(dut.trip_bar, "bar", unit)
            limit = pressure_text(dut.limit_bar, "bar", unit)
            if not messagebox.askyesno(
                    "Start the physical pump?",
                    "This will power the Proportion-Air controller using test.ctl wiring.\n\n"
                    f"PAROS {pressure_text(reference.paros, 'psi', unit)}    ·    "
                    f"Raw {dut.label} {pressure_text(reference.dut_bar, 'bar', unit)}\n"
                    f"Profile {profile.minimum:g} to {profile.maximum:g} m and back\n"
                    f"{repeat}    ·    {duration_text(profile.duration)} per fall and rise\n"
                    f"{vents}\n"
                    f"Peak {pressure_text(peak, 'psi', unit)} above surface, about "
                    f"{pressure_text(predicted, 'bar', unit)} on the raw DUT reading\n"
                    f"Command limit {command}   ·   Software trip {trip}\n\n"
                    "Finish & vent ends the profile early and requests the final vent. "
                    "Stop pump or Esc requests immediate shutdown and can leave pressure.\n\n"
                    "Start only if the system is depressurized, the exhaust path is safe and independent protection "
                    f"limits pressure to the rig rating and at most {limit} on the DUT. "
                    "Software alone cannot prevent overshoot. Remain at the bench.\n\nStart the run?",
                    parent=self, default="no", icon="warning"):
                return
            started = time.monotonic()
            self.controller.request(profile, reviewed=reference)
        except ValueError as exc:
            messagebox.showerror("Cannot start pump", str(exc), parent=self)
            return
        self.progress = self.controller.state
        self.finish.config(state="normal" if self.progress.can_finish_run else "disabled")
        if self.recording is not None:
            self.recording.close()
        self.recording = Recording(started, dut_offset_bar=self.dut_offset_bar)
        if self.on_activity is not None:
            self.on_activity()
        self.archive_warning.grid_remove()
        self._scope(True)
        self._controls()
        self._display()
        self.refresh()

    def _request_finish(self):
        if self._active() and self.controller.state.can_finish_run:
            self.controller.finish_run()
            self.finish.config(state="disabled")
            self.stop.focus_set()

    def _cancel_pump(self, event=None):
        if self.header_action or self._active():
            self.controller.stop("Esc" if event is not None else "Stop pump")

    def _can_export(self):
        return (self.recording is not None and not self._active() and not self.header_action
                and not self.external_busy and self.recording.has_data and not self.recording.archive_error)

    def _export_state(self):
        self.export.config(state="normal" if self._can_export() else "disabled")
        if self.recording and self.recording.archive_error:
            self.archive_warning.config(text=f"CSV unavailable. {self.recording.archive_error}")
            self.archive_warning.grid(row=3, column=0, sticky="ew", pady=(6, 0))

    def _export(self):
        # A native file dialog can capture Escape and block the Tk heartbeat.
        if not self._can_export():
            return
        unit = self.unit.get()
        correction = offset_text(self.recording.dut_offset_bar, unit)
        filename = filedialog.asksaveasfilename(
            parent=self.winfo_toplevel(), title=f"Export last Prawler run ({unit})   ·   {correction}",
            defaultextension=".csv", filetypes=[("CSV files", "*.csv")],
            initialfile=f"prawler_{datetime.now():%Y%m%d_%H%M%S}_{unit}.csv")
        if not filename:
            return
        try:
            self.recording.export_csv(filename, unit)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Could not export measurements", str(exc), parent=self)

    def destroy(self):
        if self.recording is not None:
            self.recording.close()
        super().destroy()

    def accept(self, update):
        if update.device in ("PAROS", DUT):
            if self.recording is not None:
                self.recording.accept(update)
                if self.recording.finished is not None:
                    self._export_state()
            self._redraw()

    def _finish_run(self, now):
        self.recording.finished = now
        if self.on_activity is not None:
            self.on_activity()
        self._controls()
        self._display()
        # Keep remaining pressure visible after an interrupted run.
        self._scope(self.run_view and self.progress.phase == "Complete")
        if self.progress.error:
            for chart in self.charts:
                chart.show(self.statuses[chart.device], now, None)
            self._show_fault()

    def tick(self, now):
        if self.controller is not None:
            if self.header_action and not self.controller.state.active:
                self.set_header_action(None)
                if self._faulted():
                    self._show_fault()
            if self._active():
                previous = self.progress
                self.progress = self.controller.state
                if not self.progress.active:
                    self._finish_run(now)
                elif self.progress.can_finish_run != previous.can_finish_run:
                    self.finish.config(state="normal" if self.progress.can_finish_run else "disabled")
        if self.recording and self.recording.archive_error and not self.archive_warning.winfo_manager():
            self._export_state()
        if not self.winfo_ismapped():
            return
        if self._active() or self.header_action == "Vent":
            self._display()
        if now >= self.next_draw:
            for chart in self.charts:
                chart.show(self.statuses[chart.device], now, self.recording if self.run_view else None)
            self.next_draw = now + 1

    def _display(self):
        live, p = self.progress, self.profile
        phase = live.phase if live else "Ready" if p else "Check inputs"
        if self.header_action:
            phase = self.controller.state.phase if self.header_action == "Vent" else "Initializing"
        if self._faulted():
            phase = "Pump fault"
        self.phase.config(text=phase, fg=STATES["Offline"][0] if phase == "Pump fault" else VIOLET)
        unit = self.unit.get()
        elapsed = live.elapsed if live else 0.0
        timing = "Enter a valid profile"
        if p:
            iteration = live.iteration if live else 1
            count = f"{iteration} of {p.iterations}" if p.iterations is not None else str(iteration)
            timing = f"Iteration {count}    ·    {duration_text(elapsed)} / {duration_text(p.duration)}"
        self.timing.config(text=timing)
        fields = ("—", "—", "—")
        self.pressure_label.config(text="PAROS above zero")
        if self.header_action == "Vent":
            self.timing.config(text="Manual vent   ·   Stop with Esc")
            self.pressure_label.config(text="FIO6 monitor")
            reading = self.controller.state.vent_latest
            fields = ("—", "—", pressure_text(reading.pa, "psi", unit) if reading else "—")
        elif live:
            if live.phase == "Stopped":
                self.timing.config(text="Stopped   ·   Check for remaining pressure")
            elif live.phase == "Fault":
                self.timing.config(text="Pump fault   ·   Check pressure and isolation")
            elif live.phase == "Checking":
                self.timing.config(text="Checking fresh zero-depth readings")
            elif live.phase in ("Settling", "Retrying"):
                self.timing.config(text="Checking minimum PWM and FIO5 voltage")
            elif live.phase == "Powering":
                self.timing.config(text="Power on   ·   Waiting for fresh readings")
            elif live.phase == "Approaching":
                self.timing.config(text=f"Approaching {p.minimum:g} m   ·   Iteration {count}")
            elif live.phase == "Venting":
                vent = {"start": "Venting before start",
                        "between": f"Venting after iteration {live.iteration}",
                        "end": "Final vent"}
                self.timing.config(text=vent.get(live.vent_stage, "Waiting for pressure to fall"))
            fields = (f"{live.target / PSI_PER_METER:.2f} m", pressure_text(live.target, "psi", unit),
                      pressure_text(live.feedback, "psi", unit) if live.feedback is not None else "—")
        for detail, text in zip(self.details, fields):
            detail.config(text=text)
        self._preview()

    def _preview(self):
        c, p = self.preview, self.profile
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if not p or w < 100 or h < 42:
            return
        top, bottom = 21, h - 22
        turn = 7 + (w - 14) * (p.fall_seconds / p.duration)
        c.create_polygon(7, top, turn, bottom, w - 7, top, fill="#f1eefc")
        c.create_line(7, top, turn, bottom, w - 7, top, width=2, fill=VIOLET)
        font = ("Segoe UI", -12, "bold")
        c.create_text(4, 8, text=f"{p.minimum:g} m", anchor="w", fill=MUTED, font=font)
        c.create_text(w - 4, 8, text=f"{p.minimum:g} m", anchor="e", fill=MUTED, font=font)
        c.create_text(max(56, min(w - 56, turn)), h - 8, text=f"{p.maximum:g} m",
                      fill=VIOLET, font=font)
        if self.progress:
            t = self.progress.elapsed
            x = 7 + (w - 14) * (t / p.duration)
            y = top + (bottom - top) * ((p.depth_at(t) - p.minimum) / (p.maximum - p.minimum))
            c.create_line(x, top, x, y, fill=VIOLET, dash=(3, 3))
            c.create_oval(x - 5, y - 5, x + 5, y + 5, fill=VIOLET, outline=WHITE, width=2)

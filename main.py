"""EDD Pressure Tester. Run with py -3.12 edd_pressure_tester.pyw."""

from queue import Empty
import time
import tkinter as tk
from tkinter import messagebox, ttk

from bench_config import DEFAULT_DUT
from calibration import CalibrationTab
from dut import DUT, PSI_PER_BAR
from labjack_io import ATMOSPHERE_PSI, CHANNELS
from monitor import HISTORY_SECONDS, POLL_SECONDS, U3, Monitor, Status
from prawler import PrawlerTab
from pump_control import ZERO_BAND
from widgets import (BG, WHITE, RULE, NAVY, INK, MUTED, TEAL, BLUE, METRICS, STATES,
                     axis, button, draw_history, label, panel)

APP_NAME = "EDD Pressure Tester"


def vent_report(state, statuses, now, dut):
    """Keep the powered readings separate from the dashboard snapshot."""
    before, latest = state.vent_before, state.vent_latest
    if state.phase == "Vent finished":
        lines = ["Vent sequence ended. Pressure release unverified."]
    else:
        lines = [f"Stopped via {state.stop_source}" if state.stop_source else state.phase]
    if state.error:
        lines.append(state.error)
    if latest and latest.outside_band:
        warnings = latest.outside_band.replace(DUT, dut.label)
        lines.append(f"Outside the ±{ZERO_BAND:g} psi vent warning band while enabled — {warnings}.")
    elif latest is None:
        lines.append("No complete set of fresh readings after controller startup.")
    if state.vent_enable_seen:
        lines.extend((
            "", f"Time from enable check to shutdown request   {state.elapsed:.1f} s",
            "U3 verified FIO0 and FIO3 high, FIO2 low, PWM16 at 65535.",
        ))
    else:
        lines.append("The U3 enable check did not complete.")
    if state.vent_trigger_psi is not None:
        lines.append(f"FIO6 read {state.vent_trigger_psi:.2f} psi "
                     f"(≤ {ZERO_BAND:g} psi), starting the final second.")
    if latest is not None:
        lines.extend((
            "", "Before enable → last readings with enable high",
            f"PAROS   {before.paros:.2f} → {latest.paros:.2f} psi",
            f"Raw {dut.label}   {before.dut_bar:.4f} → {latest.dut_bar:.4f} bar",
            f"FIO6 monitor   {before.pa:.2f} → {latest.pa:.2f} psi",
        ))
    lines.extend(("", "Latest samples when this report opened"))
    for role in ("PAROS", DUT):
        status = statuses[role]
        name = f"Raw {dut.label}" if role == DUT else role
        _, unit, digits, _ = METRICS[role]
        availability = status.state(now)
        if availability == "Online":
            sample = status.latest
            lines.append(f"{name}   {sample.reading.value:.{digits}f} {unit}   ·   {sample.clock}")
        else:
            lines.append(f"{name}   {availability} — reading unavailable")
    lines.extend(("", "FIO6 controls the vent timer. It cannot verify valve motion or zero "
                  "outlet pressure. Keep the source isolated and check pressure independently."))
    return "\n".join(lines)


class DeviceCard:
    def __init__(self, parent, name, column, dut, *, last):
        self.name = name
        self.display_name = dut.label if name == DUT else name
        self.reference = dut.reference if name == DUT else "Reference unknown"
        title, unit, self.precision, accent = METRICS[name]
        outer = panel(parent)
        outer.grid(row=0, column=column, sticky="nsew", padx=(8 if column else 0, 0 if last else 8))
        tk.Frame(outer, height=3, bg=accent).pack(fill="x")
        box = tk.Frame(outer, bg=WHITE, padx=18, pady=13)
        box.pack(fill="both", expand=True)
        top = tk.Frame(box, bg=WHITE)
        top.pack(fill="x")
        label(top, self.display_name, 16, INK, True).pack(side="left")
        self.badge = label(top, size=12, bold=True)
        self.badge.pack(side="right", ipady=3, ipadx=9)
        label(box, title, 14, MUTED).pack(anchor="w", pady=(10, 0))

        reading = tk.Frame(box, bg=WHITE)
        reading.pack(fill="x")
        self.value = label(reading, size=38, bold=True)
        self.value.pack(side="left")
        label(reading, unit, 18, MUTED, True).pack(side="left", padx=7, pady=(15, 0))
        self.alternate = label(reading, size=15, color=accent, bold=True)
        self.alternate.pack(side="right", pady=(15, 0))
        info = tk.Frame(box, bg=WHITE)
        info.pack(fill="x", pady=(1, 12))
        self.detail = label(info, size=13, color=MUTED, anchor="w")
        self.detail.pack(side="left", fill="x", expand=True)
        self.error = ""
        self.more = tk.Button(info, text="Details", cursor="hand2", bg=WHITE, fg=BLUE,
                              command=self.show_error,
                              font=("Segoe UI", -13, "underline"), relief="flat",
                              bd=0, padx=0, pady=0)
        tk.Frame(box, height=1, bg=RULE).pack(fill="x")
        foot = tk.Frame(box, bg=WHITE)
        foot.pack(fill="x", pady=(10, 0))
        self.connection = label(foot, size=13, color=MUTED)
        self.connection.pack(side="left")
        self.clock = label(foot, size=13, color=MUTED)
        self.clock.pack(side="right")

    def show_error(self):
        messagebox.showinfo(f"{self.display_name} connection", self.error,
                            parent=self.more.winfo_toplevel())

    def render(self, status, state, offset_bar=None):
        fg, bg = STATES[state]
        self.badge.config(text=f"●  {state}", fg=fg, bg=bg)
        update = status.latest
        reading = update.reading if state == "Online" else None
        self.alternate.config(text="")
        self.more.pack_forget()
        if reading is None:
            self.value.config(text="—", fg=MUTED)
            if state == "Connecting":
                detail = "Waiting for first reading"
            elif state == "Stale":
                detail = "No recent reading"
            else:
                detail = update.error.replace("\n", " ")
                if len(detail) > 27:
                    detail = detail[:26] + "…"
                self.error = update.error
                self.more.pack(side="right", before=self.detail)
            self.detail.config(text=detail, fg=fg)
            self.connection.config(text="Retrying automatically" if state == "Offline" else "")
        else:
            value = reading.value
            if self.name == DUT and offset_bar is not None:
                value += offset_bar
            self.value.config(text=f"{value:.{self.precision}f}", fg=INK)
            if self.name == U3:
                detail = f"Firmware {reading.firmware:.2f}    ·    Internal AIN30"
            else:
                if self.name == DUT:
                    self.alternate.config(text=f"{value * PSI_PER_BAR:.2f} psi")
                detail = self.reference
                if reading.temperature is not None:
                    detail = f"{reading.temperature:.2f} °C    ·    {detail}"
                if self.name == DUT and offset_bar is not None:
                    detail = f"Corrected   ·   Raw {reading.value:.4f} bar"
                    if reading.temperature is not None:
                        detail += f"   ·   {reading.temperature:.1f} °C"
            self.detail.config(text=detail, fg=MUTED)
            self.connection.config(text=reading.connection)
        self.clock.config(text=update.clock if update else "")


class History:
    def __init__(self, parent, statuses, dut):
        self.statuses = statuses
        self.dut_offset_bar = None
        box = panel(parent)
        box.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        top = tk.Frame(box, bg=WHITE)
        top.pack(fill="x", padx=18, pady=(14, 0))
        label(top, "Pressure history", 18, bold=True).pack(side="left")
        self.tabs = {}
        for name in ("PAROS", DUT):
            if name not in statuses:
                continue
            caption = dut.label if name == DUT else name
            tab = button(top, caption, lambda key=name: self.select(key), BG, MUTED, RULE)
            tab.pack(side="right", padx=(3, 0))
            self.tabs[name] = tab
        self.subtitle = label(box, color=MUTED, size=13)
        self.subtitle.pack(anchor="w", padx=18, pady=(3, 0))
        self.graph = tk.Canvas(box, bg=WHITE, highlightthickness=0, height=90, width=200)
        self.graph.pack(fill="both", expand=True, padx=16, pady=10)
        self.graph.bind("<Configure>", lambda event: self.draw(time.monotonic()))
        self.select(DUT if DUT in statuses else "PAROS")

    def select(self, name):
        self.device = name
        title, unit, _, accent = METRICS[name]
        correction = "   ·   Corrected" if name == DUT and self.dut_offset_bar is not None else ""
        self.subtitle.config(text=f"{title} ({unit})    ·    Last {HISTORY_SECONDS} seconds{correction}")
        for key, tab in self.tabs.items():
            tab.config(bg=accent if key == name else BG, fg=WHITE if key == name else MUTED,
                       activebackground=accent if key == name else RULE)
        self.draw(time.monotonic())

    def draw(self, now):
        status = self.statuses[self.device]
        offset = self.dut_offset_bar if self.device == DUT else None
        draw_history(self.graph, self.device, status.history, now, status.state(now), offset=offset or 0.0)


class PinPanel:
    def __init__(self, parent):
        box = panel(parent)
        box.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        label(box, "LabJack I/O", 18, bold=True).pack(anchor="w", padx=18, pady=(15, 0))
        label(box, f"Amber indicates a mode mismatch    ·    PA offset {ATMOSPHERE_PSI:g} psi",
              13, MUTED).pack(anchor="w", padx=18, pady=(3, 7))
        label(box, "* FIO5 uses test.ctl scaling. Physical tap unverified.",
              13, MUTED).pack(side="bottom", anchor="w", padx=18, pady=(0, 10))
        table = tk.Frame(box, bg=WHITE)
        table.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        table.columnconfigure(1, weight=1)
        for column, title in enumerate(("Pin", "Signal", "test.ctl", "U3 now", "Scaled")):
            label(table, title, 12, MUTED, True).grid(
                row=0, column=column, sticky="w" if column < 2 else "e", padx=6, pady=(0, 4))
        self.cells = []
        for i, channel in enumerate(CHANNELS):
            table.rowconfigure(i + 1, weight=1)
            cells = []
            for col, title in enumerate((f"FIO{i}", channel.name, channel.mode, "—", "—")):
                cell = label(table, title, 13, MUTED if col in (0, 2) else INK,
                             col in (0, 4), anchor="w" if col < 2 else "e")
                cell.config(bg="#f3f7fa" if i % 2 == 0 else WHITE, padx=6)
                cell.grid(row=i + 1, column=col, sticky="nsew")
                cells.append(cell)
            self.cells.append((cells[3], cells[4]))

    def render(self, reading):
        for i, (raw, scaled) in enumerate(self.cells):
            pin = reading.pins[i] if reading else None
            mismatch = pin and pin.mode != CHANNELS[i].mode
            raw.config(text=pin.raw if pin else "—", fg="#96510a" if mismatch else INK)
            scaled.config(text=pin.scaled if pin else "—")


class Dashboard:
    def __init__(self, root, monitor):
        self.root = root
        self.monitor = monitor
        self.statuses = {device: Status() for device in monitor.sources}
        self.previous = {}
        root.title(APP_NAME)
        root.configure(bg=BG)
        root.geometry("1120x760")
        root.minsize(980, 690)
        root.bind("<F5>", self.refresh)
        root.bind("<Control-q>", self.close)
        root.protocol("WM_DELETE_WINDOW", self.close)

        header = tk.Frame(root, bg=NAVY, padx=16, pady=15)
        header.pack(fill="x")
        gauge = tk.Canvas(header, width=36, height=34, bg=NAVY, highlightthickness=0)
        gauge.pack(side="left", padx=(0, 12))
        gauge.create_arc(3, 3, 33, 33, start=-36, extent=252, style="arc",
                         outline="#69e2cf", width=3)
        gauge.create_line(18, 18, 26, 10, fill=WHITE, width=3)
        gauge.create_oval(15, 15, 21, 21, fill=WHITE, outline="")
        label(header, APP_NAME, 22, WHITE, True).pack(side="left")
        self.refresh_button = button(header, "Refresh", self.refresh, "#2b4961", WHITE, "#385d78")
        self.refresh_button.pack(side="right")
        self.vent_button = button(header, "Vent", self.vent, "#ffdb99", NAVY, "#ffe9bd")
        self.vent_button.pack(side="right", padx=(0, 9))
        self.vent_button.config(disabledforeground="#aabfce")
        self.initialize_button = button(header, "Initialize", self.initialize,
                                        "#78ead2", NAVY, "#a6f4e4")
        self.initialize_button.pack(side="right", padx=(0, 9))
        self.initialize_button.config(disabledforeground="#aabfce")
        self.summary = label(header, size=14, color=WHITE, bold=True)
        self.summary.pack(side="right", padx=12)
        self.report_button = button(header, "Vent report", self._show_vent_report,
                                    "#2b4961", WHITE, "#385d78")
        self.setup_status = label(header, size=13, color="#bcd4e4")
        self.setup_status.pack(side="right")

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TNotebook", background=NAVY, borderwidth=0, tabmargins=(22, 0, 0, 0))
        style.configure("TNotebook.Tab", font=("Segoe UI", -14, "bold"),
                        padding=(18, 7), borderwidth=0, background=NAVY, foreground="#cedeeb")
        style.map("TNotebook.Tab", background=[("selected", BG), ("active", "#284962")],
                  foreground=[("selected", INK), ("active", WHITE)])
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True)
        status_page = tk.Frame(self.tabs, bg=BG)
        self.prawler = PrawlerTab(self.tabs, self.statuses, monitor.refresh, monitor.controller, dut=monitor.dut)
        self.calibration = CalibrationTab(self.tabs, self.statuses, monitor, self._sync_operations,
                                          self._set_dut_offset, self.prawler._show_fault)
        self.tabs.add(status_page, text="System Status", underline=0)
        self.tabs.add(self.calibration, text="Calibration Mode", underline=0)
        self.tabs.add(self.prawler, text="Prawler Mode", underline=0)
        self.prawler.on_activity = self._sync_operations
        root.bind("<Escape>", self._escape)
        self.tabs.enable_traversal()

        footer = tk.Frame(status_page, bg=BG, padx=24, pady=10)
        footer.pack(side="bottom", fill="x")
        mode = "Monitoring only" if self.monitor.controller is None else "System Status"
        label(footer, mode, 13, TEAL, True).pack(side="left")
        label(footer, f"PA monitor 10 Hz   ·   Other U3 inputs 1 Hz   ·   Sensors every {POLL_SECONDS} s",
              13, MUTED).pack(side="left", padx=18)
        label(footer, "Truck unmonitored    ·    Relay and valve positions unverified",
              13, MUTED).pack(side="right")

        top = tk.Frame(status_page, bg=BG)
        top.pack(fill="x", padx=22, pady=(20, 16))
        count = len(self.statuses)
        top.columnconfigure(tuple(range(count)), weight=1, uniform="device")
        self.cards = {name: DeviceCard(top, name, i, monitor.dut, last=i == count - 1)
                      for i, name in enumerate(self.statuses)}
        bottom = tk.Frame(status_page, bg=BG)
        bottom.pack(fill="both", expand=True, padx=22)
        bottom.columnconfigure(0, weight=2, uniform="panel")
        bottom.columnconfigure(1, weight=2, uniform="panel")
        bottom.rowconfigure(0, weight=1)
        self.history = History(bottom, self.statuses, monitor.dut)
        self.pins = PinPanel(bottom)
        self.next_draw = 0
        self.tick()

    def _set_dut_offset(self, offset_bar):
        # Only the presentation layer and future Prawler recordings use this.
        self.prawler.set_dut_offset(offset_bar)
        self.history.dut_offset_bar = offset_bar
        self.history.select(self.history.device)
        status = self.statuses[DUT]
        self.cards[DUT].render(status, status.state(time.monotonic()), offset_bar)

    def _running(self):
        return self.prawler._active() or self.calibration.active

    def _sync_operations(self):
        owner = None
        if self.calibration.active:
            owner = self.calibration
        elif self.prawler._active():
            owner = self.prawler
        for tab in self.tabs.tabs():
            locked = owner is not None and tab != str(owner)
            self.tabs.tab(tab, state="disabled" if locked else "normal")
        self.prawler.set_external_busy(self.calibration.active)
        self._setup_header()

    def _escape(self, event):
        if self.calibration.active:
            self.calibration.stop(event)
        else:
            self.prawler._cancel_pump(event)

    def close(self, event=None):
        # Keep the display alive through output shutdown and any driver fault.
        if self.prawler.header_action or self._running():
            self.monitor.controller.stop("window close")
            return
        self.root.destroy()

    def initialize(self):
        controller = self.monitor.controller
        if controller is None or self._running():
            return
        if self.prawler.header_action == "Initialize":
            controller.stop()
            return
        if self.prawler.header_action:
            return
        if controller.state.phase == "Fault":
            self.prawler._show_fault()
            return
        try:
            reference = controller.review()
            if not messagebox.askyesno(
                    "Initialize pressure controller?",
                    f"PAROS {reference.paros:.2f} psi    ·    Raw {self.monitor.dut.label} {reference.dut_bar:.4f} bar\n\n"
                    "Check the sensors and set FIO4 to minimum PWM (65535). "
                    "Controller power, signal and watchdog enables will be held low. "
                    "This will not start a pressure cycle.\n\n"
                    "Confirm the pressure source is isolated and stored pressure is secured.",
                    parent=self.root, default="no", icon="warning"):
                return
            controller.initialize(reviewed=reference)
        except ValueError as exc:
            messagebox.showerror("Cannot initialize", str(exc), parent=self.root)
            return
        self.prawler.set_header_action("Initialize")
        self.monitor.refresh()
        self._setup_header()

    def vent(self):
        controller = self.monitor.controller
        if controller is None or self._running():
            return
        if self.prawler.header_action == "Vent":
            controller.stop("Stop vent")
            return
        if self.prawler.header_action or controller.state.phase == "Fault":
            return
        try:
            paros, dut_bar = controller.review_vent()
            if not messagebox.askyesno(
                    "Vent the pressure system?",
                    f"PAROS {paros:.2f} psi    ·    Raw {self.monitor.dut.label} {dut_bar:.4f} bar\n\n"
                    "Vent powers the Proportion-Air controller and watchdog with the "
                    "signal relay commanded off and PWM at 65535. Power stays on while "
                    f"FIO6 reads above {ZERO_BAND:g} psi, then for one more second.\n\n"
                    "There is no fixed vent timeout. Remain at the bench. "
                    "Use Stop vent or Esc to stop. Pressure can remain when the sequence ends.\n\n"
                    "Confirm the pressure source is isolated, the exhaust path is safe "
                    "and independent pressure protection is in place. "
                    "Check for remaining pressure afterward.\n\nStart venting?",
                    parent=self.root, default="no", icon="warning"):
                return
            controller.vent()
        except ValueError as exc:
            messagebox.showerror("Cannot vent", str(exc), parent=self.root)
            return
        self.prawler.set_header_action("Vent")
        self.monitor.refresh()
        self._setup_header()

    def _show_vent_report(self):
        state = self.monitor.controller.state
        if state.manual_vent and not state.active and not self._running():
            messagebox.showwarning("Last vent attempt",
                                   vent_report(state, self.statuses, time.monotonic(), self.monitor.dut),
                                   parent=self.root)

    def _setup_header(self):
        controller = self.monitor.controller
        state = controller.state if controller else None
        action = self.prawler.header_action
        venting = action == "Vent"
        initializing = action == "Initialize"
        enabled = controller is not None and not self._running()
        self.calibration.set_external_busy(self.prawler._active() or bool(action))
        text, color = "", "#bcd4e4"
        if action:
            text = {"Checking": "Checking instruments…", "Settling": "Waiting for PWM…",
                    "Retrying": "Rechecking FIO5…"}.get(state.phase, "Checking outputs…")
            if venting and state.phase == "Venting":
                detail = "Waiting for FIO6" if state.vent_trigger_psi is None else "Final second"
                text = f"Venting {state.elapsed:.1f} s   ·   {detail}"
        elif state and state.phase == "Vent finished":
            if not state.vent_latest:
                text, color = "Last vent   ·   Missing readings", "#ffb8a4"
            elif state.vent_latest.outside_band:
                text, color = "Last vent   ·   Pressure warning", "#ffb8a4"
            else:
                text, color = "Last vent   ·   Verify pressure", "#ffdb99"
        elif state and state.manual_vent and state.phase == "Stopped":
            text, color = "Vent stopped   ·   Verify pressure", "#ffdb99"
        elif state and state.phase == "Initialized":
            text, color = f"Initialized   ·   FIO5 {state.zero_signal_v:.3f} V", "#78ead2"
        elif state and state.phase == "Fault":
            text, color = "Pump fault latched", "#ffb8a4"
        self.setup_status.config(text=text, fg=color)
        if enabled and not action and state.manual_vent and not state.active:
            self.report_button.pack(side="right", before=self.setup_status, padx=(9, 0))
        else:
            self.report_button.pack_forget()
        title = "Cancel" if initializing else "Initialize"
        fault = state is not None and state.phase == "Fault"
        if not action and fault:
            title = "Fault details"
        can_init = enabled and not venting
        can_vent = enabled and not initializing and not fault
        self.initialize_button.config(text=title, state="normal" if can_init else "disabled",
                                      bg=("#ffb8a4" if initializing else "#78ead2") if can_init else "#2b4961")
        self.vent_button.config(text="Stop vent" if venting else "Vent",
                                state="normal" if can_vent else "disabled",
                                bg=("#ffb8a4" if venting else "#ffdb99") if can_vent else "#2b4961")

    def refresh(self, event=None):
        if self.refresh_button["state"] == "normal":
            self.monitor.refresh()
            self.refresh_button.config(state="disabled", disabledforeground="#b1cadb")
            self.root.after(700, lambda: self.refresh_button.config(state="normal"))

    def tick(self):
        while True:
            try:
                update = self.monitor.updates.get_nowait()
            except Empty:
                break
            self.statuses[update.device].accept(update)
            self.prawler.accept(update)
            self.calibration.accept(update)

        now = time.monotonic()
        count = 0
        for device, status in self.statuses.items():
            state = status.state(now)
            count += state == "Online"
            last = status.latest
            key = (last.reading, last.clock, last.error, state) if last else state
            if self.previous.get(device) != key:
                self.cards[device].render(status, state, self.history.dut_offset_bar)
                if device == U3:
                    self.pins.render(status.latest.reading if state == "Online" else None)
                else:
                    self.next_draw = 0
                self.previous[device] = key
        total = len(self.cards)
        self.summary.config(text=f"●  {count} of {total} online",
                            fg="#78ead2" if count == total else "#ffdb99")
        # The dashboard owns the heartbeat for every pump operation.
        if self.monitor.controller is not None:
            self.monitor.controller.heartbeat()
        self.prawler.tick(now)
        self.calibration.tick(now)
        self._setup_header()
        if now >= self.next_draw and self.history.graph.winfo_ismapped():
            self.history.draw(now)
            self.next_draw = now + 1
        self.root.after(100, self.tick)


def main(*, pump_enabled=True, dut=DEFAULT_DUT):
    root = tk.Tk()
    monitor = Monitor(pump_enabled=pump_enabled, dut=dut)
    Dashboard(root, monitor)
    monitor.start()
    try:
        root.mainloop()
    finally:
        monitor.close()


if __name__ == "__main__":
    main()

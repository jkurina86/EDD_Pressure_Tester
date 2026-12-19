"""Shared Tk components for the pressure tester."""

import math
import tkinter as tk

from dut import DUT
from monitor import HISTORY_SECONDS, STALE_SECONDS, U3
from pressure_units import DECIMALS, MINIMUM_TICK, convert_pressure


BG, WHITE, RULE = "#eff3f7", "#ffffff", "#dbe4ec"
NAVY, INK, MUTED = "#10283e", "#142e43", "#536a80"
TEAL, BLUE, VIOLET = "#007f78", "#2864c6", "#6651b4"
METRICS = {
    DUT: ("Output pressure", "bar", 4, TEAL),
    "PAROS": ("Feedback pressure", "psi", 2, BLUE),
    U3: ("Internal temperature", "°C", 2, VIOLET),
}
STATES = {
    "Online": ("#086a50", "#def6ed"),
    "Connecting": (MUTED, BG),
    "Offline": ("#a43432", "#ffebea"),
    "Stale": ("#8a5100", "#fff2d8"),
}


def label(parent, text="", size=14, color=INK, bold=False, **options):
    return tk.Label(parent, text=text, bg=parent["bg"], fg=color, bd=0, padx=0, pady=0,
                    font=("Segoe UI", -size, "bold" if bold else "normal"), **options)


def button(parent, text, command, bg, fg, active):
    return tk.Button(parent, text=text, command=command, relief="flat", overrelief="flat",
                     bg=bg, fg=fg, activebackground=active, activeforeground=fg,
                     cursor="hand2", padx=14, pady=5, bd=0, font=("Segoe UI", -13, "bold"))


def panel(parent):
    return tk.Frame(parent, bg=WHITE, highlightbackground=RULE, highlightthickness=1)


def duration_text(seconds):
    if 0 < seconds < 1:
        return f"{seconds:.2g} s"
    if seconds >= 360000:
        return f"{seconds / 3600:.3g} h"
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours}:" if hours else "") + f"{minutes:02}:{seconds:02}"


def axis(values, minimum_tick):
    """Five grid lines with a minimum range so small noise stays small."""
    low, high = min(values), max(values)
    target = max((high - low) / 3, minimum_tick)
    power = 10 ** math.floor(math.log10(target))
    step = next(n * power for n in (1, 2, 2.5, 5, 10) if n * power >= target)
    base = round(((low + high) / 2) / step) * step - 2 * step
    return base, step


def tick_text(seconds, window, elapsed):
    if seconds == 0 and not elapsed:
        return "Now"
    prefix = "" if elapsed else "−"
    if window <= 120:
        return f"{prefix}{seconds:.0f} s"
    if window <= 7200:
        return f"{prefix}{seconds / 60:.1f} min"
    return f"{prefix}{seconds / 3600:.1f} h"


def draw_history(graph, device, history, now, state, window=HISTORY_SECONDS, origin=None, *,
                 unit=None, offset=0.0):
    """Apply the native-unit offset to real samples, leaving gaps across disconnects."""
    graph.delete("all")
    left, right = 65, graph.winfo_width() - (36 if origin is not None else 22)
    top, bottom = 19, graph.winfo_height() - 32
    if right <= left or bottom <= top:
        return
    start = now - window
    _, native, _, color = METRICS[device]
    unit = unit or native
    factor = convert_pressure(1, native, unit)
    points = [(t, None if v is None else (v + offset) * factor)
              for t, v in history if start <= t <= now]
    values = [v for _, v in points if v is not None]
    if not values:
        message = f"No {device} samples in this run" if origin is not None else f"Waiting for {device} readings"
        graph.create_text((left + right) / 2, (top + bottom) / 2, text=message,
                          fill=MUTED, font=("Segoe UI", -15))
        return
    base, step = axis(values, MINIMUM_TICK[unit])
    decimals = min(DECIMALS[unit], 4) if unit != "bar" else 3
    tick_font = ("Segoe UI", -12)
    for i in range(5):
        y = bottom - i * (bottom - top) / 4
        x = left + i * (right - left) / 4
        graph.create_line(left, y, right, y, fill=RULE)
        graph.create_text(left - 10, y, text=f"{base + i*step:.{decimals}f}", anchor="e",
                          fill=MUTED, font=tick_font)
        seconds = (4 - i) * window / 4 if origin is None else start - origin + i * window / 4
        graph.create_text(x, bottom + 18, text=tick_text(seconds, window, origin is not None),
                          fill=MUTED, font=tick_font)
    # Keep long recordings responsive by drawing one polyline per continuous
    # segment. Disconnects and stale intervals still break the trace.
    segment = []
    previous = None
    for t, value in points:
        if value is None or (previous is not None and t - previous >= STALE_SECONDS):
            if len(segment) >= 4:
                graph.create_line(*segment, fill=color, width=2)
            segment.clear()
            previous = None
        if value is None:
            continue
        x = right - (now - t) / window * (right - left)
        y = bottom - (value - base) * (bottom - top) / (4 * step)
        if previous is None or len(points) <= 100:
            graph.create_oval(x - 2, y - 2, x + 2, y + 2, fill=color, outline=color)
        segment.extend((x, y))
        previous = t
    if len(segment) >= 4:
        graph.create_line(*segment, fill=color, width=2)
    if previous is not None and state == "Online":
        graph.create_oval(x - 5, y - 5, x + 5, y + 5, fill=color, outline=WHITE, width=2)

"""LabJack monitoring profile from test.ctl. No relay or PWM writes."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import math


# CLASS_SETTINGS default, in psi. Only the PA monitor uses this offset.
ATMOSPHERE_PSI = 10.5
PA_INTERVAL = 0.1
SLOW_INTERVAL = 1.0
PA_PIN = 6


@dataclass(frozen=True)
class Channel:
    name: str
    mode: str
    slope: float = 0
    offset: float = 0
    unit: str = ""


# Index equals the U3-LV FIO number. See docs/test_ctl/configuration.md
# and docs/test_ctl/sequences/SETUP_PWM.txt for Timer 0.
CHANNELS = (
    Channel("24 V enable", "OUT"),
    Channel("PA temperature", "AIN", 100, 0, "°C"),
    Channel("Signal relay", "OUT"),
    Channel("Watchdog enable", "OUT"),
    Channel("PWM command", "PWM16"),
    Channel("Signal voltage*", "AIN", 5.4, -0.107, "V"),
    Channel("PA monitor", "AIN", 540, 1.08 - ATMOSPHERE_PSI, "psi"),
    Channel("Main supply", "AIN", 12.092, 0.3285, "V"),
)
ANALOG_PINS = tuple(i for i, channel in enumerate(CHANNELS) if channel.mode == "AIN")


@dataclass(frozen=True)
class Pin:
    mode: str
    raw: str
    scaled: str = "—"
    value: float | None = None


def _bit(get, pin, kind):
    # Only _DIR and _STATE are non-mutating. A plain GET_DIGITAL_BIT
    # would silently switch an output to input.
    value = get("DIGITAL_BIT_" + kind, pin)
    if value not in (0, 1):
        raise OSError(f"Invalid FIO{pin} {kind} readback ({value!r})")
    return bool(value)


def is_output(get, pin):
    # On the bench U3, PORT_DIR with width 8 returned 0x08 for 0x0D.
    # Use each pin's direction for both monitoring and output verification.
    return _bit(get, pin, "DIR")


def is_high(get, pin):
    return _bit(get, pin, "STATE")


def pin_modes(get, config):
    modes = ["AIN" if get("ANALOG_ENABLE_BIT", pin) else None for pin in range(8)]

    first = int(config("TIMER_COUNTER_PIN_OFFSET"))
    timers = int(config("NUMBER_TIMERS_ENABLED"))
    for timer in range(timers):
        if first + timer < 8:
            mode = int(get("TIMER_MODE", timer))
            modes[first + timer] = {0: "PWM16", 1: "PWM8", 10: "Sys timer"}.get(
                mode, f"T{timer} mode {mode}")
    pin = first + timers
    for counter in (0, 1):
        if get("COUNTER_ENABLE", counter) and pin < 8:
            modes[pin] = f"Counter {counter}"
            pin += 1
    return tuple(mode or ("OUT" if is_output(get, pin) else "IN")
                 for pin, mode in enumerate(modes))


def reset_timer_on_fio4(get, config, modes):
    """Recognize the U3 ConfigIO reset state with all pump enables driven low."""
    return (modes[4] == "Sys timer"
            and config("NUMBER_TIMERS_ENABLED") == 1
            and config("TIMER_COUNTER_PIN_OFFSET") == 4
            and get("TIMER_MODE", 0) == 10
            and config("TIMER_CLOCK_BASE") == 2
            and not get("ANALOG_ENABLE_BIT", 4)
            and not any(get("COUNTER_ENABLE", i) for i in (0, 1))
            and all(modes[i] == "OUT" and not is_high(get, i) for i in (0, 2, 3)))


@contextmanager
def monitor_inputs(get, config, set_analog):
    """Avoid a ConfigIO write that would reset a running PWM timer to mode 10."""
    before = pin_modes(get, config)
    if config("NUMBER_TIMERS_ENABLED") and not reset_timer_on_fio4(get, config, before):
        # An existing PWM or unrelated timer must survive monitor open/close.
        yield
        return
    with ExitStack() as restore:
        for pin in ANALOG_PINS:
            # Respect any existing output, timer, counter or analog assignment.
            if before[pin] == "IN":
                set_analog(pin, True)
                restore.callback(set_analog, pin, False)
        after = pin_modes(get, config)
        for pin, mode in enumerate(before):
            expected = "AIN" if pin in ANALOG_PINS and mode == "IN" else mode
            if after[pin] != expected:
                raise OSError(f"FIO{pin} expected {expected}, found {after[pin]}")
        try:
            yield
        finally:
            # An explicit pressure run may have configured PWM since entry.
            # Even restoring a single analog pin can reset the timer mode.
            # https://support.labjack.com/docs/configio-u3-and-u6
            pending = restore.pop_all()
            if config("NUMBER_TIMERS_ENABLED") == 0:
                pending.close()


def analog_reading(get, pin):
    volts = get("AIN", pin)
    if not math.isfinite(volts):
        raise ValueError(f"Invalid voltage on FIO{pin}")
    channel = CHANNELS[pin]
    raw = f"{volts:.3f} V"
    if channel.mode != "AIN":
        return Pin("AIN", raw)
    value = channel.slope * volts + channel.offset
    return Pin("AIN", raw, f"{value:.2f} {channel.unit}", value)


def read_pins(get, config):
    modes = pin_modes(get, config)
    pins = []
    for pin, mode in enumerate(modes):
        if mode == "AIN":
            pins.append(analog_reading(get, pin))
        elif mode in ("IN", "OUT"):
            level = "High" if is_high(get, pin) else "Low"
            pins.append(Pin(mode, f"{mode} {level}"))
        else:
            pins.append(Pin(mode, mode))
    return tuple(pins)


def sample_pins(get, config, previous, full):
    """Read PA pressure on every tick and refresh the remaining pins at 1 Hz."""
    if full or not previous or previous[PA_PIN].mode != "AIN":
        return read_pins(get, config)
    if not get("ANALOG_ENABLE_BIT", PA_PIN):
        raise OSError("FIO6 analog input is no longer enabled")
    pins = list(previous)
    pins[PA_PIN] = analog_reading(get, PA_PIN)
    return tuple(pins)

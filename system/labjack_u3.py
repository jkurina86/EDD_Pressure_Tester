"""LabJack U3-LV session for monitoring and operator-requested outputs."""

from contextlib import contextmanager
import ctypes as ct
import os
from pathlib import Path
import time

from labjack_io import ANALOG_PINS, PA_INTERVAL, SLOW_INTERVAL, monitor_inputs, sample_pins
from readings import Reading

U3_SERIAL = "320061080"


@contextmanager
def connect(controller=None):
    dll = Path(os.environ["SystemRoot"]) / "System32" / "LabJackUD.dll"
    if not dll.exists():
        raise OSError("LabJack UD driver not installed")
    ud = ct.WinDLL(str(dll))
    number, string, value = ct.c_long, ct.c_char_p, ct.c_double
    ud.OpenLabJackS.argtypes = [string, string, string, number, ct.POINTER(number)]
    ud.eGetSS.argtypes = [number, string, string, ct.POINTER(value), number]
    ud.eGetS.argtypes = [number, string, number, ct.POINTER(value), number]
    ud.ePutS.argtypes = [number, string, number, value, number]
    ud.ErrorToString.argtypes = [number, ct.POINTER(ct.c_char)]
    ud.ErrorToString.restype = None
    ud.Close.argtypes = []
    ud.Close.restype = None
    handle = number()

    def check(code):
        if code:
            message = ct.create_string_buffer(512)
            ud.ErrorToString(code, message)
            raise OSError(f"UD {code} · {message.value.decode(errors='replace')}")

    def config(field):
        result = value()
        check(ud.eGetSS(handle, b"LJ_ioGET_CONFIG", ("LJ_ch" + field).encode(),
                        ct.byref(result), 0))
        return result.value

    def get(field, channel, count=0):
        result = value()
        check(ud.eGetS(handle, ("LJ_ioGET_" + field).encode(), channel,
                       ct.byref(result), count))
        return result.value

    def set_analog(pin, enable):
        if pin not in ANALOG_PINS:
            raise ValueError(f"FIO{pin} is not a project analog input")
        check(ud.ePutS(handle, b"LJ_ioPUT_ANALOG_ENABLE_BIT", pin, int(enable), 0))

    try:
        check(ud.OpenLabJackS(b"LJ_dtU3", b"LJ_ctUSB", U3_SERIAL.encode(),
                              0, ct.byref(handle)))
        if int(config("SERIAL_NUMBER")) != int(U3_SERIAL) or config("U3HV"):
            raise ValueError("Unexpected LabJack device")
        firmware = config("FIRMWARE_VERSION")
        outputs = None
        if controller is not None:
            from pump_io import PumpOutputs
            outputs = PumpOutputs(ud, handle, check, get, config)
        pins = ()
        tick = 0
        temp = None

        def read(force=False):
            nonlocal tick, pins, temp
            acquired = time.monotonic()
            full = force or tick == 0 or (controller is not None and controller.state.active)
            pins = sample_pins(get, config, pins, full)
            if full:
                temp = get("AIN", 30) - 273.15
            tick = (tick + 1) % round(SLOW_INTERVAL / PA_INTERVAL)
            reading = Reading(temp, f"USB  /  {U3_SERIAL}", firmware=firmware, pins=pins)
            if controller is not None:
                controller.service(outputs, reading, acquired)
            return reading

        with monitor_inputs(get, config, set_analog):
            try:
                yield read
            finally:
                if controller is not None:
                    controller.disconnect()
    finally:
        ud.Close()

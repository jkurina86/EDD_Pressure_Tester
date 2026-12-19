"""Windows HID transport for the pressurizer's KELLER D-Line adapter."""

import ctypes as ct
from contextlib import contextmanager
import struct
import subprocess
import time

from dut import DeviceUnderTest
from . import Reading

ADAPTER = "00003AC8"
PRODUCT = 62680190
# Transmitter 62680190 reports a 0–30 bar PA measurement range in words
# 0x13–0x16 (docs/keller_i2c.md). This is the documented measurement
# maximum. The application ceiling is 95% of this value, or 28.5 bar.
FULL_SCALE_BAR = 30.0
INTERFACE = r"\\?\hid#vid_07c0&pid_1503&mi_01#"


def _interface():
    listing = subprocess.check_output(
        ["pnputil.exe", "/enum-devices", "/connected", "/class", "HIDClass", "/interfaces"],
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=5,
    ).decode("ascii", errors="ignore")
    paths = [path for path in listing.split() if path.lower().startswith(INTERFACE)]
    if not paths:
        raise OSError("D-Line adapter not found")
    if len(paths) != 1:
        raise OSError("Multiple D-Line adapters")
    return paths[0]


class Adapter:
    def __init__(self, handle):
        self.handle = handle

    def transfer(self, packet=None):
        import _winapi as win

        if packet is None:
            op, err = win.ReadFile(self.handle, 64, True)
        else:
            report = bytes(packet).ljust(64, b"\0")
            op, err = win.WriteFile(self.handle, report, True)
        if err == win.ERROR_IO_PENDING and win.WaitForSingleObject(op.event, 1200):
            op.cancel()
            op.GetOverlappedResult(True)
            raise TimeoutError("D-Line adapter timed out")
        size, status = op.GetOverlappedResult(True)
        if status or size != 64:
            raise OSError(f"HID transfer failed ({status}, {size} bytes)")
        if packet is None:
            return op.getbuffer()

    def request(self, *packet):
        self.transfer(packet)
        reply = self.transfer()
        if reply[0] != packet[0] or (reply[0] in (2, 3) and reply[1] & 0xC0):
            raise OSError(f"Unexpected HID response {reply[:7].hex(' ')}")
        if reply[0] == 3 and reply[1] != packet[1]:
            raise OSError("Incomplete D-Line response")
        return reply

    @contextmanager
    def i2c(self):
        """Restore the initial adapter mode before returning each reading."""
        mode = self.request(0xFE)[1]
        if mode not in (0, 1):
            raise OSError("Unknown I²C adapter mode")
        try:
            if not mode:
                self.transfer([1, 1, 0])
                time.sleep(0.03)
                if self.request(0xFE)[1] != 1:
                    raise OSError("Could not enable adapter I²C")
            yield
        finally:
            if not mode:
                self.transfer([1, 0, 0])
                time.sleep(0.02)
                if self.request(0xFE)[1] != 0:
                    raise OSError("Could not restore adapter I²C mode")

    def query(self, command):
        # Only identification, scaling and single-measurement commands.
        if command not in (0, 1, 0x12, 0x13, 0x14, 0x15, 0x16, 0xAC):
            raise ValueError("Unsupported transmitter command")
        count = 5 if command == 0xAC else 3
        self.request(2, 0xC2, 0x80, command)
        time.sleep(0.020 if count == 5 else 0.006)
        for _ in range(5):
            data = self.request(3, count, 0x81)[2:2 + count]
            if data[0] & 0x20:
                time.sleep(0.01)
                continue
            if data[0] & 0xFC != 0x40:
                raise OSError(f"Transmitter status 0x{data[0]:02X}")
            return data[1:]
        raise TimeoutError("Transmitter stayed busy")

    def read(self):
        with self.i2c():
            bar, temp = decode(self.query(0xAC))
        return Reading(bar, "USB HID  /  I²C 0x40", temperature=temp)

    def verify_sensor(self):
        product = int.from_bytes(self.query(1) + self.query(0), "big")
        mode = self.query(0x12)[1] & 3
        limits = struct.unpack(">ff", b"".join(self.query(i) for i in range(0x13, 0x17)))
        if product != PRODUCT or mode != 1 or limits != (0.0, FULL_SCALE_BAR):
            raise ValueError("Unexpected KELLER model, reference or range")


def decode(data):
    pressure, temperature = struct.unpack(">HH", data)
    return (pressure - 16384) * FULL_SCALE_BAR / 32768, ((temperature >> 4) - 24) * 0.05 - 50


@contextmanager
def connect():
    import _winapi as win

    # A second reader could consume a pending reply or change the adapter mode.
    handle = win.CreateFile(_interface(), win.GENERIC_READ | win.GENERIC_WRITE,
                            0, 0, win.OPEN_EXISTING, win.FILE_FLAG_OVERLAPPED, 0)
    try:
        serial = ct.create_unicode_buffer(128)
        get_serial = ct.windll.hid.HidD_GetSerialNumberString
        get_serial.restype = ct.c_ubyte
        if not get_serial(ct.c_void_p(handle), serial, ct.sizeof(serial)):
            raise OSError("Cannot identify D-Line adapter")
        if serial.value != ADAPTER:
            raise ValueError(f"Expected D-Line adapter {ADAPTER}")
        adapter = Adapter(handle)
        with adapter.i2c():
            adapter.verify_sensor()

        yield adapter.read
    finally:
        win.CloseHandle(handle)


KELLER = DeviceUnderTest(
    name="KELLER",
    connect=connect,
    full_scale_bar=FULL_SCALE_BAR,
    reference="Sealed gauge",
    calibration_id=f"keller_dline-{ADAPTER}-{PRODUCT}",
    # PA zero is 1 bar absolute. Small negative offsets are possible.
    valid_pressure=lambda bar: bar > -1.0,
)

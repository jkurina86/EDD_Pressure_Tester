"""PAROS feedback transducer on the bench FTDI serial adapter."""

from contextlib import contextmanager
import math

from readings import Reading

PAROS_PORT_ID = "A9053V68A"


def paros_query(port, command):
    port.write(f"*0100{command}\r\n".encode("ascii"))
    line = port.read_until(b"\r\n", size=80)
    if not line.endswith(b"\r\n"):
        raise TimeoutError(f"No complete PAROS reply to {command}")
    if not line.startswith(b"*0001"):
        raise ValueError("Unexpected PAROS response address")
    return line[5:-2]


def paros_number(payload):
    value = float(payload)
    if not math.isfinite(value):
        raise ValueError("Invalid PAROS reading")
    return value


@contextmanager
def connect():
    try:
        import serial
        from serial.tools.list_ports import comports
    except ImportError as exc:
        raise RuntimeError("Install pyserial to read PAROS") from exc

    # Follow the known FTDI adapter if Windows reassigns its COM port.
    matches = [p.device for p in comports() if p.serial_number == PAROS_PORT_ID
               and (p.vid, p.pid) == (0x0403, 0x6001)]
    if len(matches) != 1:
        raise OSError("PAROS adapter not found")
    port = serial.Serial(port=None, baudrate=9600, timeout=2, write_timeout=1)
    port.port = matches[0]
    port.dtr = port.rts = False
    with port:
        # Measurements carry no units. Reject an unexpected or streaming reply.
        if paros_query(port, "UN") != b"UN=1" or paros_query(port, "TU") != b"TU=0":
            raise ValueError("Expected PAROS single readings in psi and °C")

        def read():
            pressure = paros_number(paros_query(port, "P3"))
            temp = paros_number(paros_query(port, "Q3"))
            return Reading(pressure, f"{port.port}  /  9600 baud", temperature=temp)

        yield read

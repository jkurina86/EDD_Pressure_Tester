# EDD Pressure Tester

Windows desktop software for a pressure test bench with a PAROS reference
sensor, a LabJack U3-LV and a Proportion-Air controller. The current
device under test (DUT) is a KELLER D-Line pressure transducer.

| Tab | Purpose |
| --- | --- |
| System Status | Inspect live instrument readings, pressure history and LabJack signals. |
| Calibration Mode | Compare up to ten depth stations, save a CSV and review an additive DUT offset. |
| Prawler Mode | Run repeated depth profiles, plot both sensors and export measurements. |

## Run on Windows

Use 64-bit Python 3.12 with Tkinter and the LabJack UD driver. From the
repository root, run these commands in PowerShell.

```powershell
py -3.12 -m pip install -r requirements.txt
py -3.12 edd_pressure_tester.pyw
```

For subsequent launches, you can also double-click
[edd_pressure_tester.pyw](edd_pressure_tester.pyw).

The [system drivers](system/) and [DUT drivers](devices/) target specific
hardware identifiers. Review the [DUT selection](bench_config.py) and
[LabJack pin assignments](labjack_io.py) before connecting a different bench.

## Physical pump cycle

Prawler Mode vents at the start and end of a run. It also vents between
iterations when the minimum depth is below 10 m. Choose **Finish & vent**
to end a continuous run or finish early. **Stop pump** and **Esc** request
immediate shutdown and can leave pressure in the system.

## Vent

The header **Vent** button runs a separate powered sequence. It waits for
FIO6 to read 5 psi or less, then holds for one more second. The manual
sequence has no fixed timeout. Use **Stop vent** or **Esc** to interrupt it.
Check for remaining pressure independently.

## Test offline

The test suite uses simulated instrument responses and a memory-only LabJack.

```powershell
py -3.12 -m unittest discover -s tests -t .
```

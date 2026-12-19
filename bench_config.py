"""Select the pressure device under test here before opening the app."""

from devices.keller_dline import KELLER

# Set to None for PAROS and LabJack monitoring without a DUT.
DEFAULT_DUT = KELLER

"""Ford make profile: PCM enhanced reads (Mode 22) on HS-CAN. Data only; the rules live in make_profile.py.

Talking to a module (OBDLink EX / STN2232, OBDLink Family Reference and Programming Manual rev. F, 2025-08-29,
https://www.scantool.net/scantool/downloads/682/obdlink_frpm_f.pdf): Ford 11-bit modules answer on request
ID + 8, which matches the adapter's automatic flow-control pairing (section 12), so no STCFCPA. Ford reads
work in the default session: this profile never asks for service 10.

Services: 22 (read by identifier), 19 01 / 19 02 (DTC count / DTCs by status mask, for #80) and 3E 00
(tester present, for #79's presence check).

DID table: adapted from OBDb Ford-Fusion (https://github.com/OBDb/Ford-Fusion): signalsets/v3/default.json
for the formulas and tests/test_cases/2010 for which ones a 2010 Fusion V6 answered. OBDb data is licensed
CC BY-SA 4.0 (https://creativecommons.org/licenses/by-sa/4.0/); the DIDS table below is shared under the same
licence, with credit to OBDb. OBDb marks 2011 and 2012 unverified for these, so each one is "seen on a 2010"
until it answers on the car (`./diag <vehicle> module probe` records that in module_support.json).

More modules (ABS, IPC, RCM... #79) and the MS-CAN bus (STP 53 / STP 33, #81) are added here, not in core.
"""
from make_profile import Bus, Did, MakeProfile, Module

OBDB = "from OBDb, seen on a 2010"


def _d(did, name, nbytes, unit, column, **kw):
    return Did(did=did, name=name, module="PCM", nbytes=nbytes, unit=unit, confidence="seen", source=OBDB,
               column=column, **kw)


DIDS = (  # CC BY-SA 4.0, from OBDb Ford-Fusion (see module docstring)
    _d("1E1C", "Transmission fluid temp", 2, "°C", "tft_C", div=16, signed=True),
    _d("0345", "Misfire events, latest cycle", 4, "count", "misf_events"),
    _d("0382", "Misfire acceleration, cylinder 1", 1, "", "misf_c1", div=64, signed=True),
    _d("0388", "Misfire acceleration, cylinder 2", 1, "", "misf_c2", div=64, signed=True),
    _d("038A", "Misfire acceleration, cylinder 3", 1, "", "misf_c3", div=64, signed=True),
    _d("038B", "Misfire acceleration, cylinder 4", 1, "", "misf_c4", div=64, signed=True),
    _d("038C", "Misfire acceleration, cylinder 5", 1, "", "misf_c5", div=64, signed=True),
    _d("0398", "Misfire acceleration, cylinder 6", 1, "", "misf_c6", div=64, signed=True),
    _d("03EC", "Ignition correction, cylinder 1", 2, "°", "ign_corr_c1_deg", div=512, signed=True),
    _d("0403", "Knock sensor 1, raw", 2, "count", "knock1"),
    _d("0404", "Knock sensor 2, raw", 2, "count", "knock2"),
    _d("0334", "Cylinder head temp", 2, "°C", "cht_C", div=64, signed=True),
    _d("038E", "EVAP pressure sensor, raw", 2, "count", "evap_raw"),
    _d("1166", "EVAP purge commanded", 2, "%", "purge22_pct", mul=100, div=32768),
    _d("0316", "Intake cam solenoid duty", 2, "%", "vct_int_duty_pct", mul=25, div=8192),
    _d("0318", "Intake cam position, actual", 2, "°", "vct_int_act_deg", div=16, signed=True),
    _d("03BC", "Intake cam position, desired", 2, "°", "vct_int_des_deg", div=16, signed=True),
    _d("031A", "Intake cam position error", 2, "°", "vct_int_err_deg", div=16, signed=True),
    _d("F43C", "Catalyst temp (Ford mirror of PID 3C)", 2, "°C", "cat_temp22_C", div=10, add=-40),
    _d("0304", "Commanded generator voltage", 2, "V", "gen_cmd_V", mul=0.000488),
    _d("16E8", "Commanded generator duty", 2, "%", "gen_duty_pct", mul=0.003052),
    _d("1E12", "Current gear", 1, "", "gear"),
    _d("D137", "DTC count", 1, "count", "dtc_count22"),
)

# `obd_log --enhanced` / `drive start --enhanced` (#82): the PCM values for this car's open problems, as extra
# log columns read on the slow rows. Only the ones `module probe` found supported on the car are asked.
LOG_DIDS = ("0382", "0388", "038A", "038B", "038C", "0398",  # misfire acceleration, cylinders 1-6
            "0345",                                           # misfire events, latest cycle
            "1E1C", "0334",                                   # transmission fluid temp, cylinder head temp
            "0403", "0404",                                   # knock sensors 1 and 2, raw
            "1166")                                           # EVAP purge commanded

PROFILE = MakeProfile(
    make="Ford",
    names=("Ford",),
    # Ford-brand WMIs from the public list (Wikibooks, Vehicle Identification Numbers (VIN codes)/World
    # Manufacturer Identifier (WMI): https://en.wikibooks.org/wiki/Vehicle_Identification_Numbers_(VIN_codes)/
    # World_Manufacturer_Identifier_(WMI)). Lincoln and Mercury are left out until one is checked.
    wmis=("1FA", "1FB", "1FC", "1FD", "1FM", "1FT", "1ZV", "2FA", "2FM", "2FT",
          "3FA", "3FE", "3FM", "3FT"),
    buses=(Bus(name="HS-CAN", protocol="6", default=True),),  # OBD pins 6/14, ISO 15765-4 CAN 11/500 (STP 33)
    modules=(Module(name="PCM", request_id="7E0", response_id="7E8", bus="HS-CAN", confidence="checked",
                    source="answers Mode 01-0A on the 2012 Fusion's scans; OBDb 2010 test data for Mode 22"),),
    dids=DIDS,
    services=("22", "1901", "1902", "3E00"),
    attribution="DID table adapted from OBDb Ford-Fusion (github.com/OBDb/Ford-Fusion), CC BY-SA 4.0",
    log_dids=LOG_DIDS,
)

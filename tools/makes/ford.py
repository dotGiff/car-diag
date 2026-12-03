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

HS-CAN module table (#79), 2010-2012 Fusion (CD338). Which modules sit on HS-CAN: Ford workshop manual, 2011
Fusion FWD V6-3.0L, Module Communications Network, Principles of Operation (via charm.li): ABS, APIM (if
equipped), HCM (if equipped), IPC (the only gateway, on both buses), OCSM, PCM, PSCM (if equipped), RCM, TCM (if
equipped). Addresses and confidence per module below: checked = answered on the owner's car; seen = answered on
a 2010 Fusion in OBDb test data; reported = a Ford module chart for a related model or a community list;
unknown = find by scan. Every module's presence check is 22 F188 (Ford software part number, reported for Ford
modules), then 3E 00 once (`./diag <vehicle> module discover`). Modules on both buses get a name per bus
(IPC-HS / IPC-MS, APIM-HS / APIM-MS). Those are added here, not in core.

MS-CAN (#81): the medium-speed body bus on OBD pins 3 and 11 (ISO 15765, 11-bit, 125 kbps). The OBDLink EX
(STN2232, "Low cost OBD to USB with support for MS CAN", FRPM rev. F section 3.1) switches its one CAN
transceiver there with `STP 53` and back to HS-CAN with `STP 33`, confirmed by `STPR` printing 33 (FRPM section
8.6; only one bus is active at a time). Core sends these from the MS-CAN Bus below, never hard-coded. Which
modules sit on MS-CAN: the same Ford manual page lists APIM (if equipped), ACM, DSP (if equipped), DDM (if
equipped), DSM (if equipped), DCSM (if equipped), FCIM, FDIM, GPSM (if equipped), HVAC (if equipped), ILCM (if
equipped), IPC (gateway), PAM (if equipped), SJB, SOD-L and SOD-R (if equipped). In OBDb's 2010 test data the
SJB (726) DIDs got no answer on HS-CAN, which fits it living on MS-CAN. Only modules with a sourced address are
in the table; DDM, DSM, DCSM, DSP, GPSM, ILCM, SOD-L and SOD-R stay out until a source or the car confirms one
(an unknown ID is never addressed).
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

# Module codes (#80): Ford's engineering tool (DET) sent 19 02 8F to module 727 and got back
# 59 02 CA E1 00 00 0A E1 01 00 0A 9A 89 13 0A = U2100:00, U2101:00, B1A89:13, each status 0A. The same thread
# shows `03 19 02 8F` (a length byte in front) refused with 7F 03 11: send the service bytes only.
DET = ("Ford DET log, module 727, 19 02 8F: https://stackoverflow.com/questions/17621766/ford-can-data-and-elm327")

FFGUIDE = ("Ford Focus module chart https://www.ffguide.net/module_configuration_diagnosis_and_testing-687.html; "
           "https://carcoding.app/en/ecu/brand/ford/")
FOFUSION2 = ("2013+ Fusion chart https://www.fofusion2.com/ford_fusion_module_configuration_system_operation_and_"
             "component_description_description_and_operation-2618.html")


DET_ACM = "Ford DET capture of 727 answering 19 02 8F: https://stackoverflow.com/questions/17621766/ford-can-data-and-elm327"


def _m(name, req, resp, confidence, source, note="", bus="HS-CAN"):
    return Module(name=name, request_id=req, response_id=resp, bus=bus, confidence=confidence, source=source,
                  presence_did="F188", note=note)


def _ms(name, req, resp, confidence, source, note=""):
    return _m(name, req, resp, confidence, source, note, bus="MS-CAN")


MODULES = (  # HS-CAN candidates, in the issue's order; discovery addresses only these
    _m("PCM", "7E0", "7E8", "checked", "answers Mode 01-0A on the 2012 Fusion's scans; OBDb 2010 test data for "
       "Mode 22", "engine computer"),
    _m("ABS", "760", "768", "seen", "OBDb 2010 test data (answered 22 3987 wheel speeds, 22 3201 steering angle)",
       "anti-lock brakes"),
    _m("IPC-HS", "720", "728", "seen", "OBDb 2010 test data (answered 22 404C odometer on HS-CAN)",
       "instrument cluster, HS-CAN side (gateway to MS-CAN)"),
    _m("RCM", "737", "73F", "reported", FFGUIDE, "airbag (restraints control)"),
    _m("OCSM", "765", "76D", "reported", FFGUIDE, "occupant classification (seat weight)"),
    _m("PSCM", "730", "738", "reported", FOFUSION2, "power steering, if equipped"),
    _m("TCM", "7E1", "7E9", "unknown", "OBDb lists 7E1 DIDs as unverified; on this car the transmission may be "
       "run from the PCM", "transmission, if equipped"),
    _m("APIM-HS", "7D0", "7D8", "reported", f"{FFGUIDE}; {FOFUSION2}; on both buses",
       "SYNC, HS-CAN side, if equipped"),
    _m("HCM", "734", "73C", "reported", FOFUSION2, "headlamps, if equipped"),
    # MS-CAN candidates (#81), read after STP 53 with the car parked, key on
    _ms("SJB", "726", "72E", "reported", f"{FFGUIDE} (SJB 726); {FOFUSION2} (BCM 726); OBDb 2010: no answer at 726 "
        "on HS-CAN", "body module (smart junction box, also called BCM or GEM)"),
    _ms("ACM", "727", "72F", "reported", DET_ACM, "audio"),
    _ms("IPC-MS", "720", "728", "reported", "seen on HS-CAN at 720 (OBDb 2010 test data); Ford manual: the IPC is on "
        "both buses", "instrument cluster, MS-CAN side (gateway)"),
    _ms("APIM-MS", "7D0", "7D8", "reported", f"{FFGUIDE}; {FOFUSION2}; on both buses", "SYNC, MS-CAN side, if equipped"),
    _ms("FCIM", "7A7", "7AF", "reported", FFGUIDE, "front controls (radio / climate buttons)"),
    _ms("FDIM", "7A6", "7AE", "reported", FFGUIDE, "front display"),
    _ms("HVAC", "733", "73B", "reported", FFGUIDE, "climate control, if equipped"),
    _ms("PAM", "736", "73E", "reported", FOFUSION2, "parking aid, if equipped"),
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
    buses=(Bus(name="HS-CAN", protocol="6", default=True),  # OBD pins 6/14, ISO 15765-4 CAN 11/500 (STP 33)
           # OBD pins 3/11, ISO 15765 11-bit 125 kbps (OBDLink FRPM 8.6); protocol: ATDPN isn't read on this bus
           Bus(name="MS-CAN", protocol="", enter=("STP 53",), leave=("STP 33",), confirm=("STPR", "33"),
               enter_confirm=("STPR", "53"))),  # FRPM 8.6: STPR prints 53 after the switch
    modules=MODULES,
    dids=DIDS,
    services=("22", "1901", "1902", "3E00"),
    attribution="DID table adapted from OBDb Ford-Fusion (github.com/OBDb/Ford-Fusion), CC BY-SA 4.0",
    log_dids=LOG_DIDS,
    dtc_mask="8F",
    dtc_form="{code}:{ft}",  # B1A89:13, as Ford tools print it
    dtc_source=DET,
)

#!/usr/bin/env python3
"""NHTSA lookups for a used-car check (public APIs, no key). Prints JSON to stdout.

  ./diag run nhtsa decode <VIN>                         # vPIC: year/make/model/engine/...
  ./diag run nhtsa recalls <make> <model> <year>         # recall campaigns for the model
  ./diag run nhtsa complaints <make> <model> <year> [--top N]
                                                                       # owner complaints counted by component

Recalls are per model/year, not per VIN: whether a recall is still open on a specific car needs the
VIN at https://www.nhtsa.gov/recalls (or the maker's site). Complaints are unverified owner reports;
use the counts as evidence for common problems, not as proof. Stdlib only (urllib, json).
"""
import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

UA = "car-diag-nhtsa/1.0 (python-urllib)"
VPIC = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}?format=json"
RECALLS = "https://api.nhtsa.gov/recalls/recallsByVehicle?"
COMPLAINTS = "https://api.nhtsa.gov/complaints/complaintsByVehicle?"


class Fail(Exception):
    pass


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):  # api.nhtsa.gov answers 400 for an unknown make/model/year
            return {}
        raise Fail(f"NHTSA returned HTTP {e.code} for {url}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Fail(f"Can't reach NHTSA ({getattr(e, 'reason', e)}). Check the internet connection and retry.")
    except json.JSONDecodeError:
        raise Fail(f"NHTSA sent a non-JSON reply for {url}")


def short(text, n=220):
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + "…"


def decode(vin):
    res = (get(VPIC.format(vin=urllib.parse.quote(vin.strip().upper()))).get("Results") or [{}])[0]
    g = lambda k: (res.get(k) or "").strip() or None
    disp = g("DisplacementL")
    try:
        disp = f"{float(disp):.1f}L" if disp else None
    except ValueError:
        pass
    engine = " ".join(x for x in [disp, f"{g('EngineCylinders')}-cyl" if g("EngineCylinders") else None,
                                  g("EngineConfiguration"), g("EngineModel")] if x) or None
    trans = " ".join(x for x in [f"{g('TransmissionSpeeds')}-speed" if g("TransmissionSpeeds") else None,
                                 g("TransmissionStyle")] if x) or None
    plant = ", ".join(x for x in [g("PlantCity"), g("PlantState"), g("PlantCountry")] if x) or None
    return {
        "vin": vin.strip().upper(), "year": int(g("ModelYear")) if (g("ModelYear") or "").isdigit() else None,
        "make": g("Make"), "model": g("Model"), "trim": g("Trim") or g("Series"), "series": g("Series"),
        "body": g("BodyClass"), "engine": engine, "displacement_l": disp, "cylinders": g("EngineCylinders"),
        "fuel": " / ".join(x for x in [g("FuelTypePrimary"), g("FuelTypeSecondary")] if x) or None,
        "transmission": trans, "drive": g("DriveType"), "plant": plant, "manufacturer": g("Manufacturer"),
        "error_code": g("ErrorCode"), "error_text": g("ErrorText"),
    }


def q(make, model, year):
    return urllib.parse.urlencode({"make": make, "model": model, "modelYear": year})


def recalls(make, model, year):
    rows = get(RECALLS + q(make, model, year)).get("results") or []
    out = [{"campaign": r.get("NHTSACampaignNumber"), "component": r.get("Component"),
            "date": r.get("ReportReceivedDate"), "summary": short(r.get("Summary"), 400),
            "consequence": short(r.get("Consequence"), 250), "remedy": short(r.get("Remedy"), 250),
            "park_it": r.get("parkIt"), "status": "check_by_vin"} for r in rows]
    return {"make": make, "model": model, "year": year, "count": len(out), "recalls": out,
            "note": "Model-year recalls. Whether each is still open on a given car: check the VIN at nhtsa.gov/recalls."}


def split_components(text):
    """Component names from NHTSA's "components" field: split on a bare comma only."""
    return re.split(r",(?!\s)", text or "UNKNOWN")


def complaints(make, model, year, top=8):
    rows = get(COMPLAINTS + q(make, model, year)).get("results") or []
    by = Counter()
    examples = {}
    for r in rows:
        # one complaint can name several components ("ENGINE,FUEL SYSTEM, GASOLINE"); count each once.
        # The API joins them with a bare ",", while names carry ", " ("SERVICE BRAKES, HYDRAULIC").
        comps = {c.strip() for c in split_components(r.get("components")) if c.strip()} or {"UNKNOWN"}
        for c in comps:
            by[c] += 1
            ex = examples.setdefault(c, [])
            if len(ex) < 2 and r.get("summary"):
                ex.append({"odi": r.get("odiNumber"), "date": r.get("dateComplaintFiled"),
                           "crash": r.get("crash"), "fire": r.get("fire"), "summary": short(r.get("summary"))})
    return {"make": make, "model": model, "year": year, "total_complaints": len(rows),
            "components": len(by),
            "top": [{"component": c, "count": n, "examples": examples.get(c, [])} for c, n in by.most_common(top)],
            "note": "Unverified owner reports; one complaint can list several components."}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("decode"); d.add_argument("vin")
    for name in ("recalls", "complaints"):
        p = sub.add_parser(name)
        p.add_argument("make"); p.add_argument("model"); p.add_argument("year", type=int)
        if name == "complaints":
            p.add_argument("--top", type=int, default=8)
    a = ap.parse_args()
    try:
        if a.cmd == "decode":
            out = decode(a.vin)
        elif a.cmd == "recalls":
            out = recalls(a.make, a.model, a.year)
        else:
            out = complaints(a.make, a.model, a.year, a.top)
    except Fail as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(f"nhtsa.py: {e}")
    json.dump(out, sys.stdout, indent=2, ensure_ascii=False)
    print()


if __name__ == "__main__":
    main()

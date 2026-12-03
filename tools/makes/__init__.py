"""Make profiles for enhanced (manufacturer) reads. One module per make, each exposing PROFILE (a
make_profile.MakeProfile). make_profile.load_profiles() validates every one against the core rules: a profile
can add modules, identifiers and read services from core's ENABLEABLE list, never a blocked service.

Add a make: write makes/<make>.py with PROFILE, add its name to MAKES, cite sources (and licences) for every
table, and add tests with recorded replies.
"""
import importlib

MAKES = ["ford"]


def profiles():
    return [importlib.import_module(f"makes.{m}").PROFILE for m in MAKES]

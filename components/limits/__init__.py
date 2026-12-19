"""Limits: why a turn stops or has a call refused.

stops.py: what ends a turn with its reason (malformed replies in a row).
repeats.py: suppress duplicates until the next serial call.
A full context is compacted. The caller sets any time or spend limits.
"""

from settings import Setting

SETTINGS = (
    Setting("max_broken_replies", "Limits", "Malformed replies that stop a turn",
            3, "int", aliases=("max_format_errors",)),
    # After this the same call runs again: the world it looks at may have
    # changed (a download grew, a service came up)
    Setting("repeat_after_seconds", "Limits",
            "Maximum age of a duplicate result in seconds", 30, "number"),
)

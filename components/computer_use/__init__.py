"""Isolated browser and desktop control, with a private sign-in pause."""

from settings import Setting

SETTINGS = (
    Setting("computer_idle_minutes", "Limits",
            "Minutes before an idle browser or virtual desktop closes (0 keeps it open)",
            5, "int", minimum=0),
    Setting("computer_viewport_width", "Limits", "Computer viewport width in pixels",
            1280, "int", minimum=320),
    Setting("computer_viewport_height", "Limits", "Computer viewport height in pixels",
            800, "int", minimum=240),
)

"""Subagents and their durable sessions, lifecycle, contacts and completion notices."""

from settings import Setting

SETTINGS = (
    Setting("subagents", "Default", "Subagents", True, "boolean",
            switchable=True),
    Setting("subagent_model", "Default", "Subagent model", None, "model",
            unset_means="session model", empty_means_none=True,
            switchable=True),
    Setting("subagent_effort", "Default", "Subagent effort", None,
            "effort", unset_means="inherit session effort",
            empty_means_none=True, none_means_default=False,
            runs_on="subagent_model", switchable=True),
    # Levels of subagents below a session the user started; 0: unlimited.
    # Breadth has no cap. Read at each use, as every limit is, so a change
    # reaches every session, open ones too
    Setting("max_subagent_depth", "Limits", "Subagents depth", 0, "int",
            minimum=0),
)

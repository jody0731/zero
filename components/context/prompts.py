from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    compacted=("when", "what", "size", "asked"),
    handoff_header=("when",),
    candidates=("lines",),
    turn_usage=("steps", "unit", "used", "reread"),
    handoff=("occasion", "replaced", "answered", "asked", "carry"),
    context_size=("tokens", "step", "turn"),
)

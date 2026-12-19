from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    started_there=("jobs",),
    means=('started',),
    running=('jobs',),
)

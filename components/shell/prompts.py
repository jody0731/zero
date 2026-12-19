from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    run_command=('shell', 'foreground_seconds', 'outside_access'),
)

from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    credentials_summary=('count', 'storage'),
)

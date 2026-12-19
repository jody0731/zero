from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    session_search=('match_count', 'side_count'),
)

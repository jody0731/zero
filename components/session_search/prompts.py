from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    search_sessions=('match_count', 'side_count'),
)

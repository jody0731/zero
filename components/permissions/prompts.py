from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    reduced_mode=('mode', 'answer'),
    consent_message=('asked', 'reply'),
)

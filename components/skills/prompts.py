from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    available=('count', 'folders'),
    available_and_user_only=('count', 'folders', 'user_only'),
    user_only=('count', 'folders'),
    none_installed=('folders',),
    write_skill=('folder',),
)

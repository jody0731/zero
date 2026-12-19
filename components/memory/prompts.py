from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    instruction_files=('files',),
    other_files=('files',),
    memory=('share',),
)

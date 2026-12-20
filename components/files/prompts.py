from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    written_there=("paths",),
    changed_files=("paths",),
    write_file=('outside_access',),
    edit_file=('outside_access',),
)

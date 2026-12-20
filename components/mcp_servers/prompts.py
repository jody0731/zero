from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    tool_description=("server", "execution", "description"),
    outside=("approver",),
    instructions=('blocks',),
    server_instructions=('server', 'instructions'),
)

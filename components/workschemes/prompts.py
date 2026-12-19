from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__, api=("work_methods", "agent_methods", "board_methods"), workshop=("starting_point", "destination"), variation=("name", "scope"),
)

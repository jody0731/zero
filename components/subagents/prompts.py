from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    task=('parent', 'task'),
    report=('id', 'title', 'how', 'use'),
    answer=('id', 'title', 'use', 'answer'),
    no_answer=('id', 'title', 'use'),
    question=("ask_id", "id", "question", "choices"),
    waiting=('id', 'title', 'parent', 'why'),
    message=('id', 'text'),
    workscheme_message=('name', 'text'),
    depth_limit=('depth',),
    start_subagent=('depth',),
)

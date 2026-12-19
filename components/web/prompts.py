from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    service=('label',),
    service_off=('label',),
    current_service=('name',),
    available_services=('names',),
    web_search=('service_choice', 'maximum', 'default_count'),
)

from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    service=('label',),
    service_off=('label',),
    current_service=('name',),
    available_services=('names',),
    transcribe_audio=('service_choice',),
    generate_image=('service_choice',),
    generate_speech=('service_choice',),
    generate_video=('service_choice',),
)

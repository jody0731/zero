"""Responses request fields, shared with the offline inspector."""


def tool(schema):
    """A tool's schema (the Chat Completions API's shape, as ZERO's tools
    declare it) as this API's function tool. Not strict: the API's default
    is, and ZERO's schemas leave arguments optional."""
    function = schema["function"]
    return {
        "type": "function", "name": function["name"],
        "description": function.get("description", ""),
        "parameters": function.get("parameters", {}),
        "strict": False,
    }


def request_fields(model, instructions, found, *, tools=None, tool_choice=None,
                    effort=None, json_schema=None, json_mode=False,
                    temperature=None, max_output_tokens=None,
                    encrypted_reasoning=False, reasoning_summary=False):
    fields = {"model": model, "input": found, "stream": True, "store": False}
    if instructions is not None:
        fields["instructions"] = instructions
    if tools:
        fields["tools"] = [tool(schema) for schema in tools]
        if tool_choice is not None:
            fields["tool_choice"] = tool_choice
    if encrypted_reasoning:
        fields["include"] = ["reasoning.encrypted_content"]
    if effort not in (None, "default"):
        fields["reasoning"] = {
            "effort": effort,
            **({"summary": "auto"}
               if reasoning_summary and effort not in (
                   "none", "minimal", "off",
               ) else {}),
        }
    if json_schema is not None:
        fields["text"] = {"format": {
            "type": "json_schema", "name": json_schema["name"],
            "strict": True, "schema": json_schema["schema"],
        }}
    elif json_mode:
        fields["text"] = {"format": {"type": "json_object"}}
    if temperature is not None:
        fields["temperature"] = temperature
    if max_output_tokens is not None:
        fields["max_output_tokens"] = max_output_tokens
    return fields


def user_message(text):
    return {"type": "message", "role": "user", "content": text}

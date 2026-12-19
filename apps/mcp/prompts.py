from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
)


def advertised(sandbox):
    """Narrow each schema independently. The original declarations remain intact."""
    from copy import deepcopy

    result = []
    for tool in deepcopy(PROMPTS.mcp_tools()):
        properties = tool["inputSchema"]["properties"]
        if "mode" in properties:
            if not sandbox.modes:
                continue
            for field, choices, key in (
                ("mode", sandbox.modes, "access"),
                ("network", sandbox.networks, "connectivity"),
            ):
                spec = properties[field]
                if tuple(spec["enum"]) != choices:
                    spec.update(enum=list(choices), description=PROMPTS.text(key))
                    if "default" in spec and spec["default"] not in choices:
                        del spec["default"]
                        tool["inputSchema"].setdefault("required", []).append(field)
        result.append(tool)
    return result

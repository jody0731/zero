"""OpenAI-compatible model metadata shared by cloud and private endpoints."""

from components.model import MODALITIES, normalize_modalities_list
from components.model.limits import TokenLimits, model_id, token_count
from components.model.providers.source import items

TOTAL_FIELDS = (
    "max_model_len", "context_length", "max_context_length", "context_window",
)


def runtime_context_window(data):
    """The effective window and whether loading can reveal it."""
    meta = data.get("meta")
    if loaded := token_count(data.get("loaded_context_length")):
        return loaded, False
    window = token_count(meta.get("n_ctx")) if isinstance(meta, dict) else None
    if window:
        return window, True
    # The router can list the model's trained length before it is loaded.
    # That value can exceed the instance's configured window.
    return None, data.get("owned_by") == "llamacpp"


def modalities(items, *, file_as_pdf=False):
    """Map an exhaustive list of modality tokens to tri-state bool dict."""
    if not isinstance(items, (list, tuple)):
        return None
    mapped = []
    for item in items:
        if not isinstance(item, str):
            continue
        token = item.strip().lower()
        if file_as_pdf and token == "file":
            token = "pdf"
        mapped.append(token)
    known = set(normalize_modalities_list(mapped))
    if not known:
        return None
    return {name: (name in known) for name in MODALITIES}


def architecture(data):
    caps = {}
    arch = data.get("architecture")
    if isinstance(arch, dict):
        in_map = modalities(arch.get("input_modalities"), file_as_pdf=True)
        out_map = modalities(arch.get("output_modalities"), file_as_pdf=False)
        modality = arch.get("modality")
        if isinstance(modality, str) and "->" in modality:
            left, _, right = modality.partition("->")
            if in_map is None:
                in_map = modalities(left.split("+"), file_as_pdf=True)
            if out_map is None:
                out_map = modalities(right.split("+"), file_as_pdf=False)
        if in_map is not None:
            caps["input"] = in_map
        if out_map is not None:
            caps["output"] = out_map
    params = data.get("supported_parameters")
    if isinstance(params, list) and params:
        names = {p.strip().lower() for p in params if isinstance(p, str)}
        if names:
            caps["tool_calling"] = "tools" in names
            if "reasoning" in names or "include_reasoning" in names:
                caps["reasoning"] = True
    return caps


def capabilities(data):
    caps = architecture(data)
    for direction in ("input", "output"):
        if reported := modalities(data.get(direction + "_modalities")):
            caps[direction] = reported
    for field in ("tool_calling", "reasoning"):
        if isinstance(data.get(field), bool):
            caps[field] = data[field]
    if isinstance(data.get("thinking"), bool):
        caps["reasoning"] = data["thinking"]
    reasoning = data.get("reasoning")
    if isinstance(reasoning, dict) and isinstance(reasoning.get("supported"), bool):
        caps["reasoning"] = reasoning["supported"]
    if isinstance(data.get("capabilities"), dict):
        for key, value in data["capabilities"].items():
            if key in ("reasoning", "tool_calling") and isinstance(value, bool):
                caps[key] = value
            if key in ("input", "output") and isinstance(value, dict):
                caps[key] = {k: v for k, v in value.items()
                             if k in MODALITIES and isinstance(v, bool)}
    return caps


def merge(row, supplement):
    """Retain fields the detailed directory omits."""
    result = {**row, **{k: v for k, v in supplement.items() if v is not None}}
    if "capabilities" in supplement:
        result["capabilities"] = {**row.get("capabilities", {}), **supplement["capabilities"]}
    return result


def model_rows(items):
    return [describe(data) for data in items
            if isinstance(data, dict) and model_id(data.get("id"))]


def describe(data):
    window, loads_window = runtime_context_window(data)
    if window is None and not loads_window:
        window = next((count for name in TOTAL_FIELDS
                       if (count := token_count(data.get(name)))), None)
    limits = TokenLimits.read({**data, "context_window": window})
    row = {"id": data["id"], "context_window": limits.context_window, **limits.as_dict()}
    if loads_window:
        row["context_reported_on_load"] = True
    methods = data.get("supported_endpoints")
    if isinstance(methods, list):
        row["supported_methods"] = [m for m in methods if model_id(m)]
        if row["supported_methods"] and not any(
            method.rstrip("/").endswith(("/responses", "/completions"))
            for method in row["supported_methods"]
        ):
            row["reply_capable"] = False
    caps = capabilities(data)
    if caps:
        row["capabilities"] = caps
    if caps.get("output", {}).get("text") is False:
        row["reply_capable"] = False
    if "reasoning" in caps:
        row["reasoning"] = caps["reasoning"]
    reasoning = data.get("reasoning")
    levels = data.get("supported_reasoning_levels")
    if levels is None and isinstance(reasoning, dict):
        levels = reasoning.get("supported_efforts")
    if isinstance(levels, list):
        literals = [level.get("effort") if isinstance(level, dict) else level for level in levels]
        if all(model_id(value) for value in literals):
            row["supported_reasoning_levels"] = literals
    for key in ("default_reasoning_level", "version", "display_name", "retirement_at"):
        if model_id(data.get(key)):
            row[key] = data[key]
    if stamp := token_count(data.get("created")):
        row["created"] = stamp
    return row


def listing(client, url, documents):
    return documents.read(client, url + "/models",
                          lambda page: model_rows(items(page, "data")))[0]

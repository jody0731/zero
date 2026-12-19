"""Plain Markdown prompt documents. Importable by the inspector and MCP app alone."""

import os
from contextvars import ContextVar


# A single render can span many independently registered hooks.
active_system = ContextVar("active_system", default=None)


ZONES = ("System", "Tools", "Notices")
TYPES = {"string": str, "integer": int, "number": float, "boolean": bool,
         "array": list, "object": dict, "null": type(None)}


def is_notice_block(text):
    return text.lstrip().startswith('<notice from="')


def blocks(text):
    """Yield zone, id, one-based heading line and original Markdown."""
    lines = text.splitlines(keepends=True)
    zone = name = None
    seen = set()
    fence = ""
    for index, line in enumerate(lines + ["# "]):
        heading = line.rstrip("\n")
        if fence:
            if index == len(lines):
                raise ValueError(f"Unclosed code fence in {name}")
            marker = heading.strip()
            if len(marker) >= len(fence) and not marker.strip(fence[0]):
                fence = ""
            continue
        if name and heading.lstrip().startswith(("```", "~~~")):
            marker = heading.lstrip()
            fence = marker[:len(marker) - len(marker.lstrip(marker[0]))]
            continue
        if name and zone == "Notices" and heading.startswith("## ") and heading[3:4].isupper():
            continue
        if heading.startswith(("# ", "## ")):
            if name is not None:
                raw = "".join(lines[start:index]).rstrip("\n")
                if not raw.partition("\n")[2].strip():
                    raise ValueError(f"Empty prompt {name}")
                yield zone, name, start + 1, raw
                name = None
            elif zone and heading.startswith("# "):
                raise ValueError(f"Empty zone {zone}")
            if index == len(lines):
                break
            if heading.startswith("# "):
                current = heading[2:]
                if current not in ZONES or zone and ZONES.index(current) <= ZONES.index(zone):
                    raise ValueError(f"Unknown or misplaced zone {heading}")
                zone = current
            else:
                name = heading[3:]
                if (not zone or not name.isascii() or not name.isidentifier()
                        or not name[0].islower() or name.lower() != name or name in seen):
                    raise ValueError(f"Duplicate or invalid prompt {heading}")
                seen.add(name)
                start = index
        elif not name and line.strip():
            raise ValueError(f"Unexpected text at line {index + 1}")
    if not seen:
        raise ValueError("Missing prompts")


def read(owner):
    path = os.path.join(os.path.dirname(owner), "prompts.md")
    with open(path, encoding="utf-8") as document:
        return document.read()


def placeholders(template):
    """Only plain named fields. Dollar-braced environment references are literal."""
    names = set()
    rest = template
    while "{" in rest:
        prefix, _, rest = rest.partition("{")
        name, close, rest = rest.partition("}")
        if not close or "}" in prefix or not name.isascii() or not name.isidentifier():
            raise ValueError(f"Invalid placeholder {name!r}")
        if not prefix.endswith("$"):
            names.add(name)
    if "}" in rest:
        raise ValueError("Unmatched closing brace")
    return names


def render(template, values):
    if not values:
        return template
    import re

    return re.sub(r"(?<!\$)\{(\w+)\}", lambda match: str(values[match[1]]), template)


def check_schema_copy(name, value):
    """Nested constraints and outputs are static, including their descriptions."""
    if isinstance(value, list):
        for item in value:
            check_schema_copy(name, item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == "description" and isinstance(item, str) and placeholders(item):
                raise ValueError(f"{name}: unbound placeholder in schema description")
            check_schema_copy(name, item)


def parse_tool(name, body):
    """Additional JSON Schema constraints go in a final fenced JSON object."""
    import json

    prose, fence, extra = body.partition("\n```json\n")
    spec = {}
    if fence:
        if not extra.endswith("\n```"):
            raise ValueError(f"{name}: unclosed schema")
        spec = json.loads(extra[:-4])
        check_schema_copy(name, spec)
        if not isinstance(spec, dict):
            raise ValueError(f"{name}: expected a schema object")
    output = spec.pop("output", {})
    constraints = spec.pop("parameters", {})
    if spec or not isinstance(constraints, dict) or not isinstance(output, dict):
        raise ValueError(f"{name}: invalid schema keys")
    description, properties, required = [], {}, []
    for line in prose.splitlines():
        if not line:
            continue
        if not line.startswith("- `"):
            if properties or line.startswith(("-", "#")):
                raise ValueError(f"{name}: malformed line {line!r}")
            description.append(line)
            continue
        key, _, tail = line[3:].partition("` (")
        kind, _, rest = tail.partition(", ")
        status, _, text = rest.partition("): ")
        kinds = kind.split("|")
        options = constraints.pop(key, {})
        if (not key.isidentifier() or key in properties or status not in ("required", "optional")
                or not text.strip() or not all(k in TYPES for k in kinds)
                or not isinstance(options, dict) or {"type", "description"} & options.keys()):
            raise ValueError(f"{name}: invalid parameter {line}")
        if status == "required":
            required.append(key)
        if "anyOf" in options:
            if [part.get("type") for part in options["anyOf"]] != kinds:
                raise ValueError(f"{name}: inconsistent union for {key}")
        else:
            options["type"] = kind if len(kinds) == 1 else kinds
        properties[key] = {**options, "description": text}
    if not description or constraints:
        raise ValueError(f"{name}: missing description or unused constraints")
    return {"name": name, "description": "\n".join(description),
            "parameters": {"type": "object", "properties": properties, "required": required}}, output


class Prompts:
    def __init__(self, text, **fields):
        self.owner = None
        self.system = {}
        self.tools = {}
        self.outputs = {}
        self.notices = {}
        self.fields = {}
        self.templates = {}
        for zone, name, _, raw in blocks(text):
            body = raw.partition("\n")[2].strip("\n")
            if zone == "System" and body.startswith("```markdown\n") and body.endswith("\n```"):
                body = body[12:-4]
            declared = set(fields.pop(name, ()))
            used = placeholders(body.partition("\n```json\n")[0] if zone == "Tools" else body)
            if declared != used:
                raise ValueError(f"{name}: unbound or unused placeholders {sorted(used ^ declared)}")
            self.fields[name] = declared
            if zone == "Notices":
                start, _, contents = body.partition("\n")
                sender = start.removeprefix('<notice from="').removesuffix('">')
                if (start != f'<notice from="{sender}">' or not sender.isidentifier()
                        or not contents.endswith("\n</notice>") or not contents[:-10].strip()):
                    raise ValueError(f"{name}: invalid notice")
                self.notices[name] = body
            else:
                self.templates[name] = body
                if zone == "System":
                    self.system[name] = body
                else:
                    self.tools[name], self.outputs[name] = parse_tool(name, body)
        if fields:
            raise ValueError(f"Missing blocks {sorted(fields)}")

    def _check(self, name, values):
        if self.fields[name] != values.keys():
            raise ValueError(f"{name}: missing or unused values {sorted(self.fields[name] ^ values.keys())}")

    def text(self, name, /, **values):
        self._check(name, values)
        if (active := active_system.get()) is not None and self.owner is not None:
            active.append((self.owner, name))
        return render(self.system[name], values)

    def notice(self, name, /, **values):
        self._check(name, values)
        import re

        escaped = {k: re.sub(r"<(/\s*notice)", r"<\\\1", str(v), flags=re.I)
                   for k, v in values.items()}
        return render(self.notices[name], escaped)

    def schema(self, name, values):
        self._check(name, values)
        function = self.tools[name]
        if values:
            params = function["parameters"]
            props = {key: {**schema, "description": render(schema["description"], values)}
                     for key, schema in params["properties"].items()}
            function = {**function, "description": render(function["description"], values),
                        "parameters": {**params, "properties": props}}
        return {"type": "function", "function": function}

    def mcp_tools(self):
        return tuple({
            "name": name, "description": spec["description"],
            "inputSchema": {**spec["parameters"], "additionalProperties": False,
                            "title": f"{name}Arguments"},
            "outputSchema": {"additionalProperties": True, "title": f"{name}DictOutput",
                             "type": "object"},
        } for name, spec in self.tools.items())

    def bind(self, handler, injected=()):
        """The Python defaults decide omission. A nullable wire type is explicit."""
        from inspect import Parameter, signature
        from typing import Literal

        def parameter_type(spec):
            if "anyOf" in spec:
                parts = [parameter_type(branch) for branch in spec["anyOf"]]
            else:
                kind = spec["type"]
                parts = [TYPES[t] for t in kind] if isinstance(kind, list) else [TYPES[kind]]
            if "enum" in spec:
                choices = spec["enum"]
                if (not isinstance(choices, list) or not choices
                        or any(type(option) not in parts for option in choices)
                        or len(set(choices)) != len(choices)):
                    raise ValueError(f"{name}: invalid enum")
                return Literal[*choices]
            result = parts[0]
            for part in parts[1:]:
                result |= part
            return result

        name = handler.__name__
        if name not in self.tools:
            raise ValueError(f"Missing tool {name}")
        params = dict(signature(handler, eval_str=True).parameters)
        for key in injected:
            if key not in params:
                raise ValueError(f"{name}: missing injected argument {key}")
            del params[key]
        schema = self.tools[name]["parameters"]
        props = schema["properties"]
        if params.keys() != props.keys():
            raise ValueError(f"{name}: parameter mismatch {sorted(params.keys() ^ props.keys())}")
        for key, param in params.items():
            expected = parameter_type(props[key])
            if (param.kind not in (Parameter.KEYWORD_ONLY, Parameter.POSITIONAL_OR_KEYWORD)
                    or (param.default is Parameter.empty) != (key in schema["required"])
                    or param.annotation != expected):
                raise ValueError(f"{name}: signature mismatch for {key}")


def load_prompts(owner, **fields):
    document = Prompts(read(owner), **fields)
    parent, folder = os.path.split(os.path.dirname(owner))
    document.owner = folder if folder == "core" else f"{os.path.basename(parent)}/{folder}"
    return document


PROMPTS = load_prompts(
    __file__,
    effort_reset=("effort", "model"),
    effort_selection=("text",),
    reply_schema=("schema",),
    reply_repair=("problem", "schema"),
    restarted=("ago", "extra"),
    rewound=("effects",),
    fallback=("main", "error", "fallback"),
    main_again=("main",),
    switch=("actor", "changes"),
    job_event=("text",),
    agent_event=("text",),
    subagent_event=("text",),
)

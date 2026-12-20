"""Plain Markdown prompt documents. Importable by the inspector and MCP app alone."""

import os
from collections import namedtuple
from contextlib import contextmanager
from functools import wraps
from types import MappingProxyType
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


# Readers publish one immutable generation per owner. A reader racing a
# replacement may finish on the old inode. The next stat chooses its own
# generation, independent of publication order.
BASE_PREFIX = "<!-- shipped: "
BASE_SUFFIX = " -->"
MAX_OVERLAY_BYTES = 1024 * 1024
overlay_dir_provider = None
read_inside = None
documents = MappingProxyType({})
active_documents = ContextVar("active_documents", default=None)
opening_inputs = ContextVar("opening_inputs", default=None)


def register(owners):
    global documents
    documents = MappingProxyType({doc.key: doc for doc in owners})


def configure(directory, reader):
    global overlay_dir_provider, read_inside
    overlay_dir_provider, read_inside = directory, reader


def fingerprint(body):
    from hashlib import sha256
    return sha256(body.encode()).hexdigest()


def schema_shape(schema):
    """Only the prose in the Markdown header and parameter list is editable."""
    import json

    params = schema["parameters"]
    fields = [(key, {k: v for k, v in value.items() if k != "description"})
              for key, value in params["properties"].items()]
    return json.dumps([params["required"], fields], sort_keys=True)


def override(document, zone, name, body):
    if document.zones.get(name) != zone:
        raise ValueError("Unknown block or wrong section.")
    if not body.strip() or "\x00" in body:
        raise ValueError("A block needs readable text.")
    text = f"# {zone}\n## {name}\n{body}"
    candidate = Prompts(text, _partial=True, **{name: document.fields[name]})
    if candidate.zones != {name: zone}:
        raise ValueError("Edit one block at a time.")
    if zone == "Tools":
        binding = document.bindings.get(name)
        if binding:
            candidate.bind(*binding)
        if (schema_shape(document.tools[name]) != schema_shape(candidate.tools[name])
                or candidate.outputs[name] != document.outputs[name]):
            raise ValueError("Keep the shipped arguments, constraints and result schema.")
    if zone == "Notices":
        if (document.notices[name].splitlines()[0] != candidate.notices[name].splitlines()[0]
                or candidate.notices[name].count("</notice>") != 1):
            raise ValueError("Keep the original notice envelope.")
    return candidate


def paired_openers(lines):
    """Give each block first claim on its own closing fences."""
    available = {}
    local = {}
    paired = set()
    for index in reversed(range(len(lines))):
        if lines[index].startswith(("# ", "## ")):
            local.clear()
        head = lines[index].strip()
        if head.startswith(("```", "~~~")):
            marker = head[0]
            rest = head.lstrip(marker)
            width = len(head) - len(rest)
            if available.get(marker, 0) >= width:
                paired.add(index)
            # A complete pair under one heading (in particular a tool schema)
            # cannot close a broken example under a previous heading.
            if local.get(marker, 0) >= width:
                del local[marker], available[marker]
            elif not rest:
                available[marker] = max(available.get(marker, 0), width)
                local[marker] = max(local.get(marker, 0), width)
    return paired


def fragments(lines):
    """Yield section and block boundaries, including the original heading lines."""
    paired = paired_openers(lines)
    zone = name = fence = ""
    section = start = 0
    for index, line in enumerate(lines):
        head = line.strip()
        if fence:
            if len(head) >= len(fence) and not head.strip(fence[0]):
                fence = ""
            continue
        if name and index in paired:
            fence = head[:len(head) - len(head.lstrip(head[0]))]
            continue
        if name and zone == "Notices" and line.startswith("## ") and line[3:4].isupper():
            continue
        if line.startswith(("# ", "## ")):
            if name:
                yield zone, name, section, start, index
            if line.startswith("# "):
                section = index
                zone, name = line[2:], ""
                if zone not in ZONES:
                    yield zone, "", section, index, index
            else:
                name = line[3:]
                if not name:
                    yield zone, "", section, index, index
            start = index
        elif not name and head:
            raise ValueError(f"Unexpected text at line {index + 1}.")
    if name:
        yield zone, name, section, start, len(lines)


def parse_overlay(document, raw, diagnostic=None):
    """Parse text once. Keep invalid sources for inspection and recovery."""
    blocks, bases, errors, selected, spans = {}, {}, {}, {}, {}
    if diagnostic:
        errors[""] = diagnostic
    if raw:
        try:
            text = raw.decode("utf-8", "surrogateescape")
            source = text.splitlines()
            for zone, name, section, start, end in fragments(source):
                if not name or not name.isascii():
                    errors[""] = "Review the unknown or malformed headings in the Markdown file."
                    continue
                if name in blocks or zone != document.zones.get(name):
                    errors[name] = "Duplicate block." if name in blocks else "Unknown block or wrong section."
                    errors[""] = "Review the duplicate or unknown headings in the Markdown file."
                    selected.pop(name, None)
                    continue
                spans[name] = (section, start, end)
                lines = source[start + 1:end]
                if lines and lines[0].startswith(BASE_PREFIX) and lines[0].endswith(BASE_SUFFIX):
                    base = lines[0][len(BASE_PREFIX):-len(BASE_SUFFIX)]
                    if len(base) == 64 and all(c in "0123456789abcdef" for c in base):
                        bases[name] = base
                        lines.pop(0)
                body = blocks[name] = "\n".join(lines).strip("\n")
                try:
                    body.encode("utf-8")
                    selected[name] = override(document, zone, name, body)
                except UnicodeEncodeError:
                    errors[name] = "Invalid UTF-8 in this block."
                except (ValueError, TypeError, LookupError, AttributeError, RecursionError, OverflowError) as error:
                    errors[name] = str(error)[:400]
            if not blocks and not errors:
                errors[""] = "Missing prompt blocks."
        except ValueError as error:
            errors[""] = str(error)[:400]
    return Overlay(raw, *(MappingProxyType(items) for items in (blocks, bases, errors, selected, spans)))


Overlay = namedtuple("Overlay", "raw blocks bases errors selected spans unreadable_stamp", defaults=[None])
EMPTY = parse_overlay(None, b"")


def overlay(document, directory):
    """Read a single bounded, non-link file. Never use another home's cache."""
    name = document.key + ".md"
    import stat

    try:
        folder = os.lstat(directory)
        if not stat.S_ISDIR(folder.st_mode) or getattr(folder, "st_reparse_tag", 0):
            raise ValueError("Expected a regular system prompts directory.")
        path = os.path.join(directory, name)

        def generation(info):
            return (directory, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns,
                    info.st_size, len(document.bindings))

        def check(info):
            if generation(info) != key:
                raise BlockingIOError("Prompt file changed while reading.")

        for _ in range(3):
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or getattr(info, "st_reparse_tag", 0):
                raise ValueError("Expected a regular prompt file.")
            key = generation(info)
            previous = document.cached
            if previous and previous[0] == key:
                return previous[1]
            try:
                data, clipped = read_inside(directory, name, MAX_OVERLAY_BYTES, check=check)
            except BlockingIOError:
                continue
            except OSError as error:
                if generation(os.lstat(path)) != key:
                    continue
                return parse_overlay(document, b"", str(error))._replace(unreadable_stamp=key)
            if generation(os.lstat(path)) == key:
                break
        else:
            raise ValueError("Prompt file changed repeatedly while reading.")
        if clipped:
            return parse_overlay(document, b"", "This prompt file exceeds 1 MiB.")._replace(
                unreadable_stamp=key,
            )
    except FileNotFoundError:
        return EMPTY
    except (OSError, ValueError) as error:
        return parse_overlay(document, b"", str(error))
    result = parse_overlay(document, data)
    document.cached = (key, result)
    return result


def directory():
    if overlay_dir_provider is None:
        return None
    return os.fspath(overlay_dir_provider())


def snapshot(*, shipped=False, owners=None):
    root = None if shipped else directory()
    if root is None or not os.path.lexists(root):
        return MappingProxyType({})
    selected = documents.values() if owners is None else owners
    return MappingProxyType({doc.key: overlay(doc, root) for doc in selected})


def turn_generation():
    """Save validated differences from shipped text for the whole logical turn."""
    saved = {}
    for owner, edits in (active_documents.get() or {}).items():
        doc = documents[owner]
        changed = {name: edit.raw[name] for name, edit in edits.selected.items()
                   if edit.raw[name] != doc.raw[name]}
        if changed:
            saved[owner] = changed
    generation = {"overrides": saved} if saved else {}
    if inputs := opening_inputs.get():
        generation["inputs"] = dict(inputs)
    return generation


def restored(saved):
    """Revalidate recorded blocks against their handlers, independent of the current home."""
    view = {}
    for owner, bodies in saved.items():
        doc = documents.get(owner)
        if doc is None:
            continue
        text = "".join(
            f"# {doc.zones[name]}\n## {name}\n{body}\n"
            for name, body in bodies.items() if name in doc.zones
        )
        view[owner] = parse_overlay(doc, text.encode("utf-8"))
    return MappingProxyType(view)


@contextmanager
def using(view, *, inputs=None):
    token = active_documents.set(view)
    previous = opening_inputs.set(dict(inputs or {}))
    try:
        yield
    finally:
        opening_inputs.reset(previous)
        active_documents.reset(token)


def opening_input(name, read):
    """Capture rendered text under a stable name so even a rebuilt turn reads it once."""
    values = opening_inputs.get()
    if values is None:
        return read()
    if name not in values:
        values[name] = read()
    return values[name]


def at_boundary(method):
    """A fresh turn in this session always supersedes an inherited context."""
    @wraps(method)
    def opening(session, *args, **kwargs):
        with using(snapshot(shipped=session.tool_context.get("shipped_prompts"))):
            return method(session, *args, **kwargs)
    return opening


def continuing(method):
    @wraps(method)
    def resume(session, *args, **kwargs):
        generation = session.prompt_generation
        with using(restored(generation.get("overrides", {})), inputs=generation.get("inputs")):
            return method(session, *args, **kwargs)
    return resume


def for_session(method):
    """Render one coherent version even when the assembly reads many files."""
    opening = at_boundary(method)

    @wraps(method)
    def render(session, *args, **kwargs):
        if active_documents.get() is not None:
            return method(session, *args, **kwargs)
        return opening(session, *args, **kwargs)
    return render


class Prompts:
    def __init__(self, text, *, _partial=False, **fields):
        self.key = None
        self.zones = {}
        self.raw = {}
        self.bindings = {}
        self.cached = None
        self.owner = None
        self.system = {}
        self.tools = {}
        self.outputs = {}
        self.notices = {}
        self.fields = {}
        self.templates = {}
        for zone, name, _, raw in blocks(text):
            body = raw.partition("\n")[2].strip("\n")
            self.zones[name] = zone
            self.raw[name] = body
            if zone == "System" and body.startswith("```markdown\n") and body.endswith("\n```"):
                body = body[12:-4]
            declared = set(fields.pop(name, ()))
            used = placeholders(body.partition("\n```json\n")[0] if zone == "Tools" else body)
            if used - declared or (not _partial and declared != used):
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

    def edits(self):
        if self.key is None:
            return EMPTY
        view = active_documents.get()
        if view is not None:
            return view.get(self.key, EMPTY)
        root = directory()
        return overlay(self, root) if root else EMPTY

    def effective(self, name):
        return self.edits().selected.get(name, self)

    def _check(self, name, values):
        if self.fields[name] != values.keys():
            raise ValueError(f"{name}: missing or unused values {sorted(self.fields[name] ^ values.keys())}")

    def text(self, name, /, **values):
        self._check(name, values)
        if (active := active_system.get()) is not None and self.owner is not None:
            active.append((self.owner, name))
        return render(self.effective(name).system[name], values)

    def notice(self, name, /, **values):
        self._check(name, values)
        import re

        escaped = {k: re.sub(r"<(/\s*notice)", r"<\\\1", str(v), flags=re.I)
                   for k, v in values.items()}
        return render(self.effective(name).notices[name], escaped)

    def schema(self, name, values):
        self._check(name, values)
        function = self.effective(name).tools[name]
        if values:
            params = function["parameters"]
            props = {key: {**schema, "description": render(schema["description"], values)}
                     for key, schema in params["properties"].items()}
            function = {**function, "description": render(function["description"], values),
                        "parameters": {**params, "properties": props}}
        return {"type": "function", "function": function}

    def mcp_tools(self):
        selected = self.edits().selected
        functions = (selected.get(name, self).tools[name] for name in self.tools)
        return tuple({
            "name": spec["name"], "description": spec["description"],
            "inputSchema": {**spec["parameters"], "additionalProperties": False,
                            "title": spec["name"] + "Arguments"},
            "outputSchema": {"additionalProperties": True, "title": spec["name"] + "DictOutput",
                             "type": "object"},
        } for spec in functions)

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
        if self.key:
            self.bindings[name] = handler, tuple(injected)


def load_prompts(owner, **fields):
    document = Prompts(read(owner), **fields)
    parent, folder = os.path.split(os.path.dirname(owner))
    document.owner = folder if folder == "core" else f"{os.path.basename(parent)}/{folder}"
    document.key = folder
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

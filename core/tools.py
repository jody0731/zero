"""The tool registry: a decorator declares each tool and builds its schema;
the assembly adds the components' tools (`add`); a component's door adds the
tools it finds at run time and takes them back (`add_found`, an MCP server's);
calls are checked, then run.

A tool carries generic capability traits (`traits`) and namespaced subsystem
metadata (`metadata`) queried through `has_trait`, `tools_with_trait`,
`metadata_of`, and `tools_with_metadata`. A found tool a session can call may
not be sent with its requests, for room (`deferred`): a tool whose
`found_tools` metadata declares `calls_by_name` calls it, and such a call is
the named tool's own from the start (`unwrapped`), so every check, ask and
record reads the tool that runs."""

import hashlib
import inspect
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from core.entries import Entry, EntryError, freeze, walk
from core.json_schema import arguments_problem
from core.prompts import active_system
from core.llm import QuotaExhausted

# The tools a session may offer, by name, in the order the model reads them:
# what the assembly added (`add`), never what a module's import declared
TOOLS = {}
# The tools found at run time, after ZERO's own: what a component's door
# added (`add_found`). Replaced whole at each change, never changed in place,
# so a session reading it while a door changes it reads one or the other
FOUND = {}
_registry_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class Observation:
    """A serial tool suspending its turn on a durable event."""
    fields: dict


@dataclass(frozen=True, slots=True)
class Result:
    """A tool's output, optional heading, and declared data."""

    output: str
    head: str = ""
    fields: Mapping = field(default_factory=dict)
    failed: bool = False
    entries: tuple[Entry, ...] = ()
    keep_in_context: bool = False

    def __post_init__(self):
        if not isinstance(self.output, str) or not isinstance(self.head, str):
            raise TypeError("tool result text must be a string")
        if self.fields is not None and not isinstance(self.fields, Mapping):
            raise EntryError("tool result fields must be an object")
        fields = dict(self.fields) if self.fields is not None else {}
        object.__setattr__(self, "fields", freeze(fields))
        if not isinstance(self.entries, (tuple, list)):
            raise EntryError("tool result entries must be an array")
        children = tuple(self.entries)
        for child in children:
            if not isinstance(child, Entry):
                raise EntryError("tool result entries must be Entry objects")
            for _ in walk(child, origin="tool"):
                pass
        object.__setattr__(self, "entries", children)

    @property
    def text(self) -> str:
        return self.head + self.output


def _copy_metadata(metadata):
    if not metadata:
        return {}
    return {
        ns: dict(val) if isinstance(val, Mapping) else val
        for ns, val in metadata.items()
    }


def provenance():
    from datetime import date
    return f"(zero, {date.today().isoformat()})"


def tool(prompts, /, *, injected=(), values=None, validate=None, ready=None,
         summary=None, traits=(), read_only=None, metadata=None):
    """Bind the complete public signature, leaving only explicit session inputs."""
    def declare(fn):
        prompts.bind(fn, injected)
        name = fn.__name__

        def schema(limits, context):
            return prompts.schema(name, {
                key: value(limits, context) for key, value in (values or {}).items()
            })

        if set(values or {}) != prompts.fields[name]:
            raise ValueError(f"{name}: missing or unused values")

        fn.declared = {
            "fn": fn,
            "found": False,
            "extra_arguments": False,
            "reachable": None,
            "output_schema": {
                "type": "object", "properties": prompts.outputs[name],
                "additionalProperties": False,
            },
            "prompts": prompts,
            "render": schema,
            "summary": summary,
            "summary_cuts": summary is not None
            and "whole" in inspect.signature(summary).parameters,
            "ready": ready,
            "validate": validate,
            "traits": frozenset(traits),
            "read_only": read_only,
            "metadata": _copy_metadata(metadata),
            "schema": {"type": "function", "function": prompts.tools[name]},
        }
        return fn

    return declare


def add(*declared):
    """Offer these tools from now on, in this order after those added before:
    each a function `tool` declared. Adding the same tool again changes
    nothing; another one by a known name is an error."""
    for fn in declared:
        entry = fn.declared
        name = entry["schema"]["function"]["name"]
        known = TOOLS.get(name)
        if known is entry:
            continue
        if known is not None:
            raise ValueError(f"tool {name!r} declared twice")
        TOOLS[name] = entry


def found_tool(name, description, parameters, run, *, ready=None, summary=None,
               validate=None, output_schema=None, extra_arguments=True,
               reachable=None, traits=(), metadata=None):
    """A tool found at run time, as `add_found` takes it: told to the model
    as `name`, `description` and `parameters` (a JSON schema of an object,
    the arguments), run as `run(args, context)`, which gives its Result.
    `ready(context)`: whether a session sends it with its requests now.
    `reachable(context)`: whether a session can call it now where `ready`
    says it isn't sent (`deferred`); None: only where it is sent.
    `extra_arguments`: whether arguments its schema doesn't list go through.
    Found tools carry the `changing` trait by default since their own side
    may change between identical calls."""
    return {
        "fn": run,
        "found": True,
        "extra_arguments": extra_arguments,
        "reachable": reachable,
        "output_schema": output_schema or {"type": "object", "properties": {}},
        "render": None,
        "summary": summary,
        "summary_cuts": summary is not None
        and "whole" in inspect.signature(summary).parameters,
        "ready": ready,
        "validate": validate,
        # What it does is its own side's, so its answer may change on its own
        "traits": frozenset({"changing", *traits}),
        "metadata": _copy_metadata(metadata),
        "schema": {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": parameters,
            },
        },
    }


def add_found(entries, *, replacing=None):
    """Offer these found tools from now on (`found_tool`'s), after those
    found before; one by a name ZERO's own tools hold is left out, and
    returned by name. Withdraw only entries still owned by the publisher."""
    global FOUND
    additions = tuple(entries)
    incoming = {entry["schema"]["function"]["name"] for entry in additions}
    with _registry_lock:
        kept, clashing = dict(FOUND), []
        for name, previous in (replacing or {}).items():
            if name not in incoming and kept.get(name) is previous:
                del kept[name]
        for entry in additions:
            name = entry["schema"]["function"]["name"]
            if name in TOOLS:
                clashing.append(name)
                continue
            kept[name] = entry
        FOUND = kept
    return clashing


def remove_found(names):
    """These found tools offered no more."""
    global FOUND
    gone = set(names)
    with _registry_lock:
        FOUND = {name: entry for name, entry in FOUND.items() if name not in gone}


def found_snapshot():
    # Readers keep an immutable generation. Run third-party callbacks outside the lock.
    with _registry_lock:
        return MappingProxyType(FOUND)


def entry_of(name):
    """A tool's declaration by its name, ZERO's own or found; None for an
    unknown one."""
    found = TOOLS.get(name)
    return found if found is not None else found_snapshot().get(name)


def entries():
    """(name, declaration) of every tool, ZERO's own first, then the found."""
    return [*TOOLS.items(), *found_snapshot().items()]


def offered(context=None):
    """(name, entry) of each tool a session offers: those ready in its
    `context`, every one without a context."""
    for name, entry in entries():
        if not allowed_in_context(entry, context):
            continue
        if (context is None or entry["ready"] is None
                or entry["ready"](context)):
            yield name, entry


def entry_has_trait(entry, trait, args=None):
    """A safe parallel read can still observe state that changes independently."""
    predicate = entry.get("read_only")
    if predicate is not None and trait in ("side_by_side", "changing"):
        reads = args is not None and predicate(args)
        if trait == "side_by_side":
            return reads
        return "changing" in entry["traits"] or not reads
    return trait in entry["traits"]


def has_trait(name, trait, args=None):
    found = entry_of(name)
    return found is not None and entry_has_trait(found, trait, args)


def tools_with_trait(trait, context=None):
    """(name, entry) of each offered tool declaring `trait`."""
    found = []
    for name, entry in entries():
        if trait not in entry["traits"] or not allowed_in_context(entry, context):
            continue
        if (context is None or entry["ready"] is None
                or entry["ready"](context)):
            found.append((name, entry))
    return found


def metadata_of(name, namespace, default=None):
    """A tool's metadata under `namespace`, or `default` if absent."""
    found = entry_of(name)
    if found is None:
        return default
    return found["metadata"].get(namespace, default)


def tools_with_metadata(namespace, context=None):
    """(name, metadata) of each offered tool carrying `namespace` metadata."""
    found = []
    for name, entry in entries():
        meta = entry["metadata"].get(namespace)
        if meta is None or not allowed_in_context(entry, context):
            continue
        if (context is None or entry["ready"] is None
                or entry["ready"](context)):
            found.append((name, meta))
    return found


def deferred(context=None):
    """(name, entry) of each found tool a session can call but doesn't send
    with its requests (`reachable`, not `ready`, in its `context`), in the
    order found: what a search for tools finds, and a tool that declares
    `calls_by_name` calls."""
    context = context or {}
    found = []
    for name, entry in found_snapshot().items():
        if not allowed_in_context(entry, context):
            continue
        reachable = entry["reachable"]
        if reachable is None or not reachable(context):
            continue
        if entry["ready"] is None or entry["ready"](context):
            continue
        found.append((name, entry))
    return found


def named_call(arguments, held_in):
    """(the found tool's name, its arguments as a dict) from a call's
    arguments (JSON) to a tool that calls one by name, `held_in` its two
    arguments; or (None, what is wrong) for one that names no found tool or
    gives its arguments as something other than an object."""
    name_argument, arguments_argument = held_in
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError as e:
        return None, f"the arguments are not valid JSON ({e})"
    if not isinstance(args, dict):
        return None, "the arguments must be a JSON object"
    name = args.get(name_argument)
    given = args.get(arguments_argument)
    if set(args) != {name_argument, arguments_argument}:
        return None, f"expected {name_argument} and {arguments_argument}"
    if not isinstance(name, str) or not name.strip():
        return None, f"{name_argument} is the name of the tool to call"
    name = name.strip()
    if name in TOOLS:
        return None, (f"{name} is among the tools sent with your requests: "
                      "call it directly")
    if name not in found_snapshot():
        return None, f"no tool found at run time is named {name!r}"
    if not isinstance(given, dict):
        return None, (f"{arguments_argument} is an object of {name}'s "
                      "arguments")
    return (name, given), None


def unwrapped(name, arguments):
    """For a well-formed call to a tool that calls a found tool by its name
    (`calls_by_name` in its `found_tools` metadata): (that tool's name, its
    arguments as JSON), the call it is; None for any other call."""
    entry = TOOLS.get(name)
    if entry is None:
        return None
    held_in = (entry["metadata"].get("found_tools") or {}).get("calls_by_name")
    if held_in is None:
        return None
    found, _ = named_call(arguments, held_in)
    if found is None:
        return None
    inner, given = found
    return inner, json.dumps(given, ensure_ascii=False)


def rendered(limits=None, context=None):
    for name, spec in offered(context or {}):
        render = spec["render"]
        yield name, render(limits or {}, context or {}) if render else spec["schema"]


def schemas(limits=None, context=None):
    return [schema for _, schema in rendered(limits, context)]


def prefix_inputs(context):
    """Persist the original tool set and a digest of its rendered values.

    Subsequent turns may have different permissions, available services or
    discovered tools. These changes leave the recorded opening intact.
    """
    blocks = []
    token = active_system.set(blocks)
    try:
        active = dict(rendered(context.get("limits"), context))
    finally:
        active_system.reset(token)
    return {"names": [name for name in active if name in TOOLS], "system_blocks": blocks,
            "values": hashlib.sha256(json.dumps(active).encode()).hexdigest()}


def allowed_in_context(entry, context):
    allowed = context.get("allowed_tools") if context else None
    if allowed is not None and (entry is None or entry["schema"]["function"]["name"] not in allowed):
        return False
    confinement = context.get("offline_tools") if context else None
    if not confinement:
        return True
    if entry is None or entry["found"]:
        return False
    traits = entry["traits"]
    return "offline_read" in traits or (confinement == "workspace-only" and "offline_write" in traits)


def summary(name, args, arguments, whole=False):
    """A checked call as an ask shows it. `whole` keeps its full contents."""
    entry = entry_of(name) or {}
    describe = entry.get("summary")
    if describe is None:
        return f"{name} {arguments}"
    if entry.get("summary_cuts"):
        return describe(args, whole=whole)
    return describe(args)


# Before what is wrong with a call, in its error's text
ERROR = "Error: "
# The found tools an unknown tool's error names, the rest counted
FOUND_NAMED_MOST = 50


def check(name, arguments):
    """Return (args, None) for a well-formed call, or (None, error text)."""
    return check_entry(name, arguments, entry_of(name))


def check_entry(name, arguments, entry, context=None):
    """Check exactly the declaration held by the caller through dispatch."""
    args, problem = _check_problem(name, arguments, entry, context)
    return args, None if problem is None else ERROR + problem


def check_problem(name, arguments):
    """Return (args, None) for a well-formed call, or (None, what is wrong
    with it), the error's text without its start (ERROR)."""
    return _check_problem(name, arguments, entry_of(name))


def _check_problem(name, arguments, entry, context=None):
    if entry is None or not allowed_in_context(entry, context):
        return None, f"unknown tool {name!r}. {available_tools(context)}"
    try:
        args = json.loads(arguments or "{}")
    except (ValueError, RecursionError) as error:
        return None, f"bad call to {name}: the arguments are not valid JSON ({error})"
    problem = arguments_problem(name, args, entry["schema"]["function"]["parameters"],
                                entry["extra_arguments"], builtin=not entry["found"])
    if problem:
        return None, problem
    validate = entry.get("validate")
    if validate is not None and (problem := validate(args)) is not None:
        return None, f"bad call to {name}: {problem}."
    return args, None


def available_tools(context=None):
    """Name the tools actually offered to this caller, bounding large server lists."""
    own, found = [], []
    for name, entry in offered(context):
        (found if entry["found"] else own).append(name)
    named = [*own, *found[:FOUND_NAMED_MOST]]
    text = f"Available tools: {', '.join(named) or '0'}"
    if len(found) > FOUND_NAMED_MOST:
        text += f", and {len(found) - FOUND_NAMED_MOST} more found at run time"
    return text + "."


TOOL_CHANGED = ("The tool changed while this call was checked; "
                "nothing ran. A new call uses its current definition.")


def run(name, args, context=None, expected_entry=None):
    """Run a tool with checked arguments and the session context."""
    return run_checked(name, args, context, expected_entry)


def run_checked(name, args, context=None, expected_entry=None):
    """Run a checked call: its Result. A tool that answers with text alone
    gives a Result of that text; one that fails, its error as a failed
    Result's text; fields its tool didn't declare are an error in it.
    Model quota exhaustion ends the turn.

    `context`: what the session hands its tools (its sandbox); a tool gets the
    parts its function names, except a name that is one of its arguments (the
    job tool's `stop` is the model's, not the turn's stop flag). The model
    can't set them: check() refuses any argument the schema doesn't list. A
    found tool gets its arguments and the whole context (`found_tool`), and
    its fields are its own side's (an MCP tool's structured content).
    """
    entry = entry_of(name)
    if entry is None or (expected_entry is not None
                         and entry is not expected_entry):
        return Result(TOOL_CHANGED, failed=True)
    if not allowed_in_context(entry, context):
        return Result("This tool is outside the agent’s available tools.", failed=True)
    fn = entry["fn"]
    try:
        if entry["found"]:
            answer = fn(args, dict(context or {}))
            return answer if isinstance(answer, Result) else Result(str(answer))
        wanted = inspect.signature(fn).parameters
        arguments = entry["schema"]["function"]["parameters"]["properties"]
        extra = {k: v for k, v in (context or {}).items()
                 if k in wanted and k not in arguments}
        answer = fn(**args, **extra)
        if isinstance(answer, Observation) and not entry_has_trait(entry, "side_by_side", args):
            return answer
        if not isinstance(answer, Result):
            return Result(str(answer))
        declared = entry["output_schema"]["properties"]
        unknown = sorted(set(answer.fields) - set(declared))
        if unknown:
            raise ValueError(f"{name} gave fields it doesn't declare: {unknown}")
        return answer
    except QuotaExhausted:
        raise
    except Exception as e:
        return Result(f"{ERROR}{type(e).__name__}: {e}", failed=True)


def normalise(arguments):
    """Same call, same key: ignore whitespace and key order in the JSON."""
    try:
        return json.dumps(json.loads(arguments or "{}"), sort_keys=True)
    except json.JSONDecodeError:
        return arguments

"""The adapter between MCP and ZERO (design rule 7: where two sides change at
different times, a layer translates and states its version). The MCP side is
the MCP SDK's (a requirement, as for `zero mcp serve`), which speaks the
protocol versions it lists and settles one with each server;
this turns what a server lists and answers into what ZERO's model reads and
ZERO's parts read, and takes what it doesn't know as a line saying so.

- A tool's name for the model: `mcp__<server>__<tool>` (Codex's, Claude
  Code's, Pi's and Hermes' form), in the characters a model's API takes, at
  most 64 of them; one changed to fit ends in a short hash of the whole, so
  two never meet (Pi's and Hermes').
- Its description: the server's own words, marked as its server's (rule 17),
  after the facts of its process's confinement and permission review.
- Its arguments: the server's schema, which must describe an object (the
  model's API takes nothing else); arguments it doesn't list go through
  unless it says they don't, for the server to judge.
- Its answer: the text blocks as they are; an image, audio or a binary
  resource as a line naming it (the model reads text); a resource link as a
  line; the structured content as the answer's fields (rule 4: what ZERO's
  parts read), its JSON as the text where there is no text; the server's
  `isError` as a failed call. The whole between <mcp_result> tags that say
  whose it is (rule 17).
"""

import hashlib
import html
import json
import re

from components.mcp_servers.prompts import PROMPTS
from core.asking import TO_APPROVER
from core.tools import ERROR, Result

PREFIX = "mcp__"
# What a model's API takes in a tool's name, and how long
NAME_CHARACTERS = re.compile(r"[^A-Za-z0-9_-]")
NAME_MOST = 64
HASH_CHARS = 8
RESULT = '<mcp_result server="{server}" tool="{tool}">\n{text}\n</mcp_result>'
RESOURCE_LIST = '<mcp_resource_list server="{server}">\n{text}\n</mcp_resource_list>'
RESOURCE_BODY = '<mcp_resource server="{server}" uri="{uri}">\n{text}\n</mcp_resource>'
PROMPT_LIST = '<mcp_prompt_list server="{server}">\n{text}\n</mcp_prompt_list>'
PROMPT_BODY = '<mcp_prompt server="{server}" name="{name}">\n{text}\n</mcp_prompt>'
CLOSING_TAG = re.compile(
    r"</(mcp_(?:resource_list|resource|prompt_list|prompt))(\s*)>",
    re.IGNORECASE,
)
NOTHING = "(The tool answered with nothing.)"
NO_RESOURCES = "(The server lists no resources.)"
EMPTY_RESOURCE = "(The resource is empty.)"
NO_PROMPTS = "(The server lists no prompts.)"
EMPTY_PROMPT = "(The prompt returned no messages.)"
# What the model reads in place of what it can't
LEFT_OUT = "[{what} ({mime}, {size:,} bytes), left out: your model reads text]"
LINK = "[A link to the resource {uri}{name}{description}]"
UNKNOWN = "[Content of type {kind}, which this ZERO doesn't read]"
RESOURCE = "[The resource {uri}]\n{text}"
# A call that didn't reach an answer: the server's error, in ZERO's words
FAILED = "the MCP server {server}'s tool {tool} gave no answer: {error}"


def tool_name(server, tool):
    """The tool's name as the model calls it."""
    whole = f"{PREFIX}{server}__{tool}"
    fitted = NAME_CHARACTERS.sub("_", whole)
    if fitted == whole and len(whole) <= NAME_MOST:
        return whole
    digest = hashlib.sha256(whole.encode()).hexdigest()[:HASH_CHARS]
    return f"{fitted[:NAME_MOST - HASH_CHARS - 1]}_{digest}"


def description(server, text, sandboxed=False):
    """The tool's description as the model reads it, marked as its
    server's."""
    words = (text or "").strip() or PROMPTS.text("no_description")
    execution = (PROMPTS.text("sandboxed") if sandboxed else
                 PROMPTS.text("outside", approver=TO_APPROVER))
    return PROMPTS.text("tool_description", server=server, execution=execution, description=words)


def parameters(schema):
    """(the arguments' schema as the model's API takes it, whether arguments
    it doesn't list go through), or None for a schema that isn't an
    object's."""
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        return None
    told = {key: value for key, value in schema.items() if key != "$schema"}
    told["type"] = "object"
    told.setdefault("properties", {})
    return told, schema.get("additionalProperties", True) is not False


def size_of(data):
    """The bytes a base64 text holds."""
    data = data or ""
    return len(data) * 3 // 4 - data[-2:].count("=")


def block_text(block):
    """One content block of an answer, as the model reads it."""
    kind = getattr(block, "type", None)
    if kind == "text":
        return block.text
    if kind in ("image", "audio"):
        return LEFT_OUT.format(what="An image" if kind == "image" else "Audio",
                               mime=block.mime_type, size=size_of(block.data))
    if kind == "resource":
        resource = block.resource
        text = getattr(resource, "text", None)
        if text is not None:
            return RESOURCE.format(uri=resource.uri, text=text)
        return LEFT_OUT.format(
            what=f"The resource {resource.uri}",
            mime=getattr(resource, "mime_type", None) or "binary",
            size=size_of(getattr(resource, "blob", "")))
    if kind == "resource_link":
        name = f", {block.name}" if getattr(block, "name", None) else ""
        about = getattr(block, "description", None)
        return LINK.format(uri=block.uri, name=name,
                           description=f": {about}" if about else "")
    return UNKNOWN.format(kind=kind or type(block).__name__)


def answer(server, tool, result):
    """A CallToolResult as ZERO's Result: its text marked as the server's,
    its structured content as fields, its isError as failed."""
    parts = [block_text(block) for block in result.content or []]
    structured = result.structured_content
    if not any(getattr(b, "type", None) == "text" for b in result.content or []
               ) and structured is not None:
        parts.append(json.dumps(structured, indent=2, ensure_ascii=False))
    text = "\n".join(part for part in parts if part) or NOTHING
    if isinstance(structured, dict):
        fields = structured
    else:
        fields = {} if structured is None else {"result": structured}
    marked = RESULT.format(server=html.escape(server),
                           tool=html.escape(tool), text=text)
    return Result(marked, fields=fields, failed=bool(result.is_error))


def failure(server, tool, error):
    """A call that got no answer (a timeout, a server gone), as a failed
    Result."""
    return Result(ERROR + FAILED.format(server=server, tool=tool, error=error),
                  failed=True)


def _escape_closing(text):
    return CLOSING_TAG.sub(r"&lt;/\1\2&gt;", text)


def resource_list(server, resources, templates):
    """Render an MCP server's resources and resource templates with attribution."""
    lines = []
    for item in resources or ():
        line = f"- {item['uri']}"
        if item.get("name"):
            line += f" ({item['name']})"
        if item.get("mime_type"):
            line += f" [{item['mime_type']}]"
        if item.get("description"):
            line += f": {item['description']}"
        lines.append(line)
    for item in templates or ():
        line = f"- template {item['uri_template']}"
        if item.get("name"):
            line += f" ({item['name']})"
        if item.get("mime_type"):
            line += f" [{item['mime_type']}]"
        if item.get("description"):
            line += f": {item['description']}"
        lines.append(line)
    text = _escape_closing("\n".join(lines)) if lines else NO_RESOURCES
    marked = RESOURCE_LIST.format(server=html.escape(server), text=text)
    return Result(marked, fields={"server": server})


def resource_read(server, uri, contents):
    """Render one read MCP resource with Design Rule 17 attribution."""
    parts = []
    items = list(contents or ())
    for item in items:
        item_uri = item.get("uri") or uri
        text = item.get("text")
        if text is not None:
            if len(items) > 1 or item_uri != uri:
                parts.append(RESOURCE.format(uri=item_uri, text=text))
            else:
                parts.append(text)
        else:
            parts.append(LEFT_OUT.format(
                what=f"The resource {item_uri}",
                mime=item.get("mime_type") or "binary",
                size=size_of(item.get("blob", "")),
            ))
    body = _escape_closing("\n".join(part for part in parts if part)) or EMPTY_RESOURCE
    marked = RESOURCE_BODY.format(
        server=html.escape(server), uri=html.escape(uri), text=body,
    )
    return Result(marked, fields={"server": server, "uri": uri})


def prompt_list(server, prompts):
    """Render an MCP server's prompt templates with attribution."""
    lines = []
    for item in prompts or ():
        args = item.get("arguments") or ()
        sig = ", ".join(
            f"{arg['name']}" + ("" if arg.get("required") else "?")
            for arg in args
        )
        line = f"- {item['name']}" + (f"({sig})" if sig else "")
        if item.get("description"):
            line += f": {item['description']}"
        lines.append(line)
    text = _escape_closing("\n".join(lines)) if lines else NO_PROMPTS
    marked = PROMPT_LIST.format(server=html.escape(server), text=text)
    return Result(marked, fields={"server": server})


def prompt_get(server, name, result):
    """Render a retrieved MCP prompt template with Design Rule 17 attribution."""
    parts = []
    if result.get("description"):
        parts.append(str(result["description"]))
    for message in result.get("messages") or ():
        role = message.get("role") or "user"
        parts.append(f"[{role}]\n{message.get('text') or ''}")
    body = _escape_closing("\n\n".join(part for part in parts if part)) or EMPTY_PROMPT
    marked = PROMPT_BODY.format(
        server=html.escape(server), name=html.escape(name), text=body,
    )
    return Result(marked, fields={"server": server, "name": name})


def reason(error):
    """An error in a line: the first of a group's, its type where its text
    says nothing."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    text = str(error).strip()
    return text or type(error).__name__

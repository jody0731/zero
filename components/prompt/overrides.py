"""The installed prompt catalog and atomic, content-bound human edits."""

from dataclasses import dataclass
from functools import cache
from hashlib import sha256
from pathlib import Path

import paths
from core import prompts
from core.components import Diagnostic


def configure():
    prompts.configure(paths.system_prompts_dir, paths.read_bounded_inside)


@cache
def external_prompts():
    # Inspect the same Markdown without loading the separate client app.
    return prompts.load_prompts(Path(__file__).resolve().parents[2] / "apps/mcp/prompts.py")


def catalog():
    return {**prompts.documents, "mcp": external_prompts()}


def document(owner):
    doc = catalog().get(owner)
    if doc is None:
        raise ValueError(f"Unknown prompt owner {owner!r}.")
    return doc


def doctor(workspace=None):
    return [Diagnostic("home", "note", f"System Prompts · {owner}.{block or '*'} · {error}")
            for owner, doc in catalog().items()
            for block, error in current(doc).errors.items()]


def current(doc):
    return prompts.overlay(doc, paths.system_prompts_dir())


def revision(edits):
    if edits is prompts.EMPTY:
        return prompts.fingerprint("missing")
    if edits.unreadable_stamp is not None:
        return prompts.fingerprint(repr(edits.unreadable_stamp))
    return sha256(b"content\0" + edits.raw).hexdigest()


def replace_block(doc, edits, block, text):
    """Splice only the reviewed block. Keep sibling bytes, order and line endings."""
    lines = edits.raw.decode("utf-8", "surrogateescape").splitlines(keepends=True)
    zone = doc.zones[block]
    replacement = ""
    if block in edits.spans:
        section, start, end = edits.spans[block]
        if block in edits.errors and any(
            line.startswith(("# ", "## ")) for line in edits.blocks[block].splitlines()
        ):
            raise ValueError("Review the ambiguous headings in the Markdown file before editing this block.")
        if text is None:
            if len(edits.spans) == 1:
                return b""
            if not any(span[0] == section for other, span in edits.spans.items() if other != block):
                start = section
    elif text is None:
        return edits.raw
    else:
        # Append to the existing section or insert a new one in document order.
        ends = [end for name, (_, _, end) in edits.spans.items() if doc.zones[name] == zone]
        if ends:
            start = end = ends[-1]
        else:
            later = prompts.ZONES[prompts.ZONES.index(zone) + 1:]
            start = end = next((span[0] for name, span in edits.spans.items()
                                if doc.zones[name] in later), len(lines))
            replacement = f"# {zone}\n"
        if start and not lines[start - 1].endswith(("\r", "\n")):
            replacement = "\n\n" + replacement
        elif start and lines[start - 1].strip():
            replacement = "\n" + replacement
    if text is not None:
        base = prompts.BASE_PREFIX + prompts.fingerprint(doc.raw[block]) + prompts.BASE_SUFFIX
        replacement += f"## {block}\n{base}\n{text}\n"
        if end < len(lines):
            replacement += "\n"
    lines[start:end] = [replacement]
    raw = "".join(lines).encode("utf-8", "surrogateescape")
    if len(raw) > prompts.MAX_OVERLAY_BYTES:
        raise ValueError("This prompt file would exceed 1 MiB.")
    return raw


def display_body(edits, doc, block):
    body = edits.blocks.get(block, doc.raw[block])
    return body.encode("utf-8", "backslashreplace").decode("utf-8")


@dataclass(frozen=True)
class Change:
    owner: str
    block: str
    before: bytes
    after: bytes
    reviewed: str

    def diff(self):
        doc = document(self.owner)
        def body(raw):
            return display_body(prompts.parse_overlay(doc, raw), doc, self.block)
        return changes(body(self.before), body(self.after), self.owner + "." + self.block)

    def commit(self):
        root = paths.system_prompts_dir()
        if root.is_symlink() or root.is_junction():
            raise ValueError("Expected a regular system prompts directory.")
        with paths.changing(root):
            edits = current(document(self.owner))
            if revision(edits) != self.reviewed:
                raise ValueError("Prompts changed. Review the latest version before saving.")
            if not edits.raw and edits.errors and edits.unreadable_stamp is None:
                raise ValueError(edits.errors[""])
            name = Path(root.name) / (self.owner + ".md")
            if self.after:
                paths.write_whole_inside(root.parent, name, self.after, 0o600)
            elif edits is not prompts.EMPTY:
                paths.remove_inside(root.parent, name)


def prepare(owner, block, text=None, *, expected=None):
    """Reset one block (or an entire owner), or validate its replacement."""
    doc = document(owner)
    edits = current(doc)
    if expected is not None and expected != revision(edits):
        raise ValueError("Prompts changed. Review the latest version before saving.")
    if not block and text is None:
        return Change(owner, "", edits.raw, b"", revision(edits))
    if block not in doc.zones:
        raise ValueError(f"Unknown prompt {owner}.{block}.")
    if "" in edits.errors:
        raise ValueError(edits.errors[""])
    blocks = dict(edits.blocks)
    if text is None:
        blocks.pop(block, None)
    else:
        blocks[block] = text = text.replace("\r\n", "\n").strip("\n")
    raw = replace_block(doc, edits, block, text)
    result = prompts.parse_overlay(doc, raw)
    if "" in result.errors:
        raise ValueError(result.errors[""])
    if block in result.errors or dict(result.blocks) != blocks:
        raise ValueError(result.errors.get(block, "Edit one prompt block at a time."))
    return Change(owner, block, edits.raw, raw, revision(edits))



def changes(before, after, label):
    from difflib import unified_diff
    lines = unified_diff(before.splitlines(True), after.splitlines(True),
                         fromfile=f"{label} (before)", tofile=f"{label} (after)")
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                   for line in lines)


def summary(doc, edits, block):
    shipped = doc.raw[block]
    base = edits.bases.get(block)
    item = {
        "id": doc.key + "." + block, "owner": doc.key, "block": block,
        "zone": doc.zones[block], "placeholders": sorted(doc.fields[block]),
        "customized": block in edits.blocks,
        "drift": bool(base and base != prompts.fingerprint(shipped)
                      and edits.blocks[block] != shipped),
        "problem": edits.errors.get(block, edits.errors.get("", "")),
    }
    if item["id"] == "prompt.soul":
        item["purpose"] = (
            "First-use template for a missing SOUL.md. Edit instructions.soul to change the current voice."
        )
    return item


def inventory():
    rows = []
    for owner, doc in sorted(catalog().items()):
        edits = current(doc)
        rows.extend(summary(doc, edits, name) for name in doc.zones)
    return rows


def inspect(owner, block):
    doc = document(owner)
    if block not in doc.zones:
        raise ValueError(f"Unknown prompt {owner}.{block}.")
    edits = current(doc)
    info = summary(doc, edits, block)
    original = doc.raw[block]
    body = display_body(edits, doc, block)
    effective = edits.selected.get(block, doc).raw[block]
    if info["id"] == "prompt.soul":
        info["seed"] = effective
        if paths.soul_file().exists():
            effective = None
    return {
        **info, "source": body, "default": original, "revision": revision(edits),
        "effective": effective,
        "diff": changes(original, body, info["id"]),
    }

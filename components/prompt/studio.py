"""Human editing of standing instruction files and individual prompt blocks."""

from hashlib import sha256

import paths
from core import prompts
from components.prompt import instructions, overrides
from components.prompt.prompts import PROMPTS


def locations(workspace):
    home = paths.home().resolve()
    yield "soul", home / "SOUL.md", PROMPTS.raw["soul"] + "\n"
    yield "user", home / "ZERO.md", instructions.ZERO.read_text(encoding="utf-8")
    root = instructions.project_root(workspace)
    if root and root != home:
        yield "project", root / "ZERO.md", ""


def read_file(block, file, shipped):
    try:
        raw, clipped = paths.read_bounded_inside(file.parent, file.name, prompts.MAX_OVERLAY_BYTES)
        if clipped:
            raise ValueError(f"{file.name} exceeds the 1 MiB editor limit.")
        text = raw.decode("utf-8")
    except FileNotFoundError:
        raw = None
        text = PROMPTS.text("soul") + "\n" if block == "soul" else shipped
    stamp = sha256(str(file).encode())
    if raw is not None:
        stamp.update(b"\0" + raw)
    return {
        "id": "instructions." + block, "owner": "instructions", "block": block,
        "path": str(file), "zone": "Files", "placeholders": [],
        "source": text, "effective": text, "default": shipped, "revision": stamp.hexdigest(),
        "customized": text != shipped, "drift": False, "problem": "",
        "diff": overrides.changes(shipped, text, file.name),
    }


def listing(workspace):
    files = []
    for block, file, shipped in locations(workspace):
        try:
            row = read_file(block, file, shipped)
            files.append({k: row[k] for k in (
                "id", "owner", "block", "path", "zone", "customized", "drift", "problem",
            )})
        except (OSError, ValueError) as error:
            files.append({"id": "instructions." + block, "owner": "instructions", "block": block,
                          "zone": "Files", "path": str(file), "problem": str(error)})
    return files + overrides.inventory()


def file_edit(workspace, block, action, text, expected):
    found = next(((file, base) for key, file, base in locations(workspace) if key == block), None)
    if not found:
        raise ValueError("Select the user or an active project instruction file.")
    file, shipped = found
    row = read_file(block, file, shipped)
    if action == "show":
        return row
    if action == "reset":
        text = shipped
    raw = text.encode("utf-8")
    if len(raw) > prompts.MAX_OVERLAY_BYTES or "\0" in text:
        raise ValueError("Use UTF-8 text up to 1 MiB.")
    if action == "validate":
        return {"diff": overrides.changes(shipped, text, file.name)}
    with paths.changing(file):
        if expected != read_file(block, file, shipped)["revision"]:
            raise ValueError("File changed. Review the new content before saving.")
        if action == "reset" and block == "project":
            if file.exists():
                paths.remove_inside(file.parent, file.name)
        else:
            paths.write_whole_inside(file.parent, file.name, raw)
    return read_file(block, file, shipped)


def inspect_or_change(workspace, action, identifier, *, text=None, revision=None):
    owner, _, block = identifier.partition(".")
    if action in ("set", "validate") and not isinstance(text, str):
        raise ValueError("Supply text for this edit.")
    if owner == "instructions":
        return file_edit(workspace, block, action, text, revision)
    if action == "show":
        return overrides.inspect(owner, block)
    if not block and action != "reset":
        raise ValueError("Choose one owner.block.")
    if not block and not revision:
        raise ValueError("Review a prompt from this owner before resetting.")
    change = overrides.prepare(owner, block, text if action != "reset" else None, expected=revision)
    if action == "validate":
        return {"diff": overrides.changes(overrides.document(owner).raw[block], text, identifier)}
    change.commit()
    return overrides.inspect(owner, block) if block else {"owner": owner}

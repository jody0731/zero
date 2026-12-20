"""Read the prompt catalog or propose one content-bound edit to its owner."""

from hashlib import sha256
from typing import Literal

from core.tools import Result, tool
from components.prompt import overrides
from components.prompt.prompts import PROMPTS


def reading(args):
    return args.get("action") in ("list", "show")


def validate(args):
    action = args["action"]
    if action != "list" and not args.get("id"):
        return "supply a prompt id"
    if action == "set" and not (args.get("text") or "").strip():
        return "supply the Markdown body"
    if action != "set" and "text" in args:
        return "text belongs to set"
    if action == "list" and "id" in args:
        return "list takes an optional owner"
    if action != "list" and "owner" in args:
        return "owner filters the list"


def proposal(identifier, text):
    owner, _, name = identifier.partition(".")
    if not name:
        raise ValueError("Choose one owner.block from the list.")
    edit = overrides.prepare(owner, name, text)
    if edit.after == edit.before:
        raise ValueError("This block already matches the requested text.")
    return edit


def receipt(edit):
    return {
        "before": sha256(edit.before).hexdigest(), "after": sha256(edit.after).hexdigest(),
        "owner": edit.owner, "block": edit.block,
    }


def crossing(args, context, notes):
    if reading(args):
        return None
    if not context or not context.get("local_prompts"):
        return None
    why = f"Review System Prompts edit to {args['id']}"
    fact = why
    if notes is not None:
        try:
            edit = proposal(args["id"], args.get("text"))
            notes.setdefault("prompt_edit", receipt(edit))
            fact = edit.diff()
        except (OSError, ValueError):
            # The tool reports the validation failure. Only a reviewed
            # before/after pair can reach the writer.
            return None
    return {"rule": "system_prompts", "fact": fact, "reason": why, "every_mode": True,
            "requires_user": True, "require_direct_approval": True}


@tool(
    PROMPTS, injected=("local_prompts", "notes"), validate=validate,
    ready=lambda context: bool(context.get("local_prompts")), read_only=reading,
    metadata={"permissions": {"crossing": crossing, "crossing_uses_notes": True}},
)
def system_prompts(action: Literal["list", "show", "set", "reset"], id: str = None,
                   owner: str = None, text: str = None, local_prompts=False, notes=None):
    if not local_prompts:
        return Result("System Prompts edits require a local interactive session.", failed=True)
    try:
        if action == "list":
            rows = [row for row in overrides.inventory() if not owner or row["owner"] == owner]
            return "\n".join(
                row["id"] + " · " + row["zone"] + (" · customized" if row["customized"] else "")
                + (" · " + row["problem"] if row["problem"] else "")
                + (" · " + row["purpose"] if "purpose" in row else "") for row in rows
            ) or "This owner has no prompts."
        if action == "show":
            group, _, block = id.partition(".")
            item = overrides.inspect(group, block)
            if "seed" in item:
                return "\n\n".join(filter(None, (item["purpose"], item["problem"], item["seed"])))
            if item["problem"]:
                return "\n\n".join([item["problem"], "Using the shipped text.", item["effective"]])
            return item["effective"]
        edit = proposal(id, text)
        if (notes or {}).get("prompt_edit") != receipt(edit):
            raise ValueError("This exact edit needs the user's approval.")
        edit.commit()
        if id == "prompt.soul":
            return overrides.inspect(edit.owner, edit.block)["purpose"]
        return f"Saved {id}. New turns use the updated prompt."
    except (OSError, ValueError) as error:
        return Result(str(error), failed=True)


TOOLS = (system_prompts,)

"""Bounded metadata lookup and masked connection setup."""

import json
from typing import Literal

from components.credentials.prompts import PROMPTS
from core.tools import Result, tool
from components.credentials.store import delete_approved
from custody import CustodyError, REF_ID, check_labels

NAME = "credentials"
ACTIONS = ("list", "get", "add", "update", "delete")

SAVED = "Credential saved. ZERO's connector can use it for the configured connection."
CANCELLED = "Credential input cancelled. The requested connection setup did not finish."


def problems(args):
    action = args.get("action")
    if action not in ACTIONS:
        return "action is list, get, add, update or delete"
    if any(not isinstance(args.get(key, ""), str) for key in ("ref_id", "owner", "query")):
        return "ref_id, owner and query are text"
    if action in ("get", "delete") and not REF_ID.fullmatch(args.get("ref_id", "")):
        return f"{action} needs the exact credential ref_id"
    if action == "list":
        try:
            check_page(args.get("offset", 0), args.get("limit", 50))
        except CustodyError as error:
            return str(error)
    if action in ("add", "update"):
        labels = args.get("labels")
        try:
            check_labels(labels)
        except CustodyError as error:
            return str(error)
        if args.get("ref_id") and args["ref_id"] != labels["ref_id"]:
            return "ref_id must agree with labels.ref_id"
        form = args.get("input_form")
        if not isinstance(form, dict) or set(form) != {"title", "instructions", "fields"} or any(
            not isinstance(form[key], str) or not form[key].strip() for key in ("title", "instructions")
        ):
            return "add or update needs a masked form with a title and instructions"
        fields = form["fields"]
        if not isinstance(fields, list) or any(
            not isinstance(row, dict) or set(row) != {"part", "label", "instructions"}
            or any(not isinstance(value, str) or not value.strip() for value in row.values())
            for row in fields
        ):
            return "each masked field needs a part name, label and instructions"
        if sorted(row["part"] for row in fields) != sorted(labels["parts"]):
            return "input_form fields must describe every part exactly once"


def check_page(offset, limit):
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 50:
        raise CustodyError("offset is at least 0 and limit is from 1 to 50")


def lookup(catalog, query, owner, offset, limit):
    if not isinstance(query, str) or not isinstance(owner, str):
        raise CustodyError("owner and query are text")
    check_page(offset, limit)
    words = query.casefold()
    matched = [
        row for row in catalog.list_entries()
        if (not owner or row["owner"] == owner)
        and any(words in value.casefold() for value in (
            row["ref_id"], row["label"], row["target"], row["description"], row["username"],
            row.get("account_label") or "", row.get("agent_name_hint") or "", *row["sites"],
        ))
    ]
    return {"entries": matched[offset:offset + limit], "total": len(matched),
            "offset": offset, "limit": limit, "has_more": offset + limit < len(matched)}


@tool(
    PROMPTS,
    injected=('credentials', 'notes'),
    validate=problems,
    ready=lambda context: context.get("credentials") is not None,
    metadata={
        "permissions": {
            "needs_permission": lambda args: args.get("action") == "delete",
            "crossing": lambda args: (
                {"rule": "credential_deletion", "every_mode": True, "fact": "Delete a saved credential"}
                if args.get("action") == "delete" else None
            ),
        },
    },
)
def credentials(
    action: Literal[*ACTIONS], ref_id: str = '', query: str = '', owner: str = '', offset: int = 0,
    limit: int = 50, labels: dict = None, input_form: dict = None, credentials=None, notes=None,
):
    if action == "list":
        return json.dumps(lookup(credentials, query, owner, offset, limit), ensure_ascii=False)
    if action == "get":
        row = credentials.get_entry(ref_id)
        if row is None:
            return Result(f"Credential {ref_id} is not saved.", failed=True)
        return json.dumps(row, ensure_ascii=False)
    if action == "delete":
        delete_approved(credentials, ref_id, (notes or {}).get("credential_delete"))
        notes["credential_deleted"] = True
        return f"Deleted credential {ref_id}."
    return Result("This setup needs the user's masked input.", failed=True)


TOOLS = (credentials,)

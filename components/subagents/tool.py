"""The tools for starting subagents, messaging contacts and receiving answers."""

import json
from typing import Literal

from components.subagents.prompts import PROMPTS
from core.tools import tool
from components.subagents import SETTINGS
from components.usage.spend import describe

# Who a notice from or about another session comes from; the system message
# names who sends notices (the assembly adds them to core's
# attribution.NOTICES). "subagent": the harness, of a subagent's turn;
# "session": another session's own words
UP = "subagent"
ACROSS = "session"
NOTICE_SENDERS = {
    UP: "the outcome and usage of a subagent you started",
    ACROSS: "a task or message from another agent",
}

DEFAULT_DEPTH = {s.name: s.default for s in SETTINGS}["max_subagent_depth"]


def how_text(outcome, detail=None):
    """How a turn a subagent couldn't finish ended, as the notice says it."""
    if outcome == "interrupted":
        return f"was stopped ({detail or 'by a stop'})"
    tail = f": {detail}" if detail else ""
    return f"ended a turn without finishing it ({outcome}{tail})"


def use_text(row, use, *, incomplete=False):
    """Actual usage including descendants."""
    text = describe(use)
    if incomplete:
        return f"{text} (incomplete: some subagent usage could not be read)"
    return text


def report_text(row, outcome, use, detail=None, *, incomplete=False):
    """The harness's word on a turn a subagent couldn't finish: how it
    ended, and what it has used."""
    return PROMPTS.text("report", id=row["session"], title=row["title"],
                         how=how_text(outcome, detail),
                         use=use_text(row, use, incomplete=incomplete))


def answer_text(row, use, answer, *, incomplete=False):
    """One receipt for each finished turn."""
    if not (answer or "").strip():
        return PROMPTS.text("no_answer", id=row["session"], title=row["title"],
                                use=use_text(row, use, incomplete=incomplete))
    return PROMPTS.text("answer", id=row["session"], title=row["title"],
                         use=use_text(row, use, incomplete=incomplete), answer=answer)


def state_text(entry):
    """A session's state as `subagents` says it."""
    state = entry["state"]
    if entry.get("outcome") and state in ("idle", "failed"):
        state += f", its last turn {entry['outcome']}"
    return state


def tree_line(entry, indent=True):
    """One session of the tree, as `subagents` lists it, indented by its
    level."""
    indent = "  " * entry["depth"] if indent else ""
    if not entry["depth"]:
        who = "agent"
    elif entry.get("by_workflow"):
        who = f"a subagent a workflow started, level {entry['depth']}"
    else:
        who = f"a subagent, level {entry['depth']}"
    this = " (this session)" if entry["this"] else ""
    if entry.get("archived"):
        this += " (archived)"
    line = (f"{indent}- {entry['id']}{this} \"{entry['title']}\": {who}; "
            f"{state_text(entry)}; used {describe(entry['use'])}")
    return line


def describe_depth(limits, context=None):
    """start_subagent's description, with how deep subagents go: the
    server's setting as it stands (session_subagents)."""
    found = (context or {}).get("session_subagents")
    depth = found.max_depth() if found is not None else DEFAULT_DEPTH
    if depth <= 0:
        return PROMPTS.text("unlimited_depth")
    if depth == 1:
        return PROMPTS.text("one_level")
    return PROMPTS.text("depth_limit", depth=depth)


def can_start(context):
    found = context.get("session_subagents")
    return found is not None and found.can_start()


def on_a_server(context):
    return context.get("session_subagents") is not None


def start_summary(args):
    """Summarize a call to start a subagent."""
    task = str(args.get("task", "")).strip().splitlines()
    return f"start subagent {args.get('title', '')}: {task[0] if task else ''}"


@tool(
    PROMPTS,
    injected=('session_subagents',),
    values={
        "depth": describe_depth,
    },
    summary=start_summary,
    ready=can_start,
    metadata={
        "prompt": {"means": lambda context: PROMPTS.text("means")},
    },
)
def start_subagent(
    task: str, title: str = None, frame: str = "", place: str = "inherit",
    context: Literal["fresh"] | dict = "fresh",
    mode: Literal["readOnly", "workspace", "full"] = None,
    network: Literal["off", "on"] = None, writable_paths: list = None, model: str = None,
    effort: str = None, tools: list = None, skills: list = None, boards: list = None,
    contacts: list = None, budget_weighted_tokens: int = None, turn_timeout_seconds: float = None,
    reply_schema: dict = None, session_subagents=None,
):
    if session_subagents is None:
        return "Subagents aren't available in this session."
    if not task.strip():
        return "Error: task is empty."
    if title is not None and not title.strip():
        return "Error: title is empty."
    found, why = session_subagents.start(
        task, context, " ".join((title or task).split())[:100],
        frame=frame, place=place, mode=mode, network=network, writable_paths=writable_paths,
        model=model, effort=effort, tools=tools, skills=skills, boards=boards, contacts=contacts,
        budget_weighted_tokens=budget_weighted_tokens,
        turn_timeout_seconds=turn_timeout_seconds, reply_schema=reply_schema,
    )
    if found is None:
        return why
    how = "with a fresh context" if context == "fresh" else "with forked history"
    return f"Started subagent {found} {how}. Its final answer reaches you automatically."


@tool(
    PROMPTS,
    injected=("session_subagents", "idempotency_key"),
    summary=lambda args: f"message to {args.get('to')}",
    ready=on_a_server,
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def message(to: str | list, message: str, *, ask_id: str = None, choice: str = None,
            reply_schema: dict = None, interrupt: bool = False,
            mode: Literal["readOnly", "workspace", "full"] = None,
            network: Literal["off", "on"] = None, model: str = None, effort: str = None,
            session_subagents=None, idempotency_key=None):
    if session_subagents is None:
        return "Messages to other agents aren't available in this session."
    return session_subagents.send(to, message, ask_id=ask_id, choice=choice,
                                  idempotency_key=idempotency_key, reply_schema=reply_schema,
                                  interrupt=interrupt, mode=mode, network=network, model=model, effort=effort)


def action_problem(args):
    if args["action"] != "list" and not (args.get("id") or "").strip():
        return f"{args['action']} requires an id"
    if args.get("cleanup") and args["action"] != "archive":
        return "cleanup requires archive"
    if args.get("force") and not args.get("cleanup"):
        return "force requires cleanup"


@tool(
    PROMPTS, injected=("session_subagents",), validate=action_problem,
    summary=lambda args: f"subagents {args['action']} {args.get('id', '')}".strip(),
    ready=on_a_server, traits=("changing",), read_only=lambda args: args.get("action") in ("list", "read"),
)
def subagents(action: Literal["list", "read", "stop", "archive"], id: str = None,
              cleanup: bool = False, force: bool = False, session_subagents=None):
    if session_subagents is None:
        return "Subagents aren't available in this session."
    if action == "list":
        return "\n".join(tree_line(entry) for entry in session_subagents.tree())
    if problem := action_problem({"action": action, "id": id}):
        return problem
    id = id.strip()
    if action == "stop":
        return session_subagents.stop(id)
    if action == "archive":
        return session_subagents.archive(id, cleanup=cleanup, force=force)
    entry = session_subagents.look(id)
    if isinstance(entry, str):
        return entry
    lines = [tree_line(entry, indent=False)]
    if "reply" in entry:
        receipt = {name: entry[name] for name in (
            "workspace", "worktree", "git_state", "git_state_error", "reply", "ask",
        ) if name in entry}
        receipt["reply"] = {"data": entry["reply"]["data"]}
        lines.append(json.dumps(receipt, ensure_ascii=False))
    if entry.get("answer"):
        lines += ["Its last turn's answer:", entry["answer"]]
    elif entry.get("ended"):
        lines.append("Its last turn ended with no answer.")
    else:
        lines.append("No turn of its own has ended yet.")
    return "\n".join(lines)


# What this component offers the model, in the order it reads them; the
# assembly adds them to core's registry (core/tools.py, add)
TOOLS = (start_subagent, message, subagents)

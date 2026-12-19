"""Component manifest for prompt."""

from core.components import ComponentManifest, SessionBuild
from components.prompt import SETTINGS
from components.prompt.hooks import Environment, Means
from components.prompt.instructions import (
    pin_workspace,
    read,
    system_prompt,
    user_instructions,
)


def prepare_session(build: SessionBuild):
    # Only when nothing else is given on the server: the first use writes the
    # user's files, and a session that reads them finds the user's skills too.
    if "instructions" in build.options:
        instructions = build.options["instructions"]
    elif build.options.get("on_a_server"):
        instructions = user_instructions()
        build.state["default_user_instructions"] = True
    else:
        instructions = None

    sandbox = build.tool_context.get("sandbox")
    workspace = sandbox.workspace if sandbox is not None else build.workspace
    most_chars = build.state.get("most_chars")
    limit_chars = most_chars() if most_chars is not None else 0
    pinned = (
        pin_workspace(workspace, admitted=build.state.get("admitted_workspace"))
        if instructions and instructions.project
        else None
    )
    found = read(instructions, workspace, limit_chars, pinned=pinned) if instructions else None

    weights = build.state.get("token_weights")
    frame = build.options.get("frame", "")
    if frame:
        build.settings["frame"] = frame
    build.state["instructions"] = instructions
    build.state["found_instructions"] = found
    build.settings["instructions"] = found.record() if found is not None else None
    allowed_tools = build.tool_context.get("allowed_tools")
    build.state["system_prompt"] = system_prompt(found, build.model, weights, frame, allowed_tools)

    def rebuild():
        # The user's files and the project's, read again as they stand now.
        current_limit = most_chars() if most_chars is not None else 0
        now = (
            read(instructions, workspace, current_limit, pinned=pinned)
            if instructions
            else None
        )
        return system_prompt(now, build.model, weights, frame, allowed_tools)

    build.state["rebuild_system_prompt"] = rebuild


def session_hooks(build: SessionBuild):
    sandbox = build.tool_context.get("sandbox")
    mode_line = build.state.get("answers_line")
    return [
        Means(build.limits),
        Environment(sandbox, mode_line, build.state.get("network_line")),
    ]


def after_session(session, build):
    values = session.tool_context.setdefault("prefix_values", [])
    values.append(Means(build.limits).system_prompt)
    # A fork may reuse the history with a different role and tool set.
    if frame := build.options.get("frame"):
        values.append(lambda _: frame)
    if (tools := build.options.get("tools")) is not None:
        values.append(lambda _: sorted(tools))


MANIFEST = ComponentManifest(
    after_session=after_session,
    name="prompt",
    order=40,
    settings=SETTINGS,
    prepare_session=prepare_session,
    session_hooks=session_hooks,
)

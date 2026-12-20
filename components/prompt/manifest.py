"""Component manifest for prompt."""

from core import prompts
from core.components import ComponentManifest, SessionBuild
from components.prompt import SETTINGS, overrides
from components.prompt.service import PromptService
from components.prompt.hooks import Environment, Means
from components.prompt.instructions import (
    InstructionsRead,
    pin_workspace,
    read,
    system_prompt,
    user_instructions,
)


def register():
    overrides.configure()


def prepare_session(build: SessionBuild):
    build.tool_context["local_prompts"] = not (
        build.options.get("autonomous") or build.options.get("unattended")
        or build.options.get("confinement")
    )
    # Only when nothing else is given on the server: the first use writes the
    # user's files, and a session that reads them finds the user's skills too.
    if "instructions" in build.options:
        instructions = build.options["instructions"]
    elif build.options.get("on_a_server"):
        instructions = user_instructions(preview=build.options.get("_preview", False))
        build.state["default_user_instructions"] = True
    else:
        instructions = None

    if instructions and instructions.shipped_soul:
        build.tool_context["shipped_prompts"] = True
    sandbox = build.tool_context.get("sandbox")
    workspace = sandbox.workspace if sandbox is not None else build.workspace
    most_chars = build.state.get("most_chars")
    pinned = (
        pin_workspace(workspace, admitted=build.state.get("admitted_workspace"))
        if instructions and instructions.project
        else None
    )

    def standing():
        limit = most_chars() if most_chars is not None else 0
        return read(instructions, workspace, limit, pinned=pinned)

    found = standing() if instructions else None

    def current_text():
        return prompts.opening_input("instructions", lambda: standing().text)

    editable = instructions and not instructions.shipped_soul
    if editable:
        prompts.opening_input("instructions", lambda: found.text)
        build.tool_context.setdefault("prefix_values", []).append(lambda _: current_text())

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
        current = InstructionsRead(text=current_text()) if editable else found
        return system_prompt(current, build.model, weights, frame, allowed_tools)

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
    doctor=overrides.doctor,
    service=lambda build: PromptService(),
    order=40,
    settings=SETTINGS,
    prepare_session=prepare_session,
    session_hooks=session_hooks,
)

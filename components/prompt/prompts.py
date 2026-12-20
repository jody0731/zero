"""Session opening and environment, also used by the offline inspector."""

from core.prompts import load_prompts


PROMPTS = load_prompts(
    __file__,
    identity=("model", "interaction"),
    frame=("frame",),
    writable=("paths",),
    narrowed=("paths",),
    weights=("cache", "output"),
    means=("trade", "lines"),
    environment=("lines",),
    environment_delta=("lines",),
    fork=("kind", "session", "title", "when", "reader", "later"),
)


def opening(model, instructions="", weights=None, frame="", allowed_tools=None):
    interaction = "tool_access"
    if allowed_tools is not None:
        interaction = "selected_tools" if allowed_tools else "evidence_only"
    identity = PROMPTS.text("identity", model=model, interaction=PROMPTS.text(interaction))
    parts = [identity, PROMPTS.text("instruction_topology"), PROMPTS.text("keywords")]
    if instructions:
        parts.append(instructions)
    if frame:
        parts.append(PROMPTS.text("frame", frame=frame))
    if weights:
        parts.append(PROMPTS.text("weights", cache=weights[0], output=weights[1]))
    return "\n\n".join(parts)


def means_facts(lines, time_or_tokens):
    if not lines:
        return ""
    return "\n\n" + PROMPTS.text("means", trade=PROMPTS.text(time_or_tokens),
                                  lines="\n".join(f"- {line}" for line in lines))


def bullets(fields):
    return "\n".join(f"- {key}: {value}" for key, value in fields.items())


def command_access(access, *, confined=True):
    return access + " " + PROMPTS.text("instance_files") if confined else access


def environment_fields(os_name, shell, workspace, mode, access, network, date, version, scratch):
    fields = {
        "os": os_name, "shell": shell, "workspace": str(workspace),
        "mode": f"{mode} ({access})" if access else mode, "network": network, "date": date,
    }
    if version:
        fields["version"] = version
    if scratch is not None:
        fields["$TMPDIR"] = str(scratch)
    return fields


def environment(fields):
    return "\n\n" + PROMPTS.text("environment", lines=bullets(fields))

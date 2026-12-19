"""Work toward an objective in fresh contexts with handoffs and an optional shell check."""

import subprocess

ARGS_SCHEMA = {
    "type": "object", "required": ["objective"], "additionalProperties": False,
    "properties": {
        "objective": {"type": "string", "minLength": 1},
        "check_command": {
            "title": "Shell command to verify completion",
            "description": "A nonzero exit code sends the output into the next round.",
            "type": "string", "minLength": 1,
        },
        "max_rounds": {"title": "Maximum rounds", "type": "integer", "minimum": 1, "default": 8},
    },
}
REPLY = {
    "type": "object", "required": ["status", "handoff"], "additionalProperties": False,
    "properties": {"status": {"enum": ["continue", "done", "stuck"]}, "handoff": {"type": "string"}},
}


def check(command):
    result = subprocess.run(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return {"exit_code": result.returncode, "output": result.stdout.decode(errors="replace")}


async def run(work, args):
    handoff = ""
    for number in range(1, args.get("max_rounds", 8) + 1):
        agent = await work.agent(
            f"Round {number}.\n{handoff}", frame=args["objective"], reply_schema=REPLY,
        )
        report = work.result(agent.receipt, structured=True)
        handoff = report["handoff"]
        if report["status"] == "done" and args.get("check_command"):
            result = await work.step(f"check-{number}", check, args["check_command"])
            if result["exit_code"]:
                handoff += f"\nCheck failed: {result}"
                continue
        if report["status"] != "continue":
            return {"round": number, **report}
    return {"round": number, "status": "limit", "handoff": handoff}

"""Build parallel prototypes, grade blinded evidence and keep the highest-scoring checkout."""

import json
import random

ARGS_SCHEMA = {
    "type": "object", "required": ["task", "rubric"], "additionalProperties": False,
    "properties": {
        "task": {"type": "string", "minLength": 1},
        "rubric": {"title": "Scoring criteria", "type": "array", "minItems": 1, "items": {"type": "string"}},
        "n": {"title": "Number of prototypes", "type": "integer", "minimum": 2, "default": 3},
    },
}


async def run(work, args):
    count = args.get("n", 3)
    task = args["task"]
    rubric = args["rubric"]
    goal = f"{task}\nInclude the relevant diff and test evidence for these checks: {rubric}"
    agents = await work.parallel(*(work.agent(goal, place="worktree") for _ in range(count)))
    selected = None
    try:
        answers = [work.result(agent.receipt) for agent in agents]
        for agent in agents:
            if not agent.worktree or agent.worktree.get("cleaned"):
                raise RuntimeError(f"Agent {agent.id} has no live checkout.")
        order = await work.step("shuffle", random.sample, list(range(count)), count)
        packet = {str(i): answers[k] for i, k in enumerate(order, 1)}
        score = {"type": "array", "minItems": len(rubric), "maxItems": len(rubric),
                 "items": {"type": "string", "enum": ["yes", "no"]}}
        schema = {"type": "object", "required": list(packet), "additionalProperties": False,
                  "properties": {key: score for key in packet}}
        grader = await work.agent(
            f"Score each numbered implementation of {task}. Give one yes/no per criterion in order.\n"
            f"{rubric}\n{json.dumps(packet, ensure_ascii=False)}", tools=[], reply_schema=schema,
        )
        scores = work.result(grader.receipt, structured=True)
        winner = max(packet, key=lambda key: scores[key].count("yes"))
        selected = agents[order[int(winner) - 1]]
        return {"winner": winner, "scores": scores, "agent_id": selected.id, "worktree": selected.worktree}
    finally:
        # Without a verdict retain every prototype. Only release unused, unchanged failed attempts.
        failures = []
        for agent in agents:
            state = agent.receipt.get("git_state") or {}
            if selected is None:
                if (agent.receipt["state"] not in ("failed", "stopped") or not agent.worktree
                        or state.get("dirty") is not False or not state.get("head_sha")
                        or state["head_sha"] != state.get("base_sha")):
                    continue
            elif agent.id == selected.id:
                continue
            try:
                await agent.stop(close=True, discard_changes=selected is not None)
            except RuntimeError as error:
                failures.append(f"{agent.id}: {error}")
        if failures and selected is not None:
            raise RuntimeError(f"Winner {selected.id} retained. Checkout cleanup failed: {failures}")

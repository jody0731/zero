"""Coordinate a warm manager, worktree builder and read-only auditor with human escalation."""

ARGS_SCHEMA = {
    "type": "object", "required": ["task"], "additionalProperties": False,
    "properties": {
        "task": {"type": "string", "minLength": 1},
        "reviews": {"title": "Maximum review passes", "type": "integer", "minimum": 1, "default": 2},
    },
}
REVIEW = {
    "type": "object", "required": ["accepted", "findings"], "additionalProperties": False,
    "properties": {"accepted": {"enum": ["yes", "no"]}, "findings": {"type": "string"}},
}


async def run(work, args):
    task = args["task"]
    manager = await work.agent(
        f"Define acceptance checks for the builder's assignment.\n{task}",
        title="Build manager", mode="readOnly", tools=[],
        frame=("You coordinate the build using the assignment and the participants’ reports. "
               "The builder implements the task in a worktree and the auditor verifies that checkout."),
    )
    brief = work.result(manager.receipt)
    builder = await work.agent(
        f"{task}\nAcceptance checks:\n{brief}", title="Builder", place="worktree",
        frame="You implement and test the change in your checkout.",
    )
    work.result(builder.receipt)
    if not builder.worktree or builder.worktree.get("cleaned"):
        raise RuntimeError(f"Builder {builder.id} has no live checkout.")
    auditor = await work.agent(
        title="Auditor", place=builder.worktree["path"], mode="readOnly",
        frame=f"You audit the checkout against this task.\n{task}\n{brief}",
    )
    for index in range(args.get("reviews", 2)):
        report = work.result(builder.receipt)
        head = (builder.receipt.get("git_state") or {}).get("head_sha")
        if not head:
            raise RuntimeError(f"Builder {builder.id}: {builder.receipt.get('git_state_error') or 'missing Git HEAD'}")
        review = await auditor.run(f"Review {head} and the working changes.", reply_schema=REVIEW)
        findings = work.result(review, structured=True)
        evidence = (f"Checkout: {builder.worktree['path']} at {head} plus working changes.\n"
                    f"Builder: {report}\nAudit: {findings}")
        if findings["accepted"] == "yes":
            break
        if index + 1 == args.get("reviews", 2):
            answer = await work.ask(f"Review unresolved at {head}. {findings['findings']}\nHow to proceed?")
            work.result(await manager.run(f"Review: {findings}\nCommissioner's direction: {answer}"))
            break
        plan = await manager.run(f"Plan the revision for the builder.\n{evidence}")
        await builder.run(work.result(plan))
    outcome = await manager.run(f"Report the result, evidence and open issues.\n{evidence}")
    return {"worktree": builder.worktree, "head_sha": head, "review": findings,
            "answer": work.result(outcome)}

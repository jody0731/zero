"""Collect blind opinions, cross-examine them on a board and synthesize surviving dissents."""

import json

ARGS_SCHEMA = {
    "type": "object", "required": ["question", "panel"], "additionalProperties": False,
    "properties": {
        "question": {"type": "string", "minLength": 1},
        "panel": {"title": "Panel roles", "type": "array", "items": {"type": "string"}, "minItems": 2},
        "rounds": {"title": "Review rounds", "type": "integer", "minimum": 1, "default": 1},
        "quiet": {
            "title": "Finish after one round",
            "description": "Wait for the panel to go quiet after the first review, then summarize.",
            "type": "boolean", "default": False,
        },
    },
}


async def run(work, args):
    question = args["question"]
    panel = await work.parallel(*(work.agent(question, frame=role) for role in args["panel"]))
    opinions = [work.result(member.receipt) for member in panel]
    board = await work.board("council", members=panel)
    await board.post(json.dumps(opinions, ensure_ascii=False))
    for index in range(args.get("rounds", 1)):
        record = await board.read()
        examination = f"Examination {index + 1}. Which claims survive? Give evidence.\n{record}"
        reviews = await work.parallel(*(member.run(examination) for member in panel))
        for review in reviews:
            await board.post(work.result(review))
        if args.get("quiet"):
            await work.wait(panel, until="quiet")
            break
    synthesis = await work.agent(f"Answer {question}\nInclude surviving dissents.\n{await board.read()}")
    return {"opinions": opinions, "board_id": board.id, "answer": work.result(synthesis.receipt)}

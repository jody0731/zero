"""Investigate independent leads and blind-grade their evidence against a binary criterion."""

import json
import random

ARGS_SCHEMA = {
    "type": "object", "required": ["question", "leads", "criterion"], "additionalProperties": False,
    "properties": {
        "question": {"type": "string", "minLength": 1},
        "leads": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "criterion": {"title": "Yes or no question for the grader", "type": "string", "minLength": 1},
    },
}


async def run(work, args):
    scouts = await work.parallel(*(
        work.agent(f"{args['question']}\nInvestigate {lead} and cite the evidence.")
        for lead in args["leads"]
    ))
    order = await work.step("shuffle", random.sample, list(range(len(scouts))), len(scouts))
    packet = {str(i): work.result(scouts[index].receipt) for i, index in enumerate(order, 1)}
    schema = {
        "type": "object", "required": list(packet), "additionalProperties": False,
        "properties": {key: {"type": "string", "enum": ["yes", "no"]} for key in packet},
    }
    grader = await work.agent(
        f"For each numbered report, does its evidence meet this criterion? {args['criterion']}\n"
        + json.dumps(packet, ensure_ascii=False), tools=[], reply_schema=schema,
    )
    verdicts = work.result(grader.receipt, structured=True)
    return [{"lead": args["leads"][index], "report": packet[key], "meets": verdicts[key]}
            for key, index in zip(packet, order)]

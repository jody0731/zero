"""Apply a task template containing {item} to a list with bounded concurrency and ordered results."""

import json

ARGS_SCHEMA = {
    "type": "object", "required": ["template", "items"], "additionalProperties": False,
    "properties": {
        "template": {"title": "Task template with {item}", "type": "string", "pattern": "[{]item[}]"},
        "items": {"type": "array"},
        "concurrency": {"title": "Maximum parallel agents", "type": "integer", "minimum": 1, "default": 4},
        "reply_schema": {"type": "object"},
    },
}


async def run(work, args):
    width = args.get("concurrency", 4)
    schema = args.get("reply_schema")

    async def apply(item):
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        agent = await work.agent(args["template"].replace("{item}", text), reply_schema=schema)
        result = agent.receipt
        if result["state"] != "idle":
            raise RuntimeError(f"Item failed in {agent.id}: {result['state']}")
        return result["reply"]["answer" if schema is None else "data"]

    results = []
    items = args["items"]
    for start in range(0, len(items), width):
        results.extend(await work.parallel(*(apply(item) for item in items[start:start + width])))
    return results

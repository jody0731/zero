# System

## means
Subagents (`start_subagent`) can work in parallel. Each has its own context and reports back to you. Their usage counts toward the session total.

## unlimited_depth
Subagents can start further subagents at any depth within their own permissions.

## one_level
The depth limit is one level below the starter.

## depth_limit
The subagent depth limit is {depth} levels below the starter.

## task
[Agent: {parent}]
{task}

## report
Subagent {id} ("{title}") {how}. Total usage is {use}.

## answer
Subagent {id} ("{title}") finished. Total usage is {use}.
{answer}

## no_answer
Subagent {id} ("{title}") finished with an empty reply. Total usage is {use}.

## question
Question {ask_id} from subagent {id}
{question}
Choices are {choices}.
You can answer with message using to={id} and ask_id={ask_id}.

## waiting
Subagent {id} ("{title}") of agent {parent} is waiting for the user's answer to a question ({why}).

## incoming_message
[Agent: {id}]
{text}

# Tools

## start_subagent
Delegate a task directly to one agent and return its id immediately. Its final answer reaches you automatically as a notice. Each subagent has a separate session and can see its own history, the agents it starts, and the contacts and boards you share. It runs within your effective permissions, time and budget ceilings. {depth}

- `task` (string, required): The goal and evidence for this subagent.
- `title` (string, optional): A short name for the agent.
- `frame` (string, optional): Role or standing context retained across compactions.
- `place` (string, optional): inherit (default), worktree, worktree:<branch>, or an authorized absolute directory. A readOnly reviewer can use another subagent’s checkout path.
- `context` (string|object, optional): fresh (default), or an object with fork_from naming a visible session or agent and optional fork_seq marking a finished turn.
- `mode` (string, optional): Filesystem access. Defaults to your mode and can only narrow it.
- `network` (string, optional): Inherits your network setting independently of mode. Off requires host network isolation.
- `writable_paths` (array, optional): Absolute writable directories within your own writable paths.
- `model` (string, optional): Explicit model route. The configured subagent model or your model is the default.
- `effort` (string, optional): Explicit reasoning effort. The configured subagent effort or your effort is the default.
- `tools` (array, optional): Available tool names. An empty list gives the agent only the supplied evidence.
- `skills` (array, optional): Skills to load for the assignment.
- `boards` (array, optional): Board ids to share with this subagent.
- `contacts` (array, optional): Agent ids this subagent can read, message and fork from.
- `budget_weighted_tokens` (integer, optional): Weighted-token ceiling for the subtree.
- `turn_timeout_seconds` (number, optional): Wall-clock ceiling per turn, in seconds.
- `reply_schema` (object, optional): JSON Schema for the final reply. Validation allows one correction.

```json
{
  "parameters": {
    "context": {"anyOf": [
      {"type": "string", "enum": ["fresh"]},
      {"type": "object", "required": ["fork_from"], "additionalProperties": false, "properties": {
        "fork_from": {"type": "string", "minLength": 1},
        "fork_seq": {"type": ["integer", "null"], "minimum": 1}
      }}
    ]},
    "mode": {"enum": ["readOnly", "workspace", "full"]},
    "network": {"enum": ["off", "on"]},
    "writable_paths": {"items": {"type": "string"}},
    "tools": {"items": {"type": "string"}},
    "skills": {"items": {"type": "string"}},
    "boards": {"items": {"type": "string"}},
    "contacts": {"items": {"type": "string"}},
    "budget_weighted_tokens": {"minimum": 1},
    "turn_timeout_seconds": {"exclusiveMinimum": 0}
  }
}
```

## message
Message contacts, agents who listed you as a contact, agents sharing a board with you, or agents who messaged you. It joins a running turn or starts a turn on an idle agent. An ask_id answers one agent's parked question. Permission requests go to the user.

- `to` (string|array, required): An agent id or a list of agent ids.
- `message` (string, required): The message or answer.
- `ask_id` (string, optional): Id of the question being answered.
- `choice` (string, optional): Selected option for a question with choices.
- `reply_schema` (object, optional): JSON Schema for one direct subagent’s next reply. A validated result appears in reply.data.
- `interrupt` (boolean, optional): Stop a direct subagent’s current turn before the new assignment. Turn options otherwise queue.
- `mode` (string, optional): Filesystem mode within the direct subagent’s ceiling.
- `network` (string, optional): Tool network access within the same ceiling.
- `model` (string, optional): Model route for the new assignment.
- `effort` (string, optional): Reasoning effort on this route.

```json
{"parameters":{
  "to":{"items":{"type":"string"},"minItems":1},
  "mode":{"enum":["readOnly","workspace","full"]},
  "network":{"enum":["off","on"]},
  "reply_schema":{"additionalProperties":true}
}}
```

## subagents
List visible agents or read one agent’s latest receipt. Stop interrupts a descendant branch including pending questions and subprocesses. Archive hides a finished branch from active lists and preserves its history.

- `action` (string, required): list, read, stop or archive.
- `id` (string, optional): Agent id for read, stop or archive.
- `cleanup` (boolean, optional): On archive, remove the descendant’s idle managed checkout and keep the branch.
- `force` (boolean, optional): Also discard local edits during cleanup.

```json
{"parameters":{"action":{"enum":["list","read","stop","archive"]}}}
```

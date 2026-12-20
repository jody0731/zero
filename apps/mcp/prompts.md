# System

## access
Filesystem access for this assignment.

## connectivity
Tool network access for this assignment.

## instructions
```markdown
Z.E.R.O. runs agents on this machine. An agent works on a goal. Its session is the conversation timeline you share with the user. Each receipt gives you the agent_id, state, latest reply, pending ask, workspace, worktree, settings, seq and usage. The from_user list contains new messages from the user since your last receipt for that agent.

start_agent opens a new timeline. message steers a running agent, answers a question or starts another turn on that timeline. waiting_for_answer accepts a reply from you or the user. waiting_for_user waits for the user in Z.E.R.O.

wait_seconds controls how long this call observes work (50 seconds by default, 0 for background work). A running receipt means execution continues. wait observes several agents together. agents(action="read") pages through events in sequence order.
```

# Tools

## start_agent
Start an agent on a goal. Each agent has its own session, with visibility through contacts and boards.

- `message` (string, required): Goal for this agent.
- `title` (string, optional): Short label for the session list.
- `frame` (string, optional): Role or task framing retained across compactions.
- `workspace` (string, optional): Working directory. Defaults to the caller’s folder or a dedicated agent workspace when unbound.
- `place` (string, optional): inherit uses the workspace. worktree creates a linked Git checkout. worktree:<branch> names its branch. An absolute directory selects an existing checkout.
- `fork_from` (string, optional): Visible agent or session whose history seeds the new session.
- `fork_seq` (integer, optional): Last event to copy from fork_from. Omission uses the latest settled event.
- `mode` (string, optional): Filesystem access. readOnly allows reads, workspace permits writes inside the workspace and refuses crossings by default, full uses host access subject to configured path limits.
- `network` (string, optional): Tool network access. off isolates commands and web tools. on permits local and internet connections.
- `model` (string, optional): Explicit server/model selection. Omission uses the configured model.
- `effort` (string, optional): Native reasoning effort supported by the selected model. default selects its dynamic or configured behavior.
- `tools` (array, optional): Tool names available to this agent. An empty list creates an evidence-only participant.
- `skills` (array, optional): Names of skills to load for the agent.
- `subagents` (boolean, optional): Makes delegation and orchestration tools available under this agent’s limits.
- `boards` (array, optional): Board IDs to join when starting.
- `ask_policy` (string, optional): Route approvals to the human with park_for_user or to this caller with return_to_caller. Omission refuses workspace crossings.
- `contacts` (array, optional): Visible agent IDs that this agent can reach.
- `budget_weighted_tokens` (integer, optional): Weighted token spending ceiling for the agent.
- `turn_timeout_seconds` (number, optional): Execution time ceiling in seconds for a turn.
- `reply_schema` (object, optional): JSON Schema for this turn’s final answer. Parsed JSON appears in reply.data. One repair attempt precedes a reply_invalid failure.
- `wait_seconds` (number, optional): Observer wait in seconds, from 0 for an immediate receipt through 3600. Execution continues after this wait expires.

```json
{
  "parameters": {
    "frame": {"default": ""},
    "place": {"default": "inherit"},
    "fork_seq": {"minimum": 1},
    "mode": {"enum": ["readOnly", "workspace", "full"], "default": "workspace"},
    "network": {"enum": ["off", "on"], "default": "on"},
    "tools": {"items": {"type": "string", "minLength": 1}},
    "skills": {"items": {"type": "string", "minLength": 1}},
    "subagents": {"default": true},
    "ask_policy": {"enum": ["park_for_user", "return_to_caller"]},
    "boards": {"items": {"type": "string", "minLength": 1}},
    "contacts": {"items": {"type": "string", "minLength": 1}},
    "budget_weighted_tokens": {"minimum": 1},
    "turn_timeout_seconds": {"exclusiveMinimum": 0},
    "reply_schema": {"additionalProperties": true},
    "wait_seconds": {"minimum": 0, "maximum": 3600, "default": 50}
  }
}
```

## agents
List visible agents, read a receipt with a forward page of events, stop an agent and its descendants, or archive it and clean up its idle managed checkout.

- `action` (string, required): list, read, stop or archive.
- `agent_id` (string, optional): Agent ID for read, stop or archive.
- `workspace` (string, optional): Working directory filter for list.
- `state` (string, optional): State filter for list.
- `since_seq` (integer, optional): Read events after this sequence. Defaults to 0. has_more indicates another page.
- `limit` (integer, optional): Page size from 1 through 500. Defaults to 50 for list and 100 for read.
- `discard_changes` (boolean, optional): Discard uncommitted changes and remove the managed branch on archive.

```json
{
  "parameters": {
    "action": {"enum": ["list", "read", "stop", "archive"]},
    "state": {"enum": ["idle", "running", "waiting_for_answer", "waiting_for_user", "stopped", "failed"]},
    "since_seq": {"minimum": 0},
    "limit": {"minimum": 1, "maximum": 500},
    "discard_changes": {"default": false}
  }
}
```

## message
Continue a conversation, steer active work or answer an agent’s question. Settings apply to the next turn.

- `agent_id` (string, required): Agent ID from a receipt.
- `message` (string, required): Follow-up message or answer text.
- `ask_id` (string, optional): Pending question ID from ask.id.
- `choice` (string, optional): Choice key from ask.choice_labels.
- `mode` (string, optional): Filesystem access. readOnly allows reads, workspace permits writes inside the workspace and refuses crossings by default, full uses host access subject to configured path limits.
- `network` (string, optional): Tool network access. off isolates commands and web tools. on permits local and internet connections.
- `model` (string, optional): Explicit server/model selection. Omission uses the configured model.
- `effort` (string, optional): Native reasoning effort supported by the selected model. default selects its dynamic or configured behavior.
- `reply_schema` (object, optional): JSON Schema for this turn’s final answer. Parsed JSON appears in reply.data. One repair attempt precedes a reply_invalid failure.
- `expected_seq` (integer, optional): Apply this message only at the given timeline sequence.
- `wait_seconds` (number, optional): Observer wait in seconds, from 0 for an immediate receipt through 3600. Execution continues after this wait expires.

```json
{
  "parameters": {
    "mode": {"enum": ["readOnly", "workspace", "full"]},
    "network": {"enum": ["off", "on"]},
    "reply_schema": {"additionalProperties": true},
    "expected_seq": {"minimum": 0},
    "wait_seconds": {"minimum": 0, "maximum": 3600, "default": 50}
  }
}
```

## wait
Observe agents together. Returns receipts and timed_out.

- `agent_ids` (array, required): IDs of agents to observe.
- `until` (string, optional): any_settled returns on the first settled agent, all_settled on all. quiet requires every agent idle with an empty inbox and no pending question. any_event returns on new activity.
- `wait_seconds` (number, optional): Observer wait in seconds, from 0 for an immediate receipt through 3600. Execution continues after this wait expires.

```json
{
  "parameters": {
    "agent_ids": {"items": {"type": "string", "minLength": 1}, "minItems": 1},
    "until": {"enum": ["any_settled", "all_settled", "quiet", "any_event"], "default": "any_settled"},
    "wait_seconds": {"minimum": 0, "maximum": 3600, "default": 50}
  }
}
```

## board
Open a shared board, append a post or read a page. A post wakes matching observers and costs members zero model turns.

- `action` (string, required): open creates a board, post appends a message, read returns ordered posts or lists active boards. Archived agents’ boards remain readable by id.
- `board_id` (string, optional): The board ID returned by open, for post or read.
- `name` (string, optional): Board name, default main.
- `members` (array, optional): Agent IDs to add when opening the board.
- `message` (string, optional): Post text. @handle and @all identify mentions.
- `since_seq` (integer, optional): Return posts strictly after this board sequence number.
- `limit` (integer, optional): Maximum rows in this page, from 1 through 500.

```json
{
  "parameters": {
    "action": {"enum": ["open", "post", "read"]},
    "members": {"items": {"type": "string", "minLength": 1}},
    "since_seq": {"minimum": 0, "default": 0},
    "limit": {"minimum": 1, "maximum": 500, "default": 100}
  }
}
```

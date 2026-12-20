# Architecture

[README](../README.md) · [User’s guide](users-guide.md) · [Connections](connections.md) · [System Prompts](system-prompts.md) · [Orchestration](orchestration.md) · **Architecture**

ZERO runs an agent on the machine where the work happens. You set the goal and the bounds
of its authority. The model decides how to proceed. The software around the model, called
the **harness**, gives it context, makes its actions possible and keeps a record of the work.

## Design principles

### Trust the model with the facts

Every procedure we prescribe reflects what we knew when we wrote it. A more capable
model may see a better way. ZERO’s default instructions give it the facts to reason from.

For instance, ZERO tells the model how much context remains and what each form of
[compaction](#context-and-compaction) preserves. The model can weigh the value of keeping
a long result in view against the space it needs for the next step. Where a limit is
binding, the [runtime enforces it](#execution-boundaries) independently of the prompt.

You can be as prescriptive as you like. [System Prompts](system-prompts.md) lets you
rewrite the defaults, including how ZERO interprets your rules. When two instructions
conflict, ZERO can show you the decision they affect and propose a revision.

### Let the agent choose the means

The best time to decide whether a task needs a second agent may be halfway through it.
By then ZERO has seen the evidence, knows what is still running and can weigh the cost of
another approach against the time and context it has left.

ZERO can work in one conversation, run a job in the background, compare alternatives in
separate checkouts or [lead a team](#orchestration). It can reconsider those choices at
each step. An agent working for another agent has the same freedom within the authority
it inherits. A subagent can lead a team of its own.

### Make mistakes cheap

Freedom to act depends on what happens when an action goes wrong. In order of preference,
ZERO’s design aims to make a mistake harmless, make it recoverable, or ask before acting.

- **Contain the effect.** An offline, read-only command can write to scratch space while the project stays untouched.
- **Preserve a way back.** A linked Git worktree isolates an experiment. Clearing a large result from context leaves the original available on disk.
- **Ask at the boundary.** A write beyond the authorized workspace can go to a person for approval. An unattended agent without an approver receives a refusal.

A conversation rewind changes what the agent remembers. It cannot reverse a command that
has already changed the world.

### The conversation belongs to the harness

“Delete this file” means different things in a request from you and in the contents of a
file the agent just read. The words alone cannot carry that distinction.

ZERO records who spoke, which tool ran and what it returned in its own
[conversation format](#conversation-and-model-apis). Each model adapter translates from
that same history. You can switch providers mid-session, reopen the conversation in another
client or fork it at an earlier decision. The original record stays on your machine.

## Runtime structure

```text
Desktop and Web ── HTTP ──┐
CLI and terminal UI ──────┼── Local protocol ── Server ── Harness ── Model API
MCP and Python ───────────┘                       │          │
                                              Sessions    Tools
```

A **project** names a folder and groups sessions. A **session** is the durable timeline.
An **agent** pursues a goal in that session. A **turn** is one run of the agent and can
include many model calls and tool results.

### Clients and server

Desktop and Web share a Workbench served by an [authenticated loopback HTTP service](../apps/http_door/door.py).
The CLI, TUI, Python client and stdio MCP adapter can speak the local protocol directly.
All reach the same [server](../server/server.py) over a Unix socket or a Windows named pipe.
[Protocol 15](../protocol/schema.json) defines the requests and replies.

[Admission](../server/admission.py) resolves the sender, session and authority before starting work.
A request ID lets the server recognize a repeated submission. An event sequence number lets a
client resume reading after a disconnect. A caller can supply `expected_seq` to make a follow-up
conditional on the conversation still being where it last read it.

The [launcher](../client/launcher.py) attaches to a compatible server or starts one on demand.
The engine can exit when idle while the window stays open. The HTTP service can wake the
engine on the next request and retire itself when its clients leave. Tools backed by external
MCP servers can be discovered from cached schemas without starting those processes.

### Dependency boundaries

Source dependencies run inward. The running system connects the pieces at [assembly](../assembly.py).

| Layer | Responsibility | Source |
| --- | --- | --- |
| Core | The turn loop, entries, tool execution and replay. The core has no dependencies on other ZERO packages. | [Loop](../core/loop.py) · [Entries](../core/entries.py) |
| Server and components | The server owns sessions and scheduling. Components contribute tools, settings, messages and services through declared interfaces. | [Services](../server/services.py) · [Turn runner](../server/turn_runner.py) |
| Clients | Send requests, follow changes and present the same timeline in different forms. | [Connection](../client/connection.py) · [Workbench](../apps/web_ui/app.js) · [Python](../client/zero_client.py) |

The engine runs on free-threaded CPython 3.14t with `GIL=False`. Shared state uses immutable
snapshots or explicit synchronization. The turn loop can execute up to eight eligible read
operations together. A tool’s action matters here. Listing skills can run alongside other
reads. Writing a skill runs in sequence.

## Instructions and tools

The [opening](../components/prompt/prompts.md) establishes identity and explains how the
current request, standing instructions and active skills fit together. Project instructions
come from the path between the project root and the working directory. A skill’s body enters
context when the skill is invoked or read.

Each component owns the Markdown behind its system text, tool descriptions and runtime
notices. [System Prompts](system-prompts.md) exposes these blocks by name.

Tools take two forms. A single operation has a verb, as in `read_file`. Related operations
share a noun and an `action`, as in `board` with `open`, `post` or `read`.

1. The [prompt engine](../core/prompts.py) combines shipped defaults with the current home’s overrides. A lock-free read reuses an immutable snapshot keyed by directory and file metadata.
2. Validation checks placeholders and binds tool parameters to the handler. A malformed block falls back to its shipped text and carries a diagnostic.
3. A turn and its parallel tools share one snapshot. A [save](../components/prompt/overrides.py) checks the reviewed revision under the home write lock and replaces the override file atomically. The next turn sees the edit.

The assembly fingerprints the effective opening, tool templates and notice overrides.
Stable instructions come first. New observations arrive as timeline entries. Opening a board
leaves the tool list intact, and changing reasoning effort alone leaves prompt text intact.
Each provider decides whether it can reuse that prefix.

## Conversation and model APIs

### One representation for every client

An [`Entry`](../core/entries.py) is the unit of conversation. A tool result, for example,
can link to an earlier call and contain both text and an attachment.

| Field | Meaning |
| --- | --- |
| `type` | The owner and kind of event, such as `tools/result`. |
| `id`, `origin`, `created_at` | Identity, source and time. Children can inherit origin and time. Nesting cannot give a child greater authority. |
| `links` | Relationships to entries recorded separately, such as the call a result answers. |
| `fields` | The event’s structured values. |
| `entries` | Ordered children with the same shape, at any depth. |

A tool’s output retains its origin even inside a system notice. Clients can render familiar
entries richly and use a plain representation for others. The runtime stops if executing an
unfamiliar pending action would require guessing its meaning.

### The hourglass between tools and models

With **M** event types and **N** model APIs, the shared representation gives ZERO **M + N**
places to describe them. A new tool describes its result once. A new adapter translates the
same entries into its own request format and translates the stream back.

[Responses](../components/model/apis/responses.py), [Chat Completions](../components/model/apis/chat_completions.py)
and [Google Interactions](../components/model/apis/google_interactions.py) keep calls and
results adjacent where the API requires it, even if a human message intervened in the journal.
Responses and Google Interactions request `store: false`. A model switch reuses the portable
history and carries provider-specific continuation data only where compatible.

### Context and compaction

The complete journal can be much larger than the context sent to the model.
[Room accounting](../components/context/room.py) starts with the smaller of the model window
and `compact_at_tokens`, using the window when that setting is absent.

```text
input room = compaction line − next reply − handoff instructions − handoff output
```

Each output reservation is capped at one eighth of the line and the model’s output limit.
A separate input limit can narrow the room further. The `usage` tool reports the remaining room.

[Compaction](../components/context/compaction.py) keeps calls with their results. At the limit
it keeps recent steps together, aiming for one fifth of the compaction line and always
retaining the latest step.
It clears eligible older outputs in one pass, replacing them with file references. If the
recovered space covers three more steps at the observed pace, that can be enough. Otherwise
a handoff summarizes older work. Active skill instructions survive the change.

The agent can request `compact(mode="clear_outputs")` separately. This pass makes no model
call. Search and replay still have the original history.

## Execution boundaries

The [confinement plan](../confinement.py) combines a filesystem mode with an independent
network setting. `workspace` with network on is the default. Confined modes preserve ordinary
host reads and cover the running instance’s home, runtime and credential storage. The runtime
shares specific inputs such as attachments and admits managed worktrees separately.

A child can inherit or narrow the parent’s authority. A command can narrow it again.
The host implements the plan with [Bubblewrap on Linux](../operating_system/linux/sandbox.py),
[restricted tokens, ACLs and AppContainer on Windows](../operating_system/windows/sandbox.py)
or [Seatbelt on macOS](../operating_system/macos/sandbox.py). If a requested isolation mode
is unavailable, admission fails.

These boundaries limit accidental changes. The [permissions guide](users-guide.md#permissions-and-network)
covers their exact reach, including the separate paths for model traffic and the human terminal.

## Models and credentials

The [catalog](../components/model/catalog.toml) describes endpoints and authentication.
[Provider adapters](../components/model/providers/registry.py) discover models, methods,
limits and rates directly. A server’s answer can depend on the account, so ZERO binds observations
to the connection that produced them. The latest successful inventory and the latest refresh
outcome are separate. A failed refresh can leave a usable picker alongside a failed status check.

[Auto](connections.md#service-routing) fills a missing capability before dispatch. A quota
failure stops the request. [Usage accounting](../components/usage/spend.py) distinguishes a
measured zero from an unknown cost and uses model-independent token weights for budgets.

The [credential store](../custody/store.py) separates a format 3 registry from machine-local
secret slots. A connector can use a credential by reference without putting its value in a
prompt. **Tool output and provider errors pass through verbatim.** If a program prints a
secret or a provider echoes one, it can appear in the conversation and logs.

## Persistence and recovery

Each session has an append-only [JSONL journal](../sessions/log.py). The format 18
[SQLite store](../server/store.py) indexes sessions, questions, receipts and checkout ownership.
[Rebuild](../server/rebuild.py) reconstructs the projection from the journals.

A process can stop after an action took effect but before it recorded the result.
[Replay](../core/replay.py) distinguishes a known result from an interrupted call with
an unknown outcome. The latter needs inspection before repeating an effect. A pending
question already recorded in the journal can be answered after restart.

## Orchestration

The lead runs the same turn loop as any other agent. An [orchestration skill](orchestration.md#orchestration-skills)
supplies a method in Markdown. The runtime supplies the mechanisms.

- **Lifetime and visibility.** [Subagents](../components/subagents/service.py) have their own sessions and retained assignments. Parentage controls lifetime and limits. Contacts and board membership control communication.
- **Isolation.** A builder can use a separate Git worktree. A read-only sibling can inspect the builder’s actual checkout. The lead can compare changes before integration.
- **Coordination.** A [wait](../components/wait/service.py) records the observation and releases the worker. An event or deadline makes it eligible to resume. A lead can wait on a group without allocating a sleeping thread per agent.
- **Results.** A caller can request a schema and read validated data from `reply.data`. Questions and new human messages travel with receipts.

An external lead has the same five operations through [stdio MCP](../apps/mcp/server.py) and
[Python](../client/zero_client.py). The person at the keyboard can participate in the same
session while the caller remains connected.

## Installation and updates

Desktop and the command share a per-user [engine store](../installation/install_folder.py).
Registration and installation verify the payload. Routine selection checks the pinned identity
of a previously verified version. Either installation can keep using the engine after the other
is removed.

An [update transaction](../installation/transaction.py) records the target installation and
home, waits for work to finish, updates the home when needed and switches the selected engine.
The transaction record supports recovery after interruption.

The [repository manifest](../protocol/repository.txt) includes the public guides and images.
The [engine manifest](../protocol/engine.txt) selects the files installed at runtime.
See [Updates](users-guide.md#update-an-installed-copy) for the separate Desktop and engine controls.

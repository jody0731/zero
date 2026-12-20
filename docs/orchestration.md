# Orchestration

[README](../README.md) · [User’s guide](users-guide.md) · [Connections](connections.md) · [System Prompts](system-prompts.md) · **Orchestration** · [Architecture](architecture.md)

In ZERO, the agent you talk to can lead a team. It can divide the work, give different
models independent assignments, compare their evidence and change course as they report
back. You can steer the lead throughout, or open a subagent’s session and speak to it directly.

Another agent can take the lead through [MCP or Python](#bring-your-own-caller).
You and the caller see the work on the same timeline.

## Agents and sessions

An **agent** works toward a goal. Its **session** keeps the conversation, actions and results.
A **subagent** is an agent started by another agent. It gets its own session and can
[choose how to carry out its assignment](architecture.md#let-the-agent-choose-the-means),
including delegating parts of it.

| Relationship | What it determines |
| --- | --- |
| Parent and child | Who can stop the work and what limits the child inherits |
| Contacts | Which peers an agent can reach and whose progress it can inspect |
| Board membership | Who can read and contribute to a shared discussion |
| Workspace or worktree | Which files an agent works on |

Two agents with the same parent can reach independent conclusions. The parent can give
each the same inputs and collect their replies privately before inviting them to a board.
Sharing a board gives access to its posts. Access to a peer’s session is a separate decision.

## Orchestration skills

A lead can delegate directly in any session with subagents enabled. An **orchestration skill**
is a `SKILL.md` that describes a reusable way to lead. It can specify roles, what evidence
each participant should collect and how to resolve a disagreement.

| Built-in skill | How it organizes the work | Result |
| --- | --- | --- |
| [council](../components/skills/builtin/council/SKILL.md) | Independent reviewers apply the same criteria. The lead tests their strongest disagreement. | A decision with supporting evidence and any remaining dissent |
| [investigate](../components/skills/builtin/investigate/SKILL.md) | Agents test competing explanations and post observations to a board. The lead reproduces the decisive result. | A diagnosis with a way to check it |
| [build-review](../components/skills/builtin/build-review/SKILL.md) | A builder works in a separate checkout. A fresh reviewer examines that checkout. The lead verifies the changes. | A reviewed change with its location and test results |

- **Desktop and Web.** Open **Orchestration** in the sidebar or type `/orchestration`.
  Select a skill, read **Instructions**, enter the goal and choose **Start session**.
- **Terminal UI.** Type `/orchestration`, highlight a skill and press **Enter** to supply the task.

For an existing conversation, enter `/council`, `/investigate` or `/build-review` followed by
the task. The skill joins that conversation. Built-in skill bodies take up no space in the
opening prompt. ZERO loads the instructions when you invoke the skill or the agent reads it.

### Customize an orchestration skill

Choose **Edit or fork**. Keeping the name replaces the instructions used for that command
in the selected scope. A new name creates a separate command. Choose **My skills** or
**Project** and select **Save skill**. In the TUI, **E** opens the editor, **F6** switches
the destination and **Ctrl+S** saves.

For any given name, the first matching skill wins.

1. **Project** — `.agents/skills/` in the working folder, then each parent up to the project root.
2. **My skills** — `$ZERO_HOME/skills/`.
3. **Shared skills** — `~/.agents/skills/`.
4. **Built in** — the skills packaged with ZERO.

For a new orchestration skill, match the folder name to `name` and set `metadata.zero` to
`orchestration`. The launcher reads the same file as the slash command. This is a complete
`.agents/skills/release-review/SKILL.md` for a project.

```markdown
---
name: release-review
description: Check a release against its public documentation.
metadata:
  zero: orchestration
---

Assign two independent read-only reviewers. Give one the installation
instructions and the other the list of changes since the last release.

Ask each for discrepancies with a file path and a way to reproduce them.
Check each reported discrepancy yourself. Report confirmed blockers first,
then any checks that still need a particular operating system or account.
```

The command is `/release-review`. The skill describes how to conduct a review.
The session’s [permissions](users-guide.md#permissions-and-network) govern the work.

## Follow the review

**Agents** in the right panel shows the lead, its subagents and their shared boards.
Select an agent to visit its session. Open its information panel for its frame, status
and controls.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="media/zero-agents-dark.png">
  <img src="media/zero-agents-light.png" alt="The lead’s conversation beside two reviewers, their status and a shared board in Agents." width="100%">
</picture>

**Files & Diff** shows the current checkout. **Worktree diff** in Agents shows changes in
a selected agent’s separate checkout. In the TUI, open `/agents` and press **D** for the diff
or **Enter** for the session. Use `/boards` for the discussion.

### Assignments and worktrees

A fresh subagent starts with its assignment and a `frame` that survives compaction.
A fork also carries the chosen portion of a visible session’s history. The lead can
select a model and reasoning effort for each assignment. Each model call can incur a charge.

| Placement | Files the agent works on |
| --- | --- |
| `inherit` | The current workspace. Writers share the same files. |
| `worktree` | A separate Git checkout and branch. Parallel writers can change the same paths independently. |
| `worktree:branch` | A linked checkout with a specified branch name. |
| An authorized absolute path | An existing directory. A read-only reviewer can inspect a sibling’s checkout, including uncommitted edits. |

A completed assignment can leave a branch and a working directory. The lead can inspect
`worktree.path`, `git_state` and the diff before integrating the change. Completion alone
leaves the primary checkout untouched when the builder worked in its own worktree.

### Messages and boards

A **message** reaches a running agent or starts a turn on an idle one. Agents can reply
to senders and contact peers on a shared board. A lead can send a new assignment to a
child or interrupt its current turn.

A **board** holds ordered posts. Each has an author, a sequence number and any mentions.
Use `@all` or a member’s handle to address a post. A post can wake a matching wait while
idle members stay idle. A direct message asks an agent to act.

With one attached board, ZERO can infer the board ID for a read or post. With several,
a read without an ID lists the active boards. A board remains readable by ID after its
activity leaves the active list.

### Waiting and completion

A lead can wait for several agents together. ZERO releases the waiting worker until an
event or deadline. A steer from you or an escalated question can reach the lead during a wait.

| Wait condition | Returns when |
| --- | --- |
| `any_settled` | At least one agent has stopped working or needs an answer. |
| `all_settled` | Every agent has stopped working or needs an answer. |
| `quiet` | Every agent is idle with an empty inbox and no pending question. |
| `any_event` | The observed group makes progress. |

**Settled includes a question.** Each receipt reports the actual state. The lead can read
a result, answer a question or follow up on a failure. The internal `wait` tool can also
watch an inbox or specific board posts.

## Bring your own caller

An external agent can give ZERO an entire assignment, decide which tools and models it can
use, and allow it to start subagents. The caller can delegate to a team of models even if
it only supports one model itself.

`zero connect` [registers ZERO](users-guide.md#connect-a-caller) with a local client.
For a client you configure manually, the stdio command is `zero mcp serve`. MCP and the
[Python client](users-guide.md#python-client) expose the same five operations.

| Operation | Purpose |
| --- | --- |
| `start_agent` | Start a session with a goal, workspace, permissions and optional reply schema. |
| `agents` | List agents, read a receipt and events, stop work or archive a session. |
| `message` | Steer a turn, answer a question or continue a session. |
| `wait` | Observe a group with a single deadline. |
| `board` | Open a board, post a message or read posts in order. |

### Concurrent requests

In Python, `wait_seconds=0` returns a receipt as soon as the assignment is admitted.
Both agents below can work before the caller waits. Run from the project directory with
the [Python client](users-guide.md#python-client) on the import path.

```python
from zero.client import ZeroClient

client = ZeroClient()
tasks = [
    "Identify public commands documented in the README.",
    "Identify public commands registered by the CLI.",
]
started = [
    client.start_agent(task, mode="readOnly", subagents=False, wait_seconds=0)
    for task in tasks
]
ids = [receipt["agent_id"] for receipt in started]
group = client.wait(ids, until="all_settled", wait_seconds=50)
for receipt in group["receipts"]:
    print(receipt["agent_id"], receipt["state"], receipt["from_user"])
    print(receipt["ask"], receipt["reply"])
if group["timed_out"]:
    print("The observation ended. Agents may still be working.")
```

Keep the caller connected and retain the agent IDs. A follow-up can include `expected_seq`
to protect a decision made against an earlier view of the conversation. Check `from_user`
on every receipt for intervening human input. See [Agents and receipts](users-guide.md#agents-and-receipts)
for answer routing, structured replies and cleanup.

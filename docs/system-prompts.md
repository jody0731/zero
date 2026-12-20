# System Prompts

[README](../README.md) · [User’s guide](users-guide.md) · [Connections](connections.md) · **System Prompts** · [Orchestration](orchestration.md) · [Architecture](architecture.md)

**System Prompts** gives you the source of the instructions ZERO sends to a model.
You can change a single tool description, the opening that defines the agent, or the
way it interprets your rules. You can also inspect the result for a particular model and
workspace before sending a message.

Open **Settings → System Prompts** or type `/system-prompts` in Desktop, Web or the terminal UI.

## Scope

An instruction can belong to a person, a project, a particular task or the agent itself.
Where you save it determines which sessions use it.

| What you want to change | Where to put it |
| --- | --- |
| The goal, a correction or an exception for this conversation | A message in the session |
| Your agent’s voice, language and style | `$ZERO_HOME/SOUL.md` |
| Your conventions across projects | `$ZERO_HOME/ZERO.md` |
| Commands and decisions specific to a project or folder | `ZERO.md` in that directory |
| A procedure you invoke by name, including an [orchestration skill](orchestration.md#orchestration-skills) | `SKILL.md` |
| The instructions that ship with ZERO | A named block in **System**, **Tools** or **Notices** |

`ZERO_HOME` defaults to `~/.zero`. In a Git checkout, ZERO reads project instructions
from the root down to the session’s working folder. Outside Git, the workspace itself is
the root. **SOUL.md & ZERO.md** shows the path of each file it edits. **Project ZERO.md**
targets the project root.

## Prompt blocks

Each block has an ID of the form `owner.name`. You can search by ID or name.
Edits to a block apply across this ZERO home wherever that block is used.

| Section | Block | What it controls |
| --- | --- | --- |
| System | `prompt.identity` | The opening line, including the model name and available interaction style |
| System | `prompt.instruction_topology` | How ZERO weighs your current request, standing rules and skills |
| Tools | `files.read_file` | How the model understands the file reader and its arguments |
| Notices | `jobs.running` | The update the model receives about a running job |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="media/zero-system-prompts-dark.png">
  <img src="media/zero-system-prompts-light.png" alt="The identity block with its model and interaction placeholders, changes from the default and reset controls." width="100%">
</picture>

### Editing and validation

1. Select a block. **Shipped text** shows the original. **Customized** marks a saved override.
2. Edit the Markdown. Click a placeholder such as `{model}` to insert it at the cursor. ZERO supplies its value when it assembles the prompt.
3. Review **Changes from default**. The editor checks the placeholders and, for tools, whether the arguments still match the implementation.
4. Choose **Save**. New turns use the edit. A turn already in progress and its parallel tools finish with the instructions they started with.

A replacement can use any subset of the block’s declared placeholders. For example,
`prompt.identity` accepts `{model}` and `{interaction}`. A misspelling such as `{modle}`
shows a validation error. Descriptions can change how the model uses a tool. The tool’s
implementation and the session’s [permissions](users-guide.md#permissions-and-network)
still determine what it can do.

### Live Preview

**Live Preview** assembles the saved opening for the selected session or model. The header
shows the model and workspace. **System** shows the assembled instructions, including
the project context. **Tools** shows the active definitions in the format the provider expects.

The preview runs locally without a model request. Its token counts are estimates at four
UTF-8 bytes per token. The preview can contain private instructions and paths. Runtime
notices appear in the conversation when their events occur.

## Working on instructions with ZERO

Under the [default instruction policy](../components/prompt/prompts.md), your current
request directs the work. Personal and project instructions carry across tasks. Skills
supply guidance for the assignment at hand. You can write a firm requirement, a preference
or a narrow exception in your own words.

When two rules disagree, ZERO can identify both sources, show the decision they affect
and propose a change. The policy governing that judgment is itself an editable block.
When ZERO writes a memory entry or a skill, it marks its contribution with
`(zero, YYYY-MM-DD)` so you can trace the instruction later.

The `system_prompts` tool can list blocks, read their effective text and propose a change
or reset. In an interactive writable session, you approve the exact diff, even in `full` mode.
If the underlying text changes, the earlier approval no longer applies. A subagent or an
external caller cannot approve that change on your behalf.

## Terminal controls

In `zero tui`, open `/system-prompts`.

| Key | Action |
| --- | --- |
| **←** / **→** | Switch sections |
| **/** | Find a block |
| **Enter** | Edit the selection |
| **D** / **B** | Show the diff or the shipped text |
| **F6** | Compare the draft while editing |
| **Ctrl+S** | Save |
| **P** | Preview the assembled opening |
| **R** / **Shift+R** | Reset the selection or its owner |

### Command line

```sh
zero system-prompt list
zero system-prompt show prompt.identity
zero system-prompt show instructions.project --workspace .
zero system-prompt render --workspace .
```

A shell edit replaces the entire block. Save the output of `show` to a UTF-8 file and
edit it before running `set`. The same command accepts `--text` or standard input.

```sh
zero system-prompt set prompt.identity --file identity.md
zero system-prompt diff prompt.identity
zero system-prompt render --session ID --json
```

The three file IDs are `instructions.soul`, `instructions.user` and `instructions.project`.
For a scripted edit, read `item.revision` from `show --json` and pass it to `set --revision`
or `reset --revision`. A stale revision prevents an intervening edit from being overwritten.

## Defaults, updates and recovery

ZERO stores customized blocks in `$ZERO_HOME/system_prompts/<owner>.md`. Untouched blocks
follow the installed version. When an update changes a default you customized, the editor
flags the change. Compare your version with **Shipped text** and keep, revise or reset it.

| Action | Effect |
| --- | --- |
| **Reset to default** or `zero system-prompt reset prompt.identity` | Remove just the identity override and use the current shipped block. |
| **Reset prompt…** or `zero system-prompt reset prompt` | Remove every override owned by `prompt`. Other owners keep their edits. |
| Reset `SOUL.md` or user `ZERO.md` | Replace that file with its shipped contents. |
| Reset project `ZERO.md` | Delete the project instruction file. Save any text you want to keep first. |

If a block edited on disk fails validation, ZERO uses its shipped default and reports the
problem in System Prompts, `zero system-prompt list` and `zero doctor`. Fix or reset the
affected block, then check Live Preview.

[How ZERO assembles a turn](architecture.md#instructions-and-tools) · [Design principles](architecture.md#design-principles)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/zero-logo-dark.svg">
    <img src="docs/media/zero-logo-light.svg" width="210" height="77" alt="Z.E.R.O.">
  </picture>
</p>

<p align="center"><strong>A local AI agent for you and your agents.</strong></p>

<p align="center">
  <a href="#design-principles">Design principles</a> ·
  <a href="#installation">Installation</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#documentation">Documentation</a>
</p>

## Overview

**As capable as the model you give it.** We build ZERO to let the model solve problems in ways we never anticipated. You set the permissions. Within them, the model has full use of its tools, from writing and running software to directing other agents and reconfiguring ZERO itself.

**Build your own agent.** [System Prompts](docs/system-prompts.md) lets you rewrite every prompt block we ship, from ZERO’s identity and how it weighs conflicting rules to individual tool descriptions and runtime notices. The engine validates your edits and lets you preview the assembled prompt and tools for your chosen model. Changes take effect on the next turn.

**A subagent that can lead its own team.** Through [MCP or Python](docs/orchestration.md#bring-your-own-caller), your agent can orchestrate ZERO as it would one of its own subagents. ZERO can split the work across several models even if the caller supports only one. You can join the same session at any time.

## Design principles

- **Trust the model with the facts.** ZERO’s default prompts describe the environment, what each tool does and which limits apply. The runtime enforces those limits even if you rewrite every prompt.
- **Let the agent choose the means.** Background jobs, parallel checkouts and subagents are tools the model can use at any step. It can decide halfway through a task that a second opinion would help.
- **Make mistakes cheap.** A sandbox limits where a command can write. A Git worktree makes an experiment easy to discard. An interactive session can ask for permission before crossing the workspace boundary.
- **The conversation belongs to the harness.** The same words carry different authority in your message and in a file ZERO reads. ZERO records that distinction in a local journal and preserves it when you switch models.

[Architecture and source guide](docs/architecture.md#design-principles)

## Installation

Each [release](https://github.com/jody0731/zero/releases/latest) includes a desktop app and a standalone command. Both bundle Python and share the same local engine. ZERO itself requires no GPU.

| Platform | Desktop app | Command line |
| --- | --- | --- |
| Linux x86_64 | `.AppImage` or `.deb` | `sh install.sh` |
| macOS Apple Silicon | `.dmg` | `sh install.sh` |
| Windows x86_64 | Per-user `.exe` | `.\install.ps1` in PowerShell |

Desktop can also install the `zero` command from **Settings → About ZERO**.

Linux requires Bubblewrap. The [macOS and Windows apps](docs/users-guide.md#desktop) are unsigned in v0.8.0.

## Quickstart

On first launch, [choose a model](docs/users-guide.md#connect-your-first-model) in **Welcome**. Hosted providers may charge for requests.

With the [default permissions](docs/users-guide.md#permissions-and-network), ZERO can write in the project, read outside it and use the network. File contents can reach the model.

### Desktop and web

1. Open a folder in Desktop with **Ctrl+O** (**⌘O** on Mac). If you use the command line, run `zero app .` or `zero web` from the project folder.
2. Describe the task. Attach a document, paste an error or ask ZERO to investigate a failing test.
3. Follow commands in **Activity**, open **Agents** to see delegated work and review changes in **Files & Diff**. Send another message to steer the task while it runs.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/zero-desktop-dark.png">
  <img src="docs/media/zero-web-light.png" alt="ZERO shows a conversation, test results and a Git diff side by side." width="100%">
</picture>

### Terminal and CLI

Run `zero tui` from your project folder. Press **Ctrl+O** to reopen a session, type `/agents` to check on a team or use `/help` to browse commands.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/zero-tui-dark.svg">
  <img src="docs/media/zero-tui-light.svg" alt="ZERO in the terminal with pinned sessions, test results and keyboard shortcuts." width="100%">
</picture>

For a single answer, use `zero -p`. Add `--json` for scripts. Here the agent can inspect files, but its commands run offline and cannot change the project.

```sh
zero -p "How do I run the tests?" --mode readOnly --network off
```

## Documentation

| I want to… | Start here |
| --- | --- |
| Connect a second computer or curate the model picker | [Connections](docs/connections.md) |
| Tune an instruction and compare it with the default | [System Prompts](docs/system-prompts.md) |
| Get independent reviews or connect an MCP client | [Orchestration](docs/orchestration.md) |
| Find shortcuts, inspect permissions or update ZERO | [User’s guide](docs/users-guide.md) |
| See what shipped | [Release notes](CHANGELOG.md) · [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md) |

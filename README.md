# Z.E.R.O. v0.8.0

**An AI agent that works in a folder on your computer.** Give ZERO a task,
choose a local or hosted model, and decide what it can change. Start in a
terminal, review the diff on your desktop and answer a question in your
browser. All three open the same session.

[Connections](#hardware-footprint-and-connections) · [Install](#install) ·
[First session](#your-first-session) · [User’s guide](docs/users-guide.md) ·
[Release notes](CHANGELOG.md) · [MIT license](LICENSE)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/zero-desktop-dark.png">
  <img src="docs/media/zero-web-light.png" alt="ZERO fixes a midnight ferry calculation and checks the wait across midnight, at departure and during the day." width="100%">
</picture>

*The midnight ferry leaves at 00:10. At 23:55, the wait should be 15 minutes.*
See the [two agents checking the boundary](docs/media/zero-desktop-dark.png)
or [the patch ready to stage](docs/media/zero-web-light.png).

## Hardware footprint and connections

**No GPU required.** ZERO runs your shell, Git, file operations and terminal
natively on your computer. A model server handles inference. Choose a hosted
account, use a server on another machine or run one locally. Only the last
option needs local resources for the model itself. ZERO bundles no inference
engine, model weights or CUDA drivers.

ZERO uses first-party APIs to discover models, limits, capabilities and
prices as providers report them. It ships no static model or price tables.
Here’s what each connection can supply when your account and model support it.

| Connection | Reasoning | Web search | STT | TTS | Image | Video |
| --- | --- | --- | --- | --- | --- | --- |
| Google Gemini API | Yes | Yes | Yes | Yes | Yes | Yes |
| OpenAI API | Yes | Yes | Yes | Yes | Yes | — |
| DeepSeek API | Yes | Yes | Yes | Yes | — | — |
| ChatGPT Sign-In (SIWC) | Yes | — | — | — | — | — |
| Local · Ollama, LM Studio, llama-server | Yes | — | Listed | Listed | Listed | — |
| Remote server · SSH or LAN | Yes | — | Listed | Listed | Listed | — |

**STT** transcribes speech. **TTS** reads text aloud. **Image** and **Video**
mean generation. **Listed** means the server advertises a compatible endpoint.
A dash means Auto needs another source for that task.

Open **Settings → Status** or run `zero status` to see the selected service
for each task. In this example Ollama answers locally, OpenAI handles
voice and images, and Gemini generates video. Check the source before
sending private material. [Choose a source or turn a service off](docs/users-guide.md#how-auto-chooses-a-service).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/zero-status-dark.png">
  <img src="docs/media/zero-status-light.png" alt="Status shows the local reasoning model, sandbox and shell, and the selected service for each extension." width="100%">
</picture>

## Install

Choose a download from the [release assets](https://github.com/jody0731/zero/releases/latest).
Desktop bundles the engine. The command includes the terminal app, browser
workbench and MCP server. Both ship with Python.

| Platform | Desktop app | Command line · TUI · Web · MCP |
| --- | --- | --- |
| Linux x86_64 | Make the `.AppImage` executable and open it, or install the `.deb` | `sh install.sh` |
| macOS Apple Silicon | Open the `.dmg` and drag **ZERO** into Applications | `sh install.sh` |
| Windows x86_64 | Run the per-user NSIS `.exe`, choose a folder and confirm installation | Run `.\install.ps1` in PowerShell |

Use the **release** copy of `install.sh` or `install.ps1`. It contains the key
for verifying the download. Linux needs Bubblewrap. See the
[platform instructions](docs/users-guide.md#install-zero) for prerequisites and paths.

The first Desktop builds are unsigned. Verify the download before proceeding.

- **macOS Gatekeeper** — For a trusted copy in Applications, prefer **Open Anyway** in Privacy & Security. `xattr -cr /Applications/ZERO.app` clears all extended attributes on that app, including quarantine.
- **Windows SmartScreen** — For a verified installer, choose **More info → Run anyway** if your device policy allows it.

Want both? In Desktop, choose **Settings → About ZERO → Install zero command in PATH**
and open a new terminal. Both use one per-user engine store. Each connects to
a compatible running server or starts the newest compatible verified engine.

## Your first session

1. Open Desktop or run `zero web` or `zero tui`. **Welcome to ZERO** picks up
   local servers automatically on their standard ports. You can also sign
   in, paste an API key or [connect over SSH or LAN](docs/users-guide.md#local-and-remote-servers).
   Choose a model and test it. A hosted service may charge for the request.
2. Open your project. In Desktop, use **Ctrl/⌘+O** or `zero app <dir>`.
   **Ctrl/⌘+Shift+Space** brings the window back from anywhere.
3. Ask a question you can check. Try *“Where does this project validate input?
   Show me a test that would catch a regression.”* Open **Activity** to follow
   the commands. Review individual changes in **Files & Diff**.

From your project folder, pick the interface that fits the task.

```sh
zero app .
zero web
zero tui
zero -p "Which tests cover input validation?" --mode readOnly --network off
```

- **Desktop and Web** have a host terminal under **Tasks**. It opens in the
  session checkout with your own permissions. Zoom with **Ctrl/⌘ +** and
  **Ctrl/⌘ −**, or set **Scale** from 70% to 200% in **Settings → General**.
- **Pin** a session or subagent for quick access above your projects. Drag
  shortcuts into any order while keeping each conversation in its original
  branch. **Alt+↓** jumps to a waiting session.
  [See how ordering works](docs/users-guide.md#find-your-work).
- Turn on **Auto-speak** in **Overview → Session** to hear new answers in
  sections. You can [interrupt playback](docs/users-guide.md#hear-a-reply)
  with **Stop**, the microphone or your next message.
- **Terminal** users can open `/model`, press **Tab** for sessions or use
  `/agents` to follow delegated work. Try `zero completions bash` or see
  [shell completions](docs/users-guide.md#shell-completions) for Zsh, Fish and PowerShell.
- **CLI** users can run `zero` to reopen the latest session in the browser,
  `zero new` for a fresh one or `zero -r` for the session list. With `zero -p`,
  add `--json` for a result or `--events` for a stream.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/zero-tui-dark.svg">
  <img src="docs/media/zero-tui-light.svg" alt="The terminal app shows the three passing ferry checks, recent sessions and keyboard shortcuts." width="100%">
</picture>

Keep the picker short with [Manage models](docs/users-guide.md#choose-which-models-appear)
under **Settings → Connections → Models**. Your choices for each server follow
you across Desktop, Web and TUI. Search the full list for a one-off choice.

## Three gears for agent work

| Gear | When to use it | Try it |
| --- | --- | --- |
| Solo | One agent can investigate and explain the result. | `zero -p "Trace a request from the router to storage."` |
| Armory | You want the same review, comparison or batch process each time. | Open **Orchestration** or inspect one of the [six Python scripts](docs/users-guide.md#workschemes) with `zero workscheme read council --scope builtin`. |
| Custom | The next step depends on what earlier agents discover. | Ask ZERO to build a workflow or [run Python inline](docs/users-guide.md#write-a-script). `zero workscheme api` shows the available calls. |

A Python orchestration can divide work among agents, share results on a
board and wait for your input. The script uses no model turns of its own.
Agents it starts use their configured models.

**Calling from another app?** Run `zero connect` for guided registration,
or configure `zero mcp serve` as a local stdio server. The
[nine MCP tools](docs/users-guide.md#connect-a-caller) let callers start, steer,
wait for, read, list and stop agents, share a board and manage or run workflows.
Use `workschemes(action="api")` for the Python API and `run_workscheme` for a saved
name or inline source. You can join the resulting session in ZERO.

## Choose access and keep ZERO current

[Filesystem mode and network](docs/users-guide.md#permissions-and-network) are
separate. `readOnly` and `workspace` can read ordinary host files while hiding this
instance’s private control files. Start with `workspace` and network access on
by default. Every project file is writable, including `.git` and `ZERO.md`.
Links to files outside the folder still respect the boundary. You decide whether to allow crossings. Unattended
agents refuse them unless you explicitly route their requests. `full`
applies **no filesystem covers**. Your OS permissions and explicit write
limits still apply. `--network off` isolates agent commands and disables web
tools on supported hosts. Model requests still go to your selected service.
Use `--network on` for connected work.

- Run `zero doctor` or open **Settings → System Health**. **Copy Diagnostics**
  shares only selected check results, without credentials, paths or log text.
- Check engine and Desktop versions with `zero update --check`. Run `zero update` or
  choose **Settings → Updates → Update & Restart** for the shared engine.
  Desktop offers its own [shell update](docs/users-guide.md#update-an-installed-copy).
- `zero uninstall` removes the command. You can remove Desktop separately.
  Each leaves the other installation and your sessions in `~/.zero` intact.

[Python client](docs/users-guide.md#python-client) · [Connection templates](components/model/catalog.toml) ·
[Protocol schema](protocol/schema.json) · [Third-party notices](THIRD_PARTY_NOTICES.md)

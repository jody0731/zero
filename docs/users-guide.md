# Z.E.R.O. user’s guide

[README](../README.md) · **User’s guide** · [Connections](connections.md) · [System Prompts](system-prompts.md) · [Orchestration](orchestration.md) · [Architecture](architecture.md)

ZERO runs on the computer that holds your work. Desktop, the browser, the terminal and
other agents share the same projects and conversations. You can start in one client and
continue in another.

| Area | In this guide |
| --- | --- |
| **Setup** | [Installation](#install-zero) · [First model](#connect-your-first-model) · [Status](#check-status) |
| **Daily use** | [Sessions](#sessions-and-projects) · [Desktop and Web](#desktop-and-browser) · [Terminal UI](#terminal-navigation) · [CLI](#command-reference) |
| **Control** | [Permissions](#permissions-and-network) · [Instructions](#instructions-and-skills) · [Models and cost](#model-discovery-and-cost) |
| **Other agents** | [Orchestration](#orchestration) · [MCP](#connect-a-caller) · [Python](#python-client) · [Receipts](#agents-and-receipts) |
| **Maintenance** | [System Health](#system-health) · [Storage](#storage-and-recovery) · [Updates](#update-an-installed-copy) · [Removal](#remove-an-installation) |

## Install ZERO

[Release downloads](https://github.com/jody0731/zero/releases/latest) include **Desktop**
and the **command line**. Desktop adds a native window, tray icon and global shortcuts.
The command includes Web, the terminal UI, scripting and MCP. Both packages contain the
runtime. Either can be installed first.

### Desktop

| System | Package | Installation |
| --- | --- | --- |
| Windows x86_64 | `.exe` | Run the per-user installer, choose a destination and select **Install**. The **Launch Z.E.R.O.** checkbox on **Finish** opens the app. |
| macOS Apple Silicon | `.dmg` | Mount the image, drag ZERO to Applications and open the installed copy. |
| Linux x86_64 | `.AppImage` or `.deb` | Make the AppImage executable and keep it in a writable folder, or install the Debian package with the system package manager. |

Windows setup prepares the shared engine before **Finish**. On first launch,
**Preparing ZERO** shows any remaining steps. Expand a row for details and elapsed time.

**Settings → About ZERO → Install zero command in PATH** adds the command to an existing
Desktop installation. The File menu offers the same action. Open a new terminal to pick up
the change.

#### Publisher notices

The initial Windows and macOS packages are unsigned at the operating system level.
The signed release manifest and individual `.sha256` files cover the downloads separately.

- **Windows.** For an [unrecognized app warning](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/publish-first-app#step-6-handle-smartscreen-for-new-apps), SmartScreen may offer **More info → Run anyway**. Use that option only for a trusted copy.
- **macOS.** For an unidentified developer, macOS offers [Privacy & Security → Open Anyway](https://support.apple.com/en-us/102445) after the first launch attempt. A damage or malware warning warrants stopping and checking the download.

### Command line

Use the installer from the release assets. It contains the publisher key and checks the
manifest, target and archive digest. The scripts in the source tree are packaging templates.

**Linux and macOS** use `curl` or `wget`, `tar`, `gzip`, OpenSSL and `sha256sum` or `shasum`.
From the download folder, run

```sh
sh install.sh
```

**Windows** uses PowerShell 5.1 or newer and `tar.exe`.

```powershell
.\install.ps1
```

Open a new terminal. For a specific release on a fresh installation, the commands are
`sh install.sh --version 0.8.0` and `.\install.ps1 -Version 0.8.0`. Registering the command
against an existing engine store preserves the selected engine. Use `zero update` to advance it.

| System | Command folder | Shared engine store |
| --- | --- | --- |
| Windows | `%LOCALAPPDATA%\Zero\bin` | `%LOCALAPPDATA%\Zero` |
| macOS | `~/.local/bin` | `~/Library/Application Support/zero` |
| Linux | `~/.local/bin` | `$XDG_DATA_HOME/zero` or `~/.local/share/zero` |

Clients attach to a compatible running server. On a cold start, ZERO chooses the newest
verified engine compatible with the client and home. If a running server is incompatible,
finish its work and use `zero server stop` before reopening. **About ZERO** shows the
engine version, installation, home and license notices.

### Host requirements

**No GPU required** for ZERO itself. Local inference uses the memory and compute resources
of the model server. ZERO ships without model weights, inference engines or GPU drivers.

Run `zero doctor` from the project folder to see which isolation modes this host supports.

- **Linux** uses Bubblewrap (`bwrap`), unprivileged user namespaces and `libseccomp.so.2`. If diagnostics mention AppArmor, check the profile for the installed Bubblewrap binary.
- **macOS** uses Seatbelt (`sandbox-exec`). Live desktop capture and input use the Screen Recording and Accessibility permissions of the requesting app.
- **Windows** checks workspace permissions and network isolation separately. A folder owned by your account is a useful starting point for a new project.

### Shell completions

`zero completions` prints a script for the named shell. These commands load it for the current
terminal. The same line can go in your shell profile.

| Shell | Command |
| --- | --- |
| Bash | `source <(zero completions bash)` |
| Zsh, after `compinit` | `source <(zero completions zsh)` |
| Fish | `zero completions fish \| source` |
| PowerShell | `Invoke-Expression (zero completions powershell \| Out-String)` |

## Connect your first model

Open Desktop, `zero web` or `zero tui`. **Welcome to ZERO** shows the setup needed for
this home.

1. Select a detected local server, sign in with ChatGPT, paste an API key or choose **Remote server · SSH or LAN**.
2. Choose a model or enter its ID. If ZERO requests a context window, enter the number of tokens allocated by the server.
3. Choose **Test and start**, **Test and connect** for a remote server, or the test action in the TUI. The test sends a short request that can incur a charge. Success sets your first default.

If accounts are already connected, Welcome can set a missing default or help repair one.
For a temporarily unreachable server or locked credential store, restore access and retry.
**Settings → Connections → Models** manages the saved account and endpoint.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="media/zero-connections-dark.png">
  <img src="media/zero-connections-light.png" alt="Connections shows detected local models, saved accounts and an SSH server." width="100%">
</picture>

### Local and remote servers

ZERO detects ready servers on this computer at Ollama `11434`, LM Studio `1234` and
llama-server `8080`. Start the server and load a chat model. A ready local model appears
in the picker automatically.

For another computer, keep ZERO with the project and connect it to the model server.
In **Connections → Models → Remote server**, enter an SSH alias or private URL,
choose **Find models**, select a model and choose **Test and connect**.
[Connections](connections.md#ssh-or-lan) covers port selection, private networks,
Tailscale and custom endpoints.

### Choose which models appear

The **Model** picker shows a shortlist, your current selection and the default.
Type to search or choose **Show all**. A one-time choice leaves the shortlist intact.

| Change | Where | Applies to |
| --- | --- | --- |
| Pick a different model or reasoning effort | **Overview → Session** | The active conversation |
| Choose a default | **Manage models → Set default**, then **General → Defaults → Apply changes** | New sessions |
| Add or hide models | **Connections → Models → Manage models** | Everyday pickers in Desktop, Web and the TUI |
| Restore the automatic shortlist | **Use suggestions** | The selected server |

Shortlist edits save immediately under `[model_picker]` in `config.toml`. A saved model ID
can reappear when the server lists it again. `zero model list` shows the full inventory.
A caller can also specify an ID through `--model`, `/model NAME` or the MCP `model` argument.

## Check Status

**Settings → Status** and `zero status` report the active configuration. **Core** covers
reasoning, sandbox and shell. **Extensions** covers search, voice, media, browser, desktop,
MCP servers and connected callers. Select a row’s arrow to open its settings.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="media/zero-status-dark.png">
  <img src="media/zero-status-light.png" alt="Status shows the reasoning model and shell, with the selected source for each optional capability." width="100%">
</picture>

| Indicator | Meaning |
| --- | --- |
| **Live** | A source is available according to the last observation. |
| **Off** | The capability is disabled or has no available source. |
| **Fault** | A check failed. Open the row for details. |

Opening Status uses cached observations and leaves idle MCP servers asleep. **Verify**
refreshes the checks without sending a model prompt. In the TUI, use `/settings`, **S**,
then **V** to verify or **Enter** to follow a row.

```sh
zero status
zero status --session ID
zero status --verify --json
zero status --open reasoning
```

For host diagnostics, see [System Health](#system-health).

## Sessions and projects

A **project** names a folder and groups its sessions. A **session** holds the conversation,
tool calls, decisions and replies. An **agent** does the work. Opening a session in another
client gives you access to the same agent and timeline.

### Open a folder

Run these commands from the project directory. `zero` and `zero web` return to the latest
matching session or open a draft. From the default workspace, the latest session can belong
to a different folder.

| Destination | Command |
| --- | --- |
| Desktop in this folder | `zero app .` |
| Browser | `zero` or `zero web` |
| Terminal UI | `zero tui` |
| New conversation | `zero new` or `zero web new` |
| Session list | `zero -r` |
| Specific session | `zero web --session ID` |

`zero app DIR` also works when Desktop is already running. Use `zero app new --cd DIR`
for a fresh draft or `zero app ./new` for a directory named `new`.

### Organize the sidebar

- **Projects.** Use **+** beside a project for a new conversation in its folder. **…** opens rename and move controls. **Enter** saves a name and **Esc** cancels.
- **Pinned.** Pin any session, including a nested subagent, to add a shortcut above the projects. **Show in sidebar** reveals the original. Unpinning leaves the original in place.
- **Order.** Drag projects among projects, sessions within their project or **Unassigned**, and children among siblings. Pinned shortcuts have their own order. New sessions start at the top of their group. Use **Move to project** to change groups.
- **Search.** **Find sessions** includes folded projects and agent trees. Each match appears once. **Archived** opens past conversations.

Green marks running work. Amber covers queued, waiting and stopping states. Red marks a
failure and blue marks unread activity. Settled sessions are neutral. A question leaves
the row in place. **Alt+↓** jumps to the oldest question in another session, then to unread
replies once no other questions remain.

### Messages and decisions

**Send** steers a running turn. To hold a follow-up until the turn ends, enable
**Settings → General → Defaults → Queue messages during a turn**. When ZERO asks a
question, answer on the card. A message sent from the composer queues separately.

A **via** label identifies another agent or caller. **Activity** shows the reasoning the
model shared, tool calls and permission decisions. **Recovered** shows an earlier request
failure when a retry succeeded.

| Action | Effect |
| --- | --- |
| Fork | Start another session with a copy of the history through the selected point. |
| Rewind | Return to an earlier point in the current conversation. Files already changed on disk stay changed. |
| Compact | Make room for more work. Keep recent context, active skills and references to earlier results. |

The [session commands](#command-reference) expose the same history for scripts.

## Desktop and browser

The Workbench has a session list on the left, a conversation in the middle and panels on
the right. Desktop and Web share the same sessions. Each browser origin and the desktop app
remember their own scale, panel layout and fold choices.

### Conversation and panels

**Ctrl+F** or the magnifier searches the current session, including earlier pages, tool
previews and command output. **Enter** and **Shift+Enter** step through matches. **Esc**
restores the folds that search opened. A focused file editor or terminal keeps its own keys.

| Panel | Controls |
| --- | --- |
| **Overview** | Goal, checkout, changes, delivered files and session settings. Choose the model, reasoning effort, mode and Auto-speak. |
| **Agents** | Assignments, sessions and shared boards. Open a name for its conversation or the information button for its frame, status and controls. |
| **Tasks** | Expand a job to read its output, inspect elapsed time or stop it. **Open terminal** starts a shell in the active checkout. |
| **Files & Diff** | Browse, edit and compare files. Stage or unstage Git hunks. **Artifacts** lists files delivered in the conversation. If a file changed on disk, copy your draft before reloading. |
| **Desktop** | Follow an active browser or desktop. When sign-in pauses the preview, choose **Go to private window**, sign in there and select **Done signing in**. |

A red dot means new activity arrived while that panel was out of view. Opening the panel
clears it. When you enter a session, earlier activity starts as seen. The live desktop
control indicator is separate.

Drag the divider or focus it and use the arrow keys. Double-click to restore its width.
**Ctrl+Shift+Enter** expands the panel to the window. **Esc** restores it when the terminal
doesn’t have focus.

### Attachments and dictation

The paperclip attaches a copy of a file. Dropping a local file in Desktop inserts its path.
Dropping it in the browser uploads it. A remote model can receive file contents and tool output.

The microphone starts dictation at the cursor. You can type while the transcript comes in.
Press the microphone again to stop and edit. **Send** during dictation waits for confirmation
of the final audio. If confirmation fails, the text stays in the composer for review.

### Speech

**Listen** plays one answer. **Overview → Session → Auto-speak** reads new replies as they
arrive. The switch is also available on new drafts and under **General → Current session →
Services & media**, where you choose the speech service. Hosted speech sends text to the
provider and can incur a charge.

ZERO speaks the first sentence, then longer sections, skipping code blocks and Markdown
tables. **Stop** cancels synthesis or playback. Starting dictation, sending a message,
changing sessions or switching Auto-speak off cancels the remaining sections. A request
already with the provider may finish and be cached. Reopening a session leaves old replies silent.

### Host terminal

**Tasks → Open terminal** runs a local shell under your account, using a PTY on Linux and
macOS or ConPTY on Windows. **The shell has your own file and network access**, including
when the agent is read-only or offline. Its output stays outside the conversation unless
you share it.

The shell stays open across panel changes and holds the checkout while it runs. Use `exit`
or **Close terminal** to release it. Finish interactive work before closing or reloading
the page. Session history cannot recreate a live shell.

### Appearance and shortcuts

**Settings → General** controls the theme, logo and scale. Choose **Light**, **Dark** or
**System**. Logo animation defaults to **On**. **System** follows reduced motion and
**Off** holds the mark still. The tray icon animates during active work when animation
is enabled. The shortcut and taskbar icons are static.

Use **⌘** in place of **Ctrl** and **Option** in place of **Alt** on macOS.

| Shortcut | Action |
| --- | --- |
| **Ctrl +** / **Ctrl −** | Scale the Workbench from 70% to 200%. |
| **Ctrl 0** | Reset scale. Clicking the percentage does the same. |
| **Ctrl+O** | Desktop opens **File → Open Project Folder…**. |
| **Ctrl+Shift+Space** | Bring Desktop to the foreground. |
| **Ctrl+Alt+Shift+Space** | Bring clipboard text into an unsent draft. The tray menu offers the same action. |

Desktop remembers window size and position for this home. Closing the window hides it in the
tray. **Quit ZERO** closes its terminals. Active turns and jobs can continue in the server.
The server exits when idle and wakes on demand. You can keep typing during **Waking ZERO…**.

## Terminal navigation

`zero tui` opens the terminal UI. Type `/` to browse commands, **Tab** to complete a
selected command or `/help` to see the active bindings. **←** and **→** switch help pages.

| In a conversation | Action |
| --- | --- |
| **Enter** / **Shift+Enter** | Send or steer / insert a line break |
| **Ctrl+J** or **Alt+Enter** | Queue a follow-up for after the answer |
| **Shift+Tab** | Cycle the filesystem mode |
| **Tab** or **Ctrl+O** | Switch between the composer and Sessions |
| **Alt+↓** / **Alt+↑** | Next session needing attention / previous session |
| **Ctrl+B** | Toggle the rail on a wide terminal or open Sessions on a narrow one |
| **Ctrl+F** | Search this session. **Enter** and **Shift+Enter** move through matches. **Esc** returns to the draft. |
| **PgUp** / **PgDn** | Scroll history or a long approval while the choices stay in view |
| **Ctrl+C** | Copy selected text. With no selection, stop active speech, interrupt the turn or clear the input according to state. |
| **Ctrl+D** | Leave the terminal UI |

At 118 columns and 24 lines or more, the rail shows pinned shortcuts, the current
session and recent work. Drafts and pending attachments stay with their sessions
while this window is open.

### Sessions and activity

- **Sessions.** **Alt+P** pins or unpins. **Alt+L** moves between a pinned shortcut and its original. **Ctrl+↑** and **Ctrl+↓** reorder the selection within its group.
- **Activity.** `/agents`, `/boards` and `/jobs` open the three views. Switch with **1**, **2** and **3**. Select with the arrows, use **Tab** to scroll details and **Esc** to return.
- **Agents.** **Enter** opens a session. **D** shows its worktree diff.
- **Boards.** `[` reads older posts, `]` returns to the latest and **P** starts a post.
- **Tasks.** **X** requests confirmation before stopping a job.

### Settings and commands

`/settings` opens **Session**, **Defaults**, **Terminal** and **More**. Use **←** and
**→** to move between sections. **Terminal** holds theme and mouse preferences.
**More** includes connections, key bindings and advanced settings.

| Command | Controls |
| --- | --- |
| `/model` | Choose a model. Type to search and use **Tab** to change lists. |
| `/mode`, `/network`, `/cd` | Change access or working folder for the next turn. |
| `/accounts` | Manage accounts and MCP secrets. Also available with **A** in Connections. |
| `/system-prompts` | Edit standing instructions and preview the prompt. |
| `/orchestration` | Browse, edit or launch orchestration skills. |
| `/update` | Inspect installed versions and check for updates. |

In **More → Connections → Manage models**, **Tab** changes filters, **Enter** toggles a
model and **Ctrl+R** restores suggestions.

## Permissions and network

The default is **`workspace` with networking on**. File access and network access are
independent settings. Choose them under **General → Current session**, in the terminal UI
or with `--mode` and `--network`. **Defaults** applies to new sessions after **Apply changes**.

### Filesystem access

**All three modes can read ordinary files outside the project.** This includes documents a
tool can inspect on your behalf. A workspace is a write boundary. The operating system’s
own permissions always apply.

| Mode | Persistent writes | Instruction changes through `memory` |
| --- | --- | --- |
| `readOnly` | None. Commands have private session scratch space. | Refused for personal and project files. |
| `workspace` | The workspace and any additional authorized paths. | Project rules directly. Personal instructions require approval of the diff. |
| `full` | Files your account can change, subject to explicit write limits. | Direct edits to all three files. |

The workspace includes `.git`, `ZERO.md` and project scripts. Symlinks and Git pointers
that lead outside it meet the outer boundary. Managed worktrees protect the parent checkout,
shared Git administration and worktree links.

In `readOnly` and `workspace`, the command and file tools hide this ZERO instance’s home,
runtime directory and credential storage. ZERO shares the session’s attachments and skills
back read-only. Managed checkouts retain their own write limits. Other installations and
ordinary host files follow the account’s permissions.

In `full` and for a command you approve outside confinement, the instance directories are
visible with your account’s permissions. Explicit write limits still apply. Isolated document
readers and local transcription use a confined, offline environment.

### Network access

| Setting | Effect |
| --- | --- |
| `on` | Commands can reach the internet, localhost and the LAN. Web tools are available when configured. |
| `off` | ZERO isolates commands from the network and disables web tools. |

A remote model or configured media service can still receive requests. For local processing,
review [service routing](connections.md#service-routing) as well as command access.

If the host cannot enforce a requested setting, ZERO refuses it. On Windows, **System Health**
checks Git separately. An installation of Git that cannot run offline can leave other
offline commands available.

### Permission requests

An interactive workspace session can ask to write outside its scope or run a command
with `outside_sandbox`. The available choices can remember a grant for the session,
project or all projects. Use `zero grant list ID` to inspect saved permissions.

Unattended sessions and subagents refuse crossings unless an approver is explicitly bound.
A child inherits or narrows its parent’s authority. Some decisions, including agent proposals
to change System Prompts, always need a human. See [how ZERO limits the consequences of mistakes](architecture.md#make-mistakes-cheap).

When `zero -p` needs an answer it prints the question and exits with code 2. Reply with
the session and question IDs. For a named choice, include `--choice CODE`.

```sh
zero session send "Your answer" --session ID --reply-to ASK_ID
```

## Instructions and skills

**Settings → System Prompts** or `/system-prompts` opens the instruction editor.
Use `SOUL.md` for voice, your `ZERO.md` for personal rules and a project’s `ZERO.md` for
its conventions. A `SKILL.md` describes a task that you or the agent can invoke by name.

The **System**, **Tools** and **Notices** sections edit the text ZERO supplies to the model.
**Live Preview** shows the assembled opening and tool definitions. See
[System Prompts](system-prompts.md) for validation, approval, comparisons and resets.

```sh
zero system-prompt list
zero system-prompt show prompt.instruction_topology
zero system-prompt render --workspace .
```

## Model discovery and cost

The provider’s directory supplies model IDs, methods, context windows and any published
rates. ZERO keeps its latest successful inventory in `$ZERO_HOME/state/` for offline browsing.
A model request can establish support for a feature the directory omitted. ZERO remembers
specific rejections for up to 24 hours and checks again when the provider revision changes.

`$ZERO_HOME/models.toml` can supply a known limit. Replace `server_name` and `MODEL_ID`
with the connection name and the model’s exact ID. Use the window configured on that server.

```toml
[server_name.models."MODEL_ID"]
context_window = 32768
```

### Cost and budgets

A reported charge takes precedence. Otherwise ZERO needs token counts and applicable rates.
The optional `price` array in the model table holds three USD rates per million tokens
for cached input, uncached input and output, in that order. A missing rate or measurement
can make the total **Cost unavailable** (`dollars: null`). This includes subscription use
without a per-call price.

The weighted token budget uses the same weights across models.

| Token | Weight |
| --- | ---: |
| Uncached input | 1 |
| Cached input | 0.10 |
| Output | 4 |

For example, 1,000 uncached input tokens, 600 cached input tokens and 50 output tokens
consume **1,260 weighted tokens**. A budget limits use even when the dollar cost is unknown.

### How Auto chooses a service

**General → Services & media** sets each service to **Auto**, a specific source or **Off**.
Auto prefers the reasoning connection. For a missing capability it checks saved accounts,
private servers and keyless services, in that order. A quota error ends the request.
A separately connected service can see the data it processes and charge for it.

**Yes** means a direct adapter exists. **Listed** requires an advertised endpoint.
**—** means the default connection needs another source for that service. STT transcribes
speech and TTS speaks text. Image and video refer to generation.

| Connection | Reasoning | Web search | STT | TTS | Image | Video |
| --- | --- | --- | --- | --- | --- | --- |
| Google Gemini API | Yes | Yes | Yes | Yes | Yes | Yes |
| OpenAI API | Yes | Yes | Yes | Yes | Yes | — |
| ChatGPT Sign-In (SIWC) | Yes | — | — | — | — | — |
| Anthropic | Yes | — | — | — | — | — |
| DeepSeek API | Yes | Yes | Yes | Yes | — | — |
| xAI | Yes | — | — | — | — | — |
| OpenRouter | Yes | — | — | — | — | — |
| Kimi / Moonshot | Yes | Yes | — | — | — | — |
| Qwen / DashScope | Yes | — | — | — | — | — |
| GLM / Zhipu | Yes | — | — | — | — | — |
| Local · Ollama | Yes | — | Listed | Listed | Listed | — |
| Local · LM Studio | Yes | — | Listed | Listed | Listed | — |
| Local · llama-server | Yes | — | Listed | Listed | Listed | — |
| Remote · SSH or LAN / Tailscale | Yes | — | Listed | Listed | Listed | — |
| Custom OpenAI-compatible endpoint | Yes | — | — | — | — | — |

**Tavily** offers remote search without a key. **LocalWhisper** transcribes audio locally
with an installed Whisper program and model. See [Connections](connections.md#service-routing)
for the distinction between live dictation and recorded audio, automatic selection and
how to keep requests on the local machine.

## Command reference

Run commands from the project folder. Replace `ID`, `ASK_ID` and `PATH` with the session,
question or file you want to use.

### One request

```sh
zero -p "Summarize the changes in this checkout." --mode readOnly --network off
zero -p "Review this document." --attach PATH --json
zero -p "List the remaining checks." --session ID --events
```

`-p` prints a result when the session settles. `--json` returns one JSON object and
`--events` streams newline-delimited events. A remote model receives the context needed
for the work. See [Permissions](#permissions-and-network) before sharing sensitive material.

### Project and session history

```sh
zero project add "$PWD" --name "Experiment"
zero session list
zero session search parser
zero session read ID --after-seq 0 --limit 100 --json
zero session send "Continue the review." --session ID
zero session compact ID
zero session rewind ID
zero session fork ID 12
```

`zero session rewind ID` lists candidate messages. A sequence number selects a point
in that session. The fork command above uses sequence 12 as an example. Inspect the
session’s own sequence numbers before choosing a point.

### Tools and results

| In Activity | What the operation does |
| --- | --- |
| `read_file` | Read lines, list a directory, view an image or inspect and select parts of a document, workbook or archive. |
| `edit_file` | Apply multiple replacements as one file change. A failed match leaves the original intact. |
| `run_command` and `job` | Run a command with a working folder, timeout or narrower access. Read output, wait for completion or stop a background job. |
| `worktrees` | Isolate changes in a linked checkout while the session stays in its primary workspace. |
| `model` and `usage` | Inspect the active model, effort choices, context headroom and limits. Requested model changes respect existing pins. |
| `compact` | Clear eligible outputs to recoverable file references or create a handoff for older context. |

```sh
zero setting list
zero job list
zero attachment list --session ID
zero transcribe PATH
zero speak "Hello" --output reply.wav
```

## Orchestration

A lead can start subagents directly or use a named orchestration skill. **Orchestration**
in the sidebar and `/orchestration` open the launcher. Use `/council` for independent
recommendations, `/investigate` for competing explanations or `/build-review` for a change
and a separate review.

The **Agents** panel shows assignments and boards. A message steers an agent. A board post
shares evidence. A lead can give a builder a Git worktree and ask a read-only reviewer
to inspect that same checkout. See [Orchestration](orchestration.md) for skill editing,
scope, collaboration and group waits.

## Connect a caller

`zero connect` registers ZERO with another application as a local Model Context Protocol
(MCP) server. It checks initialization and the five available tools before writing a
registration. Repeating it leaves a matching entry intact.

| Command | Default registration |
| --- | --- |
| `zero connect claude` | [Claude Code](https://code.claude.com/docs/en/mcp) in `~/.claude.json` |
| `zero connect codex` | [Codex](https://developers.openai.com/codex/mcp) in `~/.codex/config.toml` under `[mcp_servers.zero]` |
| `zero connect antigravity` | [Antigravity](https://antigravity.google/docs/mcp/) in `~/.gemini/config/mcp_config.json` |
| `zero connect cursor` | [Cursor](https://cursor.com/docs/context/mcp) in `~/.cursor/mcp.json` |
| `zero connect one` | Checks that a local O.N.E. caller can use `zero mcp serve` through `PATH`. |

For another client, use the absolute path of `zero` as the stdio command and
`["mcp", "serve"]` as the arguments. Keep the process connected across related calls.
The server tracks new human messages separately for each caller.

**MCP servers used by ZERO** run in the opposite direction. Manage them in **Connections**
or with `zero mcp list`, `zero mcp add` and `zero mcp remove`. **Terminal setup** shows
the commands. Store MCP secrets under **Credentials**.

## Agents and receipts

| MCP tool or Python method | Command line |
| --- | --- |
| `start_agent` | `zero agent start MESSAGE` |
| `agents` | `zero agent list`, `read`, `stop` or `archive` |
| `message` | `zero agent send ID MESSAGE` |
| `wait` | `zero agent wait ID …` |
| `board` | `zero agent board open`, `post` or `read` |

```sh
zero agent start "Identify untested behavior." --mode readOnly --wait-seconds 0 --json
zero agent list --state idle
zero agent read ID --since-seq 0 --limit 100 --json
zero agent send ID "Check empty input as well." --json
zero agent wait ID --until all_settled --json
```

The first receipt gives you an `agent_id`. Keep it for follow-ups. Read `state`, `reply`,
`ask` and `from_user` together. A person can join the conversation while the caller waits.
Receipts also carry `workspace`, `worktree`, `settings`, `seq` and `usage`.

| State | Meaning and next action |
| --- | --- |
| `running` | Work continues. The caller can steer, wait or return later. |
| `idle` | Inspect `reply.answer` or `reply.data`. A new message starts another turn. |
| `waiting_for_answer` | The caller or user can answer with `ask_id` and, when applicable, a `choice`. |
| `waiting_for_user` | A person must review and answer in ZERO. |
| `failed` | Inspect `error` and the timeline. `reply_invalid` indicates a structured reply failed validation. |
| `stopped` | Inspect what finished before cancellation. |

**Reading progress.** `agents(action="read")` returns `events` and `has_more`. Page with
the last event’s `seq` as `since_seq`. The receipt’s top-level `seq` identifies the timeline
tail, which may be ahead of that page. Use `expected_seq` for a follow-up that depends
on the timeline remaining unchanged.

**Waiting.** `wait_seconds` controls observation, from 0 for an immediate receipt to 3,600
seconds, with a default of 50. A group wait returns `receipts` and `timed_out`.
[Wait conditions](orchestration.md#waiting-and-completion) include questions as settled
outcomes. An observation timeout leaves the work running.

### Assignment options

| Option | Effect |
| --- | --- |
| `workspace`, `place` | Use a folder, a linked worktree or an authorized checkout. An unbound agent gets a dedicated workspace. |
| `fork_from`, `fork_seq` | Copy a visible history through a selected point. New assignments otherwise start fresh. |
| `frame` | Retain the assignment’s standing context through compaction. |
| `mode`, `network`, `ask_policy` | Set authority and route approvals. `park_for_user` waits for a person. `return_to_caller` routes eligible questions to the caller. Omission refuses workspace crossings. |
| `contacts`, `boards` | Set peer visibility and board membership. |
| `tools`, `skills`, `subagents` | Choose available tools, load skills and allow delegation. `tools=[]` supplies the evidence alone. On the CLI, use `--tools` with no names and `--no-subagents` to restrict both. |
| `model`, `effort` | Explicit choices are strict. Omit them to inherit the configured defaults. |
| `turn_timeout_seconds`, `budget_weighted_tokens` | Bound execution time and [weighted usage](#cost-and-budgets). |
| `reply_schema` | Require JSON matching a schema. ZERO allows one repair attempt. A valid result appears in `reply.data`. |

`zero agent stop ID` stops active work and descendants. `zero agent archive ID` archives
the session and cleans up its managed checkout. Review the diff first.
`--discard-changes` authorizes discarding uncommitted changes and removing the managed branch.

## Python client

Use a Python environment whose import path includes the directory containing ZERO’s
`zero/`, `client/` and `protocol/` packages. In an installed engine this is the outer
`zero/` directory alongside `bin/`. The [Python client](../client/zero_client.py) connects
to the server on demand.

```python
from zero.client import ZeroClient

client = ZeroClient()
review = client.start_agent(
    "Name a missing test case. Return a JSON object with a case field.",
    frame="Review the parser tests in this checkout.",
    mode="readOnly",
    subagents=False,
    reply_schema={
        "type": "object",
        "required": ["case"],
        "properties": {"case": {"type": "string"}},
    },
    wait_seconds=0,
)
agent_id = review["agent_id"]
observed = client.wait([agent_id], until="all_settled")
for receipt in observed["receipts"]:
    print(receipt["state"], receipt["reply"], receipt["ask"], receipt["from_user"])
```

Send a follow-up with `client.message(agent_id, text)`. For an answer to an existing
question, include `ask_id=receipt["ask"]["id"]` and the selected `choice` if applicable.

### Boards

The following uses the same client and agent ID. Board sequences are independent of session
sequences. Pass the last post’s `seq` as `since_seq` to read new posts.

```python
board = client.board("open", name="review", members=[agent_id])
board_id = board["board_id"]
client.board("post", board_id=board_id, message="@all The test results are available.")
page = client.board("read", board_id=board_id, since_seq=0)
print(page["posts"])
```

See the [MCP tool definitions](../apps/mcp/prompts.md) for parameter names and the
[Protocol 15](../protocol/schema.json) schema for local requests and replies.

## System Health

**Settings → System Health** and `zero doctor` check the operating system, sandbox,
Python runtime and storage. In the TUI, open **/settings → More → System Health** and press
**R** to recheck. [Status](#check-status) covers the model and connected services.

**Copy Diagnostics**, **C** in the TUI and `zero doctor --json` provide a report limited to
check IDs, states, remedy IDs and selected measurements. Credentials, machine paths, free-form
errors and log text stay out of that report. Review any logs you share separately. A command
or provider error can contain sensitive text.

## Storage and recovery

`ZERO_HOME` defaults to `~/.zero`. This directory contains your work history and settings.
The [engine store](#command-line) contains installed software.

| Location under `ZERO_HOME` | Contents |
| --- | --- |
| `config.toml` and `models.toml` | Preferences, model shortlists, server definitions and model overrides |
| `SOUL.md` and `ZERO.md` | Personal instructions |
| `system_prompts/` and `skills/` | Edited prompt blocks and personal skills |
| `state/sessions/` | Session journals and saved results |
| `worktrees/` | Managed Git checkouts |
| `logs/` | Service and crash logs, rotated at 1 MiB with two older files per log |

For an interrupted turn, reopen the session and check the last tool result. An action
can complete before its result is recorded. Inspect the affected files or external
service before repeating a command with an uncertain outcome.

Use `zero server status` to identify work keeping the server active. It starts on demand
and exits when idle. `zero job list` shows background jobs. A waiting question can be
answered from another client.

## Update an installed copy

The **Engine** runs sessions for every client. **Desktop** provides the native window and
system integration. Each has its own version and update action.

| Client | Check for updates | Apply an engine update |
| --- | --- | --- |
| Desktop | **Check for Updates…** in the File or tray menu, or **Settings → Updates** | **Update & Restart** |
| Web | **Settings → Updates → Check for updates** | **Update & Restart** |
| Terminal UI | `/update` or **/settings → More → Updates**, then **C** | **U** |
| Command line | `zero update --check` | `zero update` |

When an update is available, it appears in the Workbench sidebar. Automatic checks run
on use at most once every 24 hours. Change the preference in **Updates**, press **A**
in the terminal UI or set `auto_check_updates = false` in `config.toml`.

### Engine and home

1. Save file edits and drafts. Close host terminals and let running turns, queued work, jobs and sign-ins finish. A question awaiting your answer can survive a compatible update.
2. Start the update. If ZERO reports busy work, inspect `zero server status` and retry when it finishes.
3. ZERO verifies the download, stops the listeners and stages any required home changes with a backup. It switches engines after the home update completes.
4. Reopen ZERO if interrupted. A browser with unsent text can wait to reload until you finish editing.

For a stopped home, `zero doctor --verify --home PATH` verifies stored data offline.
`zero update --home PATH` updates that home’s data with the current engine.

### Desktop application

Open **Settings → Updates** in Desktop. The available action depends on the installed package.

| Package | Action |
| --- | --- |
| Windows NSIS | **Update Desktop** closes the app and runs the per-user installer. |
| macOS disk image | **Download .dmg** retrieves the verified image. Quit ZERO and replace the copy in Applications. |
| Linux AppImage | **Update Desktop** replaces the portable image. |
| Debian package | **Get package** downloads the verified file and shows the package-manager command. |

After moving Desktop, open it from the new location to update its registration.
If the executable is missing, reinstall Desktop to restore `zero app`.

## Remove an installation

The two installation paths are independent. **Both preserve `ZERO_HOME`**, including
sessions, settings and saved credentials.

**Command line.** Finish active work, close clients and quit Desktop from the tray. Then run

```sh
zero server stop
zero uninstall
```

The uninstaller closes any remaining Web listener for this home and removes the registered
command and its PATH changes. A registered Desktop installation retains the shared engine.
When the command is the only owner, ZERO retires the engine files too.

**Desktop.** Use the Windows uninstaller or Linux package manager, or remove the AppImage
or macOS app. An independently installed command keeps working. Moving or deleting a
Desktop executable can leave its registration and shared engine files in place.

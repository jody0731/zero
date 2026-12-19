# Using Z.E.R.O.

[Home](../README.md) · [Install](#install-zero) · [First model](#connect-your-first-model) ·
[Connections](#local-and-remote-servers) · [Auto](#how-auto-chooses-a-service) · [Status](#check-status) ·
[Workbench](#desktop-and-browser) · [Terminal](#terminal-navigation) ·
[Permissions](#permissions-and-network) · [Agents](#agents-and-receipts) ·
[MCP](#connect-a-caller) · [Python](#python-client) · [Workschemes](#workschemes) ·
[Health](#system-health) · [Updates](#update-an-installed-copy) · [Uninstall](#remove-an-installation)

## Install ZERO

Choose **Desktop** for a native window, global shortcuts and a tray icon.
Choose the **command** for the terminal, a local browser window, scripts or
MCP. The packages include their runtimes. You can add the other option later
and keep your projects, settings and sessions.

Start at the [official release](https://github.com/jody0731/zero/releases/latest).
Match the architecture and compare the SHA-256 of your download with its
`.sha256` file before running it. For a named file use `sha256sum FILE` on
Linux, `shasum -a 256 FILE` on macOS or `Get-FileHash FILE -Algorithm SHA256`
in PowerShell. Stop if the values differ or the source is unfamiliar.

### Desktop

| System | Package and first launch |
| --- | --- |
| Linux x86_64 | Mark the `.AppImage` executable and launch it from a writable folder. On Debian or Ubuntu you can instead install the downloaded `.deb` through your package manager. |
| macOS Apple Silicon | Mount the `.dmg`, copy **ZERO** into Applications and open that copy. |
| Windows x86_64 | Run the NSIS `.exe` as your normal user. Confirm the destination and choose **Install**. On **Finish**, leave **Launch Z.E.R.O.** checked to open it now. |

The first macOS and Windows Desktop packages are unsigned. The release
manifest signature covers downloaded files separately from OS publisher
checks.

- If Gatekeeper cannot verify the developer of a copy you trust, try opening
  the app once, then use [Privacy & Security → Open Anyway](https://support.apple.com/en-us/102445).
  For the verified app at the exact path shown, `xattr -cr /Applications/ZERO.app`
  recursively removes **all** extended attributes, including quarantine.
  A malware or damage warning warrants stopping and checking the download.
- On a [SmartScreen warning about an unrecognized app](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/publish-first-app#step-6-handle-smartscreen-for-new-apps),
  use **More info → Run anyway** only for a verified copy and only when
  Windows offers that choice.

On a fresh Windows installation, setup copies, verifies and tests the
shared engine before **Finish**. Opening Desktop completes any remaining
setup. Expand a row on **Preparing ZERO** to see what is happening. A
check mark and elapsed time appear as each step finishes.

To add the command, choose **Settings → About ZERO → Install zero command
in PATH** and open a new terminal. The File menu also offers this action.

### Command line

Download the installer from the same release assets. The published script
contains the publisher key. The source templates in this repository lack
that key. The installer checks the signed manifest, target and archive
digest before installing the engine.

**Linux x86_64 and Apple Silicon macOS** need `curl` or `wget`, `tar`, `gzip`,
OpenSSL and `sha256sum` or `shasum`. Linux also needs `bwrap`. Run the
installer from the download folder.

```sh
sh install.sh
```

**Windows x86_64** needs PowerShell 5.1 or newer and `tar.exe`. Run the script
from the download folder.

```powershell
.\install.ps1
```

Open a new terminal so it picks up the PATH change. For a fresh installation,
select the release to download with `sh install.sh --version 0.8.0` or
`.\install.ps1 -Version 0.8.0`. If the shared store already has an engine,
registering the command keeps that engine selected. Use `zero update` to
advance it.

| Platform | Command folder | Shared engine store |
| --- | --- | --- |
| Linux | `~/.local/bin` | `$XDG_DATA_HOME/zero` or `~/.local/share/zero` |
| macOS | `~/.local/bin` | `~/Library/Application Support/zero` |
| Windows | `%LOCALAPPDATA%\Zero\bin` | `%LOCALAPPDATA%\Zero` |

Each client attaches to the running server when its protocol and features
match. Otherwise, with the server stopped, ZERO starts the newest verified
engine compatible with the client and your home. If an existing server is
incompatible, let work finish and use `zero server stop` before reopening.
**About ZERO** shows the engine, home, installed options and license notices.

### Hardware footprint and host requirements

**No GPU required** for ZERO itself. The agent runs commands, manages Git
worktrees, stores sessions and hosts terminals natively on your machine.
A server runs the model. With a hosted or remote server, the model’s
memory and compute requirements belong to that server. For local inference,
budget RAM, disk and any GPU memory separately for your chosen model.
ZERO ships without model weights, an inference engine or CUDA drivers.

Check the actual project folder with `zero doctor`. The available modes and
network choices depend on the operating system and the folder’s permissions.

- **Linux** uses Bubblewrap (`bwrap`), unprivileged user namespaces and
  `libseccomp.so.2`. On Ubuntu, if diagnostics mention AppArmor, have the
  administrator check the profile for the installed Bubblewrap binary.
- **macOS** checks Seatbelt (`sandbox-exec`). Allow Screen Recording and
  Accessibility for the requesting app in Privacy & Security if you want
  live screen capture and input.
- **Windows** checks restricted access to the workspace and network
  isolation separately. Use a folder owned by your account and check the
  supported settings before starting an offline job.

### Shell completions

`zero completions` prints a script for the named shell. Load it in an
interactive shell or add the matching line to your shell profile.

| Shell | Load for this shell |
| --- | --- |
| Bash | `source <(zero completions bash)` |
| Zsh, after `compinit` | `source <(zero completions zsh)` |
| Fish | `zero completions fish \| source` |
| PowerShell | `Invoke-Expression (zero completions powershell \| Out-String)` |

## Connect your first model

Open **ZERO**, `zero web` or `zero tui`. The **Welcome to ZERO** card guides setup.

1. Select a detected local server, sign in with ChatGPT, use **Paste an API
   key** or add a [remote server](#local-and-remote-servers).
2. Choose a model or enter its ID. When asked for a context window, use
   the token count configured on that server.
3. Choose **Test and start** (**Test and connect** for a remote server)
   or follow the test prompt in the TUI. The test sends a short model
   request and can incur a charge. Success sets your first default.

Already connected? With a working default, start typing. With connections
but no default, choose one on the card. If the default needs attention,
review its account and model ID in **Settings → Connections → Models**.
If ZERO temporarily cannot reach or verify a server, check the connection
or unlock the credential store and retry before changing the default.

To change the default later, select **Manage models → Set default**,
review **General → Defaults** and choose **Apply changes**. In `zero tui`
open `/settings` and select **More → Connections**. See
[model lists](#choose-which-models-appear) for the difference between
your default and the models offered in each picker.

### Local and remote servers

**On this computer**, start your preferred server and load a chat model.
ZERO looks on IPv4 loopback for Ollama on port `11434`, LM Studio on `1234`
and llama-server on `8080`. A ready server appears automatically. You
can pick its model without adding a connection or entering a key.

**If the model runs on another computer**, open ZERO on the machine
with your project. Choose **Remote server · SSH or LAN** on Welcome or
**Settings → Connections → Models → Remote server**. Use the address
that matches how you reach the model server.

| Address | What ZERO connects to |
| --- | --- |
| `ssh://studio` | The standard model ports on the remote computer’s loopback interface. The name can be a host alias in `~/.ssh/config`. |
| `ssh://studio:2222/8080` | SSH on port `2222` and the model server on port `8080`. Include the model port when supplying an API key. |
| `http://studio.lan:8080` | An API already reachable on your private network. Private IPv4, IPv6 ULA, Tailscale addresses and `.ts.net` names also work. |

For SSH, make sure the system SSH client knows the host and can connect
without prompting. ZERO opens the connection as needed. The model port
can stay on the remote machine’s loopback interface. Plain HTTP on a LAN
sends requests and keys in clear text. Prefer SSH or HTTPS for private data.

Select **Find models**, confirm the server name, choose the model and
press **Test and connect**. On Welcome the test also sets the default.
Use **Connections** to add a server without changing your usual model.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="media/zero-connections-dark.png">
  <img src="media/zero-connections-light.png" alt="Connections lists a local Ollama server, OpenAI and Gemini accounts and a studio machine reached over SSH." width="100%">
</picture>

### How Auto chooses a service

A local chat can use cloud dictation. A ChatGPT sign-in can use a separate
account for image generation. This table shows what ZERO can request
**directly** from each connection, subject to the models and permissions
on your account.

| Connection | Reasoning | Web search | STT | TTS | Image | Video |
| --- | --- | --- | --- | --- | --- | --- |
| Google Gemini API | Yes | Yes | Yes | Yes | Yes | Yes |
| OpenAI API | Yes | Yes | Yes | Yes | Yes | — |
| DeepSeek API | Yes | Yes | Yes | Yes | — | — |
| ChatGPT Sign-In (SIWC) | Yes | — | — | — | — | — |
| Local · Ollama, LM Studio, llama-server | Yes | — | Listed | Listed | Listed | — |
| Remote server · SSH or LAN | Yes | — | Listed | Listed | Listed | — |

**STT** means speech to text, **TTS** means text to speech, and **Image**
and **Video** mean generation. A model that can *read* an image may still
need a separate service to *create* one. **Listed** requires a compatible
endpoint advertised by the server. A transcription endpoint alone enables
batch transcription. Live dictation requires streaming support.

A dash means the task needs another source. **Auto** prefers your
reasoning server. When a service is missing, ZERO checks saved accounts
first, then private servers, then services that need no key. To use a
different paid provider automatically, add its account in **Connections**.
A key set only in your shell won’t add it to that list.

ZERO chooses the source before sending a request. If that source runs
out of quota, the request stops. Ordinary chat leaves hosted search off.

Check the selected source before dictating or sharing sensitive material.
That service receives the task data and may bill separately. Under
**Settings → General**, choose **Current session** or **Defaults** and
open **Services & media**. Leave a service on **Auto**, select one source
or choose **Off**. To keep model and utility calls on this computer,
use a local model and set each service to a local source or **Off**.
The command sandbox’s [network setting](#permissions-and-network) is separate.

### Check Status

Open **Settings → Status** or run `zero status`. **Core** shows the reasoning
model, sandbox and shell. **Extensions** lists the selected services,
browser, desktop, configured MCP servers and connected clients.
Follow a row’s arrow to its settings. See an [example in light](media/zero-status-light.png)
or [dark](media/zero-status-dark.png).

- **Live** means a source is available according to the current report.
  **Off** means disabled or unavailable. **Fault** indicates a check failed.
- **Verify** checks connections without sending a model prompt. Opening
  Status uses cached observations and leaves sleeping MCP servers alone.
- In `zero tui` open `/settings`, press **S**, then **V** to verify or
  **Enter** on a row to visit its settings.

```sh
zero status
zero status --session ID
zero status --verify --json
zero status --open reasoning
```

### Model discovery and cost

ZERO reads model IDs, methods, limits and prices from first-party APIs.
The [connection templates](../components/model/catalog.toml) contain
endpoints and sign-in options. There are no bundled model or price tables.
ZERO saves the latest successful directory under `ZERO_HOME/state/` so
you can reopen the picker offline. Using a remote model still needs a
connection.

When metadata is incomplete, a request can establish support for an input
type or thinking effort. ZERO remembers specific rejections for up to
24 hours and reconsiders them when the provider revision changes.
You can set a context window or rates per model in `~/.zero/models.toml`.
Replace `server_name` and `MODEL_ID` with the server’s short name and exact
model ID, and use your actual configured token count.

```toml
[server_name.models."MODEL_ID"]
context_window = 32768
```

If you set `price` here, use three USD rates per million tokens in this
order — cached input, uncached input, output. ZERO can also use a reported
charge or provider rates such as OpenRouter’s. If neither a charge nor
rates are available, the cost is unknown (`dollars` is `null`). A subscription has no per-call
USD total in ZERO.

A [weighted token budget](#agents-and-receipts) works even when the price
is unknown. Each uncached input token counts as 1, each cached token as
0.10 and each output token as 4. For example, 1,000 uncached input tokens,
600 cached tokens and 50 output tokens use 1,260 weighted tokens.

## Work in a folder

Launch ZERO from the project directory. `zero` and `zero web` open the
latest matching session or a fresh draft. In the default workspace the
latest session can come from another folder. To start with a clean slate,
run `zero web new`. Use `zero -p` to print a single result. Add `--json` for one JSON object or `--events`
for newline-delimited events. A remote model receives the context needed
for its work, which can include file contents and tool output.

```sh
zero doctor
zero model server list
zero model list
zero setting list
zero project add "$PWD" --name "Experiment"
zero -p "Which test covers the parser?" --mode readOnly --network off
```

A project names a folder and groups sessions. A **session** is the timeline
of messages, actions, results and decisions. Open the same session in another
window to follow the work or steer it. A public reply reaches the human and
the caller. An **agent** is the worker with a goal on that timeline. A
**subagent** is a worker the agent starts for part of its task.

Use `zero new` for a fresh conversation or `zero -r` for the session list.
The CLI accepts `--json` for scripts. In the examples, replace uppercase IDs
with the values shown by the previous command.

```sh
zero session list
zero session read ID --after-seq 0 --limit 100 --json
zero session search parser
zero session send "Run the focused test." --session ID
zero session compact ID
zero session fork ID 12
zero session rewind ID
```

A fork copies history up to the selected point. Rewind shows earlier messages
and lets you return to one. These operations change conversation history.
Edits already on disk remain there. Compaction keeps a handoff, active skills,
attachment references and saved outputs. The agent’s `frame` survives each
compaction.

## Desktop and browser

Run these commands from a project folder. Use `--session ID` to open a specific
session, or `-r` to choose from your session list.

```sh
zero app
zero app .
zero web
zero app new --cd "$PWD"
zero web -r
zero tui
```

`zero app <dir>` opens that folder in the installed Desktop app, including
when it is already running. `zero app new --cd DIR` requests a fresh draft.
For a folder actually named `new`, use an explicit path such as `./new`.
The browser needs only the command and a browser. Both hosts use the same
terminal service and share projects and session history.

### Find your work

Choose a project on the left. Its **+** opens a new conversation in that
folder. **Find sessions** searches inside
collapsed projects and agent trees. Use the **…** menu to rename a project
or session in place. **Enter** saves the name and **Esc** cancels the edit.
Select **Archived** to search old sessions.

Choose **… → Pin** on a session, subagent or orchestration to add a shortcut
to **Pinned** above the projects. You can open a child directly while its
parent stays folded. Use **… → Show in sidebar** on a shortcut to reveal
its original row. **Unpin** removes the shortcut. Search shows each match once.

Drag shortcuts into any order. The project list and its branches keep their
own order. Drag projects among projects, sessions within a project or
**Unassigned**, and children among siblings. New sessions appear at the top
of their group. To change a session’s project, use **Move to project**.

A question changes the status marker and keeps the session in place. Press
**Alt+↓** to jump to the oldest question in another session, then to unread
replies when there are no other questions.

A dot marks an agent. The branching icon marks a Python run. Green means
running, amber means queued, waiting or stopping, and red means failed.
Settled work is neutral. Blue marks unread updates. Select a project
heading or the marker beside a parent to fold its children. Select a name
to open it.

Your messages appear on the right. A **via** label names a caller or
orchestration. Open **Activity** beside a reply to read formatted reasoning
shared by the model alongside tools and permission decisions. If a request
succeeds after a retry, expand **Recovered** to see what went wrong.
Pending questions stay in view, including the diff
for a memory edit or the source and SHA-256 of a project orchestration.

Press **Ctrl+F** (**⌘F** on Mac) or the magnifier to search this session,
including earlier pages, tool previews and the run log. **Enter** and
**Shift+Enter** move between matches. **Esc** restores folds opened by the
search. A focused terminal or file editor keeps its own keys.

Pick the model, thinking effort and mode in **Overview**. Use the paperclip
to attach a file or the microphone to dictate. You can type alongside a
transcript. Tap the microphone again to stop and edit the draft. Check the
last few words before sending. If you press **Send** while dictating, ZERO
waits for confirmation of the final audio. Without confirmation the text
stays in the composer for you to review.

While a turn is running, **Send** steers it. To wait for the answer
instead, enable **Queue messages
during a turn** in **Settings → General → Defaults**. When ZERO asks a
question, answer on the card. The composer queues a separate message.

In **General → Current session**, change network access, subagents, services,
media and limits. Session changes take effect immediately or on the next
turn. Defaults wait for **Apply changes** or **Discard edits**. Manage model
keys and MCP secrets in **Connections**. Select a saved account under
**Credentials** to open its server settings. For a first MCP server,
**MCP servers → Terminal setup** shows the commands for your build.

Search **Advanced** by label or setting name. Under **General → Appearance**,
choose **Light**, **Dark** or **System**. Desktop remembers window size
and position for this home. See [System Health](#system-health) for host
checks and [Updates](#update-an-installed-copy) for version changes.

**Logo animation** controls the red dots independently of window effects.
Choose **On** to keep the dots circulating (the default), **System** to
follow your reduced-motion preference, or **Off** for a still mark. With
animation enabled, the desktop tray icon moves while an agent is running.
The shortcut and taskbar icons stay still.

**Settings → General → Scale** adjusts the entire workbench from 70% to
200%. Press **Ctrl +** or **Ctrl −** to change the scale, or **Ctrl 0**
to reset it. On Mac use **⌘**. Clicking the percentage resets it too.
Each browser origin and the desktop app remember their own scale.

### Choose which models appear

Open **Model** in Overview or Defaults. The picker starts with a short
list drawn from provider directories and your local and custom models.
The current choice and default stay visible. Type to search the full directory or
choose **Show all**. Choosing a model once leaves your shortlist alone.

In **Settings → Connections → Models**, select a server and **Manage models**.
Check or uncheck names to change the shortlist on the desktop, in the
browser and in the terminal. Changes save immediately. **Enabled** shows
your choices. **Reasoning** shows models with known reasoning support.
**Use suggestions** restores automatic choices, even if you cleared them all.

In `zero tui`, open `/model` and press **Enter** on Model. Type to search
or press **Tab** to switch lists. Under **/settings → More → Connections**,
select a server and **Manage models**. Press **Tab** to change filters,
**Enter** to toggle the selected model and **Ctrl+R** to restore suggestions.

Preferences live in `[model_picker]` in `config.toml`. An unlisted saved ID
returns to the picker when the server lists it again. `zero model list` still
shows the full directory. You can use a model ID directly with `--model`,
`/model NAME` or the MCP `model` argument.

### Use the side panel

Drag the divider or focus it and press the arrow keys. Double-click the
divider to reset its width. The top-right buttons hide the panel or expand
it to the whole window. **Ctrl+Shift+Enter** (**⌘+Shift+Enter** on Mac)
toggles the full window. **Esc** returns to the side panel unless the
terminal has focus.

A red dot marks new activity in a panel you aren’t viewing. Open the tab
to clear it. Returning to a session starts with its existing activity seen.
The live Desktop control indicator stays separate.

The desktop app and each browser origin remember their own layout, including
the selected tab, drawer size and the last 800 fold choices. These preferences
are separate from the conversation.

| Panel | What you can do |
| --- | --- |
| Overview | Review the goal, checkout, changed files and delivered artifacts. Set the model, effort, mode and Auto-speak. Use the settings icon for more session controls. |
| Orchestration | Select a name to open a conversation or Python run. Use the info button for the frame, status and controls. Follow numbered board posts. Where you’re a member, post with `@all` or `@` followed by an agent ID. |
| Tasks | Expand a running job for output and elapsed time, or stop it. In Desktop and Web, choose **Open terminal** to start a shell in the active checkout. |
| Files & Diff | Browse the checkout, edit text, compare changes and stage or unstage a Git hunk. If a save finds a newer version on disk, copy your draft before reloading. Open Artifacts for files delivered in the conversation. |
| Desktop | Watch a browser or virtual desktop while it’s active. During sign-in, the preview pauses. Choose **Go to private window**, finish in that window, then return and choose **Done signing in**. |

#### Hear a reply

For one answer, choose **Listen** beside the reply. For new replies, turn
on **Overview → Session → Auto-speak**. It works on a new draft too. The
same switch is in **Settings → General → Current session → Services & media**.
Choose a text-to-speech service there. A hosted service receives the text
and can charge for synthesis.

ZERO speaks the opening sentence first, then longer sections. It skips
code blocks and Markdown tables. Press **Stop** during synthesis or playback.
Starting dictation, sending or steering, changing sessions or switching
Auto-speak off also stops playback and cancels the remaining sections.
A request already with the provider may finish and be cached. Reopening
a conversation won’t play old answers.

#### Use the host terminal

Under **Tasks**, the interactive terminal uses a local PTY on Linux and
macOS or ConPTY on Windows. Type commands as yourself. Your shell has your
own filesystem and network access, even when the agent is read-only or
offline. Its output stays out of the conversation. To ask ZERO about a
result, paste the relevant lines into a message.

Switch panels to keep the shell open. Use `exit` or **Close terminal** to
release the checkout. Finish interactive work before closing or reloading
the page. Terminals are live processes and cannot resume from session history.

### Desktop shortcuts

Press **Ctrl+O** (**⌘O** on Mac) or choose **File → Open Project Folder…**
to switch to another folder.

**Ctrl+Shift+Space** summons the app. Add **Alt** to insert clipboard text
into an unsent draft. On Mac use **⌘** and **Option**. If your desktop
reserves a shortcut, choose **Bring clipboard to draft** in the tray menu. Dropping
a local file into the desktop composer inserts its path into the draft.
Use the paperclip to attach a copy. The browser uploads dropped files.

Closing the desktop window hides it in the tray. **Quit ZERO** closes its
terminals. The server continues running agent turns and background jobs,
and exits when idle. Return to the window or start typing to wake the
server. You can keep editing a draft while **Waking ZERO…** is visible.

### Terminal navigation

In `zero tui` press **Tab** to browse sessions or type `/` to find a command.
With a command selected, **Tab** completes its name. Use `/help` for the
guide, your current shortcuts and the command list. **Left** and **Right**
switch pages.

Press **Ctrl+O** for the session list. **Alt+P** pins or unpins the
selected session. **Alt+L** jumps between a shortcut and its original row.
**Ctrl+↑** and **Ctrl+↓** reorder shortcuts, move a session within its
group or move a project among projects. **Alt+↓** jumps to a session needing your
attention. While Auto-speak is active, **Ctrl+C** stops it when no text
is selected.

At 118 columns and 24 lines or more, the rail shows pinned shortcuts,
the current workflow and recent sessions. **Ctrl+B** toggles it. In smaller windows the same key
opens Sessions. Drafts and staged attachments follow their session while
this window is open. **PgUp** and **PgDn** scroll a long approval so you
can review it with your choice still visible.

Type `/agents`, `/boards` or `/jobs`. Switch between them
with **1**, **2** and **3**. Use the arrow keys to select a row and **Tab**
to scroll its details. **Enter** opens an agent’s session. On a board,
**[** shows older posts, **]** returns to the latest and **P** starts a
post. In Tasks, **X** asks before stopping a running job. **Esc** returns
to the conversation.

In `/settings` use **Left** and **Right** to change sections. **Session**
includes network access. **Defaults** includes queueing. **Terminal**
controls theme and mouse behavior. **More** opens connections, key bindings
and advanced settings. In **Connections**, press **A** for accounts and MCP
secrets or use `/accounts` directly. **PgUp** and **PgDn** scroll details in
these lists.

Press **Ctrl+F** for a snapshot of matches in this session. **Enter** and
**Shift+Enter** move between them. **Esc** returns to the draft.

Type `/orchestration` for the library. Press **N** for a new global design,
**I** to inspect a file or **E** to adapt it. In `/agents`, the branching
mark identifies a Python run. Open it to follow the log. Use `/archive` on a finished run to
archive its branch. Repeating the command restores it.

## Permissions and network

Choose the filesystem mode and network access independently. Use the session
settings or supply `--mode` and `--network` on the command line.
A new installation defaults to `workspace` with `network=on`.

| Mode | Files and permission requests | Changes to instruction files through `memory` |
| --- | --- | --- |
| `readOnly` | Read host files. Write only in private session scratch space. | All three targets are refused. |
| `workspace` | Write within the workspace, authorized extra paths and session scratch space. Interactive crossings require approval unless already granted. | Edit project instructions directly. Review a diff to change personal instructions. |
| `full` | Use the account’s filesystem access within configured path limits. | Edit all three targets directly. |

`network=off` isolates commands from the network and disables web tools.
`network=on` includes internet, localhost and LAN access. Model and utility
requests use the configured model services. `zero doctor` reports the choices
your host supports. If the host cannot isolate offline commands, ZERO
refuses that setting. On Windows, **System Health** checks Git separately.
If a local Git installation cannot run in Windows network isolation, other
offline tools remain available. ZERO never turns the network on to run a
command that requested isolation.

All three modes allow reads of ordinary host files, including files outside
the project. The default `workspace` permits writes to every file inside the
workspace, including `.git` and `ZERO.md`. Git metadata or symbolic links
pointing outside it still meet the outer write boundary. Managed worktrees
protect the parent checkout, its shared Git repository and the worktree links.
The command and file tools in `readOnly` and `workspace` hide this running
instance’s home, server socket directory and credential store. Skills and
the session’s attachments are shared read-only. Verified managed worktrees follow the
session’s write limits. Other installations and similarly named folders
follow ordinary filesystem permissions.

In `full` or for a command you approve outside the sandbox, ZERO places no
filesystem covers over those directories. Your account can access them too. Explicit write limits still apply. Turning
the network off leaves the filesystem view unchanged. Isolated file readers
and local transcription always use the confined view and work offline.

Sessions start with `workspace` and network on by default. An interactive
session asks when a file tool requests a write outside the workspace or
a command requests `outside_sandbox`. Use the session, project or global
choice to remember a grant. Unattended agents, subagents and workflows
refuse crossings unless an approver is explicitly bound. In a delegated task,
the parent’s authority and resource ceilings still apply. The environment
shown at the start of a session is a snapshot. Later environment notices
update individual fields as they change.

Use `zero grant list ID` to inspect remembered permissions. `zero -p` prints
a pending question and returns exit code 2 when it needs an answer. To
answer from the CLI, use `zero session send "Your answer" --session ID --reply-to ASK_ID`.
Add `--choice CODE` for an offered choice. Approvals marked for you appear
in the browser and terminal with their exact choices.

## Agents and receipts

```sh
zero agent start "Propose a regression test." --frame "You review edge cases." \
  --mode readOnly --network off --wait-seconds 0 --json
zero agent read ID --since-seq 0 --limit 100 --json
zero agent send ID "Check the empty input case." --json
zero agent wait ID --until all_settled --json
zero agent list --state idle
zero agent stop ID
```

A receipt includes `kind`, `agent_id`, `state`, `reply.answer`, `reply.data`,
`ask`, `from_user`, `workspace`, `worktree`, `settings`, `seq` and `usage`. Save
the ID. For `kind="agent"` it identifies a conversation. For
`kind="python_run"` it identifies the run you can read, wait for, stop or
answer when the script asks a question. `read_agent` also returns
`events` and `has_more`. To request the next page, pass the last returned
event’s `seq` as `since_seq`. The receipt’s own `seq` is the timeline tail.
Use `expected_seq` on a message that depends on what you just read. If the
timeline advanced, read the new events before choosing your next action.

| State | What you can do |
| --- | --- |
| `running` | Keep working elsewhere, steer the agent, or wait. |
| `idle` | Read the answer, inspect the result or start another turn. |
| `waiting_for_answer` | You or the caller can answer with `ask_id` and a message, plus `choice` when relevant. |
| `waiting_for_user` | The human can review and answer in Z.E.R.O. |
| `failed` | Inspect `error` and the timeline. A failed structured reply reports `reply_invalid`. |
| `stopped` | Review what finished before cancellation. |

`wait_seconds` is how long a call observes the work. It defaults to 50, accepts
0 for an immediate receipt and goes up to 3600 seconds. A timed-out observation
leaves execution running. `turn_timeout_seconds` limits execution itself.
`budget_weighted_tokens` sets a usage ceiling using the same
[token weights](#model-discovery-and-cost) across models.

`wait_for_agents` returns `receipts` and `timed_out`. Choose `any_settled` for
the first settled result, `all_settled` for all results, `any_event` for the
next change or `quiet` for a group that is entirely idle with no pending
questions or queued work. A question counts as settled. Inside a run,
`until="message"` also watches for incoming messages.

### Choose what the agent can see

- `place="inherit"` uses the caller’s working folder. An unbound agent gets a
  dedicated folder under `ZERO_HOME/workspaces`. Supply `workspace` explicitly
  to select a project. `place="worktree"` creates a linked Git checkout.
  `place="worktree:branch"` names its branch. An authorized directory can be
  the `place` of a second agent reviewing an existing checkout.
- `fork_from` and optional `fork_seq` copy visible history into a new session.
  Otherwise the agent starts fresh. Its own `frame` remains part of its context.
- `contacts` names the agents it can reach. `boards` names the boards it can
  read and post to. A parent controls a child’s lifetime and ceilings.
  Giving two agents the same parent alone gives them no view into one
  another’s conversations.
- `tools=[]` gives a grader the supplied evidence alone. `skills` selects
  installed skills. `subagents=false` removes delegation. On the CLI, use
  `--tools` with no names and `--no-subagents`.
- Explicit `model` and `effort` choices are strict. To inherit configured
  defaults, omit the fields. The default effort leaves reasoning depth to
  the model on routes that support dynamic effort.
- `reply_schema` requests a JSON answer. Z.E.R.O. validates it and can make one
  automatic repair attempt. Read the parsed result in `reply.data`.

`zero agent stop ID` stops active work and descendants. Add `--close` to
archive the agent and clean up an idle managed worktree. Review changes first.
`--close --discard-changes` authorizes discarding work in that checkout.

## Connect a caller

Run `zero connect` and choose the app, or name it directly. The command
checks initialization and all nine tools over stdio before registering the
absolute launcher path with arguments `["mcp", "serve"]`. Repeating the
command leaves a matching entry intact.

| Command | Local registration |
| --- | --- |
| `zero connect claude` | [Claude Code](https://code.claude.com/docs/en/mcp) user configuration in `~/.claude.json` |
| `zero connect codex` | [Codex](https://developers.openai.com/codex/mcp) `[mcp_servers.zero]` in `~/.codex/config.toml` |
| `zero connect antigravity` | [Antigravity](https://antigravity.google/docs/mcp/) `~/.gemini/config/mcp_config.json` |
| `zero connect cursor` | [Cursor](https://cursor.com/docs/context/mcp) `~/.cursor/mcp.json` |
| `zero connect one` | Verify `zero mcp serve` on `PATH` for a local O.N.E. caller. |

For a different MCP client, configure the same launcher and arguments as
a local stdio server. The browser has a separate loopback HTTP door.
`zero mcp list` and `zero mcp add` manage external MCP servers whose tools
Z.E.R.O. can use.

Each stdio process has a caller identity. Keep the connection open for a
sequence of calls. The server tracks which human messages that caller has
seen on each timeline and includes new ones in `from_user`. Check it on every
receipt, including after a wait.

| MCP tool and Python method | CLI |
| --- | --- |
| `start_agent(message, …)` | `zero agent start MESSAGE` |
| `send_message(agent_id, message, …)` | `zero agent send ID MESSAGE` |
| `wait_for_agents(agent_ids, …)` | `zero agent wait ID …` |
| `read_agent(agent_id, …)` | `zero agent read ID` |
| `list_agents(…)` | `zero agent list` |
| `stop_agent(agent_id, …)` | `zero agent stop ID` |
| `board(action, …)` | `zero agent board open\|post\|read` |
| `run_workscheme(name=…, …)` or `run_workscheme(source=…, …)` | `zero workscheme run NAME` or `zero workscheme run --source -` |
| `workschemes(action, …)` | `zero workscheme api\|list\|read\|save` |

## Python client

Run from a Python environment with Z.E.R.O.’s source folder on its import
path. In a release the folder is `zero/` alongside `bin/`. The client connects
to the local server on demand.

```python
from zero.client import ZeroClient

client = ZeroClient()
review = client.start_agent(
    "Which boundary case is missing? Return a JSON object with a case field.",
    frame="You review the parser tests.",
    mode="readOnly",
    network="off",
    reply_schema={
        "type": "object",
        "required": ["case"],
        "properties": {"case": {"type": "string"}},
    },
    wait_seconds=0,
)
agent_id = review["agent_id"]
observed = client.wait_for_agents([agent_id], until="all_settled")
for receipt in observed["receipts"]:
    print(receipt["state"], receipt["reply"], receipt["ask"], receipt["from_user"])
```

If a question asks which case to prioritize, reply with
`client.send_message(agent_id, "The empty file", ask_id=receipt["ask"]["id"])`.
Open-ended follow-ups take the same two positional arguments without an
`ask_id`.

### Boards

Use a board to collect evidence without starting extra model turns.

```python
board = client.board("open", name="parser", members=[agent_id])
board_id = board["board_id"]
post = client.board("post", board_id=board_id, message="@all Reproduced on an empty file.")
page = client.board("read", board_id=board_id, since_seq=0)
print(page["posts"])
```

Posts have an author, ordered `seq`, text and parsed mentions. Supply the
last seen sequence to fetch later posts. Publishing wakes matching observers.
Members get `board_post` and `board_read` when attached. Send a direct
message when you want an agent to take a turn.

## Workschemes

A workscheme is a Python file with an `async def run(work, args)` entry
point. Run a saved script by name or send source directly. The Armory ships
six examples you can inspect and customize. In a chat or MCP call,
`workschemes(action="api")` returns the Python signatures and a runnable
example. Use `run_workscheme` with `name` for a saved design or `source` for
inline Python.

For one-off work, ask the current agent to coordinate directly. It can
start subagents, open a board and wait for answers. A Python run is useful
when you want repeatable steps with a durable log. The script itself uses
zero model turns. Agents it starts have their own conversations and usage.

In the desktop app or browser, open **Orchestration** at the bottom left.
Choose a working folder and a design. Use **Inspect code**, fill in the
inputs and choose **Run** or **Review and run**. The right **Orchestration**
tab shows the workflow and board posts. Open the Python run for its steps,
result and links to workers.

To save a reusable design, ask your agent in chat or choose **Create with
agent** or **Adapt with agent** in the library. **Start design session**
opens a dedicated conversation. **Global library** saves across workspaces,
even when adapting a project example. **This project** explicitly selects
`.zero/workschemes/` in the chosen folder. The design session uses the
selected destination throughout. Review the path and source before saving.
Each revision gets a new name. Choose **Inspect and run** on the saved file.

The CLI, MCP and Python API call a design a `workscheme`. When a script
uses `work.board()`, its commissioner can read the posts. Posting and
sharing require membership. A worker sees only the boards shared with it.
Run receipts include each readable board's `board_id`, name and latest
`seq`. An agent can pass the **run** receipt's `seq` to a single-target
`wait(until="any_event", …)` to catch progress since launch, then use the
**board** sequence to follow new posts. Archived runs drop out of board
listings. Reading by `board_id` still works after archive.

Use `zero workscheme api` or `workschemes(action="api")` to see the
installed host's signatures and a runnable concurrent example. Calling
`await work.agent(message, wait=False)` returns a handle at launch.
`await work.wait([a, b], until="any_settled")` updates both receipts
so the script can add another worker while a review is still in progress.

An agent can use `manage_subagents` to stop a descendant with `stop=true`
or archive its finished branch with `archive=true`. Pending questions,
queued turns and running jobs keep a branch active. In the app, choose
**Archive branch** on the run, then **Archived → Restore branch** to
bring it back. The history and checkouts stay on disk.

| Script | Required arguments | What you get |
| --- | --- | --- |
| [council](../armory/council.py) | `question`, `panel` | Independent opinions, a shared examination and a synthesis with dissent. |
| [investigate](../armory/investigate.py) | `question`, `leads`, `criterion` | Independent reports graded in randomized order. |
| [build_review](../armory/build_review.py) | `task` | A managed checkout and a read-only review, with escalation on unresolved findings. |
| [best_of_n](../armory/best_of_n.py) | `task`, `rubric` | The selected checkout and scores. The script discards the losing checkouts. |
| [map](../armory/map.py) | `items`, `template` containing `{item}` | Results in input order with bounded concurrency. |
| [rounds](../armory/rounds.py) | `objective` | Fresh contexts with handoffs and an optional `check_command`. |

```sh
zero workscheme api
zero workscheme list --json
zero workscheme read council --scope builtin
zero workscheme run council --args-json '{"question":"How should we test the parser?","panel":["Test author","Maintainer"]}'
zero workscheme run map --args-json '{"template":"Summarize {item}","items":["README.md","LICENSE"],"concurrency":2}'
zero workscheme copy rounds --project
```

Name lookup starts in `.zero/workschemes/` inside the workspace, then checks
`ZERO_HOME/workschemes/` and finally the built-in Armory. Both `save` and
`copy` default to the global user folder. A project script shows its source and SHA-256 for review.
You can run it once or trust those bytes for a registered project. An edit
prompts a fresh review. If an untrusted file shadows another script, select
`--scope project` to review the local file or specify the other scope directly.
List and read inspect the source without executing it. Use `workscheme save
NAME --source -` to save a script from stdin.

### Write a script

Try a question and a local step without a model call.

```sh
zero workscheme run --source - --json <<'PY'
from pathlib import Path

async def run(work, args):
    files = await work.step("inventory", lambda: sorted(p.name for p in Path(".").iterdir()))
    focus = await work.ask("Which file should we review first?")
    return {"files": files, "focus": focus}
PY
```

Open the run in the browser or reply through the command line.

```sh
zero agent send ID "README.md" --ask-id ASK_ID --json
```

To use agents inside `run`, keep agent handles for follow-up turns. This
example shows two independent reads followed by a shared board.

```python
async def run(work, args):
    writer, reader = await work.parallel(
        work.agent("Summarize the installation steps.", mode="readOnly"),
        work.agent("Find the runtime requirements.", mode="readOnly"),
    )
    notes = await work.board("review", members=[writer, reader])
    for agent in (writer, reader):
        if agent.receipt["state"] != "idle":
            return agent.receipt
        await notes.post(agent.receipt["reply"]["answer"])
    return await notes.read()
```

| Operation | Effect |
| --- | --- |
| `await work.agent_access()` | Inspect the launch defaults and available network settings for each file access mode. |
| `await work.agent(message, …)` | Start an agent. Omit the message to create a handle for later. Pass `wait=False` to start in the background. |
| `await a.run(message, …)` | Run another turn on the same agent and return its receipt. `a.id`, `a.worktree` and `a.receipt` describe the handle. |
| `work.result(a.receipt)` | Read a successful agent’s answer. Use `structured=True` for reply data. Missing or incomplete answers raise `RuntimeError`. |
| `await a.send(message)` or `await work.send(targets, message)` | Deliver a message to one handle or ID, or multicast to a list. |
| `await a.answer(ask_id, message, choice=…)` | Answer the identified pending question. |
| `await a.stop(close=True)` | Stop, archive and request cleanup. Set `discard_changes=True` to discard changes. |
| `await work.board(name, members=…)` | Open a board. Use `await b.post(text)`, `await b.read(since_seq)` or `await b.wait(since_seq, mentions=…, timeout_seconds=…)`. |
| `await work.wait(targets, until="all_settled")` | Observe a group and refresh its handles. `timeout_seconds` bounds the observation. |
| `await work.parallel(*branches)` | Run coroutines or callables together and return results in input order. |
| `await work.step(name, fn, *args, **kwargs)` | Run a local function and journal its result. |
| `await work.ask(question, choices=…)` | Park on the run’s own timeline until the caller or user answers. |
| `await work.restart(new_args)` | Begin another iteration with a fresh replay history. Pass warm handles in `new_args` to retain them. |

`work.agent` takes the same framing, model, authority, contacts, boards and
reply schema options as `start_agent`. Its history selector is
`context="fresh"` or `context={"fork_from": a.id, "fork_seq": 12}`.
Use `place=a.worktree["path"]` to review another agent’s managed checkout.

A child inherits the network setting even when you narrow file access.
If isolation is essential, check the host before starting a group. For example,
`"off" in (await work.agent_access())["network_by_mode"].get("readOnly", [])`
checks whether an offline reader is available. The run records this result
for replay. Each launch still checks the host, so a request for isolation
will fail if the machine can no longer provide it. If access changes while
an agent waits and the server refuses to resume, the parent receives a
failed turn with the reason. Review that result before starting another
agent.

### Replay and side effects

The run snapshots the script, hash, arguments and permission ceilings at
launch. Python runs in a separate confined interpreter. When all branches
wait on durable events, that process can exit. On wake, a new interpreter
replays completed calls from the journal. The saved source determines the
rest of that run, even after you edit the file.

Keep the order of calls deterministic. Put filesystem reads, random choices
and external effects inside named steps. A crash between an effect and its
journal entry can repeat the step, so arrange for repeated execution to be
safe. For example, replace a generated report using a stable filename.
Changing the sequence of recorded calls produces `replay_diverged`.
Return JSON values from steps and use the public handles to pass agent or
board references between iterations.

## System health

Run `zero doctor` for local details and remedies. In Desktop and Web,
choose **Settings → System Health**. In the TUI choose **/settings → More →
System Health** and press **R** to recheck. A blocked check tells you what
needs attention. System Health covers the operating system, sandbox,
Python runtime and storage. See [Status](#check-status) for model,
media and MCP connections.

Use **Copy Diagnostics** (**C** in the TUI) or `zero doctor --json` for
a shareable report. Only check IDs, status, remedy IDs and selected
measurements are included. Credentials, local paths, free-form errors
and log text stay out of the report. Review any separate logs yourself
before sharing them.

## Storage and recovery

- `ZERO_HOME` defaults to `~/.zero`. `config.toml` holds settings and
  `models.toml` describes additional model servers. Use **Connections** for
  credentials. `SOUL.md` and `ZERO.md` hold personal instructions.
- `state/sessions/` contains session logs and saved outputs. Worktrees live
  under `worktrees/`. A result too large for the context can be read from
  its saved path. `zero job list` shows background jobs.
- Attach a file through the composer or `zero -p "Review this" --attach PATH`.
  `zero attachment list --session ID` shows the session’s attachments.
  `zero transcribe PATH` and `zero speak "Hello" --output reply.wav` use the
  configured media services.
- `zero server status` shows what is keeping the server active. It starts
  on demand and exits after an idle interval. Detached service and crash
  logs under `ZERO_HOME/logs/` rotate at 1 MiB, with two older files per log.

### Update an installed copy

The **Engine** runs sessions for every client. The **Desktop** version
identifies the window and its native integration. You can update the engine
even when your Desktop package needs a manual update.

| Where you are | Check versions and release notes | Apply the engine update |
| --- | --- | --- |
| Command line | `zero update --check` | `zero update` |
| Terminal app | `/update` or **/settings → More → Updates**, then **C** | **U** |
| Web | **Settings → Updates → Check for updates** | **Update & Restart** |
| Desktop | The same settings, or **Check for Updates…** in the File or tray menu | **Update & Restart** |

An available update also appears in the workbench rail. Automatic checks
run on use, at most once per 24 hours. Toggle them in Updates (**A** in
the TUI) or set `auto_check_updates = false` in `config.toml`.

Save editor changes, finish drafts, close drawer terminals and let active
turns, jobs, queued work and sign-ins finish first. A question parked for
your answer can wait across a compatible update. If ZERO reports busy
work, check `zero server status`, finish it and retry.

ZERO verifies the download before it stops the listeners. When the home
format changes, ZERO stages a copy and retains a backup. The engine
switches after the home commits. If interrupted, reopen ZERO to recover.
A browser with a draft can reload after you finish editing. For a stopped
home, `zero update --home PATH` updates only its stored data with the
current engine. `zero doctor --verify --home PATH` verifies it offline.

**Desktop shell updates** start in **Settings → Updates** inside Desktop.
Follow the action for your package, then reopen the app.

| Package | Action |
| --- | --- |
| Linux AppImage | **Update Desktop** replaces the portable image. |
| Debian package | **Get package** downloads a verified file and shows the package-manager command. |
| Unsigned macOS app | **Download .dmg** gives you the verified disk image. Quit ZERO and replace the copy in Applications. |
| Windows NSIS | **Update Desktop** starts the per-user installer and closes the app. |

If Desktop moved, launch it from its new location to register it again.
If the app is missing, reinstall the package to restore `zero app`.

### Remove an installation

To remove the command, finish active work, close clients, quit Desktop
from the tray and run

```sh
zero server stop
zero uninstall
```

`zero uninstall` closes the remaining Web listener for this home and
removes the registered command and its PATH changes. It keeps the
shared engine for a registered Desktop app. If the command was the only
owner, ZERO retires its engine files too.

Remove Desktop independently using the Windows uninstaller, the Linux
package manager or by removing the AppImage or macOS app. The command
keeps working. A moved or missing Desktop can retain its registration
and shared engine files. Both removal paths preserve `ZERO_HOME`,
including sessions, settings and credentials.

The CLI, workbench, terminal app and MCP adapter speak
[Protocol 14](../protocol/schema.json). The [MCP tool reference](../apps/mcp/prompts.md)
lists the exact parameter names and shapes for callers.

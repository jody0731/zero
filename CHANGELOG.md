# Changelog

## 0.8.0

### Start in one place and finish in another

- Install ZERO Desktop or the standalone command on Linux x86_64, Apple
  Silicon Macs and Windows x86_64. Both include the engine and share your
  sessions. Desktop can add the `zero` command to your PATH.
- Follow startup step by step on **Preparing ZERO**. Windows setup prepares
  the shared engine before first launch. Choose **On**, **System** or **Off**
  for logo animation in **General**.
- Summon Desktop with Ctrl/⌘+Shift+Space and open a project with Ctrl/⌘+O.
  Keep typing in your draft while the server wakes from idle.
  In Desktop and Web, inspect changes, stage individual Git hunks and run
  your own shell beside the conversation.
- In `zero tui`, switch sessions, search earlier work and follow agents,
  tasks and boards from the keyboard.
- Pin shortcuts to sessions and subagents above your projects. Arrange them
  independently of their original branches. Waiting sessions keep their
  place. Jump to a question with Alt+↓. Red dots in the side panel
  clear when you view the activity.
- On Windows, confirm the install location and choose whether to launch on
  **Finish**. Switch drives in the folder picker. Commands in `full` mode
  with network on and unrestricted writes use your regular Windows account
  and desktop. Newly installed commands can appear without a server restart.

### Choose where each task runs

- Start Ollama, LM Studio or llama-server locally and ZERO finds it.
  Connect another computer over SSH or LAN, sign in with ChatGPT or add
  an API key.
- Choose from live model directories. ZERO keeps the last successful
  listing for offline browsing and learns limits from model responses.
  Shortlist your everyday models across Desktop, Web and TUI.
- Open **Settings → Status** or run `zero status` to see which service
  handles search, voice, images and video. **Auto** prefers your model’s
  server and can use another connected service for a missing capability.
  Pick a specific source or turn a service off in **General**.
- Compare usage with the same token weights across models. When a call
  has no known dollar price, its cost appears as unavailable.

### Delegate work and review the result

- Type while dictating. Tap the microphone again to edit the draft.
  Sending during dictation waits for the last words to be confirmed.
- Follow formatted reasoning shared by the model alongside commands in
  **Activity**. Expand a recovered request to inspect its retry history.
  Agents can wait for a background job and read its output in one call.
- Turn on **Auto-speak** from **Overview → Session**. Hear the opening
  sentence while ZERO prepares the rest. Use **Stop** or start dictating
  to interrupt it.
- Give an agent its own Git checkout, a time or token limit and a required
  reply format. Follow the run in Orchestration or collect a structured
  result from the command line.
- Try a built-in review panel or write a Python workflow that runs agents
  in parallel, shares findings on a board and pauses for your decision.
  Check available file and network settings with `await work.agent_access()`
  before launching a group.
- Use `zero connect` to register ZERO with an MCP client. You can open
  the same session to see what the caller requested and answer questions.
- Choose `readOnly`, `workspace` or `full` independently of network access.
  By default, `workspace` with networking on lets the agent edit all project
  files, including `.git` and `ZERO.md`. Review edits to personal instructions
  and other changes outside the project.

### Maintain your installation

- Check host capabilities with `zero doctor` or System Health. Copy Diagnostics
  gives you a shareable report with selected measurements.
- Preview versions with `zero update --check`. Update the shared engine from
  any interface and the Desktop shell from Desktop. If an engine update is
  interrupted, reopen ZERO to resume recovery.

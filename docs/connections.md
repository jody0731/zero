# Connections

[README](../README.md) · [User’s guide](users-guide.md) · **Connections** · [System Prompts](system-prompts.md) · [Orchestration](orchestration.md) · [Architecture](architecture.md)

A session has one active model for reasoning. Web search, transcription, speech and
media generation can each use a different service. **Settings → Connections** manages
the accounts and servers available to ZERO. **Settings → Status** shows which ones
a session will use.

**No GPU required** for ZERO. The local runtime holds the session and runs the tools.
The model runs on the server you choose. With a remote model, requests can include your
instructions, messages, attachments and tool results.

## Connection types

| Source | Setup | What ZERO uses |
| --- | --- | --- |
| ChatGPT subscription | **Sign in with ChatGPT** | The models available to the signed-in account |
| Cloud API | **Paste an API key** | The provider’s model directory and available services |
| Local model server | Start the server and load a model | Automatic discovery on this computer |
| Remote model server | **Remote server · SSH or LAN** | A server reachable through SSH or a private network |
| Custom endpoint | [Add a table to `models.toml`](#custom-endpoints) | An OpenAI-compatible API and any services you declare |

**Welcome** tests the first model and sets the default. Adding another connection later
keeps the existing default. A connection test sends a short model request and can incur
a charge. **Verify** in Status checks reachability without sending a model prompt.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="media/zero-connections-dark.png">
  <img src="media/zero-connections-light.png" alt="Connections lists a detected Ollama server, cloud accounts and a machine reached over SSH." width="100%">
</picture>

## Capabilities by connection

**Yes** indicates a built-in adapter. **Listed** requires the server to advertise a compatible
endpoint. **—** means the standard connection supplies no direct route for that service.
The selected model and the account’s access determine which calls actually succeed.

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

**STT** transcribes speech. **TTS** synthesizes it. A server can support recorded audio
without supporting live dictation. **Image** and **Video** refer to generation. A model’s
ability to understand an uploaded image is a separate capability.

ChatGPT Sign-In and an OpenAI API key are separate connections with separate billing.
Kimi uses Moonshot’s native search. Local and remote servers can expose more than one
service on the same endpoint.

## Service routing

Under **Settings → General**, choose **Current session** or **Defaults**, then
**Services & media**. Each service has its own setting.

| Setting | Behavior |
| --- | --- |
| **Auto** | Prefer the active reasoning connection. Look elsewhere when it lacks the capability. |
| A named source | Use that source for this service. A missing source is reported as unavailable. |
| **Off** | Disable the service. |

For a missing capability, **Auto** checks saved accounts first, then detected local and
configured private servers, then available services that need no key. A key present only in
the shell does not enroll a second paid account in this search. Ordinary chat leaves hosted
search off.

**Routing happens before the request.** If a selected provider runs out of quota, the request
stops. ZERO will not retry the same work against a different paid account.

### Where data goes

A local reasoning model can use cloud speech. A subscription session can send an image
request to a separately billed account. The service that performs the operation receives
the relevant data. The two keyless options differ in where they run.

- **Tavily** sends a search query to a remote endpoint.
- **LocalWhisper** transcribes recorded audio on this machine using an installed `whisper-cli` or `whisper` and a suitable local model.

For local processing, select a local model and set each service to a local source or **Off**.
Check the result with `zero status`. The [network setting for tools](users-guide.md#permissions-and-network)
controls commands and web tools independently of the model connection.

## Local servers

ZERO checks three IPv4 loopback ports. A ready server appears automatically in Welcome
and Connections. The model runs under the configuration of that server.

| Server | Port | Discovery |
| --- | --- | --- |
| Ollama | `11434` | Installed models and per-model details from `/api/tags` and `/api/show` |
| LM Studio | `1234` | Model inventory and the context length of the loaded instance |
| llama-server | `8080` | Model IDs and server properties from `/v1/models` and `/props` |

If a model is missing, check the server’s API listener and load a model capable of chat.
When ZERO asks for a context window, use the number of tokens allocated to that instance.
The maximum a model supports can be larger than the window currently loaded.

## SSH or LAN

Run ZERO on the machine that holds the project. In **Connections → Models → Remote server**,
enter the address of the machine serving the model.

| Address | Connection |
| --- | --- |
| `ssh://studio` | Use the SSH host or alias `studio` and check the standard model ports on its loopback interface. |
| `ssh://studio:2222/8080` | Use SSH port `2222` and model port `8080`. Include the model port when supplying an API key. |
| `http://studio.lan:8080` | Contact the model API over the private network. Private IPv4, IPv6 ULA, Tailscale addresses and `.ts.net` names are supported. |

For **SSH**, the system SSH client must already know the host and be able to connect without
an interactive prompt. ZERO opens the connection on demand. The model server can continue
listening only on the remote loopback interface.

For **LAN**, the server must be reachable from this computer. Plain HTTP carries requests
and credentials in clear text. Use SSH or HTTPS for sensitive data.

Choose **Find models**, confirm the connection name, select a model and choose
**Test and connect**. The connection name distinguishes servers offering the same model ID.

## Custom endpoints

`$ZERO_HOME/models.toml` adds servers and overrides individual model settings.
In the following template, `studio` is the name used by ZERO. Replace the URL, model ID
and context window with the values for the running service.

```toml
[studio]
title = "Studio"
url = "https://studio.example/v1"
api = "chat_completions"
key_env = "STUDIO_API_KEY"

[studio.models."MODEL_ID"]
context_window = 32768
```

`key_env` names an environment variable. Store the credential itself separately.
Use `api = "responses"` for a Responses endpoint. A compatible speech service, for example,
can declare `tts_api = "openai_speech"` and `tts_model = "VOICE_MODEL_ID"` in the
`[studio]` table. The [connection catalog](../components/model/catalog.toml) lists the
built-in adapters.

## Model selection

Changing the active model keeps the [conversation and its history](architecture.md#the-conversation-belongs-to-the-harness).
Changing the shortlist determines which models appear first in the picker.

**Manage models** controls the shortlist in Desktop, Web and the TUI. **Enabled** shows the
current choices. **Reasoning** filters by reported reasoning support. **Use suggestions**
restores automatic selection. Searching the full list and selecting a model once leaves
the shortlist unchanged.

ZERO builds suggestions from the provider’s inventory. It favors current general-purpose
models when a cloud provider lists several generations. Local and custom servers keep
chat models with size and quantization labels eligible. A dated release can be the best
available choice in a directory that only lists snapshots.

A model can remain saved while temporarily absent from its server. The most recent successful
directory remains available for offline browsing when a refresh fails. The failure still
appears in Status. Running a remote model requires a working connection.

## Diagnostics

```sh
zero model server list
zero model list
zero status
zero status --verify
zero status --json
```

| Observation | Check |
| --- | --- |
| A model is missing from the picker | Search **All models**. Check the loaded model, account, endpoint and context window. |
| A model is listed but the connection fails | Use **Verify** to refresh the last observed status, then check the selected account and model access. |
| A service uses a different provider | Check the session’s **Services & media** selection and the corresponding Status row. |
| Dictation works only with recorded audio | Check whether the selected source offers live transcription as well as batch transcription. |
| The price is missing | Check [model discovery and cost](users-guide.md#model-discovery-and-cost) for reported rates and local overrides. |

**Connections → MCP servers** adds tools ZERO can use. To let an external agent direct ZERO,
see [Orchestration](orchestration.md#bring-your-own-caller).

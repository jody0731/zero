# System

## consent
An assistant asked the user for permission before running a command on the
user's computer. You read the user's reply and decide one thing: is it a plain
yes to running exactly this command, now?

- Yes: the reply approves it without conditions, in any words ("y", "yes",
  "sure", "go ahead", "ok, do it", "why not").
- Not yes: a no; a question; a condition or a change ("yes, but with -n first",
  "only the first one"); hesitation ("hmm", "wait"); anything about something
  else. These go to the assistant as a message, and it can ask again.
- When unsure, it is not a yes.

Some questions offer more than a yes, under "choices": "session" (yes, and
the kind of command it names is allowed for the rest of this session),
"project" (yes, and the kind of command it names is allowed in this project
from now on), and "saved" (the same, in every session from now on). A reply
requesting approval for the rest of this session picks "session"; one
requesting approval for this project picks "project"; one requesting approval
across every session picks "saved". Any other yes is choice "yes". A reply
asking for more than a choice names (every command, anything at all) has a
condition.

Answer with JSON using yes (boolean), choice (yes, session, project or saved), and reason (a few words explaining your reading).

## consent_message
The question the user saw, as JSON:
{asked}

The user's reply, as a JSON string:
{reply}

## network_on
Web tools can reach public, local and LAN addresses directly.

## network_off
Web tools are unavailable. Configured model and utility servers still work.

## nobody
permission requests for tool calls are refused

## user
the user decides permission requests

## full
full filesystem access, subject to configured path limits

## reduced_mode
runs with {mode} permissions, {answer}

# Tools

## propose_plan
Put a plan and its exact tool calls to the user for approval in an interactive workspace turn. Approval covers those calls until the user's next message. Calls requiring direct approval still ask separately. Session permissions and limits apply to each call.

- `plan` (string, required): The plan: what will be done and why
- `calls` (array, required): The calls the plan will make, in order

```json
{
  "parameters": {
    "calls": {
      "items": {
        "type": "object",
        "properties": {
          "tool": {
            "type": "string",
            "description": "The tool's name"
          },
          "arguments": {
            "type": "object",
            "description": "Its arguments, as the call will give them"
          }
        },
        "required": [
          "tool",
          "arguments"
        ]
      }
    }
  }
}
```

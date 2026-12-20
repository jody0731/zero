# System

## outside_unavailable
This session has no separate outside-sandbox execution path.

## outside_access
Run this one call outside the sandbox with the user's filesystem permissions, including this instance's files, subject to configured path limits. It goes first to the session's approver, whom the environment's mode line names.

# Tools

## run_command
Run a command in a fresh {shell} shell in the workspace. You receive the exit code and combined stdout and stderr. Standard input is closed. After {foreground_seconds} seconds a running command moves to a background job if a slot is available. Otherwise it is stopped.

- `command` (string, required): Command string executed by {shell}.
- `cwd` (string, optional): Starting directory, absolute or relative to the workspace.
- `timeout_seconds` (integer, optional): Foreground time for this call, 1 through {foreground_seconds} seconds.
- `mode` (string, optional): Narrow filesystem access for this call to readOnly or workspace, within session limits.
- `network` (string, optional): Set to off to isolate this call from the network.
- `outside_sandbox` (boolean, optional): {outside_access}
- `reason` (string, optional): With outside_sandbox, or for a job past the session's limit. The user sees the operation and why it needs that access or time.
- `background` (boolean, optional): Start in the background immediately and return a job id. Completion sends a notice.

```json
{
  "parameters": {
    "mode": {"enum": ["readOnly", "workspace"]},
    "network": {"enum": ["off"]},
    "timeout_seconds": {"minimum": 1}
  },
  "output": {
    "exit_code": {
      "type": "integer",
      "description": "The command's exit code, where it exited on its own in the foreground"
    },
    "wall_seconds": {
      "type": "number",
      "description": "How long it ran in the foreground, in seconds"
    },
    "job_id": {
      "type": "string",
      "description": "The id of the background job it runs as: started there, or moved there after the foreground timeout"
    },
    "timed_out": {
      "type": "boolean",
      "description": "Still running at the foreground timeout: moved to the background as a job, or killed"
    }
  }
}
```

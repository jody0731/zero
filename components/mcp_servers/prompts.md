# System

## instructions
MCP server instructions (in each server's own words):
{blocks}

## server_instructions
<mcp_instructions server="{server}">
{instructions}
</mcp_instructions>

## tool_description
From the MCP server "{server}". {execution} In its server's words: {description}

## sandboxed
Its process runs in a read-only sandbox with nothing writable and no network or connections. Its calls run without review.

## outside
Its process runs outside the sandbox. Each call goes first to {approver}. A remembered permission can cover this whole MCP server.

## no_description
(The server gives no description.)

## unprobed
(Not yet loaded. Its description and arguments load on first use.)

# Tools

## mcp_servers
List configured MCP servers, remove one by name or add one to ZERO's list, probe it once to cache its tools, resources, prompts, and instructions, and make it available immediately to sessions. Specify either command (local stdio; read-only sandbox by default unless outside_sandbox is true) or url (remote http or sse; requires network on), or copy an existing entry with from_agent (claude, codex, or opencode). Secret values in env or headers can reference ${VAR} placeholders backed by credentials (owner "mcp", ref_id "mcp:<name>", kind "service_secret"), and OAuth servers use auth "oauth" with sign-in via zero mcp login <name>.

- `action` (string, required): list, add or remove.
- `name` (string, optional): For add and remove, server name (1 to 32 letters, digits, - or _)
- `command` (string, optional): Local stdio executable to start
- `args` (array, optional): Arguments for the local command
- `env` (object, optional): Environment variables for the command (may use ${VAR} placeholders)
- `cwd` (string, optional): Working directory for the local command
- `url` (string, optional): Remote MCP server URL (http or sse; requires network on)
- `transport` (string, optional): Remote transport (http or sse)
- `headers` (object, optional): HTTP headers for the remote server (may use ${VAR} placeholders)
- `auth` (string, optional): Remote authentication mode (oauth)
- `oauth_scopes` (array, optional): OAuth scopes to request
- `oauth_client_id` (string, optional): Static OAuth client ID (optional when server supports DCR)
- `tools` (array, optional): Allowlist of tool names to expose
- `outside_sandbox` (boolean, optional): Run local stdio server outside the read-only sandbox
- `stateful` (boolean, optional): Isolate colliding sessions into dedicated per-session server copies
- `idle_seconds` (number, optional): Idle timeout in seconds before closing the server back to idle
- `from_agent` (string, optional): Copy an existing entry from another agent's configuration
- `source_name` (string, optional): Source server name when copying with from_agent under a new name

```json
{
  "parameters": {
    "action": {"enum": ["list", "add", "remove"]},
    "args": {
      "items": {
        "type": "string"
      }
    },
    "env": {
      "additionalProperties": {
        "type": "string"
      }
    },
    "transport": {
      "enum": [
        "http",
        "sse"
      ]
    },
    "headers": {
      "additionalProperties": {
        "type": "string"
      }
    },
    "auth": {
      "enum": [
        "oauth"
      ]
    },
    "oauth_scopes": {
      "items": {
        "type": "string"
      }
    },
    "tools": {
      "items": {
        "type": "string"
      }
    },
    "from_agent": {
      "enum": [
        "claude",
        "codex",
        "opencode"
      ]
    }
  },
  "output": {
    "name": {
      "type": "string",
      "description": "Added MCP server name"
    },
    "state": {
      "type": "string",
      "description": "Server state after probe"
    },
    "tools": {
      "type": "integer",
      "description": "Number of cached tools"
    }
  }
}
```

## read_mcp_resource
List or read resources from an MCP server. First use starts the selected server under its configured permissions.

- `action` (string, required): Whether to list resources or read one URI
- `server` (string, required): Name of the MCP server
- `uri` (string, optional): Exact resource URI to read (required when action is read)

```json
{
  "parameters": {
    "action": {
      "enum": [
        "list",
        "read"
      ]
    }
  },
  "output": {
    "server": {
      "type": "string",
      "description": "MCP server name"
    },
    "uri": {
      "type": "string",
      "description": "Resource URI when reading"
    }
  }
}
```

## get_mcp_prompt
List or render prompt templates from an MCP server. First use starts the selected server under its configured permissions.

- `action` (string, required): Whether to list prompts or render one
- `server` (string, required): Name of the MCP server
- `name` (string, optional): Prompt name to render (required when action is get)
- `arguments` (object, optional): String arguments for the prompt template

```json
{
  "parameters": {
    "action": {
      "enum": [
        "list",
        "get"
      ]
    },
    "arguments": {
      "additionalProperties": {
        "type": "string"
      }
    }
  },
  "output": {
    "server": {
      "type": "string",
      "description": "MCP server name"
    },
    "name": {
      "type": "string",
      "description": "Prompt name when rendering"
    }
  }
}
```

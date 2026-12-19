# System

## credentials_summary
Credentials: {count} saved ({storage}). The credentials tool takes secret values through a separate user input form. Connectors supply those values directly to the configured recipients.

# Tools

## credentials
Manage connection credentials. Connectors obtain saved values directly from the credential store. list and get return metadata. add and update open a masked form and return a receipt. delete requests approval to remove an API key. OAuth accounts use Sign in and Sign out.

- `action` (string, required): Operation to run on the credential store
- `ref_id` (string, optional): Exact credential reference for get or delete
- `query` (string, optional): Case-insensitive substring filter for list
- `owner` (string, optional): Exact credential owner filter for list
- `offset` (integer, optional): How many matching entries to pass over, default 0
- `limit` (integer, optional): Page size from 1 to 50, default 50
- `labels` (object, optional): For add or update: non-secret metadata and part names
- `input_form` (object, optional): For add or update: the user's masked form

```json
{
  "parameters": {
    "action": {
      "enum": [
        "list",
        "get",
        "add",
        "update",
        "delete"
      ]
    },
    "labels": {
      "additionalProperties": false,
      "required": [
        "ref_id",
        "kind",
        "label",
        "owner",
        "target",
        "url",
        "sites",
        "username",
        "description",
        "parts"
      ],
      "properties": {
        "ref_id": {
          "type": "string",
          "description": "For a model server, model:<server>"
        },
        "kind": {
          "type": "string",
          "enum": [
            "api_key",
            "oauth",
            "service_secret"
          ]
        },
        "label": {
          "type": "string"
        },
        "owner": {
          "type": "string",
          "description": "For model API keys, model"
        },
        "target": {
          "type": "string",
          "description": "Name of the configured connection"
        },
        "url": {
          "type": "string",
          "description": "Configured API URL"
        },
        "sites": {
          "type": "array",
          "items": {
            "type": "string"
          }
        },
        "username": {
          "type": "string"
        },
        "description": {
          "type": "string"
        },
        "parts": {
          "type": "array",
          "items": {
            "type": "string"
          },
          "description": "For model API keys, [\"api_key\"]"
        }
      }
    },
    "input_form": {
      "additionalProperties": false,
      "required": [
        "title",
        "instructions",
        "fields"
      ],
      "properties": {
        "title": {
          "type": "string",
          "description": "The user's connection setup task"
        },
        "instructions": {
          "type": "string",
          "description": "Why the connection needs this credential"
        },
        "fields": {
          "type": "array",
          "items": {
            "type": "object",
            "additionalProperties": false,
            "required": [
              "part",
              "label",
              "instructions"
            ],
            "properties": {
              "part": {
                "type": "string",
                "description": "One of labels.parts"
              },
              "label": {
                "type": "string",
                "description": "Readable name of the value"
              },
              "instructions": {
                "type": "string",
                "description": "How to find the value"
              }
            }
          }
        }
      }
    }
  }
}
```

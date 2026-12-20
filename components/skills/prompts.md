# System

## available
Skills: {count} available across {folders} (via skills).

## available_and_user_only
Skills: {count} available across {folders} (via skills, plus {user_only} user-invoked via /name).

## user_only
Skills: none available for model lookup across {folders} ({count} user-invoked via /name).

## none_installed
Skills: none installed in {folders}.

# Tools

## skills
List, search or read model-invocable skills. Read returns the complete SKILL.md, its folder and file list. Write replaces a skill in {folder} and updates sibling files by name. Changes take effect immediately.

- `action` (string, required): list by name glob, search names, descriptions and instructions by regex, read by name or write.
- `pattern` (string, optional): Case-insensitive glob for list (default "*") or required regex for search (up to 256 characters).
- `limit` (integer, optional): List returns 20 by default (up to 100), search 10 (up to 50).
- `name` (string, optional): Exact name for read and write. New names use lowercase letters, digits and single hyphens, up to 64 characters.
- `description` (string, optional): Summary for write, up to 1,024 characters.
- `instructions` (string, optional): SKILL.md body for write.
- `files` (object, optional): Relative file paths with text to save or null to remove.
- `compatibility` (string, optional): Programs and environment the skill uses.
- `reason` (string, optional): Reason for writing the skill.

```json
{
  "parameters": {
    "action": {"enum": ["list", "search", "read", "write"]},
    "files": {"additionalProperties": {"type": ["string", "null"]}}
  },
  "output": {
    "skills": {"type": "array", "items": {"type": "string"}},
    "total": {"type": "integer"},
    "name": {"type": "string"},
    "folder": {"type": "string"},
    "found_in": {"type": "string"}
  }
}
```

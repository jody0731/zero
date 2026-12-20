# System

## instruction_files
The memory tool edits your instruction files. You loaded their contents with comments omitted.
{files}

## other_files
Other agents have instruction files here: {files}.

# Tools

## memory
Edit SOUL.md (soul), the user’s ZERO.md (user), or ZERO.md in the workspace (project). readOnly refuses all edits. workspace applies project edits directly. Soul and user edits in workspace require approval of the exact diff in this call. full applies all three directly. Explicit writable directories limit every target. The result shows the updated file. New sessions load these files within {share} of the context limit.

- `target` (string, required): Instruction file to edit.
- `action` (string, required): Append text, replace a unique match or remove it.
- `text` (string, optional): For add, the text; for replace, what takes old_text's place
- `old_text` (string, optional): For replace and remove, the exact text, found once
- `heading` (string, optional): For add, the heading whose section it goes under
- `reason` (string, optional): Why the change

```json
{
  "parameters": {
    "target": {
      "enum": [
        "soul",
        "user",
        "project"
      ]
    },
    "action": {
      "enum": [
        "add",
        "replace",
        "remove"
      ]
    }
  }
}
```

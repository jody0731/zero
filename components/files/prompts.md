# System

## written_there
Files the file tools wrote or edited there: {paths}.

## changed_files
Changed since then, by something other than this turn: {paths} (this turn had read or written them).

## outside_unavailable
This session has no separate outside-sandbox execution path.

## outside_access
Request the user's filesystem permissions for this call, subject to explicit path limits. An out-of-scope write also requests this automatically. It goes first to the session's approver, whom the environment's mode line names.

# Tools

## read_file
Read numbered text lines, list a directory, view an image or inspect a PDF, Office file or archive. Select pages, slides, spreadsheet cells or archive members in place. Supply a path or a session attachment id. With limit omitted, text fits its share of the context's room.

- `path` (string, optional): File or directory, workspace-relative or absolute.
- `attachment_id` (string, optional): Session attachment id.
- `mode` (string, optional): inspect for structure and metadata, text for rich slices, render for PNG previews, ocr for image text.
- `pages` (string, optional): 1-based page/slide range (e.g. '1-3')
- `sheet` (string, optional): Spreadsheet sheet name
- `range` (string, optional): Spreadsheet range (e.g. 'A1:F30')
- `member` (string, optional): Archive member path
- `offset` (integer, optional): 1-based start line/paragraph/row
- `limit` (integer, optional): Max lines/paragraphs/rows
- `dpi` (integer, optional): Render DPI (72-200, default 150)
- `crop` (string, optional): Image crop 'x,y,width,height'
- `allow_over_limit` (boolean, optional): Store rendered previews past the soft cap. Goes first to the session's approver, whom the environment's mode line names
- `reason` (string, optional): With allow_over_limit: why

```json
{
  "parameters": {
    "mode": {
      "enum": [
        "inspect",
        "text",
        "render",
        "ocr"
      ]
    }
  },
  "output": {
    "size_bytes": {"type": "integer"},
    "kind": {
      "type": "string",
      "description": "Detected file kind"
    },
    "media_type": {
      "type": "string",
      "description": "Detected MIME type"
    },
    "mode": {
      "type": "string",
      "description": "Mode used"
    },
    "rendered_attachments": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Rendered PNG attachment IDs"
    },
    "path": {
      "type": "string",
      "description": "Path read"
    },
    "attachment_id": {
      "type": "string",
      "description": "Attachment ID read"
    }
  }
}
```

## write_file
Create a file and missing folders, or replace the entire contents of a file you have read. Replacement checks for changes since your last read.

- `path` (string, required): The file: relative to the workspace, or absolute
- `content` (string, required): The file's whole new content
- `outside_sandbox` (boolean, optional): {outside_access}
- `reason` (string, optional): With outside_sandbox: why the task needs it

## edit_file
Replace a unique occurrence of old_string with new_string, or every occurrence with replace_all. Matching accepts \n for CRLF files and preserves line endings. Changes since your last read or write cancel the edit.

- `path` (string, required): The file: relative to the workspace, or absolute
- `old_string` (string, optional): The exact text to replace
- `new_string` (string, optional): The text to put in its place
- `replace_all` (boolean, optional): Replace every occurrence of a single pair.
- `edits` (array, optional): Instead of a single pair, up to 100 old_string and new_string pairs applied in order. The file is written once after all match.
- `outside_sandbox` (boolean, optional): {outside_access}
- `reason` (string, optional): With outside_sandbox: why the task needs it

```json
{"parameters":{"edits":{"minItems":1,"maxItems":100,"items":{"type":"object","required":["old_string","new_string"],"additionalProperties":false,"properties":{"old_string":{"type":"string","minLength":1},"new_string":{"type":"string"}}}}}}
```

## present_file
Surface a file (`path` or `attachment_id`) to the user as a reference-only deliverable card (outside your media input). Snapshots workspace files within the size limit; for larger files, links the workspace path in place if the user declines snapshotting.

- `path` (string, optional): File path to present
- `attachment_id` (string, optional): Existing attachment ID to present
- `title` (string, optional): Display label
- `allow_over_limit` (boolean, optional): Snapshot past the soft cap. Goes first to the session's approver, whom the environment's mode line names
- `reason` (string, optional): With allow_over_limit: why

```json
{
  "output": {
    "delivery": {
      "type": "string",
      "description": "Always 'reference'"
    },
    "snapshotted": {
      "type": "boolean",
      "description": "Whether snapshotted into store"
    },
    "attachment_id": {
      "type": "string",
      "description": "Attachment ID if snapshotted"
    },
    "path": {
      "type": "string",
      "description": "Presented file path"
    },
    "name": {
      "type": "string",
      "description": "Display filename"
    },
    "media_type": {
      "type": "string",
      "description": "Detected MIME type"
    },
    "size_bytes": {
      "type": "integer",
      "description": "File size in bytes"
    }
  }
}
```

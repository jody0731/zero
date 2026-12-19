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
Read a file or session attachment. Text lines are numbered (12→text). offset starts at 1. An explicit limit returns whole lines. Without a limit the text fits its share of the context's room. Readable images attach for vision models.

- `path` (string, optional): The file: relative to the workspace, or absolute
- `offset` (integer, optional): The first line to read, from 1
- `limit` (integer, optional): How many lines to read
- `attachment_id` (string, optional): A session attachment ID to read

## write_file
Create a file and missing folders, or replace the entire contents of a file you have read. Replacement checks for changes since your last read.

- `path` (string, required): The file: relative to the workspace, or absolute
- `content` (string, required): The file's whole new content
- `outside_sandbox` (boolean, optional): {outside_access}
- `reason` (string, optional): With outside_sandbox: why the task needs it

## edit_file
Replace a unique occurrence of old_string with new_string, or every occurrence with replace_all. Matching accepts \n for CRLF files and preserves line endings. Changes since your last read or write cancel the edit.

- `path` (string, required): The file: relative to the workspace, or absolute
- `old_string` (string, required): The exact text to replace
- `new_string` (string, required): The text to put in its place
- `replace_all` (boolean, optional): Replace every occurrence
- `outside_sandbox` (boolean, optional): {outside_access}
- `reason` (string, optional): With outside_sandbox: why the task needs it

## inspect_file
Inspect a file's structure and metadata in place (`path` or `attachment_id`, no copy): PDF, Excel, Word, PowerPoint, images, audio/video, archives, and text.

- `path` (string, optional): File path (workspace-relative or absolute)
- `attachment_id` (string, optional): Session attachment ID

```json
{
  "output": {
    "kind": {
      "type": "string",
      "description": "Detected file kind"
    },
    "media_type": {
      "type": "string",
      "description": "Detected MIME type"
    },
    "size_bytes": {
      "type": "integer",
      "description": "File size in bytes"
    },
    "path": {
      "type": "string",
      "description": "Inspected path"
    },
    "attachment_id": {
      "type": "string",
      "description": "Inspected attachment ID"
    }
  }
}
```

## read_file_part
Read a bounded slice of a file in place (`path` or `attachment_id`): `mode='text'` for PDF/Office/spreadsheet/archive text and tables, `mode='render'` for PNG pages/slides/images, `mode='ocr'` for local OCR.

- `path` (string, optional): File path (workspace-relative or absolute)
- `attachment_id` (string, optional): Session attachment ID
- `mode` (string, optional): Mode: 'text' (default), 'render' (PNG), or 'ocr'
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
        "text",
        "render",
        "ocr"
      ]
    }
  },
  "output": {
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

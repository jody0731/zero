# Tools

## browser
Use an isolated browser. Snapshots return numbered element references (default 200). readOnly blocks input, back and tab changes. pause_for_sign_in opens a visible window and pauses capture.

- `action` (string, required): Operation to perform.
- `url` (string, optional): Page address for open or sign-in.
- `ref` (integer, optional): Numbered element in a snapshot for click, type or element capture.
- `snapshot_id` (integer, optional): Snapshot number that supplied ref.
- `selector` (string, optional): CSS selector for a snapshot or element capture.
- `snapshot_limit` (integer, optional): Maximum interactive elements to return.
- `scope` (string, optional): Area to capture.
- `detail` (string, optional): Image resolution preset.
- `region` (array, optional): Rectangle [x, y, width, height] for region capture.
- `fresh` (boolean, optional): Capture a new frame even if a previous frame is available.
- `coordinate` (array, optional): Pointer position [x, y] in capture pixels.
- `text` (string, optional): Text to type.
- `submit` (boolean, optional): Press Enter after typing.
- `key` (string, optional): Key or key combination to press.
- `direction` (string, optional): Scroll direction.
- `amount` (integer, optional): Positive scroll distance.
- `tab_action` (string, optional): List, switch, create or close a tab.
- `tab_index` (integer, optional): One-based tab number to switch to or close.
- `reason` (string, optional): Reason shown to the user for access or sign-in.
- `instructions` (string, optional): Sign-in steps for the user.

```json
{
  "parameters": {
    "action": {
      "enum": [
        "open",
        "snapshot",
        "screenshot",
        "click",
        "type",
        "press",
        "scroll",
        "back",
        "tabs",
        "pause_for_sign_in",
        "close"
      ]
    },
    "scope": {
      "enum": [
        "viewport",
        "element",
        "region",
        "full_page"
      ]
    },
    "detail": {
      "enum": [
        "standard",
        "high",
        "low"
      ]
    },
    "region": {
      "items": {
        "type": "integer"
      },
      "minItems": 4,
      "maxItems": 4
    },
    "coordinate": {
      "items": {
        "type": "integer"
      },
      "minItems": 2,
      "maxItems": 2
    },
    "direction": {
      "enum": [
        "up",
        "down"
      ]
    },
    "tab_action": {
      "enum": [
        "list",
        "switch",
        "new",
        "close"
      ]
    }
  },
  "output": {
    "snapshot_id": {
      "type": "integer",
      "description": "The latest number for referencing elements"
    },
    "url": {
      "type": "string",
      "description": "The page URL"
    },
    "title": {
      "type": "string",
      "description": "The page title"
    },
    "visible_text": {
      "type": "string",
      "description": "An excerpt of visible page text"
    },
    "elements": {
      "type": "array",
      "description": "The numbered interactive elements"
    },
    "element_count": {
      "type": "integer",
      "description": "The total number of interactive elements"
    },
    "tabs": {
      "type": "array",
      "description": "Browser tabs and the active tab"
    },
    "frame": {
      "type": "object",
      "description": "The screenshot origin, dimensions and coordinate scale"
    }
  }
}
```

## desktop
Launch and control apps on a virtual desktop under session permissions. Live desktop access requires approval in workspace and runs directly in full. Input coordinates use capture pixels. pause_for_sign_in uses the live surface.

- `action` (string, required): Operation to perform.
- `surface` (string, optional): Virtual session desktop (default) or the user’s live desktop.
- `scope` (string, optional): Area to capture.
- `detail` (string, optional): Image resolution preset.
- `region` (array, optional): Rectangle [x, y, width, height] for region capture.
- `fresh` (boolean, optional): Capture a new frame even if a previous frame is available.
- `command` (string, optional): Command to launch on the virtual desktop.
- `outside_sandbox` (boolean, optional): Request launch with the user’s filesystem permissions.
- `window_id` (string, optional): Window identifier from list_windows for focus or capture.
- `title` (string, optional): Window title to match for focus.
- `app` (string, optional): Application name to match for focus.
- `coordinate` (array, optional): Pointer position [x, y] in capture pixels.
- `from_coordinate` (array, optional): Drag start [x, y] in capture pixels.
- `to_coordinate` (array, optional): Drag end [x, y] in capture pixels.
- `direction` (string, optional): Scroll direction.
- `amount` (integer, optional): Positive scroll distance.
- `text` (string, optional): Text to type.
- `key` (string, optional): Key or key combination to press.
- `reason` (string, optional): Reason shown to the user for access or sign-in.
- `instructions` (string, optional): Sign-in steps for the user.

```json
{
  "parameters": {
    "action": {
      "enum": [
        "capture",
        "launch",
        "list_windows",
        "focus_window",
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type",
        "press",
        "pause_for_sign_in",
        "close"
      ]
    },
    "surface": {
      "enum": [
        "virtual",
        "live"
      ]
    },
    "scope": {
      "enum": [
        "window",
        "screen",
        "region",
        "all_displays"
      ]
    },
    "detail": {
      "enum": [
        "standard",
        "high",
        "low"
      ]
    },
    "region": {
      "items": {
        "type": "integer"
      },
      "minItems": 4,
      "maxItems": 4
    },
    "coordinate": {
      "items": {
        "type": "integer"
      },
      "minItems": 2,
      "maxItems": 2
    },
    "from_coordinate": {
      "items": {
        "type": "integer"
      },
      "minItems": 2,
      "maxItems": 2
    },
    "to_coordinate": {
      "items": {
        "type": "integer"
      },
      "minItems": 2,
      "maxItems": 2
    },
    "direction": {
      "enum": [
        "up",
        "down",
        "left",
        "right"
      ]
    }
  },
  "output": {
    "frame": {
      "type": "object",
      "description": "The screenshot origin, dimensions and coordinate scale"
    },
    "windows": {
      "type": "array",
      "description": "Visible windows and their bounds"
    },
    "window": {
      "type": "object",
      "description": "The window that was focused"
    },
    "pid": {
      "type": "integer",
      "description": "The launched app's process id"
    }
  }
}
```

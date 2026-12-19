"""Read and edit [tui] and [tui.keys] in the shared UTF-8 config.toml."""

import re
import tomllib
from pathlib import Path

from apps.tui import keybindings
from operating_system import home_lock
import paths
import settings
from settings import Setting, SettingsError

# Textual's own themes (8.2), offered after ZERO's auto, dark and light; named
# here, so a test can check the list against Textual's
TEXTUAL_THEMES = (
    "textual-dark", "textual-light", "ansi-dark", "ansi-light", "atom-one-dark",
    "atom-one-light", "catppuccin-frappe", "catppuccin-latte",
    "catppuccin-macchiato", "catppuccin-mocha", "dracula", "flexoki", "gruvbox",
    "monokai", "nord", "rose-pine", "rose-pine-dawn", "rose-pine-moon",
    "solarized-dark", "solarized-light", "tokyo-night",
)
SETTINGS = (
    Setting("theme", "TUI", "Theme", "auto", "choice",
            choices=("auto", "dark", "light", *TEXTUAL_THEMES)),
    # On (as Claude Code's and Codex's full screens): ZERO selects and
    # Ctrl+C copies, never on release; Shift+drag is the terminal's own
    # selection, and a click on a detached widget is dropped (Textual #6643).
    # Off: the terminal selects and no click reaches Textual. Read when zero
    # opens
    Setting("mouse", "TUI", "Mouse input",
            "on", "choice", choices=("off", "on")),
)
BY_NAME = {setting.name: setting for setting in SETTINGS}
# keys: an action's id → its keys, where the user changed them
DEFAULTS = {**{s.name: s.default for s in SETTINGS}, "keys": {}}


def _values(data, path, notes=None):
    table = data.get("tui", {})
    if not isinstance(table, dict):
        raise SettingsError(f"{path}: [tui] is a table")
    unknown = table.keys() - DEFAULTS.keys()
    if unknown and notes is not None:
        notes.append(paths.unknown_note(f"{path} [tui]", unknown))
    keys = table.get("keys", {})
    if not isinstance(keys, dict) or not all(isinstance(v, str) for v in keys.values()):
        raise SettingsError(f"{path}: [tui.keys] maps each action to a string")
    for action in keybindings.ACTIONS.keys() & keys.keys():
        if not keybindings.split(keys[action]):
            raise SettingsError(f"{path}: [tui.keys] {action} needs a key")
    values = {**DEFAULTS, "keys": dict(keys)}
    for name, setting in BY_NAME.items():
        if name in table:
            if problem := settings.check(setting, table[name]):
                raise SettingsError(f"{path}: {problem}")
            values[name] = table[name]
    return values


def _read(path):
    try:
        text = settings.read(path)
        return text, tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise SettingsError(f"can't read {path}: {error}") from error


def load(path=None, notes=None):
    path = Path(path) if path else paths.config_file()
    _, data = _read(path)
    return _values(data, path, notes)


def _lines(values):
    for key, value in sorted(values.items()):
        name = key if re.fullmatch(r"[\w-]+", key, re.ASCII) else settings.toml(key)
        yield f"{name} = {settings.toml(value)}\n"


def _rewrite(text, values, changes):
    """Match parsed TOML statements, including quoted headers with comments.
    Leave unrelated values, tables and multiline strings in place."""
    edits = {}
    fields = changes.keys() & BY_NAME.keys()
    if fields:
        edits["tui"] = {key: values[key] for key in fields if values[key] != DEFAULTS[key]}
    if "keys" in changes:
        edits["tui.keys"] = values["keys"]
    section = None
    parts = []
    for raw, parsed in settings.toml_statements(text):
        if raw.lstrip().startswith("["):
            section = "other"
            if parsed == {"tui": {}}:
                section = "tui"
            elif parsed == {"tui": {"keys": {}}}:
                section = "tui.keys"
            parts.append(raw)
            if additions := edits.pop(section, None):
                if not raw.endswith("\n"):
                    parts.append("\n")
                parts.extend(_lines(additions))
            continue
        if section == "tui" and parsed.keys() & changes.keys():
            continue
        if section == "tui.keys" and "keys" in changes and parsed:
            continue
        if section is None and "tui" in parsed and parsed["tui"].keys() & changes.keys():
            if parsed["tui"].keys() - changes.keys():
                raise SettingsError("Use a [tui] table to edit inline terminal settings.")
            continue
        parts.append(raw)
    for header, additions in edits.items():
        if additions:
            if parts:
                parts.append("\n" if parts[-1].endswith("\n") else "\n\n")
            parts.append(f"[{header}]\n")
            parts.extend(_lines(additions))
    return "".join(parts)


def _merge_keys(saved, before, after):
    """Reapply a shortcut edit to the latest file, including both sides of a move."""
    edited = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    merged = {key: value for key, value in saved.items() if key not in edited}
    merged.update({key: after[key] for key in edited if key in after})
    active = keybindings.current_keys(merged)
    for action in edited & active.keys():
        for key in active[action]:
            if keybindings.clashes(action, key, merged):
                raise SettingsError(f"{keybindings.pretty(key)} is already in use.")
    return merged


def save(changes, path=None, *, previous_keys=None, wait_seconds=home_lock.LOCK_WAIT_SECONDS):
    """Apply only this edit to the latest file while holding both writer locks."""
    path = Path(path) if path else paths.config_file()
    with home_lock.acquire_app_write_lock(path.parent, wait_seconds=wait_seconds), paths.changing(path):
        text, data = _read(path)
        current = _values(data, path)
        if previous_keys is not None and "keys" in changes:
            merged = _merge_keys(current["keys"], previous_keys, changes["keys"])
            changes = {**changes, "keys": merged}
        values = {**current, **changes}
        body = _rewrite(text, values, changes)
        try:
            saved = _values(tomllib.loads(body), path)
        except tomllib.TOMLDecodeError as error:
            raise SettingsError(f"Can't safely edit {path}: {error}") from error
        if saved != values:
            raise SettingsError(f"Can't safely edit [tui] in {path}")
        if body != text:
            settings.write(path, body)
        return saved

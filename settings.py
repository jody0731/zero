"""The settings engine: what config.toml may set, each setting checked, read
and written.

Each setting is declared once, by the part it belongs to, and the assembly
adds them all here when ZERO starts (`add`), in the order the settings view
lists them. The harness writes no default of its own: the assembly hands
each part its values from here.

config.toml sits in ZERO's config folder (paths.py). Its top-level settings
are ZERO's, with one writer, the server (the settings view sends each change
through it, `Config.set`); hand edits work too. A table in it is a face's own
(the full screen's [tui]): this module skips it and keeps it as it is. The
file states its format (`file_format`); a setting this ZERO doesn't know (a
newer one's, say) is reported, left out of the values and kept in the file.
"""

import io
import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock

import paths


@dataclass(frozen=True)
class Setting:
    """One setting: its group and label in the settings view (/settings), what
    holds without it, and what it takes. `kind`: "boolean" (true or false),
    "choice" (one of `choices`), "mode", "model", "string", "effort" (a native
    token or "default"), "int" (a number, `minimum` or more) or "number"
    (above 0); either at most `maximum`, where it has one (a share in percent,
    an API's own range). `unset_means`: what None means, where a setting can be
    left unset. `shown`:
    False for a setting the view leaves out (config.toml may still set it).
    `needs`: (value, feature) pairs, the feature of its model's API each value
    needs (model/features.py); `runs_on`: the setting that names that model,
    the session's model when it is unset. A value whose feature the model
    doesn't honour shows unavailable there, and is kept but not sent."""

    name: str
    group: str
    label: str
    default: object
    kind: str
    choices: tuple = ()
    minimum: int = 1
    maximum: int | None = None
    unset_means: str | None = None
    shown: bool = True
    needs: tuple = ()
    runs_on: str | None = None
    aliases: tuple = field(default=(), compare=False)
    switchable: bool = field(default=False, compare=False)
    empty_means_none: bool = field(default=False, compare=False)
    none_means_default: bool = field(default=False, compare=False)
    validate: object = field(default=None, compare=False)
    model_visible: bool = field(default=False, compare=False)


WIRE_FIELDS = (
    "name", "group", "label", "default", "kind", "choices", "minimum",
    "maximum", "unset_means", "shown", "needs", "runs_on",
)

# Every setting ZERO knows, in the settings view's order (add); by name; what
# holds without config.toml (model None: the model's default, model/); what
# the view lists. The "Limits" group is every session's limits, read at each
# use (LiveSettings), so a change reaches open sessions too
SETTINGS = []
BY_NAME = {}
DEFAULTS = {}
ALIASES = {}
SHOWN = []


def add(*declared):
    """Know these settings from now on, in the order added. Adding the same
    setting again changes nothing; another one by a known name is an error."""
    for setting in declared:
        if BY_NAME.get(setting.name) is setting:
            continue
        if setting.name in BY_NAME:
            raise ValueError(f"setting {setting.name!r} declared twice")
        SETTINGS.append(setting)
        BY_NAME[setting.name] = setting
    BY_NAME.clear()
    DEFAULTS.clear()
    ALIASES.clear()
    for setting in SETTINGS:
        BY_NAME[setting.name] = setting
        DEFAULTS[setting.name] = setting.default
        for alias in setting.aliases:
            ALIASES[alias] = setting.name
    SHOWN[:] = [s for s in SETTINGS if s.shown]


def default_limits():
    """A session's limits at their defaults: the "Limits" group, by name."""
    return {s.name: s.default for s in SETTINGS if s.group == "Limits"}


HEADER = (
    "# ZERO's settings. The settings view (/settings in zero) writes this file\n"
    "# and leaves out what is at its default; edits by hand work too.\n"
)
# config.toml's format, its first line (paths.FILE_FORMAT_KEY)
FILE_FORMAT = 1


class SettingsError(Exception):
    """config.toml can't be read, or a setting in it has a value no setting
    takes: none of it is taken, rather than half of it."""


def check(setting, value):
    """What is wrong with `value` for `setting` (a Setting, or its name);
    None if nothing."""
    if not isinstance(setting, Setting):
        setting = BY_NAME[ALIASES.get(setting, setting)]
    name = setting.name
    if value is None:
        if setting.unset_means or setting.none_means_default:
            return None
        return f"{name} needs a value"
    if setting.kind == "boolean":
        if not isinstance(value, bool):
            return f"{name} must be true or false"
    else:
        # A bool is an int in Python, and never a count of steps or minutes
        if isinstance(value, bool):
            return f"{name} has the wrong type"
        if setting.kind == "effort":
            if not is_effort(value) or value == "model_default":
                return f"{name} needs one thinking effort value"
        elif setting.kind in ("choice", "mode", "model", "service", "string"):
            if not isinstance(value, str) or not value.strip():
                return f"{name} has the wrong type"
            if setting.kind == "choice" and value not in setting.choices:
                return f"{name} is one of {', '.join(setting.choices)}"
        elif setting.kind == "int":
            if not isinstance(value, int):
                return f"{name} has the wrong type"
            if value < setting.minimum:
                return f"{name} must be {setting.minimum} or more"
            if setting.maximum is not None and value > setting.maximum:
                return f"{name} must be {setting.maximum} or less"
        else:
            if not isinstance(value, (int, float)):
                return f"{name} has the wrong type"
            if value <= 0:
                return f"{name} must be above 0"
            if setting.maximum is not None and value > setting.maximum:
                return f"{name} must be {setting.maximum} or less"
    if setting.validate is not None:
        return setting.validate(value)
    return None


def is_effort(value):
    """Whether this is an effort token, with no spaces or control characters."""
    return isinstance(value, str) and bool(value) and value.isprintable() and (
        not any(character.isspace() for character in value)
    )


def load(path=None, notes=None):
    """config.toml's settings over the defaults; no file, the defaults.
    Its tables are the faces' and left out. What this ZERO doesn't know of
    the file (a newer format, a setting it has no such name for) goes to
    `notes`, a list, when one is given."""
    return _load(Path(path) if path else paths.config_file(), notes)


def _load(path, notes):
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(DEFAULTS)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SettingsError(f"can't read {path}: {e}") from e
    told = notes if notes is not None else []
    found = data.pop(paths.FILE_FORMAT_KEY, FILE_FORMAT)
    if isinstance(found, int) and found > FILE_FORMAT:
        told.append(paths.newer_note(path, found, FILE_FORMAT))
    data = {name: value for name, value in data.items()
            if not isinstance(value, dict)}
    data = renamed(data)
    unknown = set(data) - set(DEFAULTS)
    if unknown:
        told.append(paths.unknown_note(path, unknown))
        data = {name: value for name, value in data.items()
                if name not in unknown}
    for name, value in data.items():
        problem = check(name, value)
        if problem:
            raise SettingsError(f"{path}: {problem}")
    return {**DEFAULTS, **data}


# Retired settings and their aliases are dropped on the next save.
RETIRED = (
    "bash_output_chars", "output_limit", "read_chars",
    "web_fetch_chars", "web_chars", "web_search_results", "web_results",
    "judge_model", "judge_thinking_effort", "judge_effort",
    "judge_silence_seconds", "judge_timeout", "judge_retries",
    "judge_reply_tokens", "judge_output_chars", "judge_outputs",
    "max_steps", "extra_steps", "step_grant",
    "standing_budget_minutes", "standing_budget_dollars", "max_seconds",
)
RETIRED_MODES = paths.RETIRED_MODES


class LiveSettings(Mapping):
    """The settings as they stand, read at each use: `current()`, ZERO's
    settings as the server holds them now (Config, which reads config.toml
    again when it changes), with `fixed` on top, an eval's or a test's own
    values (old names read as they are now). A session's limits are one of
    these, handed down by the assembly in place of a copy, so a change
    reaches every session, open ones too, at its next use; a call takes its
    value when it starts and keeps it. A setting `current()` lacks holds its
    default."""

    def __init__(self, current=None, fixed=None):
        self.current = current if current is not None else (lambda: DEFAULTS)
        self.fixed = renamed(dict(fixed or {}))

    def __getitem__(self, name):
        name = ALIASES.get(name, name)
        if name in self.fixed:
            return self.fixed[name]
        values = self.current()
        if name in values:
            return values[name]
        return DEFAULTS[name]

    def __iter__(self):
        return iter(self.snapshot())

    def __len__(self):
        return len(self.snapshot())

    def snapshot(self, keys=None):
        """Read requested settings together, refreshing only for live values."""
        if keys is None:
            return {**DEFAULTS, **self.current(), **self.fixed}
        names = {key: ALIASES.get(key, key) for key in keys}
        if all(name in self.fixed for name in names.values()):
            return {key: self.fixed[name] for key, name in names.items()}
        values = {**DEFAULTS, **self.current(), **self.fixed}
        return {key: values[name] for key, name in names.items()}

    def __repr__(self):
        return f"LiveSettings(fixed={self.fixed!r})"


# The offline updater owns the conversion. These names are absent from ALIASES.
COMMAND_RENAMES = (
    *((key, "command_foreground_seconds") for key in paths.RETIRED_COMMAND_DURATIONS),
    (paths.RETIRED_COMMAND_OUTPUT, "command_output_kept_chars"),
)


def renamed(values):
    """`values` under the settings' names as they are now; a new name beats
    its old one where a file has both; retired ones left out."""
    out = {ALIASES[name]: value for name, value in values.items()
           if name in ALIASES}
    out.update({name: value for name, value in values.items()
                if name not in ALIASES})
    result = {}
    for name, value in out.items():
        if name in RETIRED:
            continue
        setting = BY_NAME.get(name)
        if setting is not None and (
            (value is None and setting.none_means_default)
            or (setting.kind == "effort" and value == "model_default")
        ):
            value = setting.default
        result[name] = value
    return result


def save(values, path=None):
    """Write `values` to config.toml, leaving out what is at its default, and
    what this ZERO doesn't know of the file (its tables, a newer ZERO's
    settings) as it is; whole, and one writer at a time."""
    path = Path(path) if path else paths.config_file()
    with paths.changing(path):
        text = read(path)
        lines = [HEADER, f"{paths.FILE_FORMAT_KEY} = {FILE_FORMAT}\n"]
        for setting in SETTINGS:
            value = values.get(setting.name, setting.default)
            if value is not None and value != setting.default:
                lines.append(f"{setting.name} = {toml(value)}\n")
        lines.extend(unowned_toml(text))
        paths.write_whole(path, "".join(lines))


def unknown_settings(text):
    """Parsed top-level values this ZERO leaves to other readers."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    known = {*DEFAULTS, *ALIASES, *RETIRED, paths.FILE_FORMAT_KEY}
    return {name: value for name, value in data.items() if name not in known}


def toml_statements(text):
    """Split only at complete statements. Arrays and quoted strings can
    contain lines that look exactly like a section header or an assignment."""
    statement = []
    for line in io.StringIO(text):
        statement.append(line)
        raw = "".join(statement)
        try:
            parsed = tomllib.loads(raw)
        except tomllib.TOMLDecodeError:
            continue
        yield raw, parsed
        statement.clear()
    if statement:
        raise SettingsError("Incomplete TOML statement")


def unowned_toml(text):
    """Keep unowned root assignments and the table sections in their original form."""
    unknown = unknown_settings(text)
    tables = False
    for raw, values in toml_statements(text):
        if not tables and raw.lstrip().startswith("["):
            yield "\n"
            tables = True
        if tables or values.keys() & unknown.keys():
            yield raw


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def write(path, text):
    """The whole file in one move (paths.write_whole)."""
    paths.write_whole(path, text)


def sections(text):
    """A TOML file's text in pieces, each with its table's header line: the
    top-level keys first (header None), then each table."""
    pieces, header, lines = [], None, []
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("["):
            pieces.append((header, "".join(lines)))
            header, lines = line.strip(), []
        lines.append(line)
    pieces.append((header, "".join(lines)))
    return pieces


def toml(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, list)):
        # A JSON string is a TOML basic string, and a JSON list of strings,
        # numbers and yes/no values a TOML array
        return json.dumps(value, ensure_ascii=False)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return repr(value)


def stamp(path):
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


class Config:
    """config.toml as it stands, read again whenever the file changes, for
    the server: new sessions, the idle time, the settings view. A broken edit
    keeps the settings it had, and `error` says what is wrong; a file broken
    at the first read starts the server on the defaults, the error said."""

    def __init__(self, path=None):
        self.path = Path(path) if path else paths.config_file()
        self.lock = RLock()
        self.stamp = stamp(self.path)
        self.error = None
        # What the last read didn't know of the file (paths.unknown_note)
        self.notes = []
        try:
            self.values = _load(self.path, self.notes)
            for note in self.notes:
                print(f"ZERO's server: {note}", flush=True)
        except SettingsError as e:
            self.values = dict(DEFAULTS)
            self.error = str(e)
            print(f"ZERO's server: {e}; starting on the defaults", flush=True)
        # Published as one tuple so concurrent reads skip self.lock while unchanged.
        self._state = (self.stamp, self.values)

    def __call__(self):
        now = stamp(self.path)
        seen, values = self._state
        if now == seen:
            return values
        with self.lock:
            now = stamp(self.path)
            seen, values = self._state
            if now != seen:
                try:
                    notes = []
                    values = _load(self.path, notes)
                    self.notes = notes
                    self.error = None
                    self.values = values
                except SettingsError as e:
                    self.error = str(e)
                    print(f"ZERO's server: {e}; keeping the settings it had", flush=True)
                self.stamp = now
                self._state = (now, self.values)
            return self._state[1]

    def listing(self):
        """Every setting with its value, for the settings view: its name,
        group, label, default, kind, choices, minimum, unset_means, shown, needs and
        runs_on."""
        values = self()
        rows = []
        for s in SETTINGS:
            row = {field: getattr(s, field) for field in WIRE_FIELDS}
            row["choices"] = list(s.choices)
            row["needs"] = [list(pair) for pair in s.needs]
            row["value"] = values[s.name]
            rows.append(row)
        return rows

    def set(self, name, value):
        """Write one setting; what is wrong with it, or None once written."""
        name = ALIASES.get(name, name)
        if name not in BY_NAME:
            return f"no setting {name!r}"
        setting = BY_NAME[name]
        if value is None and setting.none_means_default:
            value = setting.default
        problem = check(name, value)
        if problem:
            return problem
        with self.lock:
            values = self()
            if self.error is not None:
                return "config.toml can't be read: fix it first"
            save({**values, name: value}, self.path)
            self.stamp = None
            self._state = (None, self.values)
            self()
        return None


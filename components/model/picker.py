"""Display choices for model pickers. Routing always uses the complete directory."""

import re
import tomllib

import paths
import settings
from components.model import connect, directory, servers
from components.model.limits import model_id
from components.model.providers.registry import priority
from operating_system import home_lock


# All models remain searchable. Only the automatic defaults use these
# structural hints, never admission, utility dispatch or saved preferences.
SNAPSHOT = re.compile(r"(?:^|[-_.])\d{4}(?:[-_]?\d{2}[-_]?\d{2})?(?=$|[-_:])")
SIZE = re.compile(r"(?:^|[-_:])(?:\d+x)?\d+(?:\.\d+)?b(?=$|[-_:])")
GENERATION = re.compile(r"[-_]v?(\d{1,3}(?:[.-]\d{1,3})*)(?=$|[-_:])")
SUBTIERS = {"lite", "mini", "nano", "small", "haiku"}
SPECIALTIES = {"embedding", "embeddings", "moderation", "transcribe", "transcription",
               "audio", "tts", "realtime", "image", "images", "video"}
SUGGESTION_LIMIT = 4


def frontier(server, rows, reasoning, limited):
    """Prefer advertised, current generalists, keeping peers of one generation together."""
    catalog = servers.catalog().get(server.name, {})
    brands = set(re.findall(r"[a-z]+", catalog.get("title", "").lower()))
    personal = not catalog or catalog.get("local_discovery")
    groups = {}
    for row in rows:
        vendor, _, name = row["id"].lower().rpartition("/")
        words = re.split(r"[-_.:]", name)
        if (row.get("retirement_at") or row.get("shutdown_date") or row.get("upgrade")
                or row.get("visibility", "list") != "list"):
            continue
        text = directory.capabilities(row).get("output", {}).get("text")
        specialty = SPECIALTIES.intersection(words) or set(row.get("utilities") or ()) - {"search"}
        if text is False or (specialty and not (text or row.get("reply_capable"))):
            continue
        # A personal deployment is itself a selection. On a public server
        # relax date, size, then reasoning/tool preferences as needed.
        rank = () if personal else (
            row["id"] in limited, bool(SUBTIERS.intersection(words) or SIZE.search(name)),
            bool(SNAPSHOT.search(name)),
        )
        groups.setdefault(rank, []).append((row, vendor, name, words))
    if not groups:
        return []

    pool = groups[min(groups)]
    names = {row["id"].lower() for row, *_ in pool}
    generations = {}
    numbered = set()
    eligible = []
    for row, vendor, name, words in pool:
        if name.endswith("-preview") and row["id"].lower().removesuffix("-preview") in names:
            continue
        family = vendor, words[0]
        version = ()
        tier = ""
        if match := GENERATION.search(name):
            # A tier can precede or follow its version. Compare generations
            # only within that tier, including hyphenated minor numbers.
            version = tuple(map(int, re.split("[.-]", match[1])))
            if "latest" not in words:
                numbered.add(family)
            tier = (name[:match.start()] + name[match.end():]).removesuffix("-preview")
            generations[family, tier] = max(version, generations.get((family, tier), ()))
        eligible.append((row, family, version, tier, "latest" in words))

    candidates = []
    for row, family, version, tier, alias in eligible:
        if alias and family in numbered:
            continue
        if version and version < generations[family, tier]:
            continue
        candidates.append((row, family, version))
    if not candidates:
        return []

    if personal:
        return [row["id"] for row, _, _ in candidates]

    # A branded family in a first-party inventory takes precedence over
    # adjacent families offered by the same provider.
    primary = [item for item in candidates if item[1][1] in brands]
    choices = primary or candidates
    identified = [item for item in choices if item[0]["id"] in reasoning or item[0].get("reply_capable")]
    ranked = sorted(identified or choices, key=lambda item: (
        not item[0].get("context_window"), not item[2], priority(item[0]),
    ))
    selected = ranked[:SUGGESTION_LIMIT]
    if len(ranked) > len(selected):
        _, family, version = selected[-1]
        if version:
            selected.extend(item for item in ranked[len(selected):2 * SUGGESTION_LIMIT] if item[1:] == (family, version))
    return [row["id"] for row, _, _ in selected]


def describe(server, listed):
    """Classify a fresh directory using passive evidence, without model probes."""
    prefix = connect.full_name(server.name, "")
    reasoning = []
    limited = set()
    candidates = []
    for row in listed:
        if not directory.is_reply_capable(row) or row.get("supported_methods") == []:
            continue
        facts = directory.capabilities(row)
        levels = directory.effort_values(directory.listed_efforts(row), subscription=server.uses_oauth)
        thinks = facts.get("reasoning") if levels is None else any(level != "none" for level in levels)
        if thinks:
            reasoning.append(row["id"])
        if thinks is False or facts.get("tool_calling") is False:
            limited.add(row["id"])
        candidates.append(row)
    if server.suggested_models is not None:
        ids = {row["id"] for row in listed}
        suggested = [model for model in server.suggested_models if model in ids]
    else:
        suggested = frontier(server, candidates, set(reasoning), limited)
    return {
        "suggested": [prefix + model for model in dict.fromkeys(suggested)],
        "reasoning": [prefix + model for model in dict.fromkeys(reasoning)],
    }


def _read(path):
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            text = stream.read()
    except FileNotFoundError:
        return "", {}
    data = tomllib.loads(text)
    choices = data.get("model_picker", {})
    if not isinstance(choices, dict):
        raise settings.SettingsError("[model_picker] must be a table in config.toml.")
    for name, models in choices.items():
        if not isinstance(models, list) or not all(map(model_id, models)) or len(set(models)) != len(models):
            raise settings.SettingsError(f"Use a list of unique model IDs for {name} in [model_picker].")
    return text, data


def preferences():
    """Read one consistent snapshot after the directory requests have completed."""
    try:
        _, data = _read(paths.config_file())
    except (OSError, ValueError, settings.SettingsError) as error:
        return {}, f"Could not read model preferences in config.toml. {error}"
    return data.get("model_picker", {}), None


def selection(name, snapshot):
    choices, error = snapshot
    saved = choices.get(name)
    result = {"saved": None if saved is None else [connect.full_name(name, model) for model in saved]}
    if error:
        result["error"] = error
    return result


def before_lookup(row, snapshot):
    """Before a directory read, show the saved list or just the known starters.
    Context-window overrides alone should not populate a cloud picker."""
    name = row["name"]
    catalog = servers.catalog().get(name, {})
    entry = servers.table().get(name, {})
    server = servers.ModelServer(name, entry, refresh=False)
    inventory = directory.inventory(server.metadata_connection()) if row["setup"] == "connected" else {}
    if server.suggested_models is not None or not catalog or catalog.get("local_discovery"):
        entries = [inventory.get(model, {"id": model}) for model in row["models"]]
    else:
        entries = list(inventory.values())
    suggested = describe(server, entries)["suggested"]
    return {**selection(name, snapshot), "suggested": suggested}


def for_setup(server, listed):
    """Apply the same choices during a first connection, before a key is saved."""
    saved = selection(server.name, preferences())["saved"]
    if saved is None:
        saved = describe(server, listed)["suggested"]
    enabled = set(saved)
    identifiers = {connect.full_name(server.name, row["id"]): row["id"] for row in listed}
    preferred = next((identifiers[name] for name in saved if name in identifiers), None)
    return [{**row, "in_picker": connect.full_name(server.name, row["id"]) in enabled,
             "recommended": row["id"] == preferred} for row in listed]


def with_preferences(row, snapshot):
    """Give each caller its own lists and apply choices after the shared lookup."""
    options = {key: list(models) for key, models in row.get("picker", {}).items()}
    options.update(selection(row["server"], snapshot))
    return {**row, "models": list(row["models"]), "picker": options}


def _edit(text, name, choices):
    """Edit the owned field, keeping unrelated tables and multiline strings intact."""
    newline = "\r\n" if "\r\n" in text else "\n"
    field = (f"{settings.toml(name)} = {settings.toml(choices[name])}{newline}"
             if name in choices else "")
    section = None
    parts = []
    for raw, parsed in settings.toml_statements(text):
        if raw.lstrip().startswith("["):
            section = parsed == {"model_picker": {}}
            parts.append(raw)
            if section and field:
                if not raw.endswith("\n"):
                    parts.append(newline)
                parts.append(field)
                field = ""
        elif section and name in parsed:
            continue
        elif section is None and "model_picker" in parsed:
            # Dotted keys and inline tables cannot be reopened with a header.
            if choices:
                parts.extend(f"model_picker.{settings.toml(server)} = {settings.toml(ids)}{newline}"
                             for server, ids in choices.items())
                choices = {}
                field = ""
        else:
            parts.append(raw)
    if field:
        if text:
            parts.append(newline if text.endswith("\n") else newline * 2)
        parts.extend(("[model_picker]" + newline, field))
    return "".join(parts)


def _local_ids(name, models):
    if models is None:
        return None
    prefix = connect.full_name(name, "")
    if not isinstance(models, list) or not all(
        isinstance(model, str) and model.startswith(prefix) and model_id(model[len(prefix):])
        for model in models
    ) or len(set(models)) != len(models):
        raise settings.SettingsError(f"Choose unique model IDs from {name}.")
    return [model[len(prefix):] for model in models]


def save(name, previous, models):
    """Null restores automatic selection. An empty list deliberately hides all."""
    try:
        _update(paths.config_file(), name, previous, models)
    except (OSError, ValueError, home_lock.HomeLockBusy, settings.SettingsError,
            servers.ModelServerError) as error:
        return str(error)
    return None


def _update(path, name, previous, models):
    with home_lock.acquire_app_write_lock(path.parent, wait_seconds=1), paths.changing(path):
        if not isinstance(name, str) or name not in servers.table():
            raise settings.SettingsError("Choose a configured model server.")
        before, selected = _local_ids(name, previous), _local_ids(name, models)
        text, data = _read(path)
        choices = data.setdefault("model_picker", {})
        current = choices.get(name)
        if current == selected:
            return
        if current != before:
            raise settings.SettingsError("This model list changed elsewhere. Reopen it before saving.")
        if selected is None:
            choices.pop(name)
        else:
            choices[name] = selected
        body = _edit(text, name, choices)
        parsed = tomllib.loads(body)
        parsed.setdefault("model_picker", {})
        if parsed != data:
            raise settings.SettingsError("Could not safely update [model_picker] in config.toml.")
        settings.write(path, body)

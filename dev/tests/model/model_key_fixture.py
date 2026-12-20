"""Disposable models and a provider-side request counter for the settings apps."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
import os
import time

import paths
from fake_server import FakeServer
from first_party import chat_metadata
from credential_fixtures import saved_model_key, seed_model_key
from components.model import servers
from protocol import entries as wire_entries

DEFAULT_MODEL = "deepseek/swift"
SAVED_KEY = "synthetic-deepseek-existing"
NEW_KEY = "synthetic-openai-first-save"
REPLACEMENT_KEY = "synthetic-openai-replacement"
RETRY_KEY = "synthetic-openai-retry"
EMPTY_KEY = "synthetic-openai-empty"
FIRST_MODELS = ("account/first-model", "first-preview")
ROTATED_MODELS = ("account/rotated-model", "rotated-preview")
UPDATED_MODELS = ("account/updated-model", "updated-preview")
RETRIED_MODELS = ("account/retried-model", "retry-preview")
EXISTING_MODEL = "deepseek/existing-account-model"
EVIDENCE = os.environ.get("ZERO_MODELS_EVIDENCE")


@contextmanager
def model_key_fixture(monkeypatch):
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-environment-only")

    tried = set()

    def openai_models(header):
        key = (header or "").removeprefix("Bearer ")
        if key == RETRY_KEY:
            if key not in tried:
                tried.add(key)
                return {"code": "directory_unavailable",
                        "message": f"Try again for {RETRY_KEY}"}
            return RETRIED_MODELS
        if key == REPLACEMENT_KEY:
            if key not in tried:
                tried.add(key)
                return ROTATED_MODELS
            return UPDATED_MODELS
        return {NEW_KEY: FIRST_MODELS, EMPTY_KEY: ()}.get(key)

    with ExitStack() as stack:
        answers = {
            "deepseek": ("swift", "existing-account-model"), "openai": (),
            "ollama": ("local-model",), "google": ("cloud-model",),
            "local": ("another-local-model",), "private": ("private-model",),
        }
        providers = {
            name: stack.enter_context(FakeServer(
                models=models,
                models_for_key=openai_models if name == "openai" else None,
            ))
            for name, models in answers.items()
        }
        lines = [f'[{name}]\nurl = "{provider.url}"\n'
                 for name, provider in providers.items()]
        lines[0] += 'context_window = 65536\nkey_env = "DEEPSEEK_API_KEY"\n'
        lines[1] += 'context_window = 32768\nkey_env = "OPENAI_API_KEY"\n'
        lines[3] += 'key_env = "GEMINI_API_KEY"\n'
        lines[-1] += 'key_env = "PRIVATE_MODEL_API_KEY"\n'
        paths.models_file().write_text("\n".join(lines))
        paths.config_file().write_text(f'model = "{DEFAULT_MODEL}"\n')
        seed_model_key("deepseek", SAVED_KEY, providers["deepseek"].url)
        yield providers


@contextmanager
def context_picker_fixture(monkeypatch):
    """Route the canonical OpenAI test provider to loopback with a mix of reported and unknown limits."""
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)
    with FakeServer(models=["prism", "prism-small", "unknown-preview"],
                    key=NEW_KEY, model_metadata=lambda name, seen: {
                        **chat_metadata(name),
                        "thinking": True if name == "unknown-preview" else None,
                        "retirement_at": "2027-01-20" if name == "prism-standard" else None,
                    }) as cloud:
        with FakeServer(models=["starter", "unknown"],
                        windows={"starter": 65_536}) as local:
            catalog = servers.catalog()
            monkeypatch.setitem(servers.CACHE, "shipped", {
                **catalog, "openai": {**catalog["openai"], "url": cloud.url},
            })
            paths.models_file().write_text(
                f'[mine]\nurl = "{local.url}"\n'
                '[ollama]\nurl = "http://127.0.0.1:1/v1"\n',
            )
            paths.config_file().write_text('model = "mine/starter"\n')
            yield cloud, local


def picker_directory():
    """A large loopback roster with three suggestions, a retired sibling and a small reasoning model."""
    models = ["prism-flex", "prism", "prism-flash", "prism-standard", "prism-small",
              "classic", "classic-fast", "speech-preview", "special-search-api",
              *(f"snapshot-{year}-12-15" for year in range(2000, 2062)),
              *(f"community/long-context-instruction-tuned-reviewer-{size}" for size in ("8B", "32B"))]
    return FakeServer(models=models, model_metadata=lambda name, seen: {
        **chat_metadata(name), "supported_reasoning_levels": ["high"] if name in models[:5] else [],
        "retirement_at": "2027-01-20" if name == "prism-standard" else None,
    })


def seed_model_picker_session(connection, workspace):
    workspace.mkdir()
    reply = connection.send("Prepare the model picker.", workspace=str(workspace))
    session = reply["session"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if any(wire_entries.entry_type(row) == "sessions/turn_end"
               for row in connection.read(session)["records"]):
            return session
        time.sleep(0.05)
    raise AssertionError("The synthetic session did not settle.")


def screenshot_path(name):
    if EVIDENCE:
        root = Path(EVIDENCE)
        root.mkdir(parents=True, exist_ok=True)
        return root / name
    return None

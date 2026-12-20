"""Puts ZERO's folder on the path and shares the test helpers.

Run these tests in their own pytest process. Another copy of ZERO has the same
module names (`core`, `sessions`, `server`), and in a shared run Python would
hand these tests whichever copy was imported first, so the guard below stops
the run instead of letting these tests pass on another copy's code.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(HERE))
# Each component's tests sit in a folder of their own, and some borrow another
# folder's by module name (from test_runtime import ...)
for folder in sorted(Path(__file__).resolve().parent.iterdir()):
    if folder.is_dir() and folder.name != "__pycache__":
        sys.path.insert(1, str(folder))

import assembly
from dev import lab
from dev.evalkit.scripted import ScriptedModel
from core.replay import replay
from helpers import attach_ask_when, kept
from scratch_folders import (
    HOME_TESTS, TMP_TESTS, clear_stale, scratch_folder,
)

if Path(assembly.__file__).resolve().parent != HERE:
    pytest.exit(
        f"these tests got {assembly.__file__}: run them in their own pytest "
        f"process (python -m pytest {HERE})",
        returncode=4,
    )


def assert_entry_replay(session, log):
    assert replay(log.records()) == session.entries


@pytest.fixture(scope="session")
def lab_dir():
    folder = lab.directory()
    if folder is None:
        pytest.skip("External lab unavailable. Set ZERO_LAB_DIR to run this integration.")
    assert folder.is_dir(), f"Missing configured lab at {folder}"
    return folder


@pytest.fixture(scope="session")
def lab_tools(lab_dir, tmp_path_factory):
    """Run the lab's relative imports against this checkout, even if an old src still exists."""
    folder = tmp_path_factory.mktemp("tools") / "agents/zero"
    (folder / "scripts").mkdir(parents=True)
    (folder / "src").symlink_to(HERE, target_is_directory=True)
    return folder


@pytest.fixture(scope="session")
def lab_evals(lab_dir, lab_tools):
    return shutil.copytree(lab_dir / "evals", lab_tools / "evals",
                           ignore=shutil.ignore_patterns("results", "__pycache__", ".pytest_cache"))


@pytest.fixture(scope="session")
def inspect_prompts(lab_dir, lab_tools):
    inspector = shutil.copy2(lab_dir / "scripts/prompts", lab_tools / "scripts")

    def run(*args):
        return subprocess.check_output([inspector, *args], text=True)

    return run


@pytest.fixture
def proof_checkout(lab_dir, lab_evals, tmp_path, monkeypatch):
    """The offline proof drivers hash a Git subtree and launch its CLI in a child process."""
    from dev.release_parity import source_paths

    repo = tmp_path / "proof-checkout"
    folder = repo / "agents/zero"
    (folder / "scripts").mkdir(parents=True)
    (repo / "scripts").symlink_to(lab_dir.parents[1] / "scripts", target_is_directory=True)
    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    shutil.copy2(lab_dir / "scripts/zero-dev", folder / "scripts")
    shutil.copytree(lab_evals, folder / "evals")
    for relative in source_paths(HERE, include_development=True):
        dest = folder / "src" / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HERE / relative, dest)
    for args in (["init", "-q"], ["add", "--", "agents/zero/src"],
                 ["-c", "user.name=Tester", "-c", "user.email=tester@example.invalid",
                  "commit", "-qm", "Offline proof inputs"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    monkeypatch.setenv("ZERO_LAB_DIR", str(lab_dir))
    return folder


@pytest.fixture
def scripted(tmp_path):
    """scripted(script, mode="workspace", ask=..., ask_when=fn,
    instructions=Instructions(...), keep_sandbox=False,
    hooks=[...], fallback=[...], fallback_model="scripted-spare", **limits).

    `ask` None means nobody is there to ask. `fallback` is the fallback
    model's script, kept as session.scripted_fallback. `hooks` are added
    after the profile's own. No
    SOUL.md or ZERO.md unless given, so the user's never reaches a test; no
    skills unless given (`skills`, a SkillFolders).
    """

    sessions = {}

    def make(
        script,
        mode="workspace",
        ask=None,
        ask_when=None,
        instructions=None,
        keep_sandbox=False,
        hooks=(),
        log=None,
        fallback=None,
        fallback_model="scripted-spare",
        skills=None,
        network="on",
        **limits,
    ):
        # Rebuilding retires the earlier in-memory instance of the same log
        if log is not None and log.path in sessions and log.path.exists():
            earlier = sessions[log.path]
            assert_entry_replay(earlier, log)
        model = ScriptedModel(script)
        options = {}
        spare = ScriptedModel(fallback) if fallback is not None else None
        if spare is not None:
            options.update(fallback_model=fallback_model, fallback_client=spare)
        session = assembly.make_session(
            "scripted",
            tmp_path / "trajectories",
            client=model,
            mode=mode,
            network=network,
            ask=ask,
            limits={"model_retry_seconds": 0, **limits},
            workspace=tmp_path / "workspace",
            instructions=instructions,
            box=kept if keep_sandbox else None,
            log=log,
            skills=skills,
            **options,
        )
        attach_ask_when(session, ask_when)
        session.hooks.hooks.extend(hooks)
        session.scripted_fallback = spare
        sessions[session.log.path] = session
        return session, model

    yield make
    for session in sessions.values():
        if session.log.path.exists():
            assert_entry_replay(session, session.log)



@pytest.fixture(scope="session", autouse=True)
def stale_cleared():
    """What a cut-off run left under the tests' parents goes at the next."""
    clear_stale(TMP_TESTS, "home")
    clear_stale(TMP_TESTS, "socket")
    clear_stale(TMP_TESTS, "runtime")
    clear_stale(HOME_TESTS, "visible")
    clear_stale(HOME_TESTS, "workspace")


@pytest.fixture
def visible_dir():
    """A folder the sandbox can see, in the home, so a test of what it stops
    can't pass by accident."""
    folder = scratch_folder(HOME_TESTS, "visible")
    yield folder
    shutil.rmtree(folder)


@pytest.fixture(autouse=True)
def no_real_unit(monkeypatch):
    """A test that starts a systemd unit names a throwaway one: a home's
    own, `zero-server` or `zero-server-<hash>`, is the user's, and a test must
    never start or meet it."""
    import client.launcher as launcher

    unit_command = launcher.unit_command

    def guarded(paths, unit, argv):
        if unit.startswith("zero-server"):
            pytest.fail(f"a test started the real {unit}; pass unit=...")
        return unit_command(paths, unit, argv)

    monkeypatch.setattr(launcher, "unit_command", guarded)


@pytest.fixture(autouse=True)
def no_real_trash(monkeypatch):
    """A deleted session goes to ZERO's own trash folder in tests, never the
    desktop's (`gio trash`)."""
    from server import trash

    monkeypatch.setattr(trash, "GIO", None)


# What the tests' Ollama runs with: the window is the server's own setting,
# which a user gives in models.toml
TEST_MODELS = """[ollama]
api = "chat_completions"
context_window = 32768
models.scripted.reasoning_efforts = ["minimal", "low", "medium", "high", "xhigh", "max"]
"""


def own_home(folder):
    """A ZERO home of the test's own, with the Ollama window the scripted
    sessions run on."""
    from paths import prepare_home

    folder.mkdir(mode=0o700, exist_ok=True)
    prepare_home(folder)
    (folder / "models.toml").write_text(TEST_MODELS)
    return folder


@pytest.fixture(autouse=True)
def own_config(tmp_path_factory, monkeypatch):
    """ZERO's home is the test's own, so a session made the server's way
    never writes the user's ZERO.md or reads their keys or servers; beside
    the test's tmp_path, which stays the test's alone."""
    top = own_home(tmp_path_factory.mktemp("zero-home"))
    for name in ("ZERO_CUSTODY_DIR", "ZERO_APP_NAME", "ZERO_DEVICE_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ZERO_HOME", str(top))
    monkeypatch.setenv("ZERO_CUSTODY_BACKEND", "local_file")
    # Tests run in their own sessions, even when started from a ZERO command.
    monkeypatch.delenv("ZERO_SESSION_ID", raising=False)
    # The agents' shared skills folder is the test's own too: a session made
    # the server's way finds the user's skills there
    import paths

    monkeypatch.setattr(paths, "shared_skills_folder",
                        lambda: top / "shared-skills")


@pytest.fixture(autouse=True)
def loopback_directory(monkeypatch):
    """Unit tests see no personal inference servers. Integration fixtures supply their own ports."""
    from operating_system import model_links

    actual = model_links.listening
    monkeypatch.setattr(model_links, "listening", lambda ports: set())
    return actual


@pytest.fixture(autouse=True)
def isolated_utility_fixtures(monkeypatch):
    from components.model.apis import credentials
    from credential_fixtures import fixture_key, utility_credentials

    resolve = credentials._configured_key

    def key_for(service):
        return fixture_key(service) or resolve(service)

    monkeypatch.setattr(credentials, "_configured_key", key_for)
    yield
    utility_credentials.clear()


@pytest.fixture
def paths(tmp_path, monkeypatch):
    """ZERO's home, the test's own and short: a Unix socket's path can't pass
    107 bytes, and the socket is in the home's run/."""
    from paths import Paths

    top = own_home(scratch_folder(TMP_TESTS, "home"))
    monkeypatch.setenv("ZERO_HOME", str(top))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    yield Paths()
    shutil.rmtree(top, ignore_errors=True)


@pytest.fixture
def update_interrupted_home(paths):
    """Exercise the offline update on a stopped runtime with a real log/SQLite gap."""
    import json
    import sqlite3
    from contextlib import closing

    import home_update

    def update():
        marker = paths.home / "format.json"
        marker.write_text(json.dumps({**json.loads(marker.read_bytes()), "store_format": 13}))
        with closing(sqlite3.connect(paths.db)) as db:
            db.execute("PRAGMA user_version = 13")
        return home_update.update(paths.home)

    return update


@pytest.fixture
def make_runtime(paths, tmp_path):
    """make_runtime(models): a Runtime whose sessions get their scripted model by
    the session's title (its first message), on the server's own profile."""

    from server.main import build_runtime
    from paths import models_file

    # Recovery scripts have no compaction reply; give the full tool set room.
    models_file().write_text(TEST_MODELS.replace("32768", "65536"))
    runtimes = []

    def make(models):
        # A new runtime replaces the old process; check it before retiring it
        for runtime in runtimes:
            for session in runtime.live.values():
                if session.log.path.exists():
                    assert_entry_replay(session, session.log)
        runtimes.clear()

        workspace = tmp_path / "workspace"
        workspace.mkdir(exist_ok=True)

        def session(sid, info, log=None, ask=None):
            return assembly.server_session(
                paths,
                sid,
                info,
                log=log, ask=ask,
                client=models[info["title"]],
                instructions=None,
            )

        runtime = build_runtime(paths, session, model="scripted")
        runtimes.append(runtime)
        return runtime

    yield make
    latest = {
        s.log.path: s for r in runtimes for s in r.live.values()
    }
    for session in latest.values():
        if session.log.path.exists():
            assert_entry_replay(session, session.log)


@pytest.fixture(autouse=True)
def no_real_web(monkeypatch):
    """No test reaches the network through the web tools: a session's own
    web refuses every request and resolves no name."""
    import httpx2

    import components.web.tool as web
    from components.model import directory
    from components.model.providers import registry
    from first_party import endpoint

    def offline(request):
        raise httpx2.ConnectError("tests have no network", request=request)

    upstream = httpx2.HTTPTransport.handle_request
    hosts = {httpx2.URL(server["url"]).host for server in registry.templates().values()
             if not server.get("local_discovery")} | {"chatgpt.com"}

    def isolated(transport, request):
        if request.url.host in hosts:
            return endpoint(request) or offline(request)
        return upstream(transport, request)

    orig_web = web.Web

    def offline_web(*args, **options):
        if len(args) < 1:
            options.setdefault("transport", httpx2.MockTransport(offline))
        return orig_web(*args, **options)

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", isolated)
    monkeypatch.setattr(directory, "read_server_version", lambda url: None)
    monkeypatch.setattr(web, "Web", offline_web)


@pytest.fixture
def discovered(no_real_web, monkeypatch):
    """Offline callers can start from a previously retrieved provider snapshot."""
    from first_party import discover

    from components.model import servers

    for name in ("openai", "deepseek", "google", "openrouter"):
        monkeypatch.setenv(servers.find(name).key_env, "offline-fixture")
        discover(name)
    return discover


# Every reply and event a server sends in any test, held to the protocol's
# strict schema (protocol/schema.py's `strict`): a field it doesn't declare,
# a column of the store's say, fails the test that made the server send it
_STRICT = {}


def _strict_validator(key):
    import jsonschema

    from protocol import schema

    if "root" not in _STRICT:
        _STRICT["root"] = schema.strict(schema.build())
    if key not in _STRICT:
        root = _STRICT["root"]
        _STRICT[key] = jsonschema.Draft202012Validator(
            {"$ref": f"#/$defs/{key}", "$defs": root["$defs"]})
    return _STRICT[key]


@pytest.fixture(autouse=True)
def replies_fit_the_schema(monkeypatch):
    from protocol import messages, schema
    from server.server import Server

    off_schema = []

    def check(name, reply, kind):
        if not isinstance(reply, dict):
            off_schema.append(f"{name}: a {type(reply).__name__}")
            return
        if reply.get("ok") is False:
            key = "error"
        elif name in messages.MESSAGES:
            key = schema.key(name) + ("." + kind if kind == "event" else ".reply")
        else:
            return
        errors = [f"{name} ({kind}): {e.json_path} {e.message}"
                  for e in _strict_validator(key).iter_errors(reply)]
        off_schema.extend(errors[:3])

    monkeypatch.setattr(Server, "reply_check", staticmethod(check))
    yield
    assert not off_schema, off_schema[:10]

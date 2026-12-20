"""API servers, their keys, empty replies, tokens in the log; DeepSeek as
the default model, replies that didn't complete (by each API's contract,
whatever the server).

No test reaches a real API: the model is scripted, and credential fixtures live
in a temporary home.
"""

from helpers import wire_history

import pytest
from helpers import run_bash, saved_turn, tool_results

import components.model.servers as servers
import paths as where
from fake_server import FakeServer
from credential_fixtures import seed_model_key
import assembly
import components.sandbox.sandbox as sandbox
from core import loop
from dev.evalkit.scripted import ScriptedModel

DEEPSEEK = "deepseek/swift"


@pytest.fixture
def no_real_key(tmp_path, monkeypatch):
    """No key in the environment, and an empty keys file in its place."""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    return where.custody_dir()


def bash(command):
    return {"tools": [("run_command", {"command": command})]}


# ---------------------------------------------------------------- servers


@pytest.mark.parametrize(
    "model, server, name",
    [
        (DEEPSEEK, "deepseek", "swift"),
        ("ornith-1.5:9b", "ollama", "ornith-1.5:9b"),
        # A namespaced Ollama model stays with Ollama
        ("hf.co/someone/model:q4", "ollama", "hf.co/someone/model:q4"),
    ],
)
def test_a_model_name_picks_its_server(discovered, model, server, name):
    found, served_name = servers.resolve(model)
    assert (found.name, served_name) == (server, name)


def test_the_key_comes_from_the_environment_first(no_real_key, monkeypatch):
    seed_model_key("deepseek", "from-file")
    assert servers.api_key(servers.find("deepseek")) == "from-file"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "from-env")
    assert servers.api_key(servers.find("deepseek")) == "from-env"


def test_no_key_stops_at_startup_and_says_where_it_goes(no_real_key, tmp_path):
    where.models_file().write_text('[deepseek]\ncontext_window = 65536\n')
    with pytest.raises(servers.ModelServerError, match="save an API key"):
        assembly.make_session(
            DEEPSEEK, tmp_path, mode="workspace", ask=None, instructions=None,
            workspace=tmp_path / "ws",
        )


def test_a_broken_registry_stops_at_startup(no_real_key):
    no_real_key.mkdir(mode=0o700)
    where.auth_file().write_text("{bad")
    where.auth_file().chmod(0o600)
    with pytest.raises(servers.ModelServerError, match="Credential file auth.json is corrupt"):
        servers.api_key(servers.find("deepseek"))


def test_ollama_needs_no_key(no_real_key):
    assert servers.api_key(servers.find("ollama")) == servers.NO_KEY


def test_a_deepseek_session_uses_observed_window_without_inventing_price(discovered, tmp_path):
    session = assembly.make_session(
        DEEPSEEK,
        tmp_path,
        client=ScriptedModel([]),
        mode="workspace",
        ask=None,
        instructions=None,
        workspace=tmp_path / "ws",
    )
    settings = session.settings
    assert settings["server"] == "deepseek"
    assert settings["context_limit"] == 1_048_576
    # The session's record keeps no limits: they are read as they stand
    assert "compact_at_tokens" not in settings
    assert settings.get("price") is None
    # The API is called with its own name for the model
    assert session.model.served_name == "swift"


def test_the_agent_calls_the_api_by_its_own_model_name(discovered, tmp_path):
    model = ScriptedModel([{"content": "."}])
    session = assembly.make_session(
        DEEPSEEK, tmp_path, client=model, mode="workspace", ask=None, instructions=None,
        workspace=tmp_path / "ws",
    )
    session.run_turn("q")
    assert model.models == ["swift"]


def test_ollama_keeps_its_own_window(scripted):
    session, _ = scripted([{"content": "."}])
    session.run_turn("q")
    settings = session.settings
    assert (settings["server"], settings["context_limit"]) == ("ollama", 32768)


# --------------------------------------------------------- keys stay hidden


@pytest.mark.parametrize("mode", ["workspace", "full"])
def test_commands_never_see_the_harness_key(scripted, monkeypatch, mode):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret")
    monkeypatch.setenv("AGENT_TEST_VISIBLE", "still-here")
    # grep, not all of env: long output is clipped in the middle
    show = "env | grep -E 'DEEPSEEK|AGENT_TEST'"
    session, _ = scripted([bash(show), {"content": "."}], mode=mode)
    session.run_turn("q")
    output = tool_results(session)[0]
    assert "sk-test-secret" not in output
    # Control: the rest of the environment is passed on
    assert "still-here" in output


def test_the_sandbox_hides_the_custody_directory(visible_dir, monkeypatch, tmp_path):
    top = visible_dir / "zero-home"
    folder = where.custody_dir(top)
    folder.mkdir(parents=True)
    secret_file = where.auth_local_file(top)
    secret_file.write_text("secret = 1\n")
    read = f"cat {secret_file}"
    # Control: with ZERO's home elsewhere, this file is readable
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "elsewhere"))
    box = sandbox.Sandbox(tmp_path / "workspace", private=sandbox.private_folders())
    assert "secret = 1" in run_bash(read, sandbox=box).text
    monkeypatch.setenv("ZERO_HOME", str(top))
    box = sandbox.Sandbox(tmp_path / "workspace", private=sandbox.private_folders())
    result = run_bash(read, sandbox=box).text
    assert "secret = 1" not in result
    assert "No such file" in result


# ------------------------------------------------------------ empty replies


def test_an_empty_reply_is_asked_again_not_taken_as_the_answer(scripted):
    session, model = scripted([{"content": ""}, {"content": "  "}, {"content": "42"}])
    assert session.run_turn("q") == "answered"
    turn = saved_turn(session)
    assert turn["answer"] == "42"
    assert [s.get("empty", False) for s in turn["steps"]] == [True, True, False]
    # The model was told, and no empty message was kept in its history
    assert model.calls[1][-1]["content"] == loop.prompts.PROMPTS.notice("empty")
    assistant = [m for m in wire_history(session) if m["role"] == "assistant"]
    assert [m["content"] for m in assistant] == ["42"]


def test_three_empty_replies_in_a_row_end_the_turn(scripted):
    session, _ = scripted([{"content": ""}] * 3 + [{"content": "never"}])
    assert session.run_turn("q") == "broken_replies"


# ------------------------------------------- replies that didn't complete


# Finish reasons the Chat Completions API doesn't name (DeepSeek's own)
@pytest.mark.parametrize("reason", ["insufficient_system_resource", "aborted"])
@pytest.mark.parametrize("partial", ["", "Half an ans"])
def test_server_cut_short_retries_only_before_output(scripted, reason, partial):
    session, model = scripted([{"content": partial, "finish_reason": reason}, {"content": "42"}])
    assert session.run_turn("q") == ("model_error" if partial else "answered")
    turn = saved_turn(session)
    if partial:
        assert "answer" not in turn and len(model.calls) == 1
    else:
        assert turn["answer"] == "42"
        assert turn["steps"][0]["retries"] == 1
    assistant = [m for m in wire_history(session) if m["role"] == "assistant"]
    assert [m["content"] for m in assistant] == ([] if partial else ["42"])


def test_a_tool_call_in_a_cut_short_reply_is_not_run(scripted, tmp_path):
    marker = tmp_path / "workspace" / "cut-short"
    partial = {**bash(f"touch {marker}"), "finish_reason": "aborted"}
    session, model = scripted([partial, {"content": "done"}])
    assert session.run_turn("q") == "model_error"
    assert len(model.calls) == 1
    assert not marker.exists()


def test_a_server_that_keeps_cutting_short_ends_the_turn(scripted):
    empty = {"content": "", "finish_reason": "insufficient_system_resource"}
    session, model = scripted([empty] * 4, model_retries=3)
    assert session.run_turn("q") == "model_error"
    assert len(model.calls) == 4


# --------------------------------------------------------------- the log


def test_tokens_and_model_time_are_logged_per_step(scripted):
    session, _ = scripted([{"cached_tokens": 60, **bash("true")}, {"content": "."}])
    session.run_turn("q")
    step = saved_turn(session)["steps"][0]
    fields = ("prompt_tokens", "cached_tokens", "completion_tokens")
    assert [step[name] for name in fields] == [100, 60, 10]
    assert "model_seconds" in step


def served_by(fake):
    """A Model on the fake server, as a server of the user's own."""
    where.models_file().write_text(
        f'[myserver]\nurl = "{fake.url}"\ncontext_window = 4096\n')
    return servers.Model("myserver/small", timeout=5)


def test_a_llama_server_counts_tokens_for_the_model():
    with FakeServer(tokenizes=True) as fake:
        model = served_by(fake)
        assert model.count_tokens("abcdef") == 3
        path, _, body = fake.seen[-1]
        assert path == "/tokenize"
        assert body == {"model": "small", "content": "abcdef"}


def test_a_server_with_no_count_is_asked_once():
    with FakeServer() as fake:
        model = served_by(fake)
        assert model.count_tokens("abc") is None
        assert model.count_tokens("abcd") is None
        assert [s[0] for s in fake.seen if s[0] != "/v1/models"] == ["/tokenize"]


def test_a_slow_count_is_counted_by_bytes_and_asked_again():
    with FakeServer(tokenizes=True) as fake:
        model = served_by(fake)
        answers = iter([None, 7])
        model._ask_count = lambda text: next(answers)
        assert model.count_tokens("abc") is None
        assert model.count_tokens("abc") == 7


@pytest.mark.parametrize("route", ["openai/prism", "google/aurora", DEEPSEEK])
def test_hosted_model_counts_use_the_adapter_instead_of_guessing_a_tokenizer(discovered, route, monkeypatch):
    server, name = servers.resolve(route, refresh=False)
    model = servers.Model(route, timeout=5, resolved=(server, name), defer_authorization=True)
    monkeypatch.setattr(servers, "NO_COUNT", set())
    monkeypatch.setattr(servers.urllib.request, "urlopen",
                        lambda *_a, **_kw: pytest.fail("unexpected root /tokenize request"))
    assert model.count_tokens("A private conversation") is None
    assert model._native_count_client("adapter") == "adapter"


def test_warm_tool_readers_can_check_the_model_file_concurrently(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    table = servers.table()
    keys = servers.read_keys()
    readers = Barrier(2, timeout=3)
    stamp = servers.stamp

    def concurrent_stamp(path):
        readers.wait()
        return stamp(path)

    monkeypatch.setattr(servers, "stamp", concurrent_stamp)
    with ThreadPoolExecutor(2) as pool:
        # A writer for another snapshot cannot stall warm reads.
        with servers._table_lock:
            results = [pool.submit(servers.table) for _ in range(2)]
            assert all(result.result(timeout=5) is table for result in results)
            assert pool.submit(servers.read_keys).result(timeout=5) is keys


def test_replaced_model_file_never_pairs_new_stamp_with_old_table(monkeypatch):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = where.models_file()
    path.write_text('[lab]\nurl="http://example.test/first"\n', encoding="utf-8")
    previous = path.stat()
    loaded = Event()
    release = Event()
    original = servers.load

    def pause(file, *args):
        result = original(file, *args)
        if file == path and not loaded.is_set():
            loaded.set()
            assert release.wait(3)
        return result

    monkeypatch.setattr(servers, "load", pause)
    with ThreadPoolExecutor(2) as workers:
        first = workers.submit(servers.table)
        try:
            assert loaded.wait(3)
            replacement = path.with_suffix(".new")
            replacement.write_text('[lab]\nurl="http://example.test/other"\n', encoding="utf-8")
            os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            replacement.replace(path)
            second = workers.submit(servers.user_table)
        finally:
            release.set()
        for result in (first.result(), second.result(), servers.table(), servers.user_table()):
            assert result["lab"]["url"].endswith("/other")


def test_late_utility_scan_cannot_overwrite_invalidation(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    paused = Event()
    release = Event()

    def discover(*args, **options):
        if not paused.is_set():
            paused.set()
            assert release.wait(3)
            return {"choice": "previous"}
        return {"choice": "current"}

    monkeypatch.setattr(servers, "discover_utility_services", discover)
    servers.invalidate_utilities()
    with ThreadPoolExecutor(1) as workers:
        scan = workers.submit(servers.utility_services, "image")
        try:
            assert paused.wait(3)
            servers.invalidate_utilities()
            assert servers.utility_services("image") == {"choice": "current"}
        finally:
            release.set()
        assert scan.result() == {"choice": "previous"}
        assert servers.utility_services("image") == {"choice": "current"}

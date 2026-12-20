"""The Studio uses a human principal and a fresh, passive session opening."""

import json
from uuid import uuid4

import pytest

import paths as locations
from apps.cli import commands
from components.prompt import overrides
from core import attribution
from dev.evalkit.scripted import ScriptedModel
from protocol import messages, version
from server.main import build_runtime
from server.server import Server
from server.services import Principal
from test_runtime import send
from test_wait import parked


@pytest.fixture
def studio(paths, tmp_path):
    runtime = build_runtime(paths, model="scripted")
    server = Server(runtime, paths)

    def call(action, *, principal=None, **fields):
        name = "prompts/" + action
        if not ("session" in fields or "workspace" in fields):
            fields["workspace"] = str(tmp_path)
        payload = messages.request(name, source="cli", **fields)
        if action in ("set", "reset"):
            payload["id"] = str(uuid4())
        return server.reply_to(name, payload, version.PROTOCOL, principal=principal)

    try:
        yield call, runtime
    finally:
        runtime.stop()


def test_studio_rejects_unauthorized_reads_and_changes(studio):
    call, _ = studio
    for principal in (Principal(), Principal(actor=attribution.DEFAULT_USER_ACTOR, max_mode="readOnly")):
        for action, fields in (
            ("show", {"prompt": "instructions.user"}), ("list", {}), ("render", {}),
            ("reset", {"prompt": "prompt.identity", "revision": "r"}),
            ("set", {"prompt": "prompt.identity", "revision": "r", "text": "changed"}),
        ):
            reply = call(action, principal=principal, **fields)
            assert not reply["ok"] and "human" in reply["error"], reply


def test_validate_diff_stale_editor_drift_and_owner_reset(studio):
    call, _ = studio
    rows = call("list")["blocks"]
    assert {row["zone"] for row in rows} == {"System", "Tools", "Notices", "Files"}
    assert any(row["id"] == "mcp.start_agent" for row in rows)
    name = "prompt.identity"
    item = call("show", prompt=name)["item"]
    assert set(item["placeholders"]) == {"interaction", "model"}
    assert "problem" in call("validate", prompt=name, text="Hello {missing}")["item"]
    body = "I am {model}."
    assert "+I am" in call("validate", prompt=name, text=body)["item"]["diff"]
    assert not locations.system_prompts_dir().exists()
    save = dict(prompt=name, text=body, revision=item["revision"])
    assert call("set", **save)["ok"]
    assert not call("set", **save)["ok"]
    edited = call("show", prompt=name)["item"]
    assert edited["customized"] and edited["effective"] == body and "+I am" in edited["diff"]
    file = locations.system_prompts_dir() / "prompt.md"
    file.write_text(file.read_text().replace(overrides.prompts.fingerprint(item["source"]), "0" * 64))
    drift = call("show", prompt=name)["item"]
    assert drift["drift"] and drift["source"] == body
    assert call("reset", prompt="prompt", revision=drift["revision"])["ok"]
    assert not file.exists()
    assert call("show", prompt=name)["item"] == item


def test_owner_reset_removes_only_the_reviewed_oversized_file(studio):
    call, _ = studio
    def inspect():
        return call("show", prompt="prompt.identity")["item"]

    missing = inspect()
    folder = locations.system_prompts_dir()
    folder.mkdir()
    file = folder / "prompt.md"
    file.write_bytes(b"x" * (overrides.prompts.MAX_OVERLAY_BYTES + 1))
    large = inspect()
    assert "1 MiB" in large["problem"]
    assert any("1 MiB" in row.detail for row in overrides.doctor())
    assert large["revision"] != missing["revision"]
    assert not call("reset", prompt="prompt", revision=missing["revision"])["ok"]
    with file.open("ab") as stream:
        stream.write(b"!")
    assert not call("reset", prompt="prompt", revision=large["revision"])["ok"]
    assert call("reset", prompt="prompt", revision=inspect()["revision"])["ok"]
    assert not file.exists() and not overrides.doctor() and inspect() == missing
    file.touch()
    assert call("reset", prompt="prompt", revision=inspect()["revision"])["ok"]
    assert not file.exists()
    file.symlink_to(folder / "absent")
    assert not call("reset", prompt="prompt", revision=inspect()["revision"])["ok"]
    assert file.is_symlink()


@pytest.mark.parametrize("name", ["soul", "user", "project"])
def test_standing_instructions_use_reviewed_file_revision(studio, name, tmp_path):
    call, _ = studio
    label = "instructions." + name
    item = call("show", prompt=label)["item"]
    assert item["zone"] == "Files"
    change = dict(prompt=label, text="Be concise. µ", revision=item["revision"])
    assert call("set", **change)["ok"]
    assert not call("set", **change)["ok"]
    row = call("show", prompt=label)["item"]
    assert row["customized"] and row["source"] == change["text"]
    assert call("reset", prompt=label, revision=row["revision"])["ok"]
    assert not call("show", prompt=label)["item"]["customized"]
    if name == "project":
        assert not (tmp_path / "ZERO.md").exists()


def test_studio_renders_provider_opening_without_starting_a_turn_or_creating_user_files(studio, paths, tmp_path):
    call, runtime = studio
    assert not locations.soul_file().exists()
    overrides.prepare("prompt", "identity", "Agent {model}").commit()
    preview = call("render")
    assert preview["ok"], preview
    row = preview["preview"]
    assert row["system"].startswith("Agent scripted")
    assert row["tools"] and "system_prompts" in json.dumps(row["tools"])
    assert row["system_tokens"] > 0 and row["tool_tokens"] > 0 and row["count_method"]
    assert not locations.soul_file().exists() and not locations.zero_md_file().exists()
    assert not runtime.store.sessions()
    assert not list(paths.sessions.glob("*.jsonl"))
    sid = runtime.start_session({"source": "cli", "workspace": str(tmp_path), "title": "Live"})
    state = runtime.state(sid)
    before = state.harness
    second = call("render", session=sid)
    assert second["ok"], second
    assert state.harness is before
    real = runtime.harness(sid)
    assert real.system_text() == second["preview"]["system"]
    assert second["preview"]["tools"] == row["tools"]


def test_soul_template_seeds_only_a_missing_file_and_studio_points_to_the_live_voice(studio, tmp_path):
    call, runtime = studio
    name = "prompt.soul"
    row = next(item for item in call("list")["blocks"] if item["id"] == name)
    assert "instructions.soul" in row["purpose"] and "SOUL.md" in row["purpose"]
    seed = call("show", prompt=name)["item"]
    assert call("set", prompt=name, revision=seed["revision"], text="MY-NEW-VOICE")["ok"]
    assert call("show", prompt="instructions.soul")["item"]["source"].strip() == "MY-NEW-VOICE"
    assert "MY-NEW-VOICE" in call("render")["preview"]["system"]
    assert not locations.soul_file().exists()
    original = seed["default"] + "\nOriginal voice.\n"
    locations.soul_file().write_text(original, encoding="utf-8")
    item = call("show", prompt=name)["item"]
    assert item["seed"] == "MY-NEW-VOICE" and item["effective"] is None
    assert "instructions.soul" in item["purpose"]
    assert call("show", prompt="instructions.soul")["item"]["effective"] == original
    sid = runtime.start_session({"source": "cli", "workspace": str(tmp_path), "title": "Voice"})
    text = call("render", session=sid)["preview"]["system"]
    assert "Original voice." in text and "MY-NEW-VOICE" not in text
    assert runtime.harness(sid).system_text() == text
    assert locations.soul_file().read_text(encoding="utf-8") == original


@pytest.mark.parametrize("operation", ["ask", "wait"])
def test_parked_turn_reopens_with_its_original_prompt_generation(make_runtime, operation):
    def save(label):
        overrides.prepare("prompt", "identity", label).commit()
        template = overrides.document("files").raw["read_file"]
        overrides.prepare("files", "read_file", label + ". " + template).commit()

    generations = []

    class Capture(ScriptedModel):
        def post(self, path, *, body, **options):
            tool = next(t.get("function", t) for t in body["tools"]
                        if t.get("function", t)["name"] == "read_file")
            generations.append(tool["description"].split(".")[0])
            return super().post(path, body=body, **options)

    save("OLD")
    args = {"question": "Which one?"} if operation == "ask" else {"wait_seconds": 60}
    model = Capture([{"tools": [(operation, args)]}, {"content": "Done."}, {"content": "Next."}])
    runtime = make_runtime({"q": model})
    try:
        sid = send(runtime, "q")["session"]
        runtime.start()
        if operation == "wait":
            parked(runtime, sid)
        else:
            assert runtime.wait(timeout=5)
        pending = runtime.store.open_ask(sid)
        assert pending and generations == ["OLD"]
    finally:
        runtime.stop()
        runtime.store.close()
    save("NEW")
    runtime = make_runtime({"q": model})
    try:
        runtime.start()
        if operation == "wait":
            parked(runtime, sid)
            send(runtime, "Continue", session=sid)
        else:
            send(runtime, "First", session=sid, reply_to=pending["id"])
        assert runtime.wait(timeout=5)
        send(runtime, "Next", session=sid)
        assert runtime.wait(timeout=5)
        assert [call[0]["content"].splitlines()[0] for call in model.calls] == ["OLD", "OLD", "NEW"]
        assert generations == ["OLD", "OLD", "NEW"]
    finally:
        runtime.stop()
        runtime.store.close()


def test_unfinished_turn_resume_uses_the_recorded_prompt_after_reset(scripted):
    original = overrides.document("files").raw["read_file"]
    overrides.prepare("files", "read_file", "OLD. " + original).commit()
    before, _ = scripted([])
    before.open_turn("First")
    overrides.prepare("files", "read_file").commit()
    after, _ = scripted([{"content": "Done."}], log=before.log)
    turn = after.resume()
    with overrides.prompts.using(turn.prompt_documents):
        assert overrides.document("files").effective("read_file").raw["read_file"] == "OLD. " + original
    assert after.run(turn) == "answered"
    assert overrides.document("files").effective("read_file").raw["read_file"] == original


@pytest.mark.parametrize("name", ["user", "soul", "project"])
def test_studio_standing_edit_matches_preview_and_next_wire_after_restart(studio, paths, tmp_path, name):
    call, runtime = studio
    # Leave room for three requests with the full server profile before compaction.
    models = paths.home / "models.toml"
    models.write_text(models.read_text(encoding="utf-8").replace("32768", "128000"), encoding="utf-8")
    client = ScriptedModel([{"content": "One."}, {"content": "Two."}, {"content": "Three."}])
    runtime.make_session.options["client"] = client
    block = "instructions." + name

    def save(text):
        item = call("show", prompt=block)["item"]
        assert call("set", prompt=block, text=text, revision=item["revision"])["ok"]

    save("OLD-DELTA")
    sid = runtime.start_session({"source": "cli", "workspace": str(tmp_path), "title": "Opening"})
    first = runtime.harness(sid)
    assert first.run_turn("First") == "answered"
    old = first.prefix_mark()
    assert "OLD-DELTA" in client.calls[0][0]["content"]
    save("NEW-DELTA")
    preview = call("render", session=sid)["preview"]["system"]
    assert "NEW-DELTA" in preview and "OLD-DELTA" not in preview
    runtime.state(sid).clear_harness()
    second = runtime.harness(sid)
    assert second.prefix_mark() != old
    assert second.run_turn("Second") == "answered"
    assert client.calls[1][0]["content"] == preview
    save("NEW-DELTA\n<!-- unchanged instruction -->")
    assert len(client.calls) == 2, [r.entry.type for r in second.log.branch()]
    assert call("render", session=sid)["preview"]["system"] == preview
    assert second.run_turn("Third") == "answered"
    assert client.calls[2][0]["content"] == preview
    assert sum(r.entry.get("why") == "code" for r in second.log.branch()) == 1


@pytest.mark.parametrize("name", ["user", "soul", "project"])
@pytest.mark.parametrize("parked", [False, True], ids=["running", "reconstructed"])
def test_handoff_keeps_standing_instructions_until_next_turn(studio, paths, tmp_path, name, parked):
    call, runtime = studio
    models = paths.home / "models.toml"
    models.write_text(models.read_text(encoding="utf-8").replace("32768", "128000"), encoding="utf-8")
    client = ScriptedModel([
        {"tools": [("ask", {"question": "Proceed?"}) if parked else ("usage", {})]},
        {"tools": [("compact", {})]}, {"content": "Handoff."}, {"content": "Done."},
        {"content": "Next."},
    ])
    runtime.make_session.options["client"] = client
    block = "instructions." + name

    def save(text):
        revision = call("show", prompt=block)["item"]["revision"]
        assert call("set", prompt=block, text=text, revision=revision)["ok"]

    save("OLD-DELTA")
    sid = runtime.start_session({"source": "cli", "workspace": str(tmp_path), "title": "Handoff"})
    session = runtime.harness(sid)
    turn = session.open_turn("Review")
    if parked:
        assert session.run(turn) == "waiting"
        ask = session.log.records()[-1].entry
    save("NEW-DELTA")
    if parked:
        runtime.state(sid).clear_harness()
        session = runtime.harness(sid)
        turn = session.reply({"ask": ask.id, "text": "Yes", "yes": True,
                              "source": "cli", "inbox": None, "consent": None})
    assert session.run(turn) == "answered"
    assert len(client.calls) == 4
    assert "Handoff." in str(client.calls[-1])
    for request in client.calls:
        assert "OLD-DELTA" in request[0]["content"] and "NEW-DELTA" not in request[0]["content"]
    assert session.run_turn("Next") == "answered"
    fresh = client.calls[-1][0]["content"]
    assert "NEW-DELTA" in fresh and "OLD-DELTA" not in fresh


def test_command_line_roundtrip(studio, tmp_path):
    call, _ = studio

    class Client:
        def call(self, payload):
            reply = call(payload.pop("message").split("/")[1], **payload)
            assert reply["ok"], reply
            return reply

    def command(action, *args):
        out = []
        assert not commands.run(["system-prompt", action, *args, "--workspace", str(tmp_path)], Client(), out.append)
        return out[0]

    label = "prompt.identity"
    initial = command("show", label)
    assert label in command("list")
    command("set", label, "--text", "Welcome {model}")
    assert "+Welcome" in command("diff", label)
    assert "Welcome scripted" in command("render")
    command("reset", label)
    assert command("show", label) == initial

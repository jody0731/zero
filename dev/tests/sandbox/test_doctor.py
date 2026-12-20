"""`zero doctor` and the sandbox's check (design rule 8): what ZERO needs from
the machine is tried, and a sandboxed command bwrap couldn't start says why."""

import subprocess

import pytest

import doctor
from helpers import run_bash
from components.sandbox import check
from components.sandbox.sandbox import Sandbox


@pytest.fixture(autouse=True)
def fresh_check(monkeypatch):
    monkeypatch.setattr(check, "LAST", {"at": None, "found": None})


def test_the_sandbox_starts_here():
    assert check.check_sandbox() is None


def test_bwraps_known_failures_name_their_cause():
    said = check.cause_of("bwrap: setting up uid map: Permission denied")
    assert said.startswith("bwrap says 'setting up uid map: Permission denied'")
    assert "user namespaces" in said and "AppArmor" in said
    assert check.cause_of("bwrap: something new") == "bwrap says 'something new'"


def test_only_bwraps_own_failure_counts_as_not_starting():
    assert check.failed_to_start(1, "bwrap: Can't mount proc on /newroot/proc")
    assert not check.failed_to_start(1, "grep: no such file")
    assert not check.failed_to_start(2, "bwrap: usage")


class NotStarting(Sandbox):
    """A sandbox whose bwrap fails before the command, as on a machine that
    blocks user namespaces."""

    def spawn(self, spec):
        return subprocess.Popen(["sh", "-c", "echo 'bwrap: setting up uid map: Permission "
                "denied' >&2; exit 1"], stdout=spec.stdout, stderr=spec.stderr,
                                start_new_session=spec.session)


def test_a_command_bwrap_couldnt_start_says_why(tmp_path, monkeypatch):
    box = NotStarting(tmp_path)
    asked = []

    def found():
        asked.append(1)
        return check.cause_of("bwrap: setting up uid map: Permission denied")

    monkeypatch.setattr(check, "check_sandbox", found)
    first = run_bash("ls", sandbox=box)
    assert "The sandbox can't start on this machine: bwrap says" in first.text
    assert "user namespaces" in first.text and "`zero doctor` checks it" in first.text
    # A second failure soon after reuses the check
    run_bash("ls", sandbox=box)
    assert asked == [1]


def test_a_command_that_fails_on_its_own_gets_no_word_of_the_sandbox(
    tmp_path, monkeypatch
):
    box = Sandbox(tmp_path)
    asked = []
    monkeypatch.setattr(check, "check_sandbox", lambda: asked.append(1))
    assert "can't start" not in run_bash("exit 1", sandbox=box).text and asked == []
    # One that prints as bwrap does is checked; the sandbox starts, so no word
    said = run_bash("echo 'bwrap: not really' >&2; exit 1", sandbox=box)
    assert "Exit code: 1" in said.text and "can't start" not in said.text
    assert asked == [1]


def test_the_doctor_says_each_need_and_fails_on_one_unmet(monkeypatch, paths):
    out = []
    assert doctor.main(out.append) == 0
    assert out[0].startswith("✓ Python 3.")
    assert "✓ The sandbox runs a command" in out
    monkeypatch.setattr(check, "check_sandbox", lambda: "bwrap says 'no'")
    out.clear()
    assert doctor.main(out.append) == 1
    assert "✗ The sandbox runs a command: no; bwrap says 'no'" in out
    assert "fix what is marked ✗" in out[-1]


def test_the_doctor_lists_what_zeros_files_hold_that_it_doesnt_know(paths):
    (paths.home / "config.toml").write_text('model = "a/b"\nshiny = 1\n')
    out = []
    doctor.main(out.append)
    notes = [line for line in out if line.startswith("! ")]
    assert any("shiny" in line for line in notes), out


def test_doctor_has_no_browser_service_or_mcp_install_requirement(paths, monkeypatch):
    monkeypatch.setattr(doctor.assembly, "doctor_checks", lambda folder: [])
    lines = "\n".join(check.detail for check in doctor.report())
    for command in ("http-door install", "mcp remove", "/mcp", "systemctl"):
        assert command not in lines


def test_only_four_system_areas_are_reported_and_exported(paths):
    import json

    response = doctor.health(doctor.report())
    expected = ["python", "host", "sandbox", "home"]
    for checks in (response["checks"], json.loads(response["diagnostics"])):
        assert [check["capability_id"] for check in checks] == expected
    from core.components import Diagnostic

    for feature in ("mcp_servers", "model", "browser_control", "search", "skills", "transcription"):
        with pytest.raises(ValueError, match="Unknown diagnostic"):
            doctor.portable(Diagnostic(feature, "ok", ""))


def test_the_doctor_reports_optional_reader_and_stt_binaries_without_failing(
    monkeypatch, paths,
):
    import shutil

    real_which = shutil.which
    optional = {"soffice", "tesseract", "ffprobe", "whisper-cli", "whisper"}
    monkeypatch.setattr(
        shutil, "which",
        lambda name, *a, **k: None if name in optional else real_which(name, *a, **k),
    )
    out = []
    assert doctor.main(out.append) == 0
    notes = [line for line in out if line.startswith("! ")]
    for name in ("soffice", "tesseract", "ffprobe", "whisper"):
        assert any(name in line for line in notes), out
    assert not any(line.startswith("✗ ") for line in out)


def test_diagnostics_allow_only_reviewed_ids_enums_and_measurements(paths, monkeypatch):
    from core.components import Diagnostic
    import json

    canary = "synthetic-sensitive-value"
    monkeypatch.setenv("UNRELATED", canary)
    (paths.home / "config.toml").write_text(f'{canary} = 1\n', encoding="utf-8")
    records = [
        *doctor.report(),
        Diagnostic("python", "ok", canary, measurements={"gil": False, "minor": 14, "patch": True,
                                                          "extra": canary, "major": canary}),
        Diagnostic("host", "note", str(paths.home), measurements={"system": canary}),
    ]
    report = doctor.health(records)
    assert canary in repr(report["checks"])
    exported = report["diagnostics"]
    assert canary not in exported and str(paths.home) not in exported and "/" not in exported
    decoded = json.loads(exported)
    assert all(set(record) == {"capability_id", "status", "remedy_id", "measurements"}
               for record in decoded)
    assert decoded[-2]["measurements"] == {"gil": False, "minor": 14}
    assert decoded[-1]["measurements"] == {}
    for invalid in (Diagnostic(canary, "ok", ""), Diagnostic("host", canary, ""),
                    Diagnostic("host", "note", "", canary)):
        with pytest.raises(ValueError, match="Unknown diagnostic"):
            doctor.portable(invalid)


def test_ubuntu_bwrap_failure_names_the_profile_and_the_same_portable_remedy(monkeypatch):
    from operating_system.contracts import HostProfile, SandboxCapabilities

    failure = "bwrap: setting up uid map: Permission denied"
    host = HostProfile("Ubuntu 24.04", "bash", SandboxCapabilities("bwrap", (), False, failure))
    monkeypatch.setattr(doctor.operating_system, "probe", lambda **options: host)
    checks = doctor.report()
    sandbox = next(row for row in checks if row.capability_id == "sandbox")
    assert sandbox.status == "blocked" and sandbox.remedy_id == "user_namespaces"
    assert "user_namespaces" in doctor.bundle(checks)
    assert failure not in doctor.bundle(checks)
    lines = []
    assert doctor.main(lines.append) == 1
    assert any("AppArmor" in line and "userns" in line and "bwrap" in line for line in lines)


def test_only_a_human_can_run_the_isolated_health_check_or_read_about(make_runtime, paths, monkeypatch):
    from server import health
    from server.server import Server
    from server.services import Refused
    import json
    import sys

    zero = Server(make_runtime({}), paths)
    for message in ("server/health", "server/about"):
        with pytest.raises(Refused):
            zero.answer({"message": message, "source": "mcp"})
        with pytest.raises(Refused):
            zero.answer({"message": message, "source": "user", "ceiling": {"max_mode": "workspace"}})
    before = sys.stderr
    seen = []
    run = subprocess.run

    def observed(argv, **options):
        seen.append((argv, options))
        return run(argv, **options)

    monkeypatch.setattr(health.subprocess, "run", observed)
    result = zero.answer({"message": "server/health", "source": "cli"})
    assert sys.stderr is before
    assert seen[0][0][1:5] == ["-I", "-B", "-X", "utf8"]
    assert seen[0][1]["stderr"] is subprocess.DEVNULL
    assert result["ok"] and json.loads(result["diagnostics"])
    assert str(paths.home) not in result["diagnostics"]
    with pytest.raises(Refused, match="absolute project folder"):
        zero.answer({"message": "server/health", "source": "user", "workspace": "relative"})
    assert len(seen) == 1
    details = zero.answer({"message": "server/about", "source": "user"})
    assert details["home"] == str(paths.home)
    assert details["version"] == zero.release and details["build"] == zero.build
    assert details["license"] and details["notices"]


@pytest.mark.parametrize("failed", [False, True])
def test_concurrent_health_requests_share_a_probe_and_release_the_next_visit(make_runtime, paths, monkeypatch, failed):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    from server import health
    from server.server import Server
    from server.services import Refused

    joined = threading.Event()
    running = threading.Event()
    probes = []
    server = Server(make_runtime({}), paths)

    class Report(health.Future):
        def result(self):
            if not self.done():
                joined.set()
            return super().result(timeout=5)

    def examine(*args, **options):
        probes.append(args)
        running.set()
        if len(probes) == 1:
            assert joined.wait(5)
            if failed:
                raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, stdout=b'{"checks":[]}')

    monkeypatch.setattr(health, "Future", Report)
    monkeypatch.setattr(health.subprocess, "run", examine)
    request = dict(message="server/health", source="user", workspace=str(paths.home))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(server.answer, request.copy())
        assert running.wait(5)
        second = pool.submit(server.answer, request.copy())
        for pending in (first, second):
            if failed:
                with pytest.raises(Refused, match="did not finish"):
                    pending.result(timeout=6)
            else:
                assert pending.result(timeout=6) == {"ok": True, "checks": []}
    assert len(probes) == 1
    assert server.answer(request)["ok"]
    assert len(probes) == 2

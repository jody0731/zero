"""Prove public CI isolation with real Git and a local disposable remote."""

from pathlib import Path
import os
import subprocess

import pytest
import yaml

import ci_snapshot as ci
from dev import release, release_parity
from protocol.version import ships


def save(folder, name, content):
    file = folder / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content if isinstance(content, bytes) else content.encode())


def commit(folder, label):
    ci.git(folder, "add", ".")
    ci.git(folder, "commit", "-q", "-m", label)


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / "checkout"
    source = repo / ci.SOURCE
    source.mkdir(parents=True)
    ci.git(repo, "init", "-q", "-b", "dev")
    workflow = release_parity.WORKFLOW
    save(repo, workflow, "candidate job")
    save(repo, ci.NATIVE, "native job")
    save(source, "protocol/repository.txt", f"{workflow}\nprotocol/repository.txt\n")
    save(source, "protocol/engine.txt", "main.py\nprotocol/engine.txt\n")
    save(source, "main.py", "version = 1")
    save(repo, ci.RUNNER, "runner")
    (repo / ci.RUNNER).chmod(0o755)
    for path in [*ci.SUPPORT, "dev/installed/proof.py", "dev/installed/upgrade.py", "dev/native/build.py"]:
        save(source, path, "pass")
    for path in ["DESIGN.md", "CHANGES.md", "dev/tests/private.py", "AGENTS.md"]:
        save(source, path, "Internal")
    save(repo, "dev/another-product/private.py", "Internal")
    commit(repo, "private initial history")
    save(repo, "dev/plan.md", "unrelated change")
    commit(repo, "second private commit")
    remote = tmp_path / "remote"
    remote.mkdir()
    ci.git(remote, "init", "-q", "-b", "main")
    save(remote, "old.py", "published")
    commit(remote, "existing public release")
    ci.git(remote, "tag", "untouched")
    return repo, remote


def sync(repo, name="snapshot", push=True, baseline=None):
    dest = repo.parent / name
    dest.mkdir()
    remote = repo.parent / "remote"
    ci.sync(repo, dest, remote, baseline or ci.git(remote, "rev-parse", "untouched"), push=push)
    return dest


def test_only_the_inspected_orphan_tree_reaches_the_ci_branch(source):
    repo, remote = source
    before = ci.git(remote, "show-ref")
    assert ci.BRANCH == "refs/heads/dev"
    assert ci.git(repo, "symbolic-ref", "HEAD") == "refs/heads/dev"
    sync(repo, "dry", push=False)
    assert ci.git(remote, "show-ref") == before
    for number in (2, 3):
        save(repo / ci.SOURCE, "main.py", f"version = {number}")
        commit(repo, f"private change {number}")
        snapshot = sync(repo, f"public-{number}")
        head = ci.git(snapshot, "rev-parse", "HEAD")
        assert ci.git(remote, "rev-list", "--parents", ci.BRANCH) == head
        refs = ci.git(remote, "show-ref").splitlines()
        refs.remove(f"{head} {ci.BRANCH}")
        assert refs == before.splitlines()
        tree = release_parity.committed_files(remote, head)
        assert tree["dev/test-native"][0] == "100755"
        assert ci.git(remote, "show", f"{head}:main.py") == f"version = {number}"
        assert ci.git(remote, "show", f"{head}:{ci.NATIVE}") == "native job"
        assert {"dev/installed/proof.py", "dev/native/build.py", "dev/installed/upgrade.py"} <= tree.keys()
        assert not {"DESIGN.md", "CHANGES.md", "dev/tests/private.py", "dev/plan.md", "AGENTS.md",
                    "dev/another-product/private.py"} & tree.keys()
        exported = repo.parent / f"shipping-{number}"
        release.export(repo, ci.SOURCE, exported)
        assert release_parity.working_files(exported, "sha1") == {
            name: row for name, row in tree.items() if ships(name, exported)
        }
        assert (exported / release_parity.WORKFLOW).is_file()
        assert not (exported / "AGENTS.md").exists()
        assert not (exported / ci.NATIVE).exists() and not (exported / "dev").exists()


@pytest.mark.parametrize("file, data", [
    (ci.NATIVE, b"local-machine"),
    (ci.SOURCE / "dev/native" / ("ghp_" + "B" * 35 + ".py"), b"pass"),
    (ci.NATIVE, b"!"+("github_pat_" + "Q" * 49).encode("utf-16-be")),
    (ci.RUNNER, b"sk-" + b"x" * 25),
    (ci.SOURCE / "dev/installed/proof.py", b"\xff\0" + b"sk-" + b"Y" * 50),
    (ci.SOURCE / "main.py", "LOCAL-MACHINE".encode("utf-16")),
    (release_parity.WORKFLOW, b"ghp_" + b"Z" * 42),
    (ci.SOURCE / "dev/native/local-machine.py", b"pass"),
])
def test_any_hit_stops_before_commit_or_push(source, monkeypatch, file, data):
    repo, remote = source
    monkeypatch.setattr(release, "local_names", lambda _: {"local-machine"})
    before = ci.git(remote, "show-ref")
    save(repo, file, data)
    commit(repo, "matched")
    with pytest.raises(ci.ReleaseError, match="public snapshot") as error:
        sync(repo)
    assert data.decode(errors="replace") not in str(error.value)
    assert ci.git(repo.parent / "snapshot", "rev-list", "--all") == ""
    assert ci.git(remote, "show-ref") == before


def test_source_and_remote_guards_stop_before_publication(source):
    repo, remote = source
    before = ci.git(remote, "show-ref")
    save(repo, "untracked", "private")
    with pytest.raises(ci.ReleaseError, match="clean"):
        sync(repo, "dirty")
    (repo / "untracked").unlink()
    with pytest.raises(ci.ReleaseError, match="baseline"):
        sync(repo, "moved", baseline="0" * 40)
    assert ci.git(remote, "show-ref") == before


def workflow(name):
    file = Path(__file__).resolve().parents[3] / name
    return yaml.load(file.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_only_public_branch_pushes_and_manual_dispatch_allocate_runners():
    for name in (ci.NATIVE, release_parity.WORKFLOW):
        data = workflow(name)
        assert data["on"] == {"push": {"branches": ["dev"]}, "workflow_dispatch": ""}
        assert data["permissions"] == {"contents": "read"}
        job, = data["jobs"].values()
        assert job["if"] == "github.repository == 'jody0731/zero' || github.event_name == 'workflow_dispatch'"
        assert len(next(iter(job["strategy"]["matrix"].values()))) == 3
    assert ships(release_parity.WORKFLOW)
    assert not any(ships(name) for name in (ci.NATIVE, "dev/test-native", *ci.SUPPORT))


@pytest.mark.parametrize("nested, proofs", [(True, True), (False, True), (False, False)])
def test_workflow_discovers_source_and_installed_proofs(tmp_path, nested, proofs):
    root = "agents/zero/src" if nested else "."
    save(tmp_path / root, "build_release.py", "")
    save(tmp_path / root, "requirements.txt", "")
    if proofs:
        save(tmp_path / root, "dev/installed/proof.py", "")

    def variables(script):
        output = tmp_path / "env"
        output.write_bytes(b"")
        subprocess.run(["bash", "-ec", script], cwd=tmp_path, check=True,
                       env={**os.environ, "GITHUB_ENV": str(output), "RUNNER_TEMP": str(tmp_path)})
        return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())

    job = workflow(release_parity.WORKFLOW)["jobs"]["build"]
    setup, = [s["run"] for s in job["steps"] if "HAS_PROOFS=1" in s.get("run", "")]
    result = variables(setup.split("python -m pip", 1)[0])
    assert result["SOURCE"] == root and (result.get("HAS_PROOFS") == "1") == proofs
    command, = [s for s in job["steps"] if "--command-only" in s.get("run", "")]
    driver, = [s for s in job["steps"] if "upgrade.py" in s.get("run", "")]
    assert command["if"] == "env.HAS_PROOFS == '1' && runner.os == 'Windows'"
    assert driver["if"] == "env.HAS_PROOFS == '1'"
    if proofs:
        job = workflow(ci.NATIVE)["jobs"]["native"]
        setup, = [s["run"] for s in job["steps"] if "NATIVE_TESTS=" in s.get("run", "")]
        assert variables(setup) == {"SOURCE": root, "NATIVE_TESTS": "agents/zero/scripts/test-native" if nested else ci.RUNNER}


def test_both_scans_refuse_multiline_values_and_unreadable_custody(source, monkeypatch):
    repo, remote = source
    before = ci.git(remote, "show-ref")
    marker = "test material\nsecond line"
    save(repo / ci.SOURCE, "main.py", marker)
    commit(repo, "marker")

    class Store:
        def entries(self):
            return ["test"]

        def get_secret(self, ref):
            return {"token": marker}

    monkeypatch.setattr(release, "CustodyStore", Store)
    assert list(release.findings("module.py", marker.encode(), (), release.secrets())) == [
        "module.py holds a key",
    ]
    with pytest.raises(ci.ReleaseError, match="public snapshot"):
        sync(repo)
    def failed(self):
        raise release.CustodyError(marker)
    monkeypatch.setattr(Store, "entries", failed)
    for check in (release.secrets, lambda: sync(repo, "failed")):
        with pytest.raises(ci.ReleaseError, match="Credential inspection") as error:
            check()
        assert marker not in str(error.value)
    assert before == ci.git(remote, "show-ref")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
def test_short_saved_credential_is_checked_as_a_whole_value(source, encoding):
    from components.model import connect, servers

    repo, remote = source
    before = ci.git(remote, "show-ref")
    key = connect.check_api_key("q71Way9")
    release.CustodyStore().save(
        "add", servers.credential_labels("openai", servers.catalog()["openai"]["url"]), {"api_key": key},
    )
    secrets = release.secrets()
    assert key in secrets
    harmless = f"prefix{key}_more"
    assert not list(release.findings(harmless, harmless.encode(encoding), (), secrets))
    assert list(release.findings(f"{key}.txt", b"", (), secrets)) == ["File path holds a key"]
    data = f'key = "{key}"'.encode(encoding)
    assert list(release.findings("main.py", data, (), secrets)) == ["main.py:1 holds a key"]
    save(repo / ci.SOURCE, "main.py", data)
    commit(repo, "short key")
    with pytest.raises(ci.ReleaseError, match="public snapshot") as error:
        sync(repo, push=False)
    assert key not in str(error.value)
    assert ci.git(remote, "show-ref") == before

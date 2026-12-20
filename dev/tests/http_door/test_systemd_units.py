"""Unit tests for HTTP door systemd unit generation and environment forwarding."""

import pytest

from apps.http_door import launcher
from operating_system.linux import activation, services
from paths import Paths


def test_systemd_units_forward_resolved_custody_and_identity_overrides(
    paths, tmp_path, monkeypatch
):
    real_custody = tmp_path / "real custody"
    real_custody.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    link = work / "shared 100%"
    link.symlink_to(real_custody, target_is_directory=True)

    monkeypatch.chdir(work)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", "shared 100%")
    monkeypatch.setenv("ZERO_APP_NAME", "ZERO Dev")
    monkeypatch.setenv("ZERO_DEVICE_NAME", "Lab 50%")

    user_units = activation.texts(paths, ["/opt/zero/bin/zero", "http-door", "serve"])
    service = user_units[f"{paths.http_door_unit}.service"]
    assert f'Environment="ZERO_HOME={paths.home}"\n' in service
    assert f'Environment="ZERO_CUSTODY_DIR={work}/shared 100%%"\n' in service
    assert 'Environment="ZERO_APP_NAME=ZERO Dev"\n' in service
    assert 'Environment="ZERO_DEVICE_NAME=Lab 50%%"\n' in service
    assert "UnsetEnvironment=ZERO_CUSTODY_DIR" not in service

    system_units = activation.clean_address_texts(paths, ["/opt/zero/bin/zero", "http-door", "serve"])
    system_service = system_units[f"{activation.CLEAN_ADDRESS_UNIT}.service"]
    assert f'Environment="ZERO_CUSTODY_DIR={work}/shared 100%%"\n' in system_service
    assert 'Environment="ZERO_APP_NAME=ZERO Dev"\n' in system_service
    assert 'Environment="ZERO_DEVICE_NAME=Lab 50%%"\n' in system_service
    assert "UnsetEnvironment=ZERO_CUSTODY_DIR" not in system_service


@pytest.mark.parametrize(
    ("raw_value", "expected_line"),
    [
        ("Alex's Laptop", 'Environment="ZERO_DEVICE_NAME=Alex\'s Laptop"\n'),
        ('Say "Hi"', 'Environment="ZERO_DEVICE_NAME=Say \\"Hi\\""\n'),
        ("Lab\\Box", 'Environment="ZERO_DEVICE_NAME=Lab\\\\Box"\n'),
        ("Two Words", 'Environment="ZERO_DEVICE_NAME=Two Words"\n'),
        ("100%", 'Environment="ZERO_DEVICE_NAME=100%%"\n'),
        ('Alex\'s "Lab\\100%"', 'Environment="ZERO_DEVICE_NAME=Alex\'s \\"Lab\\\\100%%\\""\n'),
    ],
)
def test_systemd_units_quote_environment_values_per_systemd_syntax(
    paths, monkeypatch, raw_value, expected_line
):
    monkeypatch.setenv("ZERO_DEVICE_NAME", raw_value)
    service = activation.texts(paths, ["zero"])[f"{paths.http_door_unit}.service"]
    assert expected_line in service


def test_systemd_units_omit_unset_overrides_and_reject_newlines(paths, tmp_path, monkeypatch):
    monkeypatch.delenv("ZERO_CUSTODY_DIR", raising=False)
    monkeypatch.delenv("ZERO_APP_NAME", raising=False)
    monkeypatch.delenv("ZERO_DEVICE_NAME", raising=False)

    service = activation.texts(paths, ["zero"])[f"{paths.http_door_unit}.service"]
    assert "UnsetEnvironment=ZERO_CUSTODY_DIR\n" in service
    assert 'Environment="ZERO_CUSTODY_DIR=' not in service
    assert "ZERO_APP_NAME" not in service
    assert "ZERO_DEVICE_NAME" not in service

    # An explicit other home does not inherit ambient ZERO_CUSTODY_DIR and explicitly unsets it.
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(tmp_path / "ambient-custody"))
    other = Paths(tmp_path / "other-home")
    other_service = activation.texts(other, ["zero"])[f"{other.http_door_unit}.service"]
    assert "UnsetEnvironment=ZERO_CUSTODY_DIR\n" in other_service
    assert 'Environment="ZERO_CUSTODY_DIR=' not in other_service

    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(tmp_path / "bad\nline"))
    with pytest.raises(ValueError, match="newlines"):
        activation.texts(Paths(paths.home), ["zero"])

    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(tmp_path / "bad\x07bell"))
    with pytest.raises(ValueError, match="control"):
        activation.texts(Paths(paths.home), ["zero"])


def test_http_door_launcher_isolates_custody_for_explicit_other_homes(
    paths, tmp_path, monkeypatch
):
    real_custody = tmp_path / "real-custody"
    real_custody.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    link = work / "rel-custody"
    link.symlink_to(real_custody, target_is_directory=True)

    monkeypatch.chdir(work)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", "rel-custody")
    monkeypatch.setenv("ZERO_APP_NAME", "ZERO Door")
    monkeypatch.setenv("ZERO_DEVICE_NAME", "Alex's Laptop")

    # Transient systemd-run forwards resolved custody for the current home, and unsets it for others.
    same_argv = services.browser_command(paths, "zero-door-unit", ["door-bin"])
    assert f"--setenv=ZERO_HOME={paths.home}" in same_argv
    assert f"--setenv=ZERO_CUSTODY_DIR={link}" in same_argv
    assert "UnsetEnvironment=ZERO_CUSTODY_DIR" not in same_argv

    other = Paths(tmp_path / "other-home")
    other_argv = services.browser_command(other, "zero-door-other", ["door-bin"])
    assert f"--setenv=ZERO_HOME={other.home}" in other_argv
    assert not any(arg.startswith("--setenv=ZERO_CUSTODY_DIR=") for arg in other_argv)
    unset_index = other_argv.index("UnsetEnvironment=ZERO_CUSTODY_DIR")
    assert other_argv[unset_index - 1] == "-p"

    # Detached fallback resolves relative custody for the current home and strips it for another home.
    calls = []

    def fake_knock(_port, _seconds=launcher.KNOCK_SECONDS):
        return bool(calls)

    monkeypatch.setattr(launcher, "knock", fake_knock)
    monkeypatch.setattr(launcher, "answers", lambda paths, seconds: bool(calls))
    launcher.ensure_door(
        paths, command=["door-bin"], managed=False,
        popen=lambda argv, **kw: calls.append((argv, kw)),
    )
    [(_, same_options)] = calls
    assert same_options["cwd"] == "/"
    assert same_options["env"]["ZERO_HOME"] == str(paths.home)
    assert same_options["env"]["ZERO_CUSTODY_DIR"] == str(link)
    assert same_options["env"]["ZERO_APP_NAME"] == "ZERO Door"
    assert same_options["env"]["ZERO_DEVICE_NAME"] == "Alex's Laptop"

    calls.clear()
    launcher.ensure_door(
        other, command=["door-bin"], managed=False,
        popen=lambda argv, **kw: calls.append((argv, kw)),
    )
    [(_, other_options)] = calls
    assert other_options["cwd"] == "/"
    assert other_options["env"]["ZERO_HOME"] == str(other.home)
    assert "ZERO_CUSTODY_DIR" not in other_options["env"]

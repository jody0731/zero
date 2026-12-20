"""The workbench in a paired browser with a scripted computer-use worker."""

from workbench_case import exercise


def test_browser_workbench(paths, tmp_path):
    exercise(paths, tmp_path)


def test_chromium_profile_stays_out_of_unadmitted_home(tmp_path):
    import os
    from pathlib import Path
    import subprocess

    module = Path(__file__).resolve().parents[3] / "operating_system/workbench.js"
    home = tmp_path / "virgin"
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    profiles = set()
    for configured, cache in [
        (str(home), home / "cache"), (str(home), alias / "virgin/cache"),
        ("~/virgin", home / "cache"), ("~/virgin", alias / "virgin/cache"),
    ]:
        script = """
        const host = require(process.argv[1]);
        const app = { setPath: (name, path) => console.log(path) };
        host.bootstrap(app);
        require("node:assert/strict").deepEqual(host.appearance(), { theme: "system", motion: "on" });
        require("node:assert/strict").equal(process.env.ZERO_HOME, process.argv[2]);
        """
        result = subprocess.check_output(["node", "-e", script, module, home], cwd=tmp_path, text=True,
            env={**os.environ, "ZERO_HOME": configured, "HOME": str(tmp_path),
                 "ZERO_DESKTOP_START": '{"bridge":["test"]}', "XDG_CACHE_HOME": str(cache)})
        profiles.update(result.splitlines())
        assert not home.exists()
        assert all(Path(p).is_dir() and not Path(p).resolve().is_relative_to(home)
                   for p in result.splitlines())
    assert len(profiles) == 1

    profile = home / "desktop"
    profile.mkdir(parents=True)
    layout = profile / "layout.json"
    for content, expected in [
        ('{"logoMotion":"off","theme":"dark"}', '["dark","off"]'),
        ('{"logoMotion":"system","theme":"light"}', '["light","system"]'),
        ('{"logoMotion":"unexpected","theme":"typo"}', '["system","on"]'),
        ('{', '["system","on"]'),
    ]:
        layout.write_text(content, encoding="utf-8")
        script = """
        const { theme, motion } = require(process.argv[1]).appearance();
        console.log(JSON.stringify([theme, motion]));
        """
        result = subprocess.check_output(["node", "-e", script, module], cwd=tmp_path, text=True,
            env={**os.environ, "ZERO_HOME": str(home)})
        assert result.strip() == expected
        assert layout.read_text(encoding="utf-8") == content

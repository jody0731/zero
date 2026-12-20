"""Real pipe inheritance and a sign-in launch gate without a real user display."""

import os
from pathlib import Path
import subprocess
import sys

import operating_system
from components.computer_use.cdp import PipeTransport
from operating_system import browser, browser_profiles
from operating_system.computer_processes import wait_for


def test_chrome_protocol_on_private_pipes(tmp_path):
    code = """
import os, sys
if sys.platform == "win32":
    import msvcrt
    incoming, outgoing = map(int, sys.argv[1].split('=')[1].split(','))
    reader = msvcrt.open_osfhandle(incoming, os.O_RDONLY | os.O_BINARY)
    writer = msvcrt.open_osfhandle(outgoing, os.O_WRONLY | os.O_BINARY)
else:
    reader, writer = 3, 4
data = bytearray()
while not data.endswith(b'\\0'):
    chunk = os.read(reader, 1024)
    if not chunk:
        raise SystemExit(2)
    data.extend(chunk)
with os.fdopen(writer, 'wb') as out:
    out.write(data)
"""

    def launch(argv, **options):
        if operating_system.SYSTEM == "windows":
            # Python expects user switches after the program, Chrome before.
            assert argv[1].startswith("--remote-debugging-io-pipes=")
            argv = [argv[0], *argv[2:], argv[1]]
        return subprocess.Popen(argv, cwd=tmp_path, **options)

    command = [sys.executable, "-I", "-c", code]
    process, source, sink = browser.Chrome(launch).headless(command, dict(os.environ))
    pipe = PipeTransport(source, sink)
    try:
        message = "Ω" + "x" * 200_000
        pipe.send(message)
        assert pipe.recv() == message.encode()
        assert process.wait(timeout=5) == 0
    finally:
        pipe.close()
        if process.poll() is None:
            process.kill()
            process.wait(5)


def test_private_window_waits_for_pid_then_closes_only_its_profile(tmp_path):
    profile = tmp_path / "special profile"
    flag = tmp_path / "started"
    argv = [sys.executable, "-I", "-c",
            "from pathlib import Path; import sys,time; Path(sys.argv[1]).touch(); time.sleep(20)",
            str(flag), f"--user-data-dir={profile}"]
    chrome = browser.Chrome(subprocess.Popen)
    with chrome.visible(argv, dict(os.environ)) as process:
        assert process.pid and not flag.exists()
    try:
        wait_for(process, flag.exists, "sign-in launch", timeout_seconds=5)
        assert browser_profiles.uses_profile(process.pid, profile)
        browser_profiles.stop_profile_process(process.pid, Path(str(profile) + "x"))
        assert process.poll() is None
        browser_profiles.stop_profile_process(process.pid, profile)
        assert process.wait(timeout=5) is not None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(5)

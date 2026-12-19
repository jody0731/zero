"""Peer authentication and real byte streams, independent of the application protocol."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import selectors
import socket
import subprocess
import sys
import tempfile

import pytest

import operating_system
from operating_system import door, home_lock, process_identity
import paths


def test_loopback_probe_distinguishes_free_port_from_live_listener(monkeypatch):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    if operating_system.SYSTEM == "windows":
        with monkeypatch.context() as patch:
            def unexpected(*args, **kwargs):
                pytest.fail("An unused loopback port should not wait for a TCP refusal.")
            patch.setattr(socket, "create_connection", unexpected)
            assert not operating_system.loopback_listening(port, 1)
    else:
        assert not operating_system.loopback_listening(port, 1)
    # The probe relinquishes the port and never shortcuts a real listener.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", port))
        listener.listen()
        listener.settimeout(3)
        assert operating_system.loopback_listening(port, 1)
        peer, _ = listener.accept()
        with peer:
            assert peer.recv(1) == b""


def test_local_door_authenticates_both_endpoints_and_multiplexes(tmp_path):
    with tempfile.TemporaryDirectory(prefix="zd-") as directory:
        path = Path(directory).resolve() / "door"
        server = door.listen(path)
        try:
            if operating_system.SYSTEM == "windows":
                with pytest.raises(PermissionError):
                    door.listen(path)
            with ThreadPoolExecutor(max_workers=1) as clients:
                for index in range(3):
                    with pytest.raises(TimeoutError):
                        server.accept()
                    connected = clients.submit(door.connect, path, 5)
                    stream, _ = server.accept()
                    with stream, connected.result(5) as other, selectors.DefaultSelector() as selector:
                        for end in (stream, other):
                            assert door.peer(end) == (os.getpid(), door.owner())
                        stream.setblocking(False)
                        selector.register(stream, selectors.EVENT_READ)
                        assert not selector.select(0)
                        other.sendall(str(index).encode())
                        assert selector.select(2)
                        assert stream.recv(1) == str(index).encode()
                        stream.sendall(b"ok")
                        assert other.recv(2) == b"ok"
        finally:
            server.close()
            door.remove(path)


def test_independent_server_and_maintenance_admission(tmp_path):
    places = paths.Paths(tmp_path.resolve() / "new-home")
    with home_lock.acquire_server_lock(places, wait_seconds=0):
        with pytest.raises(home_lock.HomeLockBusy):
            home_lock.acquire_server_lock(places, wait_seconds=0)
        with home_lock.acquire_app_write_lock(places.home, wait_seconds=0):
            with pytest.raises(home_lock.HomeLockBusy):
                home_lock.acquire_maintenance_lock(places)
    with home_lock.acquire_maintenance_lock(places):
        with pytest.raises(home_lock.HomeLockBusy):
            home_lock.acquire_app_write_lock(places.home, wait_seconds=0)
    assert not places.home.exists()


def test_process_exit_and_pinned_owner():
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
        try:
            target = process_identity.pin(child.pid)
            try:
                assert target.pid == child.pid
                assert not target.wait_exited(0)
                child.stdin.write(b"stop\n")
                child.stdin.flush()
                assert target.wait_exited(5)
            finally:
                target.close()
        finally:
            if child.poll() is None:
                child.kill()


def test_light_client_and_server_choose_the_same_native_endpoint(tmp_path, monkeypatch):
    from client.local import ClientPaths

    with tempfile.TemporaryDirectory(prefix="zd-") as short:
        if operating_system.SYSTEM == "windows":
            monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        else:
            monkeypatch.setenv("XDG_RUNTIME_DIR", short)
        for size in (95, 102, 103, 104, 107, 108, 161):
            length = size - len(os.fsencode(Path(short) / "x" / "run" / "zero.sock")) + 1
            top = Path(short) / ("x" * length)
            client, server = ClientPaths(top), paths.Paths(top)
            assert client.socket == server.socket and client.run == server.run
            if operating_system.SYSTEM == "windows":
                assert client.run == top / "run"
                assert door.pipe_name(client.socket).startswith("\\\\.\\pipe\\zero-")
            else:
                assert (client.run == top / "run") == (size <= door.socket_limit)
                assert len(os.fsencode(client.socket)) <= door.socket_limit


def test_web_handoff_is_limited_to_one_installation_home_and_generation(tmp_path):
    import time
    from installation import install_folder, web_host

    store = install_folder.InstallFolder(tmp_path / "store")
    store.leases.mkdir(parents=True)
    a = web_host.WebHost(store, tmp_path / "one")
    b = web_host.WebHost(store, tmp_path / "two")
    with b.serving("0.8.0", 4911) as leave:
        with ThreadPoolExecutor(max_workers=1) as callers:
            with a.serving("0.8.0", 4910) as retiring:
                assert a.retire(keep=("0.8.0", 4910)) is None
                installed = a.active()
                assert installed["pid"] == os.getpid()
                assert not retiring()
                request = callers.submit(a.retire, keep=("0.8.1", 4910))
                for _ in range(200):
                    if retiring():
                        break
                    time.sleep(0.01)
                assert retiring() and not request.done()
            assert request.result(3) == installed
        assert a.active() is None and not leave()
        # Simulate a crash between binding and cleanup.
        a.registration.write_bytes(b"lost")
        assert a.active() is None
        with a.serving("0.8.1", 4910) as new:
            assert not new() and a.active()["version"] == "0.8.1"
            with pytest.raises(TimeoutError):
                a.retire(seconds=0)
            assert not new()

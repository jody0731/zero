"""Find the browser service or start it on demand under the home's launch lock."""

import http.client
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import urlencode

from operating_system import activation, home_lock, loopback_listening, services
from apps.http_door import guard
from client.connection import Connection, NotRunning, read_token
from client.launcher import ensure_server, hello
from installation import coordinator, install_folder, web_host
from paths import CUSTODY_DIR_ENV, own_python, release_command, release_folder
from protocol import version

# How long a start may take before the door answers
START_SECONDS = 10
POLL_SECONDS = 0.05
KNOCK_SECONDS = 1.0


def url(paths):
    return f"http://127.0.0.1:{paths.http_door_port}"


def knock(port, seconds=KNOCK_SECONDS):
    """Whether something takes connections on 127.0.0.1:`port`."""
    return loopback_listening(port, seconds)


def answers(paths, seconds=2.0):
    """Whether ZERO's door answers there (its own page, signed out), not
    another program on the same port."""
    # http.client, not urllib: no proxy of the environment's in between
    conn = http.client.HTTPConnection("127.0.0.1", paths.http_door_port,
                                      timeout=seconds)
    try:
        conn.request("GET", "/ui/style.css")
        reply = conn.getresponse()
        reply.read()
        return (reply.getheader("Server") or "").startswith("ZERO")
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def door_command(code=None, *, paths=None):
    """Installed activation follows the stable command. On demand, match the server."""
    code = Path(code) if code else Path(__file__).resolve().parents[2]
    release = release_folder(code)
    if release is None:
        return [*own_python(), str(code / "apps/cli/main.py"), "http-door", "serve"]
    store = install_folder.store_for(release)
    if store is not None:
        if paths is None:
            command = store.path / "launcher" / release_command(release).name
            return [str(command), "http-door", "serve"]
        running = hello(paths)
        try:
            release = store.newest(
                paths.home, protocol=version.PROTOCOL, features=version.REQUIRED_FEATURES,
                version=running["version"] if running and not running["development"] else None,
            )
        except (OSError, install_folder.InstallError) as error:
            raise NotRunning(str(error)) from None
    return [str(release_command(release)), "http-door", "serve"]


DETACHED = "ZERO_DETACHED_HTTP_DOOR"


def ensure_door(paths, command=None, popen=subprocess.Popen,
                run=subprocess.run, managed=None, seconds=START_SECONDS):
    """The door's URL once something answers on its port: started here when
    nothing does. NotRunning when it doesn't start, or the port is another
    program's."""
    port = paths.http_door_port
    store = install_folder.installed()
    host = web_host.WebHost(store, paths.home) if store else None

    def ready():
        if not answers(paths, seconds=seconds):
            return False
        if host:
            record = host.active()
            if record is None or (record["version"], record["port"]) != (selected, port):
                raise NotRunning(f"127.0.0.1:{port} is serving a different ZERO installation.")
        return True

    try:
        lease = home_lock.acquire_door_start_lock(paths, wait_seconds=seconds)
    except home_lock.HomeLockBusy as error:
        raise NotRunning(str(error)) from None
    with lease:
        # A coordinator may have left an unfinished transaction while we waited.
        try:
            coordinator.ensure_startable(store)
        except (install_folder.Busy, install_folder.InstallError) as error:
            raise NotRunning(str(error)) from None
        if host:
            running = hello(paths)
            selected = (running["version"] if running and not running["development"]
                        else store.current_version())
            try:
                host.retire(keep=(selected, port), seconds=seconds)
            except TimeoutError as error:
                raise NotRunning(str(error)) from error
        if knock(port):
            if ready():
                return url(paths)
            raise NotRunning(f"127.0.0.1:{port} is another program's; set "
                             "[http_door] port in config.toml to another")
        command = command or door_command(paths=paths)
        if managed is None:
            managed = services.available(run)
        # A name of its own, beside the installed units' (when the socket
        # is off)
        unit = f"{paths.http_door_unit}-on-demand"
        if managed:
            result = run(services.browser_command(paths, unit, command),
                         capture_output=True, text=True, timeout=seconds)
            managed = result.returncode == 0
        if not managed:
            child_env = dict(os.environ)
            child_env.pop(CUSTODY_DIR_ENV, None)
            child_env.update(paths.environment())
            child_env[DETACHED] = "1"
            popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.STDOUT, env=child_env, **services.detached())
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if knock(port, 0.2) and ready():
                return url(paths)
            time.sleep(POLL_SECONDS)
    raise NotRunning(f"ZERO's HTTP door didn't answer on 127.0.0.1:{port}")


def web_url(paths):
    if activation.clean_address_installed(paths, door_command()):
        return "http://zero.localhost"
    return f"http://zero.localhost:{paths.http_door_port}"


def sign_in_url(paths):
    """The page's one-use sign-in link (guard.py), from the app token."""
    token = read_token(paths.app_token)
    if token is None:
        raise NotRunning(f"no app token at {paths.app_token}: ZERO's server "
                         "makes it when it starts")
    return f"{web_url(paths)}/?sign_in={guard.sign_in_code(token)}"

def open_page(paths, launch, *, report, progress=None):
    """Return a fresh, single-use link for either host, even after an idle exit."""
    if progress:
        progress("sessions")
    Connection(paths, ensure=lambda: ensure_server(paths, report=report)).hello()
    if progress:
        progress("connection")
    ensure_door(paths)
    link = sign_in_url(paths)
    return link + "&" + urlencode(launch) if launch else link

"""Give the same model API a direct or OpenSSH-backed HTTP connection."""

from ipaddress import ip_address, ip_network
import re
import weakref
from urllib.parse import urlsplit

import httpcore2
import httpx2

from operating_system import model_links


NETWORKS = tuple(map(ip_network, (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "::1/128", "fc00::/7",
)))
ALIAS = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,252}")


def ssh_target(url):
    """ssh://alias[:ssh-port]/model-port/v1 keeps each destination distinct."""
    try:
        parts = urlsplit(url)
        host = parts.netloc.partition(":")[0]
        port = parts.path.split("/", 2)[1]
        if (parts.scheme == "ssh" and ALIAS.fullmatch(host) and parts.username is None
                and parts.password is None and parts.port != 0
                and not parts.netloc.endswith(":") and re.fullmatch("[0-9]{1,5}", port)
                and 0 < int(port) <= 65535):
            return host, parts.port, int(port)
    except (IndexError, ValueError):
        pass
    raise ValueError("Use ssh://alias[:ssh-port]/model-port/v1.")


def private(url):
    try:
        parts = urlsplit(url)
        if parts.scheme == "ssh":
            return bool(ssh_target(url))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        host = parts.hostname.lower().rstrip(".")
        if host == "localhost" or host.endswith((".lan", ".ts.net")):
            return True
        address = ip_address(host)
        return any(address in network for network in NETWORKS)
    except ValueError:
        return False


def remote(url):
    return isinstance(url, str) and (url.startswith("ssh://") or (
        private(url) and urlsplit(url).hostname not in ("localhost", "127.0.0.1", "::1")
    ))


class _Stream(httpcore2.NetworkStream):
    def __init__(self, target):
        try:
            self.forward = model_links.Forward(target)
        except OSError as error:
            raise httpcore2.ConnectError(str(error)) from error
        self.stream = self.forward.stream
        # The process registry holds forwards, never their HTTP streams.
        self.release = weakref.finalize(self, self.forward.close)

    def read(self, max_bytes, timeout=None):
        try:
            self.stream.settimeout(timeout)
            return self.stream.recv(max_bytes)
        except TimeoutError as error:
            raise httpcore2.ReadTimeout(str(error)) from error
        except OSError as error:
            raise httpcore2.ReadError(str(error)) from error

    def write(self, buffer, timeout=None):
        try:
            self.stream.settimeout(timeout)
            self.stream.sendall(buffer)
        except TimeoutError as error:
            raise httpcore2.WriteTimeout(str(error)) from error
        except OSError as error:
            raise httpcore2.WriteError(str(error)) from error

    def get_extra_info(self, info):
        if info == "is_readable":
            try:
                return model_links.readable(self.stream)
            except (ValueError, OSError):
                return True
        return None

    def close(self):
        self.release()


class _Tunnel(httpcore2.NetworkBackend):
    def __init__(self, target):
        self.target = target

    def connect_tcp(self, host, port, **options):
        if (host, port) != ("127.0.0.1", self.target[2]):
            raise httpcore2.ConnectError("SSH destination changed.")
        return _Stream(self.target)


class _SSHTransport(httpx2.HTTPTransport):
    """The SDK and caches see a stable URL. Only the forwarded HTTP peer sees loopback."""

    def __init__(self, url):
        self.target = ssh_target(url)
        self._pool = httpcore2.ConnectionPool(
            network_backend=_Tunnel(self.target), max_connections=8, max_keepalive_connections=0,
        )

    def handle_request(self, request):
        if not model_links.same_target(ssh_target(str(request.url)), self.target):
            raise httpx2.ConnectError("SSH destination changed.")
        host = f"127.0.0.1:{self.target[2]}"
        path = request.url.raw_path.partition(b"/")[2].partition(b"/")[2]
        forwarded = httpx2.Request(
            request.method, httpx2.URL(f"http://{host}").copy_with(raw_path=b"/" + path),
            headers={**request.headers, "host": host}, stream=request.stream,
            extensions=request.extensions,
        )
        return super().handle_request(forwarded)


def client(url, *, timeout, transport=None, **options):
    if transport is None and url.startswith("ssh://"):
        transport = _SSHTransport(url)
    if private(url):
        options["trust_env"] = False
    if transport is not None:
        options["transport"] = transport
    return httpx2.Client(timeout=timeout, follow_redirects=False, **options)

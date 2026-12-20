"""Browser URL validation and session network availability."""

from urllib.parse import urlsplit

from components.web.tool import NETWORK_OFF


class NetworkError(ValueError):
    """The requested browser connection cannot run."""


def url_host(url):
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except (TypeError, ValueError, AttributeError):
        raise NetworkError("The browser URL must be an HTTP or HTTPS address.") from None
    if (parts.scheme not in ("http", "https") or not host or port == 0
            or parts.username is not None or parts.password is not None
            or "\\" in url or any(char.isspace() or ord(char) < 32 for char in url)):
        raise NetworkError("The browser URL must be an HTTP or HTTPS address without credentials.")
    return host_name(host)


def host_name(host):
    try:
        return host.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise NetworkError("The browser address has an invalid hostname.") from None


class BrowserNetwork:
    def __init__(self, network):
        self.network = network

    def check_url(self, url):
        if self.network != "on":
            raise NetworkError(NETWORK_OFF)
        return url_host(url)

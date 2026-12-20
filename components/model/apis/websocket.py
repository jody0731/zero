"""WebSocket handshakes pinned to the connector's original URL."""

from websockets.exceptions import InvalidStatus
from websockets.sync.client import ClientConnection, connect


class WebSocketRedirect(Exception):
    def __init__(self, status):
        self.status = status


class PinnedConnection(ClientConnection):
    def handshake(self, *args, **kwargs):
        try:
            return super().handshake(*args, **kwargs)
        except InvalidStatus as error:
            # The library retries redirects only when it receives InvalidStatus.
            status = error.response.status_code
            if 300 <= status < 400:
                raise WebSocketRedirect(status) from None
            raise


def pinned_connect(url, **options):
    return connect(url, create_connection=PinnedConnection, **options)

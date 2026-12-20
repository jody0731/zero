"""Requests use the current schema and older senders fail before dispatch."""

import pytest

from client.connection import Connection
from protocol import version
from server.server import Server
from server.services import Refused


@pytest.mark.parametrize("asked", [None, True, "15", *range(15)])
def test_old_or_invalid_protocol_is_refused(asked):
    with pytest.raises(Refused, match="protocol"):
        Server.protocol_of({"protocol": asked} if asked is not None else {})


def test_current_schema_is_the_only_reply_format():
    assert Server.protocol_of({"protocol": 15}) == version.PROTOCOL == 15
    assert Server.protocol_of({"protocol": 16}) == 15


def test_connection_distinguishes_an_omission_from_a_null_reset(paths, monkeypatch):
    connection = Connection(paths, source="cli")
    sent = []

    def remember(request):
        sent.append(request)
        return {}

    monkeypatch.setattr(connection, "call", remember)
    connection.set("session", mode="readOnly")
    connection.set("session", thinking_effort=None)
    connection.send("use config")
    connection.send("use default", thinking_effort=None)
    assert "thinking_effort" not in sent[0] and "thinking_effort" not in sent[2]
    assert sent[1]["thinking_effort"] is None
    assert sent[3]["thinking_effort"] is None

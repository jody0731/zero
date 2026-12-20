"""Masked answers survive parking and incompatible senders are refused."""

import pytest

from core import entries, replay
from custody import CustodyStore
from protocol import version
from server import replies
from server.server import Server
from test_custody import MemoryKeyring
from test_park import go, parking
from test_credentials import REF, SECRET, answer, configure, form, park, parked_model


@pytest.mark.parametrize("backend", ["keyring", "local_file"])
def test_masked_answers_require_current_protocol(parking, paths, backend):
    client_version = version.PROTOCOL
    configure()
    runtime = parking({"setup": parked_model(form())})
    service = runtime.services["credentials"]
    if backend == "keyring":
        service.store = CustodyStore(service.store.directory, keyring=MemoryKeyring())
    try:
        sid, ask = park(runtime)
        server = Server(runtime, paths)
        name = "credentials"
        status = server.answer({"message": "credentials/status"})
        assert status["storage_backend"] == backend and status["count"] == 0
        assert "storage_notice" in replies.ask_row(ask)
        record = next(r for r in runtime.read_records(sid) if entries.has(r.entry, "ask"))
        event = replies.event({"record": record})
        assert "storage_notice" in event["record"]["entry"]["fields"]
        assert "storage_notice" in runtime.settled(sid)["ask"]
        system = replay.system_entry(replay.system_now(runtime.read_records(sid))).get("text")
        expected_label = "OS keyring" if backend == "keyring" else "machine-local 0600 file"
        assert f"Credentials: 0 saved ({expected_label})." in system
        request = {**answer(sid, ask), "message": f"{name}/answer"}
        for old in range(8, version.OLDEST):
            reply = server.reply_to(request["message"], request, old)
            assert not reply["ok"] and "protocols 15 to 15" in reply["error"]
            assert service.store.get_secret(REF) is None
            assert runtime.store.open_ask(sid)["id"] == ask["id"]
        assert server.reply_to(request["message"], request, client_version) == {"ok": True, "saved": True}
        go(runtime)
        assert service.store.get_secret(REF) == {"api_key": SECRET}
        assert server.reply_to(request["message"], {**request, "cancel": True}, client_version) == {
            "ok": True, "saved": True,
        }
    finally:
        runtime.stop()

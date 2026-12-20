"""The same five operations for Python, the command line and stdio MCP."""

from pathlib import Path
import threading
import time
from typing import Literal
import uuid

from client.connection import NoAnswer, NotRunning, ProtocolError, ServerAsleep, WaitDisconnected
from client.local import LocalClient
from protocol.messages import MESSAGES, MODES, NETWORKS, request


Mode = Literal[*MODES]
Network = Literal[*NETWORKS]
State = Literal["idle", "running", "waiting_for_answer", "waiting_for_user", "stopped", "failed"]
Predicate = Literal["any_settled", "all_settled", "quiet", "any_event"]


def workspace_of(folder):
    if folder is not None:
        return str(Path(folder).expanduser().absolute())
    try:
        current = Path.cwd()
    except OSError:
        return None
    return str(current) if current != current.parent else None


def fields(arguments):
    names = {"message": "text"}
    return {names.get(k, k): v for k, v in arguments.items() if k != "self" and v is not None}


def check_cancelled(connection):
    if connection.is_cancelled():
        raise NotRunning("request cancelled")


def ensure_before(connection, deadline):
    """Bound initial startup as well as a relaunch after a disconnected wait."""
    check_cancelled(connection)
    if connection.checked or not connection.ensure:
        return
    done = threading.Event()
    errors = []

    def ensure():
        try:
            connection.ready()
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    threading.Thread(target=ensure, name="agent-connect", daemon=True).start()
    while not done.wait(min(.02, max(0, deadline - time.monotonic()))):
        check_cancelled(connection)
        if time.monotonic() >= deadline:
            raise NoAnswer("Server startup deadline expired.")
    check_cancelled(connection)
    if errors:
        raise errors[0]
    if time.monotonic() >= deadline:
        raise NoAnswer("Server startup deadline expired.")


def observe(connection, payload, *, prepare=None):
    """Reattach on a dropped connection with one immutable admission id and one time budget."""
    seconds = payload["wait_seconds"]
    if type(seconds) not in (int, float) or not 0 <= seconds <= 3600:
        raise ValueError("wait_seconds must be a number from 0 through 3600.")
    deadline = time.monotonic() + (seconds or 10)
    if MESSAGES[payload["message"]]["changes"]:
        payload["id"] = str(uuid.uuid4())
    backoff = .025
    connected = False
    while True:
        try:
            ensure_before(connection, deadline)
            if prepare is not None:
                prepare(payload)
                prepare = None
                if time.monotonic() >= deadline:
                    raise NoAnswer("Model selection deadline expired.")
            remaining = max(0, deadline - time.monotonic())
            payload["wait_seconds"] = remaining if seconds else 0
            reply = connection.reply_to(
                payload, timeout=remaining + 1, retry_on_not_running=False, ensure_ready=False,
            )
            if reply.get("bye"):
                raise WaitDisconnected(reply["bye"], reply.get("error"))
            if not reply["ok"]:
                raise ProtocolError(reply["error"], code=reply.get("code"),
                                    model_failure=reply.get("model_failure"))
            return reply
        except NoAnswer:
            raise
        except NotRunning as exc:
            check_cancelled(connection)
            if isinstance(exc, ServerAsleep) and not connected and not connection.ensure:
                raise
            connected = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            connection.checked = False
            if connection._cancel_event.wait(min(backoff, remaining)):
                raise NotRunning("request cancelled") from None
            backoff = min(.25, 2 * backoff)


class ZeroClient(LocalClient):
    """Commission agents and read durable receipts through a local connection."""

    def _select_model(self, payload):
        model = payload.get("model")
        effort = payload.get("effort")
        if model is None or effort is None:
            if (sid := payload.get("agent_id") or payload.get("fork_from")) is not None:
                # This preflight must leave new human input for the caller's receipt.
                settings = self.connection.call(request(
                    "agent/read", agent_id=sid, limit=1, advance_cursor=False,
                ))["receipt"]["settings"]
                inherited = settings.get("effort")
            else:
                settings = self.connection.hello()
                inherited = settings.get("thinking_effort")
            model = model or settings.get("model")
            effort = effort or inherited or "default"
        if model and (account := self._certify_selection(model, effort)):
            payload["require_registration_id"] = account

    def _observe_turn(self, name, arguments):
        prepare = self._select_model if "model" in arguments or "effort" in arguments else None
        return observe(self.connection, request(name, **arguments), prepare=prepare)["receipt"]

    def start_agent(
        self, message: str, *, title: str = None, frame: str = "", workspace: str = None,
        place: str = "inherit", fork_from: str = None, fork_seq: int = None,
        mode: Mode = "workspace", network: Network = "on", model: str = None, effort: str = None,
        tools: list = None, skills: list = None, subagents: bool = True, boards: list = None,
        ask_policy: Literal["park_for_user", "return_to_caller"] = None,
        contacts: list = None, budget_weighted_tokens: int = None, turn_timeout_seconds: float = None,
        reply_schema: dict = None, wait_seconds: float = 50,
    ):
        workspace = workspace_of(workspace)
        return self._observe_turn("agent/start", fields(locals()))

    def agents(
        self, action: Literal["list", "read", "stop", "archive"], agent_id: str = None, *,
        workspace: str = None, state: State = None, since_seq: int = None, limit: int = None,
        discard_changes: bool = False,
    ):
        if action == "list":
            if agent_id is not None or since_seq is not None or discard_changes:
                raise ValueError("list accepts workspace, state and limit.")
            filters = {}
            if workspace is not None:
                filters["workspace"] = workspace_of(workspace)
            if state is not None:
                filters["state"] = state
            reply = self.connection.call(request(
                "agent/list", limit=50 if limit is None else limit, **filters,
            ))
            return {"agents": reply["agents"]}
        if not agent_id or workspace is not None or state is not None:
            raise ValueError("Give an agent_id for read, stop or archive.")
        if action == "read" and not discard_changes:
            payload = request(
                "agent/read", agent_id=agent_id, since_seq=0 if since_seq is None else since_seq,
                limit=100 if limit is None else limit,
            )
        elif (action in ("stop", "archive") and (action == "archive" or not discard_changes)
              and since_seq is None and limit is None):
            payload = request("agent/stop", agent_id=agent_id, close=action == "archive",
                              discard_changes=discard_changes)
        else:
            raise ValueError("Use since_seq with read, limit with read or list, discard_changes with archive.")
        return self.connection.call(payload)["receipt"]

    def message(
        self, agent_id: str, message: str, *, ask_id: str = None, choice: str = None,
        mode: Mode = None, network: Network = None, model: str = None, effort: str = None,
        reply_schema: dict = None, expected_seq: int = None, wait_seconds: float = 50,
    ):
        return self._observe_turn("agent/send", fields(locals()))

    def wait(self, agent_ids: list, *, until: Predicate = "any_settled", wait_seconds: float = 50):
        reply = observe(self.connection, request("agent/wait", **fields(locals())))
        return {"receipts": reply["receipts"], "timed_out": reply["timed_out"]}

    def board(
        self, action: Literal["open", "post", "read"], *, board_id: str = None,
        name: str = None, members: list = None, message: str = None, since_seq: int = 0, limit: int = 100,
    ):
        return self.connection.call(request("board/command", **fields(locals())))["board"]

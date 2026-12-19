"""The same nine operations for Python, the command line and stdio MCP."""

import json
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
Scope = Literal["user", "project", "builtin"]


def workspace_of(folder):
    if folder is not None:
        return str(Path(folder).expanduser().absolute())
    try:
        current = Path.cwd()
    except OSError:
        return None
    return str(current) if current != current.parent else None


def fields(arguments):
    names = {"message": "text", "source": "script"}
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

    def send_message(
        self, agent_id: str, message: str, *, ask_id: str = None, choice: str = None,
        mode: Mode = None, network: Network = None, model: str = None, effort: str = None,
        reply_schema: dict = None, expected_seq: int = None, wait_seconds: float = 50,
    ):
        return self._observe_turn("agent/send", fields(locals()))

    def wait_for_agents(self, agent_ids: list, *, until: Predicate = "any_settled", wait_seconds: float = 50):
        reply = observe(self.connection, request("agent/wait", **fields(locals())))
        return {"receipts": reply["receipts"], "timed_out": reply["timed_out"]}

    def read_agent(self, agent_id: str, *, since_seq: int = 0, limit: int = 100):
        return self.connection.call(request("agent/read", **fields(locals())))["receipt"]

    def list_agents(self, *, workspace: str = None, state: State = None, limit: int = 50):
        if workspace is not None:
            workspace = workspace_of(workspace)
        reply = self.connection.call(request("agent/list", **fields(locals())))
        return {"agents": reply["agents"]}

    def stop_agent(self, agent_id: str, *, close: bool = False, discard_changes: bool = False):
        return self.connection.call(request("agent/stop", **fields(locals())))["receipt"]

    def board(
        self, action: Literal["open", "post", "read"], *, board_id: str = None,
        name: str = None, members: list = None, message: str = None, since_seq: int = 0, limit: int = 100,
    ):
        return self.connection.call(request("board/command", **fields(locals())))["board"]

    def run_workscheme(
        self, name: str = None, *, source: str = None, args: dict = None, workspace: str = None,
        scope: Scope = None, expected_sha256: str = None, wait_seconds: float = 50,
    ):
        if (name is None) == (source is None):
            raise ValueError("Choose one workscheme name or inline source.")
        if args is not None:
            if not isinstance(args, dict):
                raise ValueError("args must be a JSON object.")
            json.dumps(args, allow_nan=False)
        workspace = workspace_of(workspace)
        return observe(self.connection, request("workscheme/run", **fields(locals())))["receipt"]

    def workschemes(
        self, action: Literal["api", "list", "read", "save"], *, name: str = None, source: str = None,
        workspace: str = None, scope: Scope = None,
    ):
        workspace = workspace_of(workspace)
        reply = self.connection.call(request("workscheme/catalog", **fields(locals())))
        key = {"list": "workschemes", "api": "api"}.get(action, "workscheme")
        return {key: reply[key]}

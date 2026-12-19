"""JSON-line requests and a closeable, long-lived watch stream; each request
built from the protocol's messages (protocol/messages.py), naming the
protocol it is written in, the app token where the user keeps one, and, for
a message that changes something, an id of its own.

A connection that fails or drops before its reply is NotRunning: the caller may
start a server and send the same request again, with the same message id, which
the server runs once. A server that takes the connection but never answers is
NoAnswer: the request may still be running there, so it isn't sent again.
"""

import base64
import json
import os
import selectors
import socket
import threading
import time
import uuid

from client import transport
from client.transport import (
    AuthorizationRefused, NoAnswer, NotRunning, ProtocolError, ServerAsleep,
    WaitDisconnected, exchange, read_token,
)
from protocol import version
from protocol.messages import (
    AUTHORIZATION_REFUSED, MESSAGES, SESSION_ID_ENV, request as build,
)

OMITTED = object()


def command_session():
    """The session this process is a command of, as ZERO set it in the
    environment of every command it runs; None outside one."""
    return os.environ.get(SESSION_ID_ENV) or None


class RelayPool:
    """One HTTP door, one endpoint. A socket has one borrower at a time.

    Only complete, explicitly reusable replies return to the pool. Streams,
    deferred waits and uncertain writes never lend their socket to a new call.
    """

    def __init__(self, path, limit=8):
        self.path = path
        self.limit = limit
        self.lock = threading.Lock()
        self.idle = []
        self.sockets = set()
        self.closed = False
        self.authorized = threading.Event()

    def acquire(self, timeout):
        with self.lock:
            if self.closed:
                raise NotRunning("The HTTP door is closing.")
            while self.idle:
                stream, returned_at = self.idle.pop()
                if time.monotonic() - returned_at < 20:
                    # EOF, or any unsolicited bytes, retire a channel.
                    with selectors.DefaultSelector() as selector:
                        selector.register(stream, selectors.EVENT_READ)
                        if not selector.select(0):
                            return stream
                self.sockets.discard(stream)
                stream.close()
        stream = transport.connect(self.path, timeout)
        with self.lock:
            if self.closed:
                stream.close()
                raise NotRunning("The HTTP door is closing.")
            self.sockets.add(stream)
        return stream

    def release(self, stream, reusable):
        with self.lock:
            if reusable and not self.closed and len(self.idle) < self.limit and stream.fileno() >= 0:
                self.idle.append((stream, time.monotonic()))
                return
            self.sockets.discard(stream)
        stream.close()

    def close(self):
        with self.lock:
            self.closed = True
            streams = tuple(self.sockets)
            self.idle.clear()
            self.sockets.clear()
        for stream in streams:
            try:
                stream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            stream.close()


def request(path, payload, timeout=30):
    return exchange(path, payload, timeout)


_DEFAULT_REQUEST = request


def whole(payload, token=None, relayed_for_pid=None, relayed=False):
    """A request as it goes out: its protocol, the token where there is one,
    an id of its own for a message that changes something and has none, and
    for a relay, the process it sends this for."""
    payload = {"protocol": version.PROTOCOL, **payload}
    spec = MESSAGES.get(payload.get("message"))
    if spec is not None and spec["changes"] and not payload.get("id"):
        payload["id"] = str(uuid.uuid4())
    if token is not None:
        payload["token"] = token
    if relayed_for_pid is not None:
        payload["relayed_for_pid"] = relayed_for_pid
    if relayed:
        payload["relayed"] = True
    return payload


def _watch_request(session, after, draft_deltas):
    return build("session/watch", session=session, after=after, draft_deltas=draft_deltas)


class Watch:
    """A stream of events: a session's (`session/watch`), or the session
    list's (`session/list` with `watch`, `payload` given)."""

    def __init__(self, path, session=None, after=0, payload=None, token=None,
                 relayed_for_pid=None, relayed=False, *, draft_deltas=True):
        self.conn = transport.connect(path)
        self._close_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self.stream = None
        # The reason the server gave when it closed this watch, if it did
        self.bye = None
        self.relayed = relayed
        payload = whole(
            payload or _watch_request(session, after, draft_deltas),
            token, relayed_for_pid, relayed=relayed,
        )
        try:
            self.conn.sendall((json.dumps(payload) + "\n").encode())
            self.conn.settimeout(None)
            self.stream = self.conn.makefile(encoding="utf-8")
        except (ConnectionResetError, BrokenPipeError):
            self.conn.close()
            raise NotRunning("ZERO's server closed the connection") from None
        except BaseException:
            self.conn.close()
            raise

    def __iter__(self):
        """Events until the server closes the watch; a `bye` ends it, and its
        reason is kept in `bye`."""
        while True:
            with self._read_lock:
                if self.stream is None:
                    return
                line = next(self.stream, None)
            if line is None:
                return
            event = json.loads(line)
            if event.get("ok") is False:
                if self.relayed and event.get("code") == AUTHORIZATION_REFUSED:
                    raise AuthorizationRefused(event["error"])
                raise ProtocolError(event["error"])
            if "bye" in event:
                self.bye = event["bye"]
                return
            yield event

    def close(self):
        # Both the UI and its reader can finish a watch. Interrupt a blocked
        # read before waiting for exclusive access to the text stream.
        with self._close_lock:
            if self.stream is None:
                return
            try:
                self.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            with self._read_lock:
                stream, self.stream = self.stream, None
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            try:
                self.conn.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class Connection:
    """`ensure()` finds or starts a server, and checks its versions: called before
    the first request, and again when a request finds no server.
    `relayed_for_pid`: for a relay (ZERO's HTTP door), the process of its own
    client that each request is sent for, where the kernel named it."""

    def __init__(self, paths, ensure=None, source=None, relayed_for_pid=None,
                 relayed=False, *, actor=None, ceiling=None, pool=None,
                 _cancel_event=None, _active_sockets_lock=None,
                 _active_sockets=None):
        self.paths = paths
        self.ensure = ensure
        self.source = source or f"terminal-{os.getpid()}"
        self.relayed_for_pid = relayed_for_pid
        self.relayed = bool(relayed)
        self.pool = pool
        self.actor = actor
        self.ceiling = dict(ceiling) if isinstance(ceiling, dict) else None
        self._ready = threading.Event()
        self._launch_lock = threading.Lock()
        self._token = None
        self._features = None
        self._cancel_event = _cancel_event if _cancel_event is not None else threading.Event()
        self._active_sockets_lock = (
            _active_sockets_lock if _active_sockets_lock is not None else threading.Lock()
        )
        self._active_sockets = _active_sockets if _active_sockets is not None else set()

    def with_context(self, *, actor=OMITTED, ceiling=OMITTED):
        """Return a Connection snapshot with overridden actor/ceiling sharing cancel state."""
        cloned = Connection(
            self.paths,
            ensure=self.ensure,
            source=self.source,
            relayed_for_pid=self.relayed_for_pid,
            relayed=self.relayed,
            pool=self.pool,
            actor=self.actor if actor is OMITTED else actor,
            ceiling=self.ceiling if ceiling is OMITTED else ceiling,
            _cancel_event=self._cancel_event,
            _active_sockets_lock=self._active_sockets_lock,
            _active_sockets=self._active_sockets,
        )
        cloned._ready = self._ready
        cloned._launch_lock = self._launch_lock
        cloned._token = self._token
        cloned._features = self._features
        return cloned

    def is_cancelled(self):
        return self._cancel_event.is_set()

    def cancel(self):
        """Abort any active blocking socket on this Connection immediately."""
        self._cancel_event.set()
        with self._active_sockets_lock:
            sockets = tuple(self._active_sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _track_socket(self, sock, active):
        if active:
            with self._active_sockets_lock:
                self._active_sockets.add(sock)
                cancelled = self._cancel_event.is_set()
            if cancelled:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
                raise NotRunning("request cancelled")
        else:
            with self._active_sockets_lock:
                self._active_sockets.discard(sock)

    def token(self):
        """The app token, read once there is one to read."""
        if self._token is None:
            self._token = read_token(getattr(self.paths, "app_token", None))
        return self._token

    @property
    def checked(self):
        return self._ready.is_set()

    @checked.setter
    def checked(self, value):
        if value:
            self._ready.set()
        else:
            self._ready.clear()

    def ready(self):
        """All actor snapshots share a single initial server discovery."""
        if self.ensure is not None and not self.checked:
            with self._launch_lock:
                if not self.checked and not self.is_cancelled():
                    self.ensure()
                    self.checked = True

    def call(self, payload, timeout=None):
        """The server's reply; ProtocolError for its no."""
        reply = self.reply_to(payload, timeout)
        if not reply["ok"]:
            raise ProtocolError(
                reply["error"],
                model_failure=reply.get("model_failure"),
                draft=reply.get("draft"),
                over_limit=bool(reply.get("over_limit")),
                code=reply.get("code"),
            )
        return reply

    def reply_to(
        self, payload, timeout=None, *, retry_on_not_running=True, ensure_ready=True,
    ):
        """The server's reply as it came, its no too (a relay passes it on
        whole)."""
        if self._cancel_event.is_set():
            raise NotRunning("request cancelled")
        if ensure_ready:
            self.ready()
        spec = MESSAGES.get(payload.get("message")) or {}
        if timeout is None:
            timeout = spec.get("timeout_seconds", 30)
        if payload.get("message") == "server/update":
            # Bind before sending, including relayed requests from the browser.
            from installation import install_folder
            store = install_folder.installed()
            payload = {**payload, "installation_id": store.identity if store else ""}
        if spec.get("stamp_source"):
            payload = {**payload, "source": self.source}
        if self.actor is not None and "actor" not in payload:
            payload = {**payload, "actor": self.actor}
        if self.ceiling and "ceiling" not in payload:
            payload = {**payload, "ceiling": dict(self.ceiling)}
        payload = whole(
            payload, self.token(), self.relayed_for_pid, relayed=self.relayed,
        )

        def _send_once(wire_payload):
            if request is _DEFAULT_REQUEST:
                return exchange(
                    self.paths.socket, wire_payload, timeout,
                    on_socket=self._track_socket, pool=self.pool,
                )
            return request(self.paths.socket, wire_payload, timeout)

        try:
            reply = _send_once(payload)
        except NoAnswer:
            raise
        except NotRunning:
            self._features = None
            if self._cancel_event.is_set() or not retry_on_not_running or self.ensure is None:
                raise
            self.checked = False
            self._token = None
            self.ready()
            # The same request, its id too: the server runs it once
            payload = whole(
                payload, self.token(), self.relayed_for_pid,
                relayed=self.relayed,
            )
            reply = _send_once(payload)
        if self.relayed and reply.get("code") == AUTHORIZATION_REFUSED:
            raise AuthorizationRefused(reply["error"])
        if (payload.get("message") == "server/update" and payload.get("action") == "apply"
                and reply.get("ok") and reply.pop("handoff", False)):
            return self._take_over_update(payload, reply)
        return reply

    def _take_over_update(self, payload, reply):
        # The local client survives server shutdown. Authenticate the selected
        # generation here before launching it outside the server's process tree.
        from installation import coordinator, install_folder, transaction

        store = install_folder.installed()
        if store is None or store.identity != payload["installation_id"]:
            return {"ok": False, "error": "Use the same installed ZERO client for this update."}
        try:
            operation = coordinator.handoff(store, self.paths.home, payload["operation_id"])
        except (OSError, ValueError, install_folder.Busy, install_folder.InstallError) as error:
            return {"ok": False, "error": str(error)}
        return {**reply, "operation": transaction.summary(operation)}

    def start(self, title, mode=None, model=None, workspace=None,
              thinking_effort=None, network=None, project_id=OMITTED, *,
              worktree=None, fork_session_id=None, fork_seq=None,
              effort=OMITTED, ask_policy=None,
              skills=None, writable_paths=None, budget_weighted_tokens=None,
              timeout_seconds=None, subagents=OMITTED, subagent_model=OMITTED,
              subagent_effort=OMITTED, request_id=None):
        """Create an idle session."""
        given = {
            "mode": mode, "network": network, "model": model,
            "workspace": workspace, "thinking_effort": thinking_effort,
            "worktree": worktree, "fork_session_id": fork_session_id,
            "fork_seq": fork_seq,
            "ask_policy": ask_policy, "skills": skills,
            "writable_paths": writable_paths,
            "budget_weighted_tokens": budget_weighted_tokens,
            "timeout_seconds": timeout_seconds,
        }
        fields = {name: value for name, value in given.items() if value is not None}
        if project_id is not OMITTED:
            fields["project_id"] = project_id
        if effort is not OMITTED:
            fields["effort"] = effort
        if subagents is not OMITTED:
            fields["subagents"] = subagents
        if subagent_model is not OMITTED:
            fields["subagent_model"] = subagent_model
        if subagent_effort is not OMITTED:
            fields["subagent_effort"] = subagent_effort
        if request_id is not None:
            fields["id"] = request_id
        return self.call(build("session/start", title=title, source=self.source,
                               **fields))

    def send(self, text, session=None, mode=None, model=None, reply_to=None,
             workspace=None, when_busy="steer", choice=None, thinking_effort=OMITTED,
             attachments=None, search_service=None,
             stt_service=None, tts_service=None, image_service=None,
             video_service=None, auto_speak=None, network=None, project_id=OMITTED,
             expected_seq=None, actor=None, *, worktree=None, fork_session_id=None,
             fork_seq=None, effort=OMITTED, ask_policy=None,
             skills=None, writable_paths=None, budget_weighted_tokens=None,
             timeout_seconds=None, subagents=OMITTED, subagent_model=OMITTED,
             subagent_effort=OMITTED, request_id=None, title=None,
             require_settings=None, require_registration_id=None):
        """`reply_to`: the open ask's id, for a line typed at its prompt.
        `workspace` and `thinking_effort`: a new session's folder and thinking.
        `when_busy`: "queue" makes a follow-up that waits for the running
        turn's answer. `choice`: one of the open ask's choices, picked at its
        box. `attachments`: staged
        attachment ids (routes through fail-closed `*_with_attachments` ops)."""
        msg_id = request_id or str(uuid.uuid4())
        att_list = list(attachments) if attachments else None
        if att_list:
            op = (
                "session/submit_with_attachments"
                if session else "session/send_with_attachments"
            )
        else:
            op = "session/submit" if session else "session/send"
        request = build(
            op,
            id=msg_id, text=text, session=session, mode=mode,
            model=model, source=self.source, reply_to=reply_to,
            workspace=workspace, when_busy=when_busy,
            **({"attachments": att_list} if att_list else {}),
        )
        if thinking_effort is not OMITTED:
            request["thinking_effort"] = thinking_effort
        if effort is not OMITTED:
            request["effort"] = effort
        if project_id is not OMITTED:
            request["project_id"] = project_id
        if subagents is not OMITTED:
            request["subagents"] = subagents
        if subagent_model is not OMITTED:
            request["subagent_model"] = subagent_model
        if subagent_effort is not OMITTED:
            request["subagent_effort"] = subagent_effort
        for name, value in (
            ("network", network),
            ("title", title),
            ("worktree", worktree),
            ("fork_session_id", fork_session_id),
            ("fork_seq", fork_seq),
            ("ask_policy", ask_policy),
            ("skills", skills),
            ("writable_paths", writable_paths),
            ("budget_weighted_tokens", budget_weighted_tokens),
            ("timeout_seconds", timeout_seconds),
            ("search_service", search_service),
            ("stt_service", stt_service),
            ("tts_service", tts_service),
            ("image_service", image_service),
            ("video_service", video_service),
            ("auto_speak", auto_speak),
        ):
            if value is not None:
                request[name] = value
        if choice is not None:
            request["choice"] = choice
        if expected_seq is not None:
            request["expected_seq"] = expected_seq
        if actor is not None:
            request["actor"] = actor
        if require_settings is not None:
            request["require_settings"] = require_settings
        if require_registration_id is not None:
            request["require_registration_id"] = require_registration_id
        return {**self.call(request), "id": msg_id}

    def continue_session(self, session, *, expected_seq=None, request_id=None):
        """`session/continue`: a turn that ended without an answer goes on."""
        msg_id = request_id or str(uuid.uuid4())
        fields = {"expected_seq": expected_seq} if expected_seq is not None else {}
        return {**self.call(build(
            "session/continue", id=msg_id, session=session, source=self.source,
            **fields,
        )), "id": msg_id}

    def set(self, session, mode=None, model=None, workspace=None, thinking_effort=OMITTED,
            search_service=None, stt_service=None, tts_service=None, image_service=None,
            video_service=None, auto_speak=None, network=None,
            subagents=OMITTED, subagent_model=OMITTED, subagent_effort=OMITTED,
            expected_seq=None, *, effort=OMITTED,
            ask_policy=OMITTED, skills=OMITTED, writable_paths=OMITTED,
            budget_weighted_tokens=OMITTED, timeout_seconds=OMITTED,
            request_id=None):
        """Change a session's mode, network, model, workspace, thinking effort or
        utility service settings from its next turn."""
        given = {
            "mode": mode, "network": network, "model": model, "workspace": workspace,
            "search_service": search_service, "stt_service": stt_service,
            "tts_service": tts_service, "image_service": image_service,
            "video_service": video_service, "auto_speak": auto_speak,
        }
        fields = {name: value for name, value in given.items() if value is not None}
        for name, value in (
            ("thinking_effort", thinking_effort),
            ("effort", effort),
            ("subagents", subagents),
            ("subagent_model", subagent_model),
            ("subagent_effort", subagent_effort),
            ("ask_policy", ask_policy),
            ("skills", skills),
            ("writable_paths", writable_paths),
            ("budget_weighted_tokens", budget_weighted_tokens),
            ("timeout_seconds", timeout_seconds),
        ):
            if value is not OMITTED:
                fields[name] = value
        if expected_seq is not None:
            fields["expected_seq"] = expected_seq
        if request_id is not None:
            fields["id"] = request_id
        return self.call(build("session/set", session=session, **fields))

    def grants(self, session):
        """The grants that hold in a session."""
        return self.call(build("grant/list", session=session))["grants"]

    def forget_grant(self, session, grant):
        """Take a grant back."""
        return self.call(build("grant/forget", session=session, grant=grant))

    def status(self, *, session=None, draft=None, verify=False, terminal=False):
        fields = {"session": session, "draft": draft, "terminal": terminal}
        return self.call(build("server/status", verify=verify, **{
            name: value for name, value in fields.items() if value is not None
        }))

    def health(self, workspace=None):
        fields = {"workspace": str(workspace)} if workspace else {}
        return self.call(build("server/health", **fields))

    def about(self):
        return self.call(build("server/about"))

    def updates(self, *, check=False):
        action = "check" if check else "status"
        return self.call(build("server/update", source=self.source, action=action))

    def update_engine(self, engine, *, operation_id=None):
        """An interactive client can wait through the listener replacement."""
        from installation import coordinator, install_folder

        operation = operation_id or uuid.uuid4().hex
        reply = self.call(build("server/update", source=self.source, action="apply",
                                operation_id=operation, expected_generation=engine["current"],
                                target_version=engine["latest"], digest=engine["digest"]))
        result = reply["operation"]
        if result["phase"] not in ("complete", "failed"):
            try:
                result = coordinator.handoff(install_folder.installed(), self.paths.home, operation, wait=True)
            except (OSError, ValueError, install_folder.Busy, install_folder.InstallError) as error:
                raise ProtocolError(str(error)) from None
        if result.get("error"):
            raise ProtocolError(result["error"])
        return result

    def hello(self):
        reply = self.call(build("server/hello"))
        self._features = frozenset(reply.get("features") or ())
        return reply

    def server_features(self, *, refresh=False):
        """Lazy cache of `server/hello` features, invalidated on NotRunning."""
        if refresh or self._features is None:
            self.hello()
        return self._features

    def has_feature(self, name):
        """Whether the running server advertises feature `name`."""
        return name in self.server_features()

    def utilities(self, model=None):
        """Live utility capability discovery across all 5 service settings."""
        fields = {"model": model} if model is not None else {}
        return self.call(build("model/utilities", **fields))

    def models(self, *, server=None, cached=False):
        """Available directories, or one server's, using session-ready names."""
        fields = {"server": server} if server is not None else {}
        if cached:
            fields["cached"] = True
        return self.call(build("model/list", **fields))

    def features(self, model, test=False, *, cached_only=False, tools=False, effort=None):
        """Read model features. A measurement can make several model calls."""
        flags = {name: True for name, value in
                 (("test", test), ("cached_only", cached_only), ("tools", tools))
                 if value}
        if effort is not None:
            flags["thinking_effort"] = effort
        request = build("model/features", model=model, **flags)
        return self.call(request)

    def servers(self):
        """Every model server the server knows, whether its key is there, the
        default model and why a session on it couldn't start (None: it
        can): the server's reply as it is."""
        return self.call(build("model/server/list"))

    def credentials_status(self):
        return self.call(build("credentials/status"))

    def credentials_list(self, *, owner=None, query=None, offset=None, limit=None):
        fields = {key: value for key, value in (
            ("owner", owner), ("query", query), ("offset", offset), ("limit", limit),
        ) if value is not None}
        return self.call(build("credentials/list", **fields))

    def credentials_answer(self, session, ask, *, values=None, cancel=False):
        fields = {"cancel": True} if cancel else {"values": values}
        return self.call(build("credentials/answer", session=session, ask=ask, **fields))

    def login_start(self, name=None, *, registration_id=None, new_account=False, replace=False, device_name=None):
        fields = {"new_account": new_account}
        if name is not None:
            fields["name"] = name
        if registration_id is not None:
            fields["registration_id"] = registration_id
        if replace is not False:
            fields["replace"] = replace
        if device_name is not None:
            fields["device_name"] = device_name
        return self.call(build("model/server/login_start", **fields))

    def login_status(self, login_id, name=None):
        fields = {"name": name} if name is not None else {}
        return self.call(build("model/server/login_status", login_id=login_id, **fields))

    def login_cancel(self, login_id, name=None):
        fields = {"name": name} if name is not None else {}
        return self.call(build("model/server/login_cancel", login_id=login_id, **fields))

    def login_complete(self, name, login_id, callback_url):
        return self.call(build("model/server/login_complete", name=name,
                               login_id=login_id, callback_url=callback_url))

    def account_list(self, name=None):
        fields = {"name": name} if name is not None else {}
        return self.call(build("model/server/account/list", **fields))

    def account_use(self, name, registration_id):
        return self.call(build("model/server/account/use", name=name, registration_id=registration_id))

    def logout(self, name=None, registration_id=None, force_local=False):
        fields = {"name": name} if name is not None else {}
        if registration_id is not None:
            fields["registration_id"] = registration_id
        if force_local:
            fields["force_local"] = True
        return self.call(build("model/server/logout", **fields))

    def probe(self, name=None, url=None, key=None):
        """A server's models, for a pick list: (the url that answered,
        [{"id", "context_window"}])."""
        fields = {k: v for k, v in (("name", name), ("url", url), ("key", key))
                  if v is not None}
        reply = self.call(build("model/server/probe", **fields))
        return reply["url"], reply["models"]

    def model_window(self, model, *, name=None, url=None):
        """Resolve the model's window on its configured or proposed endpoint."""
        fields = {key: value for key, value in (("name", name), ("url", url))
                  if value is not None}
        return self.call(build("model/window", model=model, **fields))

    def set_model_window(self, model, url, context_window):
        """Remember a context window at the URL that was selected, or reset a
        saved override when `context_window` is None."""
        return self.call(build("model/window/set", model=model, url=url,
                               context_window=context_window))

    def connect(self, name, model, url=None, key=None, context_window=None,
                title=None, default=None):
        """A server's model tested, then saved (and the default if none is
        set, or if asked): the server's reply. A local server may first load
        the model, so the wait is long."""
        fields = {"url": url, "key": key, "context_window": context_window,
                  "title": title,
                  "default": default}
        given = {k: v for k, v in fields.items() if v is not None}
        request = build("model/server/connect", name=name, model=model, **given)
        return self.call(request)

    def disconnect(self, name):
        """The server's key and the user's lines for it taken out."""
        return self.call(build("model/server/disconnect", name=name))

    def set_model_picker(self, server, previous, models):
        """Change a server's displayed models. None restores automatic choices."""
        return self.call(build("model/picker/set", server=server, previous=previous, models=models))

    def set_model_server_key(self, name, key):
        """Save and list the server's models, or remove its saved key."""
        return self.call(build("model/server/key/set", name=name, key=key))

    def test_model(self, name, model):
        """Test a model using the existing connection. The server may charge."""
        request = build("model/server/test", name=name, model=model)
        return self.call(request)

    def mcp_servers(self):
        """(the MCP servers listed, each with its state; what the list says
        that ZERO can't use)."""
        reply = self.call(build("mcp/list"))
        return reply["servers"], reply["notes"]

    def mcp_server(self, name):
        """One MCP server, with its tools and its last words on stderr."""
        return self.call(build("mcp/get", name=name))["server"]

    def mcp_add(self, name, **fields):
        """An MCP server listed, then started: the server's reply. Its start
        may take the server's start time, so the wait is long."""
        given = {k: v for k, v in fields.items() if v is not None}
        request = build("mcp/add", name=name, **given)
        return self.call(request)

    def mcp_remove(self, name):
        """An MCP server taken off the list and stopped."""
        return self.call(build("mcp/remove", name=name))

    def mcp_login_start(
        self, name, *, registration_id=None, new_account=False,
        replace=False, device_name=None,
    ):
        fields = {"name": name}
        if registration_id is not None:
            fields["registration_id"] = registration_id
        if new_account:
            fields["new_account"] = True
        if replace:
            fields["replace"] = True
        if device_name is not None:
            fields["device_name"] = device_name
        return self.call(build("mcp/login_start", **fields))

    def mcp_login_status(self, name, login_id):
        return self.call(build("mcp/login_status", name=name, login_id=login_id))

    def mcp_login_cancel(self, name, login_id):
        return self.call(build("mcp/login_cancel", name=name, login_id=login_id))

    def mcp_login_complete(self, name, login_id, callback_url):
        return self.call(build(
            "mcp/login_complete", name=name, login_id=login_id,
            callback_url=callback_url,
        ))

    def mcp_logout(self, name, *, registration_id=None, force_local=False):
        fields = {"name": name}
        if registration_id is not None:
            fields["registration_id"] = registration_id
        if force_local:
            fields["force_local"] = True
        return self.call(build("mcp/logout", **fields))

    def mcp_secret_set(self, name, var, value):
        return self.call(build("mcp/secret/set", name=name, var=var, value=value))

    def settings(self):
        """ZERO's settings, each with its value, and what is wrong with
        config.toml (None if nothing): the server's to read and write."""
        reply = self.settings_reply()
        return reply["settings"], reply["error"]

    def settings_reply(self):
        """Settings with config errors and any unresolved default mode."""
        return self.call(build("setting/list"))

    def set_setting(self, name, value):
        """Write one of ZERO's settings, through the server."""
        return self.call(build("setting/set", name=name, value=value))

    def mark_seen(self, session, seq):
        return self.call(build("session/mark_seen", session=session, seq=seq))

    def rename(self, session, title):
        return self.call(build("session/rename", session=session, title=title))

    def compact(self, session, instructions=None):
        """`session/compact`'s reply: whether it compacts "now" or
        "before_next_step". `instructions`: the user's words on what the
        handoff keeps."""
        words = {"instructions": instructions} if instructions else {}
        return self.call(build("session/compact", session=session, **words))

    def user_messages(self, session):
        """The user's own messages on the session's current branch that start
        a turn, newest first (seq, time, text): where a rewind or fork begins."""
        return self.call(build("session/user_messages", session=session))["messages"]

    def rewind(self, session, seq):
        """`session/rewind`'s reply: the rewind's record, and the message's
        text for the input."""
        return self.call(build("session/rewind", session=session, seq=seq))

    def fork(self, session, seq=None, *, fork_seq=None, request_id=None):
        """`session/fork`'s reply: the new session's row, and the message's
        text for its input ("" when all of the conversation was taken)."""
        fields = {}
        if seq is not None:
            fields["seq"] = seq
        if fork_seq is not None:
            fields["fork_seq"] = fork_seq
        if request_id is not None:
            fields["id"] = request_id
        return self.call(build("session/fork", session=session,
                               source=self.source, **fields))

    def archive(self, session, archived=True, *, branch=False):
        name = "session/archive" if archived else "session/unarchive"
        return self.call(build(name, session=session, branch=branch))

    def delete(self, session):
        """Where the session's files went: the desktop's trash or ZERO's."""
        return self.call(build("session/delete", session=session))["trash"]

    def stop(self, session, expected_seq=None, *, request_id=None):
        fields = {"expected_seq": expected_seq} if expected_seq is not None else {}
        return self.call(build(
            "session/stop", id=request_id or str(uuid.uuid4()), session=session,
            source=self.source, **fields,
        ))

    def cleanup_worktree(self, session, *, keep_branch=None, force=False,
                         expected_seq=None, request_id=None):
        """Remove a session's managed linked Git worktree once idle."""
        fields = {"source": self.source}
        if keep_branch is not None:
            fields["keep_branch"] = keep_branch
        if force:
            fields["force"] = True
        if expected_seq is not None:
            fields["expected_seq"] = expected_seq
        if request_id is not None:
            fields["id"] = request_id
        return self.call(build("session/cleanup_worktree", session=session, **fields))

    def wait_sessions(self, sessions, *, wait_for="turn_settled",
                      timeout_seconds=300, keeps_server_up=True,
                      allow_missing=False, retry_on_not_running=True):
        """Wait for one or more sessions via `session/wait_sessions`."""
        extra = {"allow_missing": True} if allow_missing else {}
        payload = build(
            "session/wait_sessions",
            sessions=list(sessions),
            wait_for=wait_for,
            timeout_seconds=timeout_seconds,
            keeps_server_up=keeps_server_up,
            **extra,
        )
        rem = max(0.0, float(timeout_seconds))
        sock_timeout = rem + min(1.0, max(0.25, rem * 0.25))
        reply = self.reply_to(
            payload,
            timeout=sock_timeout,
            retry_on_not_running=retry_on_not_running,
        )
        if not reply["ok"]:
            if "bye" in reply:
                raise WaitDisconnected(reply["bye"], reply.get("error"))
            raise ProtocolError(
                reply["error"],
                model_failure=reply.get("model_failure"),
                draft=reply.get("draft"),
                over_limit=bool(reply.get("over_limit")),
                code=reply.get("code"),
            )
        return reply

    def projects(self):
        """Registered projects."""
        return self.call(build("project/list"))["projects"]

    def add_project(self, root, name=None):
        """Register a project rooted at `root`."""
        fields = {"root": str(root)}
        if name is not None:
            fields["name"] = name
        return self.call(build("project/add", **fields))["project"]

    def remove_project(self, project_id):
        """Remove a project and its project-scoped grants."""
        return self.call(build("project/remove", project_id=project_id))

    def rename_project(self, project_id, name):
        """Rename a registered project."""
        return self.call(build("project/rename", project_id=project_id, name=name))["project"]

    def pin_session(self, session, pinned):
        return self.call(build("session/pin", session=session, pinned=pinned))

    def reorder_session(self, session, anchor, position, *, section="tree"):
        return self.call(build("session/reorder", session=session, anchor=anchor,
                               position=position, section=section))

    def reorder_project(self, project_id, anchor, position):
        return self.call(build("project/reorder", project_id=project_id, anchor=anchor, position=position))

    def set_session_project(self, session, project_id, expected_seq=None):
        """Assign a session to `project_id`, or pass None to unassign it."""
        fields = {"expected_seq": expected_seq} if expected_seq is not None else {}
        return self.call(build(
            "session/project_set", session=session, project_id=project_id, **fields,
        ))

    def sessions(self, archived=None, workspace=None, project_id=None, *,
                 state=None, limit=None):
        """Every session; or only the archived ones (True) or the others
        (False); or only those whose workspace is exactly that folder; or
        only those in `project_id` (or 'unassigned'); optionally filtered by
        `state` and capped by `limit`."""
        fields = {"archived": archived, "workspace": workspace}
        if project_id is not None:
            fields["project_id"] = project_id
        if state is not None:
            fields["state"] = state
        if limit is not None:
            fields["limit"] = limit
        return self.call(build("session/list", **fields))["sessions"]

    def deliveries(self, session, ids):
        reply = self.call(build("session/deliveries", session=session, ids=ids))
        return reply["deliveries"]

    def read(self, session, after=0, limit=None, before=None, *, include_usage=False):
        """`session/read`'s whole reply: the records after the seq (and
        before `before`), or the newest `limit` of them, how many came before
        them, and what the session's next turn runs with (`runs_with`)."""
        # A limit of null asks for them all; left out, the server's window (50)
        flags = {"include_usage": True} if include_usage else {}
        return self.call(build(
            "session/read", session=session, after=after, limit=limit, before=before,
            **flags,
        ))

    def history(self, session, after=0, limit=None, before=None):
        """(records, earlier_count), as `read` gives them."""
        reply = self.read(session, after, limit, before)
        return reply["records"], reply["earlier_count"]

    def runs_with(self, session):
        """The settings the session's next turn runs with."""
        return self.read(session, limit=0)["runs_with"]

    def jobs(self, session=None):
        """A session's jobs, ended ones too; with none, every running job."""
        fields = {} if session is None else {"session": session}
        return self.call(build("job/list", **fields))["jobs"]

    def search(self, query=None, session=None, around=None, count=None):
        """What every session's log holds (session/search): the reply."""
        given = {"query": query, "session": session, "around": around,
                 "count": count}
        fields = {name: value for name, value in given.items()
                  if value is not None}
        return self.call(build("session/search", **fields))

    def watch(self, session, after=0, *, draft_deltas=True):
        return self.stream(_watch_request(session, after, draft_deltas))

    def watch_list(self, archived=False, workspace=None, project_id=None, *,
                   state=None, limit=None):
        """The session list, then incremental diffs at each change."""
        fields = {"watch": True, "archived": archived, "workspace": workspace}
        if project_id is not None:
            fields["project_id"] = project_id
        if state is not None:
            fields["state"] = state
        if limit is not None:
            fields["limit"] = limit
        return self.stream(build("session/list", **fields))

    def design_workscheme(self, text, *, workspace, name=None, scope=None, save_scope="user",
                          model=None, effort=None, mode=None, network=None):
        """Open a design conversation, optionally adapting a saved example."""
        options = {"name": name, "scope": scope, "save_scope": save_scope, "model": model, "effort": effort,
                   "mode": mode, "network": network}
        return self.call(build(
            "workscheme/design", text=text, workspace=str(workspace),
            **{key: value for key, value in options.items() if value is not None},
        ))

    def board_feed(self, session, *, board_id=None, before_seq=None, limit=40):
        """The human view of boards attached to this agent and its descendants."""
        fields = {"session": session, "limit": limit}
        if board_id:
            fields["board_id"] = board_id
        if before_seq is not None:
            fields["before_seq"] = before_seq
        return self.call(build("board/feed", **fields))

    def read_job(self, job, *, tail_bytes=None):
        """A job's retained output without consuming its notice to ZERO."""
        fields = {} if tail_bytes is None else {"tail_bytes": tail_bytes}
        return self.call(build("job/read", job=job, **fields))

    def stop_job(self, job):
        """Whether the job was running and is stopped now."""
        return self.call(build("job/stop", job=job))

    def add_attachment(self, path, *, name=None, media_type=None,
                       allow_over_limit=False):
        """Stage a local host file as an attachment."""
        fields = {"path": str(path)}
        if name is not None:
            fields["name"] = name
        if media_type is not None:
            fields["media_type"] = media_type
        if allow_over_limit:
            fields["allow_over_limit"] = True
        return self.call(build("attachment/add", **fields))["attachment"]

    def upload_attachment_chunks(
        self,
        name,
        chunks,
        *,
        expected_size=None,
        media_type=None,
        allow_over_limit=False,
        chunk_bytes=512 * 1024,
    ):
        """Stream an iterable of byte chunks in <= 512 KiB slices."""
        chunk_bytes = min(int(chunk_bytes), 512 * 1024)
        upload_id = None
        offset = 0
        pending = bytearray()

        def send_piece(piece, *, final):
            nonlocal upload_id, offset
            fields = {
                "offset": offset,
                "data": base64.b64encode(piece).decode("ascii"),
                "final": final,
            }
            if upload_id is None:
                fields["name"] = name
                if expected_size is not None:
                    fields["expected_size"] = int(expected_size)
                if media_type is not None:
                    fields["media_type"] = media_type
                if allow_over_limit:
                    fields["allow_over_limit"] = True
            else:
                fields["upload_id"] = upload_id
            reply = self.call(build("attachment/upload", **fields))
            upload_id = reply["upload_id"]
            offset += len(piece)
            return reply

        try:
            for raw in chunks:
                if not raw:
                    continue
                pending.extend(raw)
                # Flush full chunks while holding back up to chunk_bytes so we
                # know whether the final piece can finish in one call.
                while len(pending) > chunk_bytes:
                    piece = bytes(pending[:chunk_bytes])
                    del pending[:chunk_bytes]
                    send_piece(piece, final=False)
            reply = send_piece(bytes(pending), final=True)
            return reply["attachment"]
        except BaseException:
            if upload_id is not None:
                try:
                    self.call(build(
                        "attachment/upload", upload_id=upload_id, abort=True,
                    ))
                except Exception:
                    pass
            raise

    def upload_attachment(self, name, data, *, media_type=None,
                          allow_over_limit=False, chunk_bytes=512 * 1024):
        """Upload raw bytes in <= 512 KiB chunks and return staged metadata."""
        raw = bytes(data)
        return self.upload_attachment_chunks(
            name,
            (raw[i : i + chunk_bytes] for i in range(0, len(raw), chunk_bytes)),
            expected_size=len(raw),
            media_type=media_type,
            allow_over_limit=allow_over_limit,
            chunk_bytes=chunk_bytes,
        )

    def read_attachment_chunk(self, attachment_id, *, session=None,
                              offset=0, length=512 * 1024):
        """Read one <= 512 KiB chunk; returns `(chunk_bytes, size_bytes, eof)`."""
        fields = {
            "attachment_id": attachment_id,
            "offset": offset,
            "length": min(int(length), 512 * 1024),
        }
        if session is not None:
            fields["session"] = session
        reply = self.call(build("attachment/read", **fields))
        return (
            base64.b64decode(reply["data"]),
            int(reply["size_bytes"]),
            bool(reply["eof"]),
        )

    def iter_attachment(self, attachment_id, *, session=None,
                        start=0, end=None, chunk_bytes=512 * 1024):
        """Yield exact unmodified bytes for `[start, end]` in <= 512 KiB chunks."""
        offset = int(start)
        step = min(int(chunk_bytes), 512 * 1024)
        while True:
            if end is not None:
                remaining = int(end) - offset + 1
                if remaining <= 0:
                    return
                want = min(step, remaining)
            else:
                want = step
            chunk, _, eof = self.read_attachment_chunk(
                attachment_id, session=session, offset=offset, length=want,
            )
            if chunk:
                yield chunk
                offset += len(chunk)
            if eof or not chunk:
                return

    def read_attachment(self, attachment_id, *, session=None,
                        chunk_bytes=512 * 1024):
        """Read an attachment's exact unmodified bytes across <= 512 KiB chunks."""
        return b"".join(self.iter_attachment(
            attachment_id, session=session, chunk_bytes=chunk_bytes,
        ))

    def get_attachment(self, attachment_id, *, session=None):
        """Read metadata for one attachment."""
        fields = {"attachment_id": attachment_id}
        if session is not None:
            fields["session"] = session
        return self.call(build("attachment/get", **fields))["attachment"]

    def list_attachments(self, *, session=None, include_staged=False):
        """List attachments for a session or owned staged attachments."""
        fields = {}
        if session is not None:
            fields["session"] = session
        if include_staged:
            fields["include_staged"] = True
        return self.call(build("attachment/list", **fields))["attachments"]

    def prune_attachments(self, *, include_trashed=False):
        """Prune expired staged uploads and unreferenced blobs."""
        fields = {"include_trashed": True} if include_trashed else {}
        return self.call(build("attachment/prune", **fields))

    def start_dictation(
        self,
        *,
        session=None,
        model=None,
        stt_service=None,
        language=None,
        mode=None,
    ):
        """Start an owner-scoped live or batch dictation session."""
        fields = {
            k: v for k, v in (
                ("session", session),
                ("model", model),
                ("stt_service", stt_service),
                ("language", language),
                ("mode", mode),
            ) if v is not None
        }
        return self.call(build("dictation/start", **fields))

    def send_dictation_chunk(
        self, dictation_id, seq, pcm_bytes, *, sample_rate=None,
    ):
        """Send one ordered PCM16 mono audio chunk for an active dictation."""
        fields = {
            "dictation_id": dictation_id,
            "seq": int(seq),
            "data": base64.b64encode(bytes(pcm_bytes)).decode("ascii"),
        }
        if sample_rate is not None:
            fields["sample_rate"] = int(sample_rate)
        return self.call(build("dictation/chunk", **fields))

    def stop_dictation(self, dictation_id, *, allow_draft=False):
        """Return confirmed text or, when requested, a draft for editing."""
        return self.call(build("dictation/stop", dictation_id=dictation_id, allow_draft=allow_draft))

    def cancel_dictation(self, dictation_id):
        """Abort an active dictation and discard buffered audio."""
        return self.call(build("dictation/cancel", dictation_id=dictation_id))

    def watch_dictation(self, dictation_id, *, keeps_server_up=False):
        """Stream live interim and finalized dictation events."""
        return self.stream(build(
            "dictation/watch",
            dictation_id=dictation_id,
            keeps_server_up=keeps_server_up,
        ))

    def stop_auto_speak(self, session, reply_entry_id):
        return self.call(build("speech/stop", session=session, reply_entry_id=reply_entry_id))

    def synthesize_speech(
        self,
        *,
        session=None,
        reply_entry_id=None,
        text=None,
        voice=None,
        service=None,
        model=None,
    ):
        """Synthesize spoken audio for a session reply (cached) or plain text."""
        fields = {
            k: v for k, v in (
                ("session", session),
                ("reply_entry_id", reply_entry_id),
                ("text", text),
                ("voice", voice),
                ("service", service),
                ("model", model),
            ) if v is not None
        }
        return self.call(build("speech/synthesize", **fields))

    def transcribe_audio(
        self,
        *,
        path=None,
        attachment_id=None,
        session=None,
        model=None,
        service=None,
        language=None,
    ):
        """Transcribe a local audio path or attachment verbatim via the server."""
        fields = {
            k: v for k, v in (
                ("path", str(path) if path is not None else None),
                ("attachment_id", attachment_id),
                ("session", session),
                ("model", model),
                ("service", service),
                ("language", language),
            ) if v is not None
        }
        return self.call(build("media/transcribe", **fields))

    def stream(self, payload):
        self.ready()
        spec = MESSAGES.get(payload.get("message")) or {}
        if spec.get("stamp_source") and "source" not in payload:
            payload = {**payload, "source": self.source}
        if self.actor is not None and "actor" not in payload:
            payload = {**payload, "actor": self.actor}
        relayed = self.relayed_for_pid
        try:
            return Watch(self.paths.socket, payload=payload, token=self.token(),
                         relayed_for_pid=relayed, relayed=self.relayed)
        except NotRunning:
            self._features = None
            if self.ensure is None:
                raise
            self.checked = False
            self._token = None
            self.ready()
            return Watch(self.paths.socket, payload=payload, token=self.token(),
                         relayed_for_pid=relayed, relayed=self.relayed)

"""The server's server: one process for every session, a thin shell around the
runtime.

It holds server admission for its whole life and owns the socket: it
removes any socket left behind and listens on a Unix socket only the user can
open (0600 in a 0700 folder): no port, no password. A client sends one JSON
object on one line and gets one line back: the messages and their replies
are protocol/messages.py's. Each request goes through the same steps, the app
layer: who sends it (the socket's peer, else the app token: server/peers.py),
the protocol it is written in, its fields the message lacks (reported), its id run once
if it changes something (server/idempotency.py), then the kernel or a
service, its reply built from the store in one place (server/replies.py).

The user's own clients have control access. Each request is verified
before any dispatch, including watches and idempotent replies.

The server leaves after `server_idle_minutes` with no turn, no message that could start
one, no job and no client connected (a watch sent with keeps_server_up false
doesn't count: a web page left open; it ends with bye "idle"); a parked ask
waits on disk. A shutdown or
SIGTERM drains: no new messages, running turns get a few seconds, each job's
loss is written before it is killed, and what is cut off resumes at the next
start without using a try. Nothing starts it at login: `zero` starts it when
none answers (client/launcher.py).
"""

import json
import os
import selectors
import signal
import threading
import time
import traceback
from contextlib import ExitStack, contextmanager, nullcontext

from operating_system import door, home_lock, process_identity, services
import paths
import settings
from core import attribution, timeline
from server import health, peers, replies, status
from server.idempotency import MessageReplies, caller_scope
from server.services import Principal, Refused
from server.session_actions import (
    matches_project_filter, matches_state_filter, resolve_effort_alias,
)
from server.runtime import Message
from server.wait_sessions import (
    ParkedWaiter, WaitRegistry, parse_wait_sessions_request,
)
from server.watchers import peer_ready
from protocol.commands import COMMANDS, INIT
from protocol import messages, version

# How long a stop waits for running turns
DRAIN_SECONDS = 10
MAX_REQUEST = 1 << 20
# How long the list's changes gather before the list is sent again
LIST_GATHER_SECONDS = 0.1
# Seconds between two drafts on a watch: ten a second at most
DRAFT_EVERY_SECONDS = 0.1
# How long a watch's client may take to read what is sent before the watch
# is let go: a stalled client frees its thread (design rule 12)
WATCH_SEND_SECONDS = 30
STOP_REASONS = ("stopped", "restart")
# The messages the kernel serves itself; a service adds its own (server/services.py)
SERVED = ("server/authorize", "server/hello", "server/stop", "server/health", "server/about", "server/status",
          "session/send", "session/submit",
          "session/send_with_attachments", "session/submit_with_attachments",
          "session/continue",
          "session/start", "session/stop", "session/list", "session/read", "session/watch",
          "session/wait_sessions",
          "session/deliveries",
          "session/mark_seen", "session/rename", "session/archive",
          "session/unarchive", "session/delete", "session/set",
          "session/user_messages", "session/rewind", "session/fork",
          "setting/list", "setting/set")
SESSION_EDITS = ("session/mark_seen", "session/rename", "session/archive",
                 "session/unarchive", "session/delete", "session/set")
SUBMISSIONS = ("session/submit", "session/submit_with_attachments")
# The messages that change something whose id the inbox keeps, committed
# with the change itself (server/runtime.py); every other one's is
# message_replies' (server/idempotency.py)
INBOX_KEPT = (
    "session/submit", "session/send",
    "session/submit_with_attachments", "session/send_with_attachments",
    "session/continue", "session/stop",
)
# What every request carries besides its message's own fields
ENVELOPE = ("message", "protocol", "actor", "ceiling")
_CEILING_NETWORKS = frozenset(("off", "on"))


class AlreadyRunning(Exception):
    pass


def take_lock(paths, lock_wait=home_lock.LOCK_WAIT_SECONDS):
    """Hold server admission before opening the store."""
    try:
        return home_lock.acquire_server_lock(paths, wait_seconds=lock_wait)
    except home_lock.HomeLockBusy as error:
        raise AlreadyRunning(str(error)) from None


REUSE = object()


class Server:
    def __init__(self, runtime, paths, server_idle_minutes=None,
                 lock_wait=home_lock.LOCK_WAIT_SECONDS, *, lock=None, role=None):
        """`server_idle_minutes`: None reads config.toml's at each look, so a change
        in the settings view counts without a restart."""
        self.runtime = runtime
        self.paths = paths
        self.server_idle_minutes = server_idle_minutes
        self.lock_wait = lock_wait
        self.lock = lock
        self.role = role
        self.build = version.build_hash()
        self.health = health.Checks(self.paths)
        self.connected = status.Connections()
        self.verify_lock = threading.Lock()
        self.started = time.time()
        self.stopping = threading.Event()
        # The `bye` its watches get when it stops
        self.reason = "stopped"
        # Open connections of every kind: a client connected keeps it up,
        # but for the watches sent with keeps_server_up false, counted apart
        self.connections = 0
        self.changing = 0
        self.light_watches = 0
        self.connection_lock = threading.Lock()
        # Tells the user's clients from ZERO's own commands
        self.peers = peers.Peers(paths=self.paths)
        # Proves the user where the socket can't
        self.app_token = peers.AppToken(paths.app_token)
        # Each message that changes something, run once by its id
        self.message_replies = MessageReplies(runtime.store)
        # The release it runs, for hello and a restart's check
        self.release = version.release()
        # Single selector thread multiplexing all parked session/wait_sessions connections
        self.wait_registry = WaitRegistry(
            lambda *args, **kwargs: self.runtime.evaluate_wait_sessions(*args, **kwargs),
            lambda reply, proto: self.encode_reply(
                "session/wait_sessions", reply, proto,
            ),
        )

    def serve(self, ready=None):
        """Run until stop(), SIGTERM or the idle exit. `ready` is set once the
        socket listens."""
        with ExitStack() as owned:
            if self.lock is None:
                owned.enter_context(self.take_lock())
            supervised = services.needs_supervisor
            if self.role is None and supervised:
                owned.enter_context(process_identity.bind_role(self.paths.home, "server"))
            if self.lock is None:
                self.paths.make()
            reaper = None
            if (supervised and threading.current_thread() is threading.main_thread()
                    and not os.environ.get(process_identity.UNIT_ENV)):
                reaper = process_identity.ChildReaper()
            drained = False
            try:
                self.paths.socket.with_name("workflow.sock").unlink(missing_ok=True)
                listener = self.listen()
                wait_listener_token = None
                try:
                    wait_listener_token = self.runtime.watcher_hub.add_wait_listener(
                        self.wait_registry.notify,
                    )
                    self.runtime.start()
                    self.app_token.make()
                    self.message_replies.start()
                    # Signals reach the main thread only; tests serve from another.
                    if threading.current_thread() is threading.main_thread():
                        for sig in (signal.SIGTERM, signal.SIGINT):
                            signal.signal(sig, lambda *_: self.stop())
                    if ready:
                        ready.set()
                    self.accept(listener)
                finally:
                    try:
                        listener.close()
                        door.remove(self.paths.socket)
                        if self.stopping.is_set():
                            print(f"ZERO's server: stopping ({self.reason}).", flush=True)
                    finally:
                        try:
                            drained = self.runtime.stop(DRAIN_SECONDS)
                        finally:
                            try:
                                self.runtime.close_watchers(self.reason)
                            finally:
                                try:
                                    if wait_listener_token is not None:
                                        self.runtime.watcher_hub.remove_wait_listener(
                                            wait_listener_token,
                                        )
                                    self.wait_registry.close(self.reason)
                                finally:
                                    self.wait_for_connections(2)
                                    self.connected.close()
            finally:
                if reaper is not None:
                    reaper.shutdown_cleanup(drained=drained)

    def stop(self, reason="stopped"):
        self.reason = reason
        self.stopping.set()

    def take_lock(self):
        return take_lock(self.paths, self.lock_wait)

    def listen(self):
        return door.listen(self.paths.socket)

    def accept(self, listener):
        """Take connections until stopped or idle for long enough."""
        idle_since = time.monotonic()
        next_look = 0.0
        while not self.stopping.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                conn = None
            if conn is not None:
                # Counted here, in the one thread that accepts, so the idle
                # check below can't miss a connection being handed over
                with self.connection_lock:
                    self.connections += 1
                threading.Thread(
                    target=self.handle, args=(conn,), daemon=True
                ).start()
            now = time.monotonic()
            if now < next_look:
                continue
            idle_seconds = self.idle_seconds()
            # Look often enough to leave close to the idle time, at most each
            # second
            next_look = now + min(1.0, idle_seconds / 4)
            if self.holding() or self.runtime.busy_with():
                idle_since = None
            elif idle_since is None:
                idle_since = now
            elif now - idle_since >= idle_seconds and self.leave_idle():
                minutes = idle_seconds / 60
                print(f"ZERO's server: idle for {minutes:g} min, exiting.", flush=True)
                return

    def idle_seconds(self):
        minutes = (self.server_idle_minutes
                   or self.runtime.config()["server_idle_minutes"])
        return minutes * 60

    def holding(self):
        """The open connections that keep the server up."""
        return self.connections - self.light_watches

    def leave_idle(self):
        """Whether the server may go: checked once more, under the lock a new
        turn takes, so nothing starts in the moment it decides."""
        with self.connection_lock:
            if self.holding() or self.changing or self.stopping.is_set():
                return False
            if not self.runtime.close_if_idle():
                return False
            self.stop("idle")
            return True

    @contextmanager
    def light(self, request):
        """A watch sent with keeps_server_up false, counted apart while it
        lasts, so it leaves the server free to go when idle."""
        keeps = request.get("keeps_server_up", True)
        if not isinstance(keeps, bool):
            raise Refused("keeps_server_up is true or false")
        if keeps:
            yield
            return
        with self.connection_lock:
            self.light_watches += 1
        try:
            yield
        finally:
            with self.connection_lock:
                self.light_watches -= 1

    def wait_for_connections(self, seconds):
        deadline = time.monotonic() + seconds
        while self.connections and time.monotonic() < deadline:
            time.sleep(0.02)

    def handle(self, conn):
        """Dispatch one client or a succession of requests from a local relay."""
        detached = False
        try:
            detached = bool(self.serve_connection(conn))
        finally:
            if not detached:
                try:
                    conn.close()
                except OSError:
                    pass
                with self.connection_lock:
                    self.connections -= 1

    # A check every reply and event passes before it goes out, with its
    # message's name and kind ("reply", "event"): the tests hold each to
    # the schema (None: no check)
    reply_check = None

    def serve_connection(self, conn):
        while True:
            result = self.serve_request(conn)
            if result is not REUSE:
                return result
            # An idle browser relay never holds up server exit. Each next
            # request proves the peer and token again, including after rotation.
            with self.light({"keeps_server_up": False}), selectors.DefaultSelector() as selector:
                selector.register(conn, selectors.EVENT_READ)
                until = time.monotonic() + 30
                while not self.stopping.is_set() and time.monotonic() < until:
                    if selector.select(0.25):
                        break
                else:
                    return False
            # Leaving light() counts this connection under connection_lock again.
            # An idle exit that won the lock must yield EOF before we consume bytes.
            if self.stopping.is_set():
                return False

    def serve_request(self, conn):
        conn.settimeout(10)
        reuse = False
        name, protocol = None, version.PROTOCOL
        try:
            line = read_line(conn)
            if not line:
                return False
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("a request is a JSON object")
            name = request.get("message")
            protocol = self.protocol_of(request)
            # The token proves, and goes no further
            token = request.pop("token", None)
            relayed_for = request.pop("relayed_for_pid", None)
            relayed_flag = request.pop("relayed", None)
            keep_alive = request.pop("keep_alive", False)
            pid = peers.proven(conn, token, self.app_token)
            self.peers.require_user(pid)
            if relayed_for is not None:
                self.peers.require_user(relayed_for, relayed=True)
            if relayed_flag is not None and not isinstance(relayed_flag, bool):
                raise Refused("relayed is a boolean")
            relayed = (
                relayed_for is not None or bool(relayed_flag)
                or request.get("source") == "web"
            )
            principal = self.derive_principal(request, relayed=relayed)
            if not relayed and ("actor" in request or request.get("source")):
                self.connected.observe(principal.actor, pid)
            if name == "session/watch":
                with self.light(request):
                    self.watch(conn, request, protocol)
                return False
            if name == "session/wait_sessions":
                return self.wait_sessions(conn, request, protocol)
            if name in getattr(self.runtime, "deferred_wait_messages", ()):
                return self.deferred_wait_service(conn, name, request, protocol, principal)
            if name == "session/list" and request.get("watch"):
                pairing = self.connected.paired() if relayed else nullcontext()
                with self.light(request), pairing:
                    self.watch_list(conn, request, protocol)
                return False
            if name in self.runtime.streaming_messages:
                with self.light(request):
                    self.stream_service(conn, name, request, protocol, principal)
                return False
            with self.changing_request(name):
                reply = self.reply_to(name, request, protocol, principal=principal)
            reuse = relayed_flag is True and keep_alive is True and not self.stopping.is_set()
        except peers.Refused as e:
            reply = {**error(str(e)), "code": messages.AUTHORIZATION_REFUSED}
        except Refused as e:
            reply = refused_reply(e)
        except (OSError, ValueError) as e:
            reply = {"ok": False, "error": f"bad request: {e}"}
        except Exception as e:
            traceback.print_exc()
            reply = {"ok": False, "error": f"internal error: {type(e).__name__}"}
        try:
            if reuse:
                conn.sendall(self.encode_reply(name, reply, protocol, keep_alive=True))
                return REUSE
            self.send_out(conn, name, reply, protocol)
        except OSError:
            pass

    @contextmanager
    def changing_request(self, name):
        """Cover service operations from admission through their last durable write."""
        if name == "server/stop" or not messages.MESSAGES.get(name, {}).get("changes"):
            yield
            return
        with self.connection_lock:
            if self.stopping.is_set():
                raise Refused("ZERO is restarting. Retry after it reconnects.")
            self.changing += 1
        try:
            yield
        finally:
            with self.connection_lock:
                self.changing -= 1

    @staticmethod
    def protocol_of(request):
        """Refuse unversioned and older requests before dispatch."""
        asked = request.get("protocol")
        if asked is None:
            raise Refused(f"this server reads protocols {version.OLDEST} to {version.PROTOCOL}")
        if type(asked) is not int:
            raise Refused("protocol is a whole number")
        if asked < version.OLDEST:
            raise Refused(f"this server reads protocols {version.OLDEST} to "
                          f"{version.PROTOCOL}, not {asked}")
        return version.PROTOCOL

    def encode_reply(self, name, reply, protocol, kind="reply", *, keep_alive=False):
        """Encode a reply or event in `protocol` after optional strict schema check."""
        if self.reply_check is not None:
            self.reply_check(name, reply, kind)
        if keep_alive:
            reply = {**reply, "keep_alive": True}
        return (json.dumps(reply, ensure_ascii=False) + "\n").encode()

    def send_out(self, conn, name, reply, protocol, kind="reply"):
        """Write one current protocol reply or event."""
        conn.sendall(self.encode_reply(name, reply, protocol, kind))

    def send_event(self, conn, name, event, protocol):
        """One event of a watch (`name`'s), as apps read it: a record's
        parts an app shows projected by replies.event."""
        if name == "session/watch":
            event = replies.event(event)
            if event is None:
                return
        self.send_out(conn, name, event, protocol, "event")

    @staticmethod
    def _parse_ceiling(request):
        """Validate optional caller `(max_mode, max_network)` envelope ceiling."""
        if "ceiling" not in request:
            return None, None
        raw = request["ceiling"]
        if not isinstance(raw, dict):
            raise Refused("ceiling must be an object with optional max_mode and max_network.")
        extra_keys = set(raw) - {"max_mode", "max_network"}
        if extra_keys:
            raise Refused(f"unknown ceiling fields: {', '.join(sorted(extra_keys))}")
        max_mode = raw.get("max_mode")
        if max_mode is not None and (not isinstance(max_mode, str) or max_mode not in messages.MODES):
            raise Refused(f"invalid ceiling max_mode {max_mode!r}")
        max_network = raw.get("max_network")
        if max_network is not None and (
            not isinstance(max_network, str) or max_network not in _CEILING_NETWORKS
        ):
            raise Refused(f"invalid ceiling max_network {max_network!r}")
        return max_mode, max_network

    @staticmethod
    def derive_principal(request, *, relayed=False):
        """Derive a fail-closed Principal(relayed, actor, max_mode, max_network)."""
        max_mode, max_network = Server._parse_ceiling(request)
        source = request.get("source")
        raw_actor = request.get("actor")
        if raw_actor is not None:
            try:
                actor = attribution.validate_actor(raw_actor)
            except ValueError as exc:
                raise Refused(str(exc)) from None
            if actor.kind == "user" and not attribution.is_user_source(source):
                raise Refused(
                    "Non-user caller cannot claim user actor.",
                    code=messages.AUTHORIZATION_REFUSED,
                )
            return Principal(
                relayed=relayed, actor=actor,
                max_mode=max_mode, max_network=max_network,
            )
        if attribution.is_user_source(source):
            return Principal(
                relayed=relayed, actor=attribution.DEFAULT_USER_ACTOR,
                max_mode=max_mode, max_network=max_network,
            )
        if source is None and request.get("message") == "session/deliveries":
            return Principal(
                relayed=relayed, actor=attribution.DEFAULT_USER_ACTOR,
                max_mode=max_mode, max_network=max_network,
            )
        return Principal(
            relayed=relayed, actor=attribution.actor_from_source(source),
            max_mode=max_mode, max_network=max_network,
        )

    def reply_to(self, name, request, protocol, principal=None):
        """The reply to one request: its id run once when it changes
        something, its fields the message lacks reported."""
        if protocol < version.OLDEST:
            return error(f"this server reads protocols {version.OLDEST} to {version.PROTOCOL}, not {protocol}")
        if principal is None:
            if (
                name == "session/deliveries"
                and isinstance(request, dict)
                and "actor" not in request
                and request.get("source") is None
            ):
                principal = Principal(
                    relayed=bool(request.get("relayed")),
                    actor=attribution.DEFAULT_USER_ACTOR,
                )
            else:
                try:
                    principal = self.derive_principal(
                        request, relayed=bool(request.get("relayed")),
                    )
                except Refused as exc:
                    return refused_reply(exc)
        spec = messages.MESSAGES.get(name)
        unknown = []
        if spec is not None:
            known = {*ENVELOPE, *spec["fields"]}
            unknown = sorted(field for field in request if field not in known)
        if spec is not None and spec["changes"] and name not in INBOX_KEPT:
            msg_id = request.get("id")
            if msg_id is None:
                reply = error(f"{name} changes something, so it carries an "
                              "id: a string the sender picks, new for each "
                              "message")
            elif not isinstance(msg_id, str) or not 0 < len(msg_id) <= 200:
                reply = error("a message's id is a string of 1 to 200 "
                              "characters")
            elif name in self.runtime.volatile_replies:
                reply = self.answered(request, protocol, principal=principal)
            else:
                supports_deferred_claim = (
                    name == "session/set" or name in self.runtime.deferred_claim_messages
                )
                defer_claim = "expected_seq" in request and supports_deferred_claim
                atomic_commit = name in ("session/start", "session/fork", "session/set")
                reply = self.message_replies.run(
                    name, request,
                    (
                        (
                            (lambda r, claim, commit_reply: self.answered(
                                r, protocol, principal=principal,
                                claim=claim, commit_reply=commit_reply,
                            ))
                            if atomic_commit
                            else (lambda r, claim: self.answered(
                                r, protocol, principal=principal, claim=claim,
                            ))
                        )
                        if defer_claim
                        else (
                            (lambda r, commit_reply: self.answered(
                                r, protocol, principal=principal, commit_reply=commit_reply,
                            ))
                            if atomic_commit
                            else (lambda r: self.answered(
                                r, protocol, principal=principal,
                            ))
                        )
                    ),
                    principal=principal,
                    defer_claim=defer_claim,
                    atomic_commit=atomic_commit,
                )
        else:
            reply = self.answered(request, protocol, principal=principal)
        if unknown:
            reply = {**reply, "unknown_fields": unknown}
        return reply

    def answered(self, request, protocol, principal=None, *, claim=None, commit_reply=None):
        """answer()'s reply, every failure a reply too."""
        try:
            return self.answer(
                request, protocol, principal=principal, claim=claim, commit_reply=commit_reply,
            )
        except Refused as e:
            return refused_reply(e)
        except (OSError, ValueError) as e:
            return {"ok": False, "error": f"bad request: {e}"}
        except Exception as e:
            traceback.print_exc()
            return {"ok": False, "error": f"internal error: {type(e).__name__}"}

    def tree_message(self, name, request, *, principal=None, commit_reply=None):
        """The conversation's tree: the user's messages to begin from, a
        rewind to before one, a fork into a new session."""
        sid, seq = request.get("session"), request.get("seq")
        if not isinstance(sid, str):
            return error(f"{name} needs a session string")
        if seq is not None and (not isinstance(seq, int) or isinstance(seq, bool)):
            return error("seq is a record's number")
        try:
            if name == "session/user_messages":
                return {"ok": True, "messages": self.runtime.rewind_points(sid)}
            if name == "session/rewind":
                if seq is None:
                    return error("session/rewind needs the seq of one of the "
                                 "user's messages")
                done = self.runtime.rewind(sid, seq)
                return {"ok": True, **done, "rewind": replies.record(done["rewind"])}
            source = request.get("source")
            fork_seq = request.get("fork_seq")
            if fork_seq is not None and (not isinstance(fork_seq, int) or isinstance(fork_seq, bool)):
                return error("fork_seq is a record's number")
            return {"ok": True, **self.runtime.fork(
                sid, seq, source if isinstance(source, str) else "user",
                fork_seq=fork_seq,
                principal=principal,
                commit_reply=commit_reply,
            )}
        except Refused as exc:
            return refused_reply(exc)

    def answer(self, request, protocol=version.PROTOCOL, principal=None, *,
               claim=None, commit_reply=None):
        if not isinstance(request, dict):
            return error("a request is a JSON object")
        name = request.get("message")
        if protocol < version.OLDEST:
            return error(f"this server reads protocols {version.OLDEST} to {version.PROTOCOL}, not {protocol}")
        if principal is None:
            if (
                name == "session/deliveries"
                and isinstance(request, dict)
                and "actor" not in request
                and request.get("source") is None
            ):
                principal = Principal(
                    relayed=bool(request.get("relayed")),
                    actor=attribution.DEFAULT_USER_ACTOR,
                )
            else:
                try:
                    principal = self.derive_principal(
                        request, relayed=bool(request.get("relayed")),
                    )
                except Refused as exc:
                    return refused_reply(exc)
        if name == "server/authorize":
            return {"ok": True}
        if name == "server/hello":
            return self.hello(protocol)
        if name in ("server/health", "server/about", "server/status"):
            if (not attribution.is_user_actor(principal.actor)
                    or principal.max_mode is not None or principal.max_network is not None):
                raise Refused("System information is available to the user.")
            if name == "server/status":
                if "engine" in request:
                    health.check_active(request["engine"])
                view = status.View(self.runtime, request)
                if not view.verify:
                    return view.report(self.runtime, self.connected)
                if not self.verify_lock.acquire(blocking=False):
                    raise Refused("A connection check is already running.")
                try:
                    return view.report(self.runtime, self.connected)
                finally:
                    self.verify_lock.release()
            if name == "server/about":
                return health.about(self.paths, self.release, self.build)
            return self.health.check(request.get("workspace"))
        if name == "session/start":
            return {
                "ok": True,
                "session": self.runtime.start_session(
                    request, principal=principal, commit_reply=commit_reply,
                ),
            }
        if name in (*SUBMISSIONS, "session/send", "session/send_with_attachments"):
            return self.send(
                request,
                principal=principal,
            )
        if name == "session/stop":
            sid = request.get("session")
            source = request.get("source")
            turn, ask = request.get("turn"), request.get("decline_ask")
            expected_seq = request.get("expected_seq")
            if not isinstance(sid, str) or not isinstance(source, str):
                return error("session and source must be strings")
            msg_id = request.get("id")
            if not isinstance(msg_id, str) or not 0 < len(msg_id) <= 200:
                return error("a stop needs an id: a string the sender picks")
            if expected_seq is not None and (type(expected_seq) is not int or expected_seq < 0):
                return error("expected_seq must be a nonnegative integer")
            try:
                if turn is not None and not isinstance(turn, str):
                    return error("The turn id must be a string.")
                if ask is not None and (not isinstance(ask, str) or not turn):
                    return error("Declining an ask needs the ask and turn ids.")
                return {"ok": True, **self.runtime.stop_turn(
                    sid, msg_id, source, turn=turn, decline_ask=ask,
                    expected_seq=expected_seq, principal=principal,
                )}
            except Refused as exc:
                return refused_reply(exc)
        if name in ("session/user_messages", "session/rewind", "session/fork"):
            return self.tree_message(
                name, request, principal=principal, commit_reply=commit_reply,
            )
        if name == "session/continue":
            sid, msg_id = request.get("session"), request.get("id")
            source = request.get("source")
            expected_seq = request.get("expected_seq")
            if not isinstance(sid, str) or not isinstance(source, str):
                return error("session and source must be strings")
            if not isinstance(msg_id, str) or not 0 < len(msg_id) <= 200:
                return error("a continue needs an id: a string the sender picks")
            if expected_seq is not None and (type(expected_seq) is not int or expected_seq < 0):
                return error("expected_seq must be a nonnegative integer")
            return {"ok": True, **self.runtime.continue_turn(
                sid, msg_id, source, expected_seq=expected_seq, principal=principal,
            )}
        if name == "session/list":
            archived, workspace, project_id, state, limit = list_filters(request)
            return {
                "ok": True,
                "sessions": self.runtime.sessions(
                    archived, workspace, project_id=project_id,
                    state=state, limit=limit,
                ),
            }
        if name == "session/wait_sessions":
            entries_list, wait_for, timeout_seconds, _, allow_missing = (
                parse_wait_sessions_request(request)
            )
            if not allow_missing:
                for sid, _ in entries_list:
                    if self.runtime.store.session(sid) is None:
                        return error(f"no session {sid!r}")
            ready = self.runtime.evaluate_wait_sessions(entries_list, wait_for)
            if ready or timeout_seconds == 0:
                return {"ok": True, "timed_out": not ready, "ready": ready}
            return error("session/wait_sessions requires a live socket connection to park.")
        if name == "session/deliveries":
            sid, ids = request.get("session"), request.get("ids")
            if (not isinstance(sid, str) or not isinstance(ids, list)
                    or len(ids) > 100 or not all(isinstance(id, str) for id in ids)):
                return error("deliveries needs a session and up to 100 message ids")
            owner_key = caller_scope(principal) if principal is not None else ""
            return {
                "ok": True,
                "deliveries": self.runtime.store.deliveries(
                    sid,
                    ids,
                    owner_key=owner_key,
                ),
            }
        if name == "session/read":
            before = request.get("before")
            if before is not None and type(before) is not int:
                return error("before must be an integer")
            sid, after, limit = read_range(request)
            for _attempt in range(32):
                row_before = self.runtime.store.session(sid)
                rev_before = row_before.get("summary_revision") if row_before else None
                snap = self.runtime.read_session_snapshot(sid, after, limit, before)
                extra_read = self.runtime.session_read_fields(sid)
                row_after = self.runtime.store.session(sid)
                rev_after = row_after.get("summary_revision") if row_after else None
                if rev_before != rev_after:
                    continue
                result = {"ok": True,
                          "records": snap["records"],
                          "earlier_count": snap["earlier_count"],
                          "tail_seq": snap["tail_seq"],
                          "status": snap["status"],
                          "reply": snap["reply"],
                          "runs_with": self.runtime.runs_with(sid),
                          "effective_pins": self.runtime.effective_pins(sid),
                          "usage": snap["usage"],
                          "pending_ask": snap["pending_ask"],
                          "context": self.runtime.context_meter(sid)}
                if request.get("include_usage") is True:
                    if usage := self.runtime.services.get("session_usage"):
                        result["session_usage"] = usage.session_usage(sid)
                if extra_read:
                    result.update(extra_read)
                if snap.get("git_state_error") is not None:
                    result["git_state"] = None
                    result["git_state_error"] = snap["git_state_error"]
                return result
            return error("session state changed concurrently during read; retry")
        if name in SESSION_EDITS:
            return self.edit_session(
                name, request, principal=principal, claim=claim, commit_reply=commit_reply,
            )
        if name in self.runtime.messages:
            # A service's message
            handler = self.runtime.messages[name]
            try:
                kwargs = {}
                if claim is not None and name in self.runtime.deferred_claim_messages:
                    kwargs["claim"] = claim
                if name in self.runtime.principal_messages:
                    return handler(request, principal, **kwargs)
                return handler(request, **kwargs)
            except Refused as exc:
                return refused_reply(exc)
        if name == "setting/list":
            return self.settings(protocol)
        if name == "setting/set":
            setting = request.get("name")
            if not isinstance(setting, str):
                return error("setting/set needs a setting's name, a string")
            config = self.config()
            canonical = settings.ALIASES.get(setting, setting)
            problem = config.set(setting, request.get("value"))
            if problem:
                return error(problem)
            return {"ok": True, "set": {canonical: config.values[canonical]}}
        if name == "server/stop":
            return self.shutdown(request, protocol)
        served = {
            *SERVED, *self.runtime.messages, *self.runtime.streaming_messages,
        }
        known = ", ".join(m for m in messages.MESSAGES if m in served)
        return error(f"unknown message {name!r}; messages: {known}")

    def hello(self, protocol):
        """The server versions and what keeps it busy."""
        return {
            "ok": True, "protocol": protocol,
            "server_protocol": version.PROTOCOL, "version": self.release,
            "build": self.build, "development": paths.release_folder() is None,
            "pid": os.getpid(), "started_at": self.started,
            "busy_with": self.runtime.busy_with(),
            "last_session": self.runtime.last(),
            "mode": self.runtime.mode, "model": self.runtime.model,
            "network": self.runtime.network,
            "thinking_effort": self.runtime.config().get("thinking_effort", "default"),
            # What a client offers and shows without loading the harness
            "modes": [dict(row) for row in self.runtime.mode_rows],
            "networks": [dict(row) for row in self.runtime.network_rows],
            "commands": COMMANDS, "init_request": INIT,
            "default_model": self.runtime.default_model,
            "default_workspace": paths.default_workspace(),
            "features": list(self.runtime.features),
        }

    def config(self):
        """The server's config.toml (settings.Config); Refused for a server that
        reads none (the evals')."""
        config = self.runtime.config
        if not isinstance(config, settings.Config):
            raise Refused("this server reads no config.toml")
        return config

    def settings(self, protocol=version.PROTOCOL):
        """Every setting of ZERO's with its value, for the settings view."""
        config = self.config()
        rows = config.listing()
        return {"ok": True, "settings": rows, "error": config.error}

    def edit_session(self, name, request, *, principal=None, claim=None, commit_reply=None):
        """A session's seen, rename, archive, unarchive, delete and set."""
        sid = request.get("session")
        if not isinstance(sid, str):
            return error(f"{name} needs a session string")
        if name == "session/mark_seen":
            seq = request.get("seq")
            if type(seq) is not int or seq < 0:
                return error("session/mark_seen needs a seq, a nonnegative integer")
            self.runtime.mark_seen(sid, seq)
        elif name == "session/rename":
            text = request.get("title")
            if not isinstance(text, str):
                return error("session/rename needs a title string")
            self.runtime.rename(sid, text)
        elif name in ("session/archive", "session/unarchive"):
            self.runtime.archive(sid, name == "session/archive", branch=request.get("branch", False))
        elif name == "session/set":
            values = {field: request[field] for field in timeline.SWITCHABLE
                      if field in request}
            if "confinement" in request:
                values["confinement"] = request["confinement"]
            if "effort" in request:
                effort_val = request["effort"]
                if effort_val is not None and not isinstance(effort_val, str):
                    return error("effort must be a string or null")
                values["effort"] = effort_val
            for field, val in values.items():
                if val is None or field == "effort":
                    continue
                setting = settings.BY_NAME.get(field)
                if setting is not None and setting.kind == "boolean":
                    if not isinstance(val, bool):
                        return error(f"{field} must be true or false")
                elif not isinstance(val, str):
                    return error(f"session/set takes "
                                 f"{', '.join(timeline.SWITCHABLE)}, each of its kind")
            for pin_field in (
                "ask_policy", "budget_weighted_tokens",
                "timeout_seconds", "skills", "writable_paths",
            ):
                if pin_field in request:
                    values[pin_field] = request[pin_field]
            expected_seq = request.get("expected_seq")
            if expected_seq is not None and (type(expected_seq) is not int or expected_seq < 0):
                return error("expected_seq must be a nonnegative integer")
            return {"ok": True, **self.runtime.set_session(
                sid, expected_seq=expected_seq, principal=principal,
                before_commit=claim, commit_reply=commit_reply, **values,
            )}
        else:
            return {"ok": True, "trash": self.runtime.delete(sid)}
        return {"ok": True}

    def shutdown(self, request, protocol=version.PROTOCOL):
        """Stop, or say what runs: `force` stops anyway. A restart for a newer
        build is never forced, and never done for a client of an older
        protocol or release: it would put older code in this one's place
        (an older client then goes on with this server)."""
        force = request.get("force", False)
        reason = request.get("reason", "stopped")
        if not isinstance(force, bool) or reason not in STOP_REASONS:
            return error(f"server/stop takes force (boolean) and reason {STOP_REASONS}")
        busy = self.runtime.busy_with()
        if reason == "restart" and self.newer_than(request, protocol):
            return {"ok": True, "stopping": False, "busy_with": busy}
        if busy and (not force or reason == "restart"):
            return {"ok": True, "stopping": False, "busy_with": busy}
        if not force or reason == "restart":
            # Fence changes while taking the same two-look idle decision as
            # automatic exit. A PTY can have opened since busy_with() above.
            with self.connection_lock:
                if self.changing or self.stopping.is_set() or not self.runtime.close_if_idle():
                    return {"ok": True, "stopping": False, "busy_with": self.runtime.busy_with()}
                self.stop(reason)
        else:
            self.stop(reason)
        return {"ok": True, "stopping": True}

    def newer_than(self, request, protocol):
        """Whether this server is newer than the client asking it to stop:
        an older protocol, or an older release named in `version`."""
        if protocol < version.PROTOCOL:
            return True
        theirs = request.get("version")
        if not isinstance(theirs, str):
            return False
        return version.release_order(theirs) < version.release_order(self.release)

    def send(self, request, principal=None):
        msg_id, text = request.get("id"), request.get("text")
        if not isinstance(msg_id, str) or not 0 < len(msg_id) <= 200:
            return error("a message needs an id: a string the sender picks")
        if not isinstance(text, str):
            return error("a message needs its text, a string")
        op = request["message"]
        with_attachments = op in (
            "session/send_with_attachments", "session/submit_with_attachments",
        )
        if with_attachments and "attachments" not in self.runtime.features:
            return error("attachments are not available on this server")
        names = ("session", "mode", "network", "model", "thinking_effort", "reply_to", "workspace",
                 "choice", "title", "project_id", "fork_session_id")
        fields = {name: request.get(name) for name in names}
        try:
            has_effort, resolved_effort = resolve_effort_alias(request)
        except Refused as exc:
            return refused_reply(exc)
        if has_effort:
            fields["thinking_effort"] = resolved_effort
        fields["when_busy"] = request.get("when_busy") or "steer"
        fields["source"] = request.get("source")
        if not isinstance(fields["source"], str):
            return error("source must be a string")
        for name, value in fields.items():
            if value is not None and not isinstance(value, str):
                return error(f"{name} must be a string")
        if "project_id" in request:
            fields["project_id_explicit"] = True
        if "fork_seq" in request and request["fork_seq"] is not None:
            fseq_val = request["fork_seq"]
            if type(fseq_val) is not int or fseq_val < 1:
                return error("fork_seq must be a positive integer")
            fields["fork_seq"] = fseq_val
        if "worktree" in request:
            worktree_val = request["worktree"]
            if worktree_val is not None and not isinstance(worktree_val, (bool, str)):
                return error("worktree must be a boolean, branch name string, or null")
            fields["worktree"] = worktree_val
        if "expected_seq" in request and request["expected_seq"] is not None:
            seq_val = request["expected_seq"]
            if type(seq_val) is not int or seq_val < 0:
                return error("expected_seq must be a nonnegative integer")
            fields["expected_seq"] = seq_val
        # Service fields, each of the kind the protocol declares for this op.
        declared = messages.MESSAGES[op]["fields"]
        extra = {}
        initial_switches = {}
        for name in timeline.SWITCHABLE:
            if name in names or name in ("mode", "model", "workspace"):
                continue
            value = request.get(name)
            if name not in declared or name not in request:
                continue
            setting = settings.BY_NAME.get(name)
            if value is None:
                if name in timeline.EFFORT_SETTINGS:
                    initial_switches[name] = "default"
                elif setting is not None and setting.unset_means is not None:
                    initial_switches[name] = None
                continue
            if setting is not None and setting.kind == "boolean":
                if not isinstance(value, bool):
                    return error(f"{name} must be true or false")
            elif not isinstance(value, str):
                return error(f"{name} must be a string")
            initial_switches[name] = value
        if initial_switches:
            extra["initial_switches"] = initial_switches
        initial_pins = {}
        for pin_field in (
            "writable_paths", "budget_weighted_tokens", "timeout_seconds",
            "ask_policy",
        ):
            if pin_field in request and request[pin_field] is not None:
                initial_pins[pin_field] = request[pin_field]
        if initial_pins:
            extra["initial_pins"] = initial_pins
        if "skills" in request and request["skills"] is not None:
            skills_val = request["skills"]
            if not isinstance(skills_val, list):
                return error("skills must be a list of skill names")
            extra["skills"] = skills_val
        if "require_settings" in request and op in SUBMISSIONS:
            pins = request["require_settings"]
            valid_keys = (
                isinstance(pins, dict)
                and pins.keys() <= set(messages.CONFINED_SESSION)
                and {"mode", "model", "workspace", "thinking_effort"} <= pins.keys()
            )
            if (not valid_keys
                    or not all(isinstance(value, str) for value in pins.values())
                    or fields["session"] is None or fields["reply_to"] is not None):
                return error("Pinned submission needs a confined session and its complete pins.")
            extra["require_settings"] = pins
        if "require_registration_id" in request:
            registration_id = request["require_registration_id"]
            standalone = (
                fields["reply_to"] is None
                and (
                    (op in ("session/send", "session/send_with_attachments") and fields["session"] is None)
                    or op in SUBMISSIONS
                )
            )
            if (not isinstance(registration_id, str)
                    or not registration_id.strip()
                    or (not standalone and "require_settings" not in extra)):
                return error("Pinning a ChatGPT account needs a pinned submission and account ID.")
            extra["require_registration_id"] = registration_id
        for name in self.runtime.message_fields():
            value = request.get(name)
            if name not in declared or value is None:
                continue
            kind = declared[name].get("type")
            if kind == "boolean" and not isinstance(value, bool):
                return error(f"{name} must be true or false")
            if kind == "array" and not isinstance(value, list):
                return error(f"{name} must be a list")
            if value is not False:
                extra[name] = value
        if with_attachments and not extra.get("attachments"):
            return error(f"{op} requires a nonempty attachments list")
        legacy_send = op in ("session/send", "session/send_with_attachments")
        try:
            ack = self.runtime.admit(
                Message(msg_id, text, **fields),
                extra or None,
                legacy_send=legacy_send,
                principal=principal,
            )
        except Refused as e:
            return refused_reply(e)
        return {"ok": True, **ack}

    def stream_service(self, conn, name, request, protocol, principal):
        """Run a service-declared streaming watch message over the Unix socket."""
        handler = self.runtime.streaming_messages[name]
        conn.settimeout(WATCH_SEND_SECONDS)

        def emit(event):
            self.send_event(conn, name, event, protocol)

        try:
            handler(conn, request, protocol, principal, emit)
        except Refused as exc:
            try:
                emit(refused_reply(exc))
            except OSError:
                pass
        except OSError:
            pass

    def wait_sessions(self, conn, request, protocol=version.PROTOCOL):
        """Serve `session/wait_sessions`, detaching `conn` to `WaitRegistry` when parked.

        Returns True iff `WaitRegistry` took ownership of `conn` and its connection
        accounting; returns False when the reply was already written on this thread.
        """
        spec = messages.MESSAGES.get("session/wait_sessions")
        unknown = ()
        if spec is not None:
            known = {*ENVELOPE, *spec["fields"]}
            unknown = tuple(sorted(field for field in request if field not in known))

        def finish_now(reply):
            if unknown and "unknown_fields" not in reply:
                reply = {**reply, "unknown_fields": list(unknown)}
            try:
                self.send_out(conn, "session/wait_sessions", reply, protocol)
            except OSError:
                pass
            return False

        entries_list, wait_for, timeout_seconds, keeps_server_up, allow_missing = (
            parse_wait_sessions_request(request)
        )
        if not allow_missing:
            for sid, _ in entries_list:
                if self.runtime.store.session(sid) is None:
                    raise Refused(f"no session {sid!r}")

        if self.stopping.is_set():
            return finish_now({
                "ok": False,
                "bye": self.reason,
                "error": f"ZERO's server stopped ({self.reason}).",
            })

        if timeout_seconds == 0:
            ready = self.runtime.evaluate_wait_sessions(entries_list, wait_for)
            return finish_now({"ok": True, "timed_out": not ready, "ready": ready})

        # Park BEFORE checking durable state on the selector thread so zero events
        # between validation and parking can ever be missed.
        if not keeps_server_up:
            with self.connection_lock:
                self.light_watches += 1

        def on_done():
            with self.connection_lock:
                if not keeps_server_up:
                    self.light_watches -= 1
                self.connections -= 1

        waiter = ParkedWaiter(
            conn=conn,
            protocol=protocol,
            entries=entries_list,
            wait_for=wait_for,
            deadline=time.monotonic() + timeout_seconds,
            on_done=on_done,
            unknown_fields=unknown,
        )
        try:
            parked, reason = self.wait_registry.park(waiter)
        except BaseException:
            if not keeps_server_up:
                with self.connection_lock:
                    self.light_watches -= 1
            raise
        if not parked:
            if not keeps_server_up:
                with self.connection_lock:
                    self.light_watches -= 1
            return finish_now({
                "ok": False,
                "bye": reason,
                "error": f"ZERO's server stopped ({reason}).",
            })
        return True

    def deferred_wait_service(self, conn, name, request, protocol, principal):
        """Serve a component message that may park on the 0-thread WaitRegistry selector."""
        spec = messages.MESSAGES.get(name)
        unknown = ()
        if spec is not None:
            known = {*ENVELOPE, *spec["fields"]}
            unknown = tuple(sorted(field for field in request if field not in known))

        def finish_now(reply):
            if unknown and "unknown_fields" not in reply:
                reply = {**reply, "unknown_fields": list(unknown)}
            self.send_out(conn, name, reply, protocol)
            return False

        if spec is not None and spec["changes"]:
            msg_id = request.get("id")
            if msg_id is None:
                return finish_now(error(
                    f"{name} changes something, so it carries an id: a string the sender "
                    "picks, new for each message"
                ))
            if not isinstance(msg_id, str) or not 0 < len(msg_id) <= 200:
                return finish_now(error("a message's id is a string of 1 to 200 characters"))

        service = self.runtime.deferred_wait_messages[name]
        try:
            admission = self.runtime.admitting_change() if spec and spec["changes"] else nullcontext()
            with self.changing_request(name), admission:
                outcome = service.prepare_deferred_wait(name, request, principal)
                if outcome is None:
                    outcome = ("reply", self.reply_to(name, request, protocol, principal=principal))
        except Refused as exc:
            return finish_now(refused_reply(exc))
        kind = outcome[0]
        if kind == "reply":
            return finish_now(outcome[1])

        _, watch_sids, timeout_seconds, evaluate_fn, timeout_reply_fn = outcome
        if self.stopping.is_set():
            return finish_now({
                "ok": False,
                "bye": self.reason,
                "error": f"ZERO's server stopped ({self.reason}).",
            })

        def on_done():
            with self.connection_lock:
                self.connections -= 1

        deadline = (
            float("inf")
            if timeout_seconds is None
            else time.monotonic() + float(timeout_seconds)
        )
        waiter = ParkedWaiter(
            conn=conn,
            protocol=protocol,
            entries=tuple((sid, 0) for sid in watch_sids),
            wait_for="turn_settled",
            deadline=deadline,
            on_done=on_done,
            unknown_fields=unknown,
            custom_evaluate=evaluate_fn,
            custom_timeout_reply=timeout_reply_fn,
            custom_encode=lambda reply, proto: self.encode_reply(name, reply, proto),
        )
        parked, reason = self.wait_registry.park(waiter)
        if not parked:
            return finish_now({
                "ok": False,
                "bye": reason,
                "error": f"ZERO's server stopped ({reason}).",
            })
        return True

    def watch(self, conn, request, protocol=version.PROTOCOL):
        """The records after a seq, then each new one as it is appended: an ask
        is its `ask` record. Ends with a `bye` when the server stops."""
        sid, after, limit = read_range(request, limit=None)
        draft_deltas = request.get("draft_deltas", False)
        if not isinstance(draft_deltas, bool):
            raise Refused("draft_deltas is true or false")

        def emit(event):
            self.send_event(conn, "session/watch", event, protocol)

        try:
            token, watcher = self.runtime.subscribe(sid, after=after, draft_deltas=draft_deltas, connection=conn)
        except Refused as exc:
            emit(refused_reply(exc))
            return
        batches = watcher.batches()
        try:
            conn.settimeout(WATCH_SEND_SECONDS)
            # Subscribed first, so a record appended meanwhile is in the queue
            # and the seq check drops the copy
            # Read settlement first: if a turn finishes during the history
            # read, its queued records must precede its queued settled event.
            settled = self.runtime.settled(sid)
            records, earlier_count = self.runtime.history(sid, after, limit)
            if earlier_count:
                emit({"earlier_count": earlier_count})
            # The meter as the whole log has it, for a watch that starts late
            meter = self.runtime.context_meter(sid)
            if meter is not None:
                emit({"context": meter})
            for record, origin in self.runtime.record_sessions(sid, records):
                emit({"record": record, "record_session": origin})
                after = record.seq
            watcher.after = after
            if settled is not None:
                emit({"settled": settled})
            for batch in batches:
                drafted = False
                for event in batch:
                    record = event.get("record")
                    if record is not None:
                        if record.seq <= after:
                            continue
                        after = record.seq
                        watcher.after = after
                    drafted = drafted or "draft" in event or "draft_delta" in event
                    emit(event)
                if drafted:
                    # At most DRAFT_EVERY_SECONDS a draft: the newest replaces what
                    # queues meanwhile (Watcher.put)
                    if peer_ready(conn, DRAFT_EVERY_SECONDS):
                        return
                if watcher.bye:
                    emit({"bye": watcher.bye})
                    return
        except (OSError, ValueError, Refused):
            return
        finally:
            self.runtime.unsubscribe(sid, token)
            batches.close()

    def watch_list(self, conn, request, protocol=version.PROTOCOL):
        """The opening session list, then incremental `upsert`/`remove` diffs
        whenever sessions change, gathered for a moment; ends with a `bye`."""

        def emit(event):
            self.send_event(conn, "session/list", event, protocol)

        try:
            archived, workspace, project_id, state, limit = list_filters(request)
        except Refused as exc:
            emit(refused_reply(exc))
            return
        conn.settimeout(WATCH_SEND_SECONDS)

        def matches(row):
            if archived is not None and row["archived"] != archived:
                return False
            if workspace is not None and row["workspace"] != workspace:
                return False
            if not matches_project_filter(row, project_id):
                return False
            if not matches_state_filter(row, state):
                return False
            return True

        try:
            version, sessions = self.runtime.sessions_snapshot(
                archived, workspace, project_id=project_id, state=state, limit=limit,
            )
            shown = {row["id"]: row for row in sessions}
            emit({"sessions": sessions})
            while True:
                if self.stopping.is_set():
                    emit({"bye": self.reason})
                    return
                if peer_ready(conn):
                    conn.recv(1)
                    return
                now = self.runtime.wait_list(version, 0.2)
                if now == version:
                    continue
                time.sleep(LIST_GATHER_SECONDS)
                next_ver, touched = self.runtime.watcher_hub.list_changes_since(
                    version,
                )
                if touched is None:
                    next_ver, sessions = self.runtime.sessions_snapshot(
                        archived, workspace, min_version=next_ver,
                        project_id=project_id, state=state, limit=limit,
                    )
                    new_shown = {row["id"]: row for row in sessions}
                    if new_shown != shown or [
                        r["id"] for r in sessions
                    ] != list(shown):
                        emit({"sessions": sessions})
                        shown = new_shown
                    version = next_ver
                    continue
                if touched:
                    if limit is not None:
                        # Recompute the top-`limit` filtered window so rows sliding
                        # into or out of the window emit accurate upsert/remove diffs.
                        next_ver, sessions = self.runtime.sessions_snapshot(
                            archived, workspace, min_version=next_ver,
                            project_id=project_id, state=state, limit=limit,
                        )
                        new_shown = {row["id"]: row for row in sessions}
                        upsert = []
                        for row in sessions:
                            prev = shown.get(row["id"])
                            if (
                                prev is None
                                or (row["summary_revision"], row)
                                != (prev["summary_revision"], prev)
                            ):
                                upsert.append(row)
                        remove = sorted(sid for sid in shown if sid not in new_shown)
                        shown = new_shown
                    else:
                        current_rows = self.runtime.session_rows_for(
                            touched, min_version=next_ver,
                        )
                        upsert = []
                        remove = []
                        for sid in sorted(touched):
                            row = current_rows.get(sid)
                            if row is not None and matches(row):
                                prev = shown.get(sid)
                                if (
                                    prev is None
                                    or (row["summary_revision"], row)
                                    != (prev["summary_revision"], prev)
                                ):
                                    shown[sid] = row
                                    upsert.append(row)
                            elif sid in shown:
                                del shown[sid]
                                remove.append(sid)
                    diff = {}
                    if upsert:
                        diff["upsert"] = upsert
                    if remove:
                        diff["remove"] = remove
                    if diff:
                        emit(diff)
                version = next_ver
        except (OSError, ValueError):
            return

LIST_STATES = ("running", "waiting_for_approval", "waiting", "idle", "failed")


def list_filters(request):
    """session/list's `archived` (False when left out), `workspace`, `project_id`, `state`, and `limit`."""
    archived = request.get("archived", False)
    workspace = request.get("workspace")
    project_id = request.get("project_id")
    state = request.get("state")
    limit = request.get("limit")
    if archived is not None and not isinstance(archived, bool):
        raise Refused("archived must be true, false or null")
    if workspace is not None and not isinstance(workspace, str):
        raise Refused("workspace must be a string")
    if project_id is not None and not isinstance(project_id, str):
        raise Refused("project_id must be a string")
    if state is not None and (not isinstance(state, str) or state not in LIST_STATES):
        raise Refused(f"state must be one of {', '.join(LIST_STATES)}")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 500):
        raise Refused("limit must be an integer between 1 and 500")
    return archived, workspace, project_id, state, limit


def read_range(request, limit=50):
    """A request's session, `after` (a seq) and `limit` (None: all; 0: none,
    for what a reply says beside the records)."""
    sid = request.get("session")
    after = request.get("after", 0)
    limit = request.get("limit", limit)
    if not isinstance(sid, str):
        raise Refused("this message needs a session string")
    if type(after) is not int or after < 0:
        raise Refused("after must be a nonnegative integer")
    if limit is not None and (type(limit) is not int or limit < 0):
        raise Refused("limit must be a nonnegative integer")
    return sid, after, limit


def error(text):
    return {"ok": False, "error": text}


def refused_reply(exc):
    """Build an error reply preserving any structured Refused error code."""
    reply = error(str(exc))
    if getattr(exc, "code", None) is not None:
        reply["code"] = exc.code
    return reply


def read_line(conn):
    data = b""
    while not data.endswith(b"\n"):
        chunk = conn.recv(65536)
        if not chunk:
            break
        data += chunk
        if len(data) > MAX_REQUEST:
            raise ValueError("request too long")
    return data.decode()

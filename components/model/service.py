"""Model directories, saved connections and explicit tests for the apps.

Picker reads can reuse directories for the current URL and credential. A key
save refreshes just that server's directory. The directory read is separate
from connecting, testing and measuring models.
"""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock
from time import monotonic

from custody import CustodyError, LoginManager, SignInError
from server.services import Refused, Service
from components.model import SERVICE_AUTO, auth_providers, connect, directory, discovery, features, picker, servers
from components.model.apis import (
    UTILITY_CAPABILITIES, select_utility_service,
)
from components.model.limits import endpoint

UTILITY_SETTINGS = (
    ("search_service", "search"),
    ("stt_service", "stt"),
    ("tts_service", "tts"),
    ("image_service", "image"),
    ("video_service", "video"),
)

# Seconds a model may stay silent while its features are measured: a local
# server may first load it (a backstop, as model_silence_seconds)
FEATURE_SECONDS = 300
# A picker asks again on demand once its last directory read has aged.
DIRECTORY_FRESH_SECONDS = 60


@dataclass
class ModelDirectory:
    route: tuple
    reply: Future = field(default_factory=Future)
    read_at: float = 0.0


class ModelService(Service):
    name = "models"
    volatile_replies = ("model/server/login_start", "model/server/login_complete")

    def __init__(self, config=None):
        # config.toml (settings.Config), where the default goes; the server's
        # once attached. None, or a server that reads none: no default is set
        self.config = config
        self.directories = {}
        self.directory_lock = Lock()
        self.logins = {}
        self.login_lock = Lock()
        self.local = discovery.LocalServers()

    def begin(self):
        servers.set_discovery(self.local)
        try:
            self.local.refresh()
        except servers.ModelServerError:
            # An invalid models file is reported by the connection reader.
            pass

    def status_rows(self, view):
        from components.model import status
        status.add_rows(view, self, UTILITY_SETTINGS)

    def suggested_model(self):
        return self.local.preferred()

    def attach(self, runtime):
        super().attach(runtime)
        if self.config is None:
            self.config = runtime.config

    def session_built(self, sid, session):
        def commit(previous, changes, record):
            self.runtime.commit_agent_route(sid, session, previous, changes, record)

        session.tool_context["commit_route"] = commit

    def make_model(self, name, timeout=None):
        """Construct a Model handle for internal server callers (e.g. consent)."""
        return servers.Model(name, timeout=timeout)

    def effort_support(self, model, effort, *, tools):
        """Check a session selection using passive metadata."""
        try:
            name, entry, served = connect.model_route({"model": model})
            server = servers.ModelServer(name, entry, served, refresh=False)
        except (servers.ModelServerError, connect.ConnectError):
            return None
        return features.effort_support(model, server, effort, tools=tools)

    def effort_capability(self, model, *, tools):
        """Describe passive effort choices for a model selection."""
        try:
            name, entry, served = connect.model_route({"model": model})
            server = servers.ModelServer(name, entry, served, refresh=False)
        except (servers.ModelServerError, connect.ConnectError):
            return None
        return features.effort_capability(model, server, tools=tools)

    def validate_model_selection(self, model, effort=None):
        """Check an explicit route, fetching missing private metadata only for the selected model."""
        options = getattr(self.runtime.make_session, "options", {})
        try:
            servers.check_model_name(model)
            server, _ = servers.resolve(model, check_endpoint=False, refresh=False)
            servers.check_selection(model, server, effort, client=options.get("client"))
        except servers.ModelServerError as error:
            raise Refused(str(error)) from None

    def require_certified_registration(self, model, effort, registration_id):
        """Before admitting a pinned turn, verify the active account's evidence."""
        try:
            name, entry, served = connect.model_route({"model": model})
            server = servers.ModelServer(name, entry, served, refresh=False)
        except (servers.ModelServerError, connect.ConnectError) as error:
            raise Refused(str(error)) from None
        if not server.uses_oauth:
            if registration_id is not None:
                raise Refused("This model does not use a sign-in account.")
            return
        if registration_id is None:
            raise Refused(
                f"A confined {server.auth_adapter.title} turn needs the account that verified its effort. "
                "Submit a new pinned turn."
            )
        if registration_id != server.registration_id():
            raise Refused(f"The active {server.auth_adapter.title} account changed after effort verification.")
        try:
            servers.subscription_ready(server)
        except servers.SubscriptionNotReady as error:
            raise Refused(str(error)) from None
        connection = server.connection_key_for_registration(registration_id)
        capability = features.effort_capability(model, server, tools=True, connection=connection)
        if features.tool_error(model, server):
            raise Refused(f"{model} has no verified {effort} effort with tools on this account.")
        if effort in (None, "default"):
            if not capability.get("default_supported", True):
                raise Refused(f"{model} does not support default effort with tools on this account.")
            return
        if effort not in capability["values"] or capability["evidence"].get(effort) is not True:
            raise Refused(f"{model} has no verified {effort} effort with tools on this account.")

    def require_registration(self, session, registration_id):
        """Keep model requests for this turn on the admitted registration."""
        return session.model.require_registration(registration_id)

    def messages(self):
        return {"model/list": self.models_message,
                "model/picker/set": self.set_picker_message,
                "model/window": self.window_message,
                "model/window/set": self.set_window_message,
                "model/features": self.features_message,
                "model/utilities": self.utilities_message,
                "model/server/list": self.servers_message,
                "model/server/probe": self.probe_message,
                "model/server/key/set": self.set_key_message,
                "model/server/test": self.test_message,
                "model/server/connect": self.connect_message,
                "model/server/disconnect": self.disconnect_message,
                "model/server/login_start": self.login_start,
                "model/server/login_status": self.login_status,
                "model/server/login_cancel": self.login_cancel,
                "model/server/login_complete": self.login_complete,
                "model/server/account/list": self.account_list,
                "model/server/account/use": self.account_use,
                "model/server/logout": self.logout}

    def login_manager(self, adapter):
        with self.login_lock:
            kernel = auth_providers.kernel_for(adapter)
            manager = self.logins.get(adapter.server_name)
            if manager is None or manager.kernel is not kernel:
                if manager is not None:
                    manager.cancel_all()
                manager = self.logins[adapter.server_name] = LoginManager(kernel)
            return manager

    def login_managers(self):
        with self.login_lock:
            return tuple(self.logins.items())

    def shutdown(self):
        servers.retire_discovery(self.local)
        self.local.shutdown()
        for _, manager in self.login_managers():
            manager.cancel_all()

    def busy_with(self):
        return {"model_sign_in": [ident for _, manager in self.login_managers()
                                  for ident in manager.pending_ids()]}

    @staticmethod
    def sign_in_adapter(request, *, require_name=False):
        name = request.get("name")
        configured = servers.table()
        if name is None and not require_name:
            names = [adapter.server_name for adapter in auth_providers.PROVIDERS.values()
                     if adapter.server_name in configured]
            if len(names) == 1:
                name = names[0]
        if isinstance(name, str) and name in configured:
            if adapter := auth_providers.server_adapter(name):
                return adapter
        raise SignInError("Choose a model server with sign-in.")

    def login_start(self, request):
        registration_id = request.get("registration_id")
        new_account = request.get("new_account", False)
        replace = request.get("replace", False)
        device_name = request.get("device_name")
        if ((registration_id is not None and not isinstance(registration_id, str))
                or not isinstance(new_account, bool)):
            return {"ok": False, "error": "Choose a saved sign-in account or add a new one."}
        if not isinstance(replace, bool):
            return {"ok": False, "error": "replace must be a boolean."}
        if device_name is not None and not isinstance(device_name, str):
            return {"ok": False, "error": "device_name must be text."}
        try:
            adapter = self.sign_in_adapter(request)
            start = self.login_manager(adapter).start(
                registration_id, new_account=new_account, replace=replace,
                message_id=request.get("id"), device_name=device_name,
            )
            return {"ok": True, **start}
        except (SignInError, CustodyError, servers.ModelServerError) as error:
            return {"ok": False, "error": str(error)}

    def login_status(self, request):
        return self.login_state(request, cancel=False)

    def login_cancel(self, request):
        return self.login_state(request, cancel=True)

    def login_complete(self, request):
        login_id = request.get("login_id")
        if not isinstance(login_id, str):
            return {"ok": False, "error": "Supply the sign-in ID."}
        try:
            adapter = self.sign_in_adapter(request, require_name=True)
            reply = self.login_manager(adapter).complete_callback_url(
                login_id, request.get("callback_url"), message_id=request.get("id"),
            )
            return {"ok": True, **reply}
        except (SignInError, CustodyError, servers.ModelServerError) as error:
            return {"ok": False, "error": str(error)}

    def find_login(self, request, login_id):
        if request.get("name") is not None:
            adapter = self.sign_in_adapter(request, require_name=True)
            manager = self.login_manager(adapter)
            return adapter.server_name, manager, manager.find(login_id)
        for name, manager in self.login_managers():
            try:
                return name, manager, manager.find(login_id)
            except SignInError:
                continue
        raise SignInError("This sign-in is no longer available. Start a new one.")

    def login_state(self, request, *, cancel):
        login_id = request.get("login_id")
        if not isinstance(login_id, str):
            return {"ok": False, "error": "Supply the sign-in ID."}
        try:
            name, manager, attempt = self.find_login(request, login_id)
            if cancel:
                attempt.cancel()
            return {"ok": True, **attempt.status_reply(), **wire_accounts(name, manager.kernel.summary())}
        except (SignInError, CustodyError, servers.ModelServerError) as error:
            return {"ok": False, "error": str(error)}

    def logout(self, request):
        registration_id = request.get("registration_id")
        force_local = request.get("force_local", False)
        if not isinstance(force_local, bool):
            return {"ok": False, "error": "force_local must be a boolean."}
        try:
            adapter = self.sign_in_adapter(request)
            manager = self.login_manager(adapter)
            try:
                revocation = manager.kernel.logout(
                    registration_id=registration_id,
                    force_local=force_local,
                    on_fenced=manager.cancel_all if registration_id is None else None,
                )
            finally:
                self.credentials_changed(adapter.server_name)
            return {"ok": True, "revocation": revocation,
                    **wire_accounts(adapter.server_name, manager.kernel.summary())}
        except (SignInError, CustodyError, servers.ModelServerError) as error:
            return {"ok": False, "error": str(error)}

    def account_list(self, request):
        try:
            if request.get("name") is not None:
                adapters = (self.sign_in_adapter(request, require_name=True),)
            else:
                configured = servers.table()
                adapters = [adapter for adapter in auth_providers.PROVIDERS.values()
                            if adapter.server_name in configured]
            accounts = [row for adapter in adapters for row in wire_accounts(
                adapter.server_name, auth_providers.kernel_for(adapter).summary(),
            )["accounts"]]
            return {"ok": True, "accounts": accounts}
        except (SignInError, CustodyError, servers.ModelServerError) as error:
            return {"ok": False, "error": str(error)}

    def account_use(self, request):
        try:
            adapter = self.sign_in_adapter(request, require_name=True)
            summary = auth_providers.kernel_for(adapter).use_account(request.get("registration_id"))
            self.credentials_changed(adapter.server_name)
            features.invalidate_cache()
            return {"ok": True, **wire_accounts(adapter.server_name, summary)}
        except (SignInError, CustodyError, servers.ModelServerError) as error:
            return {"ok": False, "error": str(error)}

    def default(self):
        """New sessions' model, as the server has it."""
        if getattr(self, "runtime", None) is not None:
            return self.runtime.model
        return (self.config()["model"] if callable(self.config) else None) or self.suggested_model()

    def writable(self):
        return self.config if hasattr(self.config, "set") else None

    def features_message(self, request):
        model = request.get("model")
        if not isinstance(model, str) or not model.strip():
            return {"ok": False, "error": "model/features needs a model"}
        model = model.strip()
        with_tools = request.get("tools") is True
        effort = request.get("thinking_effort")
        if effort is not None and not features.is_selection(effort):
            return {"ok": False, "error": "thinking_effort needs one native effort value"}
        try:
            name, entry, server_model = connect.model_route({"model": model})
            if (not request.get("cached_only") and
                    (entry.get("reports_reasoning_efforts") or request.get("test")
                     and not servers.model_limits(name, entry, server_model)[1].context_window)):
                servers.read_directory(name, entry, server_model)
            server = servers.ModelServer(name, entry, server_model, refresh=False)
            uses_oauth = bool(server.uses_oauth)
            if uses_oauth:
                servers.subscription_ready(server)
            testing = request.get("test") is True and not request.get("cached_only")
            if testing and server.context_window is None:
                server, server_model = servers.resolve(model)
                uses_oauth = bool(server.uses_oauth)
            api = server.api
            if testing:
                with servers.make_client(
                    model, FEATURE_SECONDS, server=server,
                ) as client:
                    registration_id = (getattr(client, "oauth_registration_id", None)
                                       if uses_oauth else None)
                    if uses_oauth and not registration_id:
                        raise servers.ModelServerError(
                            f"{server.auth_adapter.title} sign-in has no active account registration."
                        )
                    connection = server.connection_key(client)
                    row = features.measure(model, api, client, server_model,
                                           FEATURE_SECONDS, server=server,
                                           tools=with_tools, effort=effort,
                                           connection=connection)
            else:
                registration_id = server.registration_id() if uses_oauth else None
                if uses_oauth and not registration_id:
                    raise servers.ModelServerError(
                        f"{server.auth_adapter.title} sign-in has no active account registration."
                    )
                connection = (server.connection_key_for_registration(registration_id)
                              if uses_oauth else server.connection_key())
                row = None
                if connection is not None:
                    row = features.record(model, api, route=server.feature_route(connection))
        except (servers.ModelServerError, features.FeatureError,
                connect.ConnectError) as error:
            return {"ok": False, "error": str(error)}
        row = row or {"features": {}}
        answer = {"ok": True, "model": model, "api": api.NAME,
                "registration_id": registration_id,
                "uses_oauth": uses_oauth,
                "measured_at": row.get("measured_at"),
                "features": {name: row["features"].get(name)
                             for name in features.FEATURES},
                "thinking_effort": features.effort_capability(
                    model, server, tools=with_tools, connection=connection,
                )}
        if with_tools and (reason := features.tool_error(model, server)):
            answer["tools_error"] = reason
        return answer

    def servers_message(self, request):
        try:
            self.local.refresh()
            # Snapshot before the account read so a just-completed sign-in is still visible.
            pending = {name: login for name, manager in self.login_managers()
                       if (login := manager.pending_login()) is not None}
            listed = connect.rows(pending_logins=pending)
            discovering = self.local.discovering()
            detected = self.local.snapshot()
            incomplete = self.local.incomplete()
            choices = picker.preferences()
            for row in listed:
                if row["name"] in detected and row["setup"] == "local":
                    row.update(setup="connected", models=detected[row["name"]])
                elif row["name"] in incomplete and row["setup"] == "local":
                    row["setup"] = "unverified"
                row["picker"] = picker.before_lookup(row, choices)
                if row.get("auth"):
                    row.update(wire_accounts(row["name"], row))
        except servers.ModelServerError as e:
            return {"ok": False, "error": str(e)}
        model = self.default()
        name = connect.server_of(model)
        reason = connect.not_ready_reason(model)
        return {"ok": True, "servers": listed, "default": model, "default_server": name,
                "discovering": discovering,
                "readiness": self.readiness(listed, model, name, reason),
                "not_ready_reason": reason}

    def readiness(self, listed, model, name, reason):
        """Local evidence only. A directory outage never invalidates a saved route."""
        routes = {row["name"]: row["setup"] for row in listed}
        if model:
            if routes.get(name) == "unverified":
                return "temporarily_unverified"
            if reason:
                return "default_needs_repair"
            with self.directory_lock:
                lookup = self.directories.get(name)
                if (lookup and lookup.reply.done()
                        and monotonic() - lookup.read_at < DIRECTORY_FRESH_SECONDS
                        and lookup.reply.result().get("error")):
                    return "temporarily_unverified"
            return "ready"
        if "connected" in routes.values():
            return "routes_without_default"
        if "unverified" in routes.values():
            return "temporarily_unverified"
        return "no_usable_route"

    def utilities_message(self, request):
        model = request.get("model")
        if model is not None and not isinstance(model, str):
            return {"ok": False, "error": "model/utilities model must be a string"}
        if not model:
            model = self.default()
        active_server = connect.server_of(model) if model else None
        capabilities = {}
        for setting_name, cap in UTILITY_SETTINGS:
            _, _, registry, keyless_apis = UTILITY_CAPABILITIES[cap]
            implemented = bool(registry or keyless_apis)
            try:
                discovered = servers.utility_services(cap)
            except servers.ModelServerError as error:
                return {"ok": False, "error": str(error)}
            chosen, _ = select_utility_service(
                discovered, active_server, SERVICE_AUTO,
            )
            services = [
                {
                    "name": item.name,
                    "title": item.title,
                    "label": item.label,
                    "keyless": item.keyless,
                    "available": True,
                    "model": item.model,
                }
                for item in discovered.values()
            ]
            capabilities[setting_name] = {
                "capability": cap,
                "implemented": implemented,
                "available": bool(services),
                "auto_service": chosen.name if chosen is not None else None,
                "services": services,
            }
        return {
            "ok": True,
            "active_server": active_server,
            "capabilities": capabilities,
        }

    def probe_message(self, request):
        try:
            reply = connect.probe_request(request)
            if name := request.get("name"):
                server = servers.find(name)
                if server and endpoint(server.url) == endpoint(reply["url"]):
                    reply["models"] = picker.for_setup(server, reply["models"])
            return {"ok": True, **reply}
        except (connect.ConnectError, servers.ModelServerError) as e:
            return {"ok": False, "error": str(e)}

    def window_message(self, request):
        try:
            return {"ok": True, **connect.window_request(request)}
        except (connect.ConnectError, servers.ModelServerError) as error:
            return {"ok": False, "error": str(error)}

    def set_window_message(self, request):
        try:
            connect.set_window_request(request)
        except (connect.ConnectError, servers.ModelServerError, OSError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True}

    def set_key_message(self, request):
        if "key" not in request:
            return {"ok": False, "error": "Supply a key or choose to remove it."}
        name, value = request.get("name"), request["key"]
        try:
            with self.directory_lock:
                server = connect.set_key(name, value)
                row = empty_directory(server)
                try:
                    key, stamp = servers.directory_credential(server)
                except servers.ModelServerError as error:
                    self.directories.pop(name, None)
                    if value is not None:
                        row["error"] = str(error)
                    pending = None
                else:
                    if value is None:
                        row = self.after_key_removal(server, key, stamp)
                        pending = None
                    else:
                        pending = self.directory_request(server, key, stamp, cached=False)
        except (connect.ConnectError, servers.ModelServerError) as error:
            return {"ok": False, "error": str(error)}
        except OSError:
            return {"ok": False, "error": "ZERO could not write the saved key."}
        if pending is not None:
            row = self.directory_result(pending)
        elif row["models"]:
            row = resolved_directory(server, row)
        return {"ok": True, "has_saved_key": value is not None,
                "directory": picker.with_preferences(row, picker.preferences())}

    def test_message(self, request):
        try:
            return {"ok": True, "model": connect.test_request(request)}
        except (connect.ConnectError, servers.ModelServerError) as error:
            return connect_failure(error)

    def connect_message(self, request):
        try:
            model = connect.connect(request)
        except (connect.ConnectError, servers.ModelServerError, OSError) as error:
            return connect_failure(error)
        with self.directory_lock:
            self.directories.pop(request["name"], None)
        config = self.writable()
        made_default = False
        if config is not None and (request.get("default") is True
                                   or not config()["model"]):
            problem = config.set("model", model)
            if problem:
                return {"ok": False, "error": f"saved {model}, but not as the "
                        f"default: {problem}"}
            made_default = True
        return {"ok": True, "model": model, "default": made_default}

    def disconnect_message(self, request):
        name = request.get("name")
        config = self.writable()
        try:
            unset = (config is not None and config()["model"] is not None
                     and connect.server_of(config()["model"]) == name)
            with self.directory_lock:
                previous = servers.find(name) if isinstance(name, str) else None
                connect.disconnect(name)
                if previous:
                    discovery.disconnect(previous.url)
                self.directories.pop(name, None)
        except (connect.ConnectError, servers.ModelServerError, OSError) as e:
            return {"ok": False, "error": str(e)}
        if unset:
            config.set("model", None)
        return {"ok": True, "removed": name, "default_unset": unset}

    def set_picker_message(self, request):
        if "models" not in request or "previous" not in request:
            return {"ok": False, "error": "Supply the saved and proposed model lists."}
        problem = picker.save(request.get("server"), request["previous"], request["models"])
        return {"ok": False, "error": problem} if problem else {"ok": True}

    def models_message(self, request):
        name = request.get("server")
        asked = []
        with self.directory_lock:
            try:
                table = servers.table()
            except servers.ModelServerError as error:
                return {"ok": False, "error": str(error)}
            if name is not None and (not isinstance(name, str) or name not in table):
                return {"ok": False, "error": "Choose a configured model server."}
            for server_name in (table if name is None else (name,)):
                server = servers.ModelServer(server_name, table[server_name])
                try:
                    key, stamp = servers.directory_credential(server)
                except servers.ModelServerError as error:
                    self.directories.pop(server_name, None)
                    if name is not None:
                        return {"ok": True, "servers": [
                            {**empty_directory(server), "error": str(error)},
                        ]}
                    continue
                asked.append(self.directory_request(
                    server, key, stamp, cached=request.get("cached") is True,
                ))
        with ThreadPoolExecutor(max_workers=max(1, len(asked))) as pool:
            rows = list(pool.map(self.directory_result, asked))
        choices = picker.preferences()
        return {"ok": True, "servers": [picker.with_preferences(row, choices) for row in rows]}

    def credentials_changed(self, name):
        """Retire discovery results after a model credential change."""
        with self.directory_lock:
            self.directories.pop(name, None)
        servers.invalidate_utilities()

    def directory_request(self, server, key, stamp, *, cached):
        """Reserve one lookup under the lock. Concurrent reads can share it."""
        route = directory_route(server, key, stamp)
        previous = self.directories.get(server.name)
        if previous and previous.route == route:
            fresh = cached and monotonic() - previous.read_at < DIRECTORY_FRESH_SECONDS
            if fresh or not previous.reply.done():
                return server, key, previous, False, cached
        directory = ModelDirectory(route)
        self.directories[server.name] = directory
        return server, key, directory, True, cached

    def directory_result(self, pending):
        server, key, lookup, send, cached = pending
        if send:
            row = server_row(server, key, cached=cached)
            with self.directory_lock:
                lookup.read_at = monotonic()
                stamp = lookup.route[-1]
                if (self.directories.get(server.name) is lookup and stamp and stamp[0] == "custody"):
                    try:
                        if stamp == servers.credential_stamp(server):
                            directory.bind_saved(server.name, server.url, stamp[2], key)
                    except servers.ModelServerError:
                        row = empty_directory(server)
            lookup.reply.set_result(row)
        while True:
            row = lookup.reply.result()
            with self.directory_lock:
                current = self.directories.get(server.name)
                if current is None:
                    return empty_directory(server)
                if current is lookup:
                    try:
                        if server.uses_oauth:
                            active = servers.subscription_ready(server)
                            if sha256(active.encode()).digest() != lookup.route[2]:
                                return empty_directory(server)
                        elif lookup.route[-1] != servers.credential_stamp(server):
                            return empty_directory(server)
                    except servers.ModelServerError:
                        return empty_directory(server)
                    break
            # A newer reservation owns publication and supplies its own result.
            lookup = current
        return resolved_directory(server, row)

    def after_key_removal(self, server, key, stamp):
        """Keep a directory already read through a still-effective credential."""
        previous = self.directories.get(server.name)
        if previous and previous.route == directory_route(server, key, stamp):
            return (previous.reply.result() if previous.reply.done()
                    else empty_directory(server))
        self.directories.pop(server.name, None)
        return empty_directory(server)


def connect_failure(error):
    reply = {"ok": False, "error": str(error)}
    if report := getattr(error, "model_failure", None):
        reply["model_failure"] = report
    return reply


def wire_accounts(name, summary):
    """Project custody accounts into the current protocol's account fields."""
    fields = ("registration_id", "account_label", "active", "signed_in", "scopes_ok", "inference_ready",
              "disconnect_pending", "revocation_status", "revocation_error", "agent_name_hint",
              "client_id_prefix", "storage_backend")

    def account_row(row):
        return {"server": name, **{field: row[field] for field in fields}}

    account = summary["account"]
    return {"account": account_row(account) if account is not None else None,
            "accounts": [account_row(row) for row in summary["accounts"]]}


def directory_route(server, key, stamp):
    return server.url, server.api.NAME, sha256(key.encode()).digest(), stamp


def empty_directory(server):
    return {"server": server.name, "title": server.title, "models": []}


def server_row(server, key, *, cached=False):
    """One server's row: its models by ZERO's names, or why there are none."""
    row = empty_directory(server)
    try:
        if server.uses_oauth:
            found = servers.subscription_directory(server, registration_id=key, cached=cached, reply_only=False)
        else:
            found = connect.listing(server.url, key, server=server.name, api=server.api,
                                    cached=cached, reply_only=False)
    except Exception as error:
        if connect.is_not_found(error):
            row["error"] = (
                "This server has no model directory at its configured API URL. "
                + connect.error_text(error, server.url)
            )
        else:
            row["error"] = (str(error) if isinstance(error, (
                connect.ConnectError, servers.ModelServerError,
            ))
                            else connect.error_text(error, server.url))
        if not directory.can_browse_offline(server.url):
            return row
        connection = (server.connection_key_for_registration(key) if server.uses_oauth else
                      directory.connection_key(server.url, server.name, key))
        found = list(directory.inventory(connection).values())
        if not found:
            return row
    row["models"] = list(dict.fromkeys(connect.full_name(server.name, model["id"]) for model in found))
    row["picker"] = picker.describe(server, found)
    return row


def resolved_directory(server, row):
    """Join available limits to the endpoint's roster without any catalog waits."""
    if not row["models"]:
        return row
    try:
        entry = servers.table().get(server.name)
    except servers.ModelServerError:
        return row
    if entry is None or endpoint(entry["url"]) != endpoint(server.url):
        return row
    prefix = connect.full_name(server.name, "")
    found = {}
    for model in row["models"]:
        _, limits = servers.model_limits(
            server.name, entry, model.removeprefix(prefix), refresh=False,
        )
        if fields := limits.as_dict():
            found[model] = fields
    return {**row, "model_limits": found} if found else row

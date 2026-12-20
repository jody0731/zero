"""The MCP servers' service in ZERO's server (server/services.py): the door
made and started with the server (loading listed servers and cached schemas
lazily into IDLE state) and closed at its stop; the door and add helper in each
session the server builds; and the `mcp/*` messages (list, get, add, remove,
OAuth login/logout, and secret set). A server listed by `add` is saved first,
then probed once to cache its tools, resources, prompts, and instructions and
closed cleanly to idle, and its reply says how its probe went: one that fails
stays listed, to be fixed and tried at its next use. The evals' server has no
list (`listed_file` None): no door, no tools.
"""

import threading
from contextlib import contextmanager, nullcontext

from custody import CustodyError, LoginManager, SignInError
from server.services import Refused, Service
from components.mcp_servers import auth as mcp_auth, listed
from components.mcp_servers.connections import (
    CHANGED_TOOL, McpServers, add_entry_signature, _server_target_signature,
)

NO_LIST = "this server reads no MCP servers' list (an eval's server)"


class McpServersService(Service):
    name = "mcp_servers"
    volatile_replies = ("mcp/login_start", "mcp/login_complete", "mcp/secret/set")

    def __init__(self, listed_file, limits):
        """`listed_file()`: the user's list (paths.mcp_servers_file), None for
        none; `limits`: the settings as they stand."""
        self.listed_file = listed_file
        self.door = None if listed_file is None else McpServers(
            listed_file, limits)
        self._name_locks_guard = threading.Lock()
        self._name_locks = {}
        self.logins = {}
        self.login_lock = threading.Lock()
        self._stopped = False
        self._notified_logins = set()

    def attach(self, runtime):
        super().attach(runtime)
        if self.door is not None:
            self.door.control_paths = runtime.paths.control
            self.door.custody_dir = lambda: runtime.paths.custody

    def _custody_dir(self):
        door = self.the_door()
        return door._custody_path()

    @contextmanager
    def _mutating(self, name):
        """Serialize add/remove/secret mutations for one server name across
        TOML, registry, and cache without holding door.lock."""
        with self._name_locks_guard:
            lock, count = self._name_locks.get(name, (None, 0))
            if lock is None:
                lock = threading.Lock()
            self._name_locks[name] = (lock, count + 1)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._name_locks_guard:
                held, count = self._name_locks[name]
                if count <= 1:
                    del self._name_locks[name]
                else:
                    self._name_locks[name] = (held, count - 1)

    def _login_managers(self):
        with self.login_lock:
            return tuple(self.logins.items())

    def _cancel_login(self, name, fence=None):
        with self.login_lock:
            manager = self.logins.pop(name, None)
        if manager is not None:
            return manager.cancel_all(fence)
        return set()

    def begin(self):
        if self.door is not None:
            self.door.start()

    def shutdown(self):
        with self.login_lock:
            self._stopped = True
            managers = tuple(self.logins.values())
            self.logins.clear()
        for manager in managers:
            manager.cancel_all()
        if self.door is not None:
            self.door.stop()

    def busy_with(self):
        return {
            "mcp_sign_in": [
                ident
                for _, manager in self._login_managers()
                for ident in manager.pending_ids()
            ],
        }

    def credentials_changed(self, target, *, probe=False, network="on", locked=False):
        if self.door is None:
            return
        guard = nullcontext() if locked else self._mutating(target)
        with guard:
            self.door.credentials_changed(target)
            if not probe:
                return
            entry = listed.read(self.listed_file()).named(target)
            if entry is None:
                return
            details = self.door.details(target)
            if details is not None and details.get("cached"):
                return
            if not entry.sandboxed and network != "on":
                return
            if not mcp_auth.entry_credentials_ready(self._custody_dir(), entry):
                return
            self.door.probe_server(entry)

    def _notify_login_completed(self, name, login_id):
        with self.login_lock:
            if self._stopped or login_id in self._notified_logins:
                return
            self._notified_logins.add(login_id)
        self.credentials_changed(name, probe=True)

    def session_built(self, sid, session):
        """The door and add helper, through which the session's tools reach MCP servers."""
        if self.door is not None and not session.tool_context.get("offline_tools"):
            session.tool_context["mcp_servers"] = self.door
            session.tool_context.setdefault("session_id", sid)
            session.tool_context["mcp_add"] = self.add_from_tool
            session.tool_context["mcp_remove"] = self.remove_message

    def messages(self):
        return {
            "mcp/list": self.list_message,
            "mcp/get": self.get_message,
            "mcp/add": self.add_message,
            "mcp/remove": self.remove_message,
            "mcp/login_start": self.login_start_message,
            "mcp/login_status": self.login_status_message,
            "mcp/login_cancel": self.login_cancel_message,
            "mcp/login_complete": self.login_complete_message,
            "mcp/logout": self.logout_message,
            "mcp/secret/set": self.secret_set_message,
        }

    def the_door(self):
        if self.door is None:
            raise Refused(NO_LIST)
        return self.door

    def status_rows(self, view):
        if self.door is None:
            return
        for entry, active, cached, failed in self.door.statuses():
            if view.verify and mcp_auth.command_problem(entry):
                failed, detail = True, "Command missing"
            elif failed:
                detail = "Check server settings"
            elif active:
                detail = "Local command" if entry.command else "Remote server"
            else:
                detail = "Saved tool schemas" if cached else "Awaiting first use"
            view.add("mcp-" + entry.name, entry.name, "MCP · " + detail, "mcp", entry.name,
                     group="appended", live=active or cached, failed=failed)

    def list_message(self, request):
        door = self.the_door()
        # What the file says now, beside what runs
        found = listed.read(self.listed_file())
        notes = [note for entry in found.entries if (note := mcp_auth.command_problem(entry))]
        return {"ok": True, "servers": door.rows(), "notes": [*found.notes, *notes]}

    def get_message(self, request):
        name = request.get("name")
        if not isinstance(name, str):
            raise Refused("mcp/get needs a name string")
        found = self.the_door().details(name)
        if found is None:
            raise Refused(f"no MCP server named {name} is listed")
        return {"ok": True, "server": found}

    def _build_add_entry(self, request):
        try:
            return listed.resolve_add_request(request)
        except ValueError as error:
            raise Refused(str(error)) from None

    def add_from_tool(self, payload, *, network="on", expected_signature=None):
        """Add and probe an MCP server on behalf of an approved session tool call."""
        door = self.the_door()
        name = payload.get("name")
        if not listed.valid_name(name):
            raise Refused(f"an MCP server's name is {listed.NAME_RULE}")
        if expected_signature == "unapproved_non_interactive":
            raise Refused(CHANGED_TOOL)
        with self._mutating(name):
            try:
                entry, notes = self._build_add_entry(payload)
            except Refused:
                if expected_signature is not None and expected_signature != "missing":
                    raise Refused(CHANGED_TOOL) from None
                raise
            if not entry.sandboxed and network != "on":
                raise Refused(
                    "Adding an unconfined or remote MCP server requires network on."
                )
            if (expected_signature is not None
                    and add_entry_signature(entry) != expected_signature):
                raise Refused(CHANGED_TOOL)
            try:
                listed.add(entry, self.listed_file())
            except ValueError as error:
                raise Refused(str(error)) from None
            door.probe_server(entry)
            return {"server": door.details(entry.name), "notes": notes}

    def add_message(self, request):
        door = self.the_door()
        entry, notes = self._build_add_entry(request)
        with self._mutating(entry.name):
            try:
                listed.add(entry, self.listed_file())
            except ValueError as error:
                raise Refused(str(error)) from None
            door.probe_server(entry)
            return {"ok": True, "server": door.details(entry.name), "notes": notes}

    def remove_message(self, request, *, expected_signature=None):
        name = request.get("name")
        if not isinstance(name, str):
            raise Refused("mcp/remove needs a name string")
        door = self.the_door()
        with self._mutating(name):
            if expected_signature is not None:
                selected = listed.read(self.listed_file()).named(name)
                if selected is None or _server_target_signature(selected) != expected_signature:
                    raise Refused(CHANGED_TOOL)
            self._cancel_login(name)
            try:
                listed.remove(name, self.listed_file())
            except LookupError as error:
                raise Refused(str(error)) from None
            door.stop_server(name, clear_cache=True)
            return {"ok": True, "removed": name}

    def _oauth_entry(self, name):
        if not isinstance(name, str) or not name:
            raise Refused("Choose an MCP server configured for OAuth.")
        entry = listed.read(self.listed_file()).named(name)
        if entry is None or entry.auth != "oauth":
            raise Refused(f"MCP server {name} is not configured for OAuth.")
        return entry

    def _get_or_make_manager(self, entry, *, allow_dcr=False, allow_fallback=False,
                             device_name=None):
        with self.login_lock:
            if self._stopped:
                raise Refused("Server is shutting down.")
            existing = self.logins.get(entry.name)
            if (existing is not None
                    and existing.kernel.provider.resource == entry.url
                    and existing.pending_ids()):
                return existing
        kernel = mcp_auth.oauth_kernel(
            self._custody_dir(), entry, allow_dcr=allow_dcr,
            allow_fallback=allow_fallback, device_name=device_name,
        )
        with self.login_lock:
            if self._stopped:
                raise Refused("Server is shutting down.")
            existing = self.logins.get(entry.name)
            if (existing is not None
                    and existing.kernel.provider.resource == entry.url
                    and existing.kernel.provider.issuer == kernel.provider.issuer
                    and existing.kernel.provider.client_id == kernel.provider.client_id):
                return existing
            if existing is not None:
                existing.cancel_all()
            manager = self.logins[entry.name] = LoginManager(kernel)
            return manager

    def login_start_message(self, request):
        self.the_door()
        name = request.get("name")
        if not isinstance(name, str) or not name:
            raise Refused("Choose an MCP server configured for OAuth.")
        registration_id = request.get("registration_id")
        new_account = request.get("new_account", False)
        replace = request.get("replace", False)
        device_name = request.get("device_name")
        if ((registration_id is not None and not isinstance(registration_id, str))
                or not isinstance(new_account, bool)):
            raise Refused("Choose a saved sign-in account or add a new one.")
        if not isinstance(replace, bool):
            raise Refused("replace must be a boolean.")
        if device_name is not None and not isinstance(device_name, str):
            raise Refused("device_name must be text.")
        with self._mutating(name):
            entry = self._oauth_entry(name)
            try:
                manager = self._get_or_make_manager(
                    entry, allow_dcr=True, device_name=device_name,
                )
                started = manager.start(
                    registration_id, new_account=new_account, replace=replace,
                    message_id=request.get("id"), device_name=device_name,
                )
                with self.login_lock:
                    if self._stopped:
                        manager.cancel_all()
                        raise Refused("Server is shutting down.")
                return {"ok": True, **started}
            except (mcp_auth.McpAuthError, SignInError, CustodyError) as error:
                raise Refused(str(error)) from None

    def _find_login(self, request):
        name = request.get("name")
        login_id = request.get("login_id")
        if not isinstance(name, str) or not name:
            raise Refused("Supply the MCP server name.")
        if not isinstance(login_id, str) or not login_id:
            raise Refused("Supply the sign-in ID.")
        with self.login_lock:
            manager = self.logins.get(name)
        if manager is None:
            raise Refused("This sign-in is no longer available. Start a new one.")
        return name, manager, login_id

    def login_status_message(self, request):
        self.the_door()
        name, manager, login_id = self._find_login(request)
        try:
            attempt = manager.find(login_id)
            reply = attempt.status_reply()
            if reply["status"] == "completed":
                self._notify_login_completed(name, login_id)
            return {"ok": True, **reply, **manager.kernel.summary()}
        except (SignInError, CustodyError) as error:
            raise Refused(str(error)) from None

    def login_cancel_message(self, request):
        self.the_door()
        _, manager, login_id = self._find_login(request)
        try:
            attempt = manager.find(login_id)
            attempt.cancel()
            return {"ok": True, **attempt.status_reply(), **manager.kernel.summary()}
        except (SignInError, CustodyError) as error:
            raise Refused(str(error)) from None

    def login_complete_message(self, request):
        self.the_door()
        name, manager, login_id = self._find_login(request)
        try:
            reply = manager.complete_callback_url(
                login_id, request.get("callback_url"), message_id=request.get("id"),
            )
            if reply["status"] == "completed":
                self._notify_login_completed(name, login_id)
            return {"ok": True, **reply, **manager.kernel.summary()}
        except (SignInError, CustodyError) as error:
            raise Refused(str(error)) from None

    def logout_message(self, request):
        self.the_door()
        name = request.get("name")
        if not isinstance(name, str) or not name:
            raise Refused("Choose an MCP server configured for OAuth.")
        registration_id = request.get("registration_id")
        force_local = request.get("force_local", False)
        if registration_id is not None and not isinstance(registration_id, str):
            raise Refused("registration_id must be a string.")
        if not isinstance(force_local, bool):
            raise Refused("force_local must be a boolean.")
        with self._mutating(name):
            entry = self._oauth_entry(name)
            try:
                custody_dir = self._custody_dir()
                on_fenced = (
                    (lambda fence: self._cancel_login(entry.name, fence))
                    if registration_id is None
                    else None
                )
                try:
                    revocation = mcp_auth.logout_oauth_resource(
                        custody_dir, entry,
                        registration_id=registration_id,
                        force_local=force_local,
                        on_fenced=on_fenced,
                    )
                finally:
                    self.credentials_changed(entry.name, locked=True)
                summary = mcp_auth.oauth_resource_summary(custody_dir, entry)
                return {"ok": True, "revocation": revocation, **summary}
            except (mcp_auth.McpAuthError, SignInError, CustodyError) as error:
                raise Refused(str(error)) from None

    def secret_set_message(self, request):
        self.the_door()
        name = request.get("name")
        var = request.get("var")
        value = request.get("value")
        if not isinstance(name, str) or not name:
            raise Refused("mcp/secret/set needs a name string")
        if not isinstance(var, str) or not var:
            raise Refused("mcp/secret/set needs a variable name")
        if not isinstance(value, str):
            raise Refused("mcp/secret/set needs a secret string value")
        with self._mutating(name):
            entry = listed.read(self.listed_file()).named(name)
            if entry is None:
                raise Refused(f"no MCP server named {name} is listed")
            try:
                saved = mcp_auth.save_secret_var(self._custody_dir(), entry, var, value)
            except (mcp_auth.McpAuthError, CustodyError) as error:
                raise Refused(str(error)) from None
            self.credentials_changed(name, probe=True, locked=True)
            return {"ok": True, "name": name, "var": var, **saved}

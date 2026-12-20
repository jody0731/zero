"""Unified CustodyStore Accounts screen in zero tui (Model + MCP accounts and secrets)."""

from dataclasses import dataclass

from textual.binding import Binding
from textual.widgets import Static

from apps.tui.dialogs import ChoiceView, PromptView
from apps.tui.panels import Picker
from apps.tui.widgets import ERRORS, Plain
from client import render

MODEL_KEY_STATE = {
    "there": "Key saved",
    "missing": "Key missing",
    "environment": "Key from environment",
    "none needed": "No key required",
}


TERMINAL_LOGIN_STATUSES = frozenset(("completed", "failed", "cancelled", "expired"))


def login_result_message(label, reply):
    """Format an honest sign-in outcome from the server reply's `status` field."""
    if not isinstance(reply, dict):
        return f"{label}: sign-in updated."
    status = reply.get("status")
    if status == "completed":
        return f"Signed in to {label}."
    detail = reply.get("login_error") or reply.get("error")
    if detail:
        return f"{label} sign-in {status or 'failed'}: {detail}"
    return f"{label} sign-in {status or 'failed'}."


def logout_result_message(label, reply):
    """Format an honest disconnect/revocation outcome from the server reply."""
    if isinstance(reply, dict):
        revocation = reply.get("revocation")
        if revocation in ("revoked", "pending_remote_confirmation", "local_only_forced"):
            return render.disconnect_text(revocation)
    return f"Signed out of {label}."


@dataclass(frozen=True)
class AccountRow:
    """One selectable row in the unified Accounts screen."""

    owner: str
    name: str
    title: str
    auth_kind: str
    status: str
    data: dict


def account_display(account):
    hint = account.get("agent_name_hint")
    label = account.get("account_label") or account.get("registration_id") or "account"
    return f"{label} · {hint}" if hint else label


def model_status(server):
    return " · ".join(filter(None, model_status_lines(server)))


def model_status_lines(server, *, compact=False):
    """A pending disconnect can belong to a different account from the active one."""
    if server.get("location") == "local" and not server.get("user_added"):
        return ("Detected" if server.get("setup") == "connected" else "Automatic"), ""
    if server.get("location") in ("ssh", "lan") and server.get("setup") == "connected":
        return server["location"].upper(), ""
    if not server.get("auth"):
        return MODEL_KEY_STATE[server["key_state"]], ""
    account = server.get("account") or {}
    disconnecting = any(item.get("disconnect_pending") for item in server.get("accounts") or ())
    if server.get("pending_login"):
        status = "Sign-in pending"
    elif not account.get("signed_in"):
        status = "Signed out"
    else:
        status = account_display(account)
        if disconnecting:
            if compact and account.get("agent_name_hint"):
                status = account["agent_name_hint"]
            status = "Active · " + status
    return ("Disconnect pending", status) if disconnecting else (status, "")


class AccountsView(Picker):
    """Unified Model + MCP CustodyStore accounts and write-only secret manager."""

    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("enter", "manage", show=False, priority=True),
        Binding("r", "refresh", show=False, priority=True),
    ]

    def __init__(self, zero, *, focus_mcp=None):
        super().__init__()
        self.zero = zero
        self.focus_mcp = focus_mcp
        self.selected = 0
        self.fetching = True
        self.status_line = ""
        self.error_line = ""
        self.model_servers = []
        self.mcp_servers = []
        self.credentials = []
        self.rows = []
        self.lines = []
        # Persist pending MCP OAuth attempts on the App across Escape/reopen.
        if not hasattr(zero, "mcp_pending_logins") or not isinstance(zero.mcp_pending_logins, dict):
            zero.mcp_pending_logins = {}
        self.mcp_pending_logins = zero.mcp_pending_logins
        self.last_notice = ""

    def compose(self):
        yield Plain("Connections · Accounts & MCP", classes="view-title")
        yield Plain(id="accounts-store-status")
        yield self.body()
        yield Plain(
            "↑↓ choose · Enter manage · r refresh · Esc back",
            classes="view-keys",
        )

    def on_mount(self):
        self.fetch()
        self.draw()

    def fetch(self):
        """Load CustodyStore status, credential metadata, model servers, and MCP servers off-thread."""
        self.fetching = True

        def work():
            found = {
                "status": "",
                "credentials": [],
                "models": [],
                "mcps": [],
                "errors": [],
            }
            conn = self.zero.connection
            if hasattr(conn, "credentials_status"):
                try:
                    reply = conn.credentials_status()
                    found["status"] = reply.get("status", "") if isinstance(reply, dict) else ""
                except ERRORS as error:
                    found["errors"].append(str(error))
            if hasattr(conn, "credentials_list"):
                try:
                    reply = conn.credentials_list(limit=50)
                    found["credentials"] = list(reply.get("entries") or ()) if isinstance(reply, dict) else []
                except ERRORS as error:
                    found["errors"].append(str(error))
            if hasattr(conn, "servers"):
                try:
                    reply = conn.servers()
                    found["models"] = list(reply) if isinstance(reply, list) else list(reply.get("servers") or ())
                except ERRORS as error:
                    found["errors"].append(str(error))
            if hasattr(conn, "mcp_servers"):
                try:
                    reply = conn.mcp_servers()
                    if isinstance(reply, tuple) and len(reply) == 2:
                        found["mcps"] = list(reply[0] or ())
                        found["errors"].extend(reply[1])
                    elif isinstance(reply, dict):
                        found["mcps"] = list(reply.get("servers") or ())
                        found["errors"].extend(reply.get("notes") or ())
                    else:
                        found["mcps"] = list(reply or ())
                except ERRORS as error:
                    found["errors"].append(str(error))
            return found

        self.request(work, then=self._fetched)

    def _fetched(self, found):
        self.fetching = False
        self.status_line = found.get("status", "")
        self.credentials = list(found.get("credentials") or ())
        self.model_servers = list(found.get("models") or ())
        self.mcp_servers = list(found.get("mcps") or ())
        self.error_line = " · ".join(found.get("errors") or ())
        self._rebuild_rows()
        if self.focus_mcp:
            target, self.focus_mcp = self.focus_mcp, None
            for index, row in enumerate(self.rows):
                if row.owner == "mcp" and row.name == target:
                    self.selected = index
                    break
            else:
                self.notify(f"{target} is no longer listed.")
        if self.query("#rows"):
            self.draw()

    def _mcp_creds_for(self, name):
        return [
            entry for entry in self.credentials
            if entry.get("owner") == "mcp" and entry.get("target") == name
        ]

    def _rebuild_rows(self):
        rows = []
        for server in self.model_servers:
            if server.get("auth"):
                auth_kind = "OAuth"
            else:
                auth_kind = "API key" if server["needs_key"] else "Optional key"
            rows.append(AccountRow(
                owner="model",
                name=server["name"],
                title=server.get("title") or server["name"],
                auth_kind=auth_kind,
                status=model_status(server),
                data=server,
            ))
        for server in self.mcp_servers:
            name = server["name"]
            auth_kind = "OAuth" if server.get("auth") == "oauth" else "Secret / env"
            saved = self._mcp_creds_for(name)
            if name in self.mcp_pending_logins:
                status = "Sign-in pending"
            elif saved:
                labels = []
                for entry in saved:
                    if entry.get("kind") == "oauth":
                        labels.append(entry.get("account_label") or "OAuth account")
                    else:
                        parts = entry.get("parts") or ()
                        labels.append(f"Saved ({', '.join(parts)})" if parts else "Saved")
                status = " · ".join(labels)
            else:
                status = server.get("state") or "None saved"
            rows.append(AccountRow(
                owner="mcp",
                name=name,
                title=name,
                auth_kind=auth_kind,
                status=status,
                data=server,
            ))
        self.rows = rows
        if self.rows:
            self.selected = max(0, min(self.selected, len(self.rows) - 1))
        else:
            self.selected = 0

    def draw(self):
        status_text = self.status_line or ("Loading accounts…" if self.fetching else "Credential store")
        if self.error_line:
            status_text = f"{status_text} · {self.error_line}"
        self.query_one("#accounts-store-status", Static).update(status_text)

        menu = self.menu()
        section = None
        if not self.rows:
            menu.note("Loading…" if self.fetching else "No model or MCP accounts configured.")
        for row in self.rows:
            heading = "Model accounts" if row.owner == "model" else "MCP accounts & secrets"
            if heading != section:
                section = heading
                menu.heading(heading)
            width = min(38, max(menu.width // 2, menu.width - 29))
            menu.item(row.title, row.status, width=width, kind=row.auth_kind)
        if self.credentials:
            menu.heading("Saved credentials (non-secret metadata)")
            for entry in self.credentials:
                owner = entry.get("owner", "")
                target = entry.get("target", "")
                kind = entry.get("kind", "")
                detail = entry.get("account_label") or ", ".join(entry.get("parts") or ())
                menu.note(f"{target}  ·  {owner}  ·  {kind}  {detail}")

        current = self.rows[self.selected] if self.rows else None
        self.present(menu, self.preview(), category="Access",
                     title=current.title if current else "", value=current.auth_kind if current else "")

    def preview(self):
        if not self.rows:
            return "Choose an account to manage its sign-in or credentials."
        row = self.rows[self.selected]
        if row.owner == "model":
            action = "sign-in" if row.data.get("auth") else "the API key"
            return f"Model · {row.title} ({row.auth_kind}) · {row.status}\nEnter manages {action}."
        return (
            f"MCP · {row.name} ({row.auth_kind}) · {row.status}\n"
            "Enter sets write-only ${VAR} secrets or manages OAuth sign-in."
        )

    def action_move(self, step):
        if self.rows:
            self.selected = (self.selected + step) % len(self.rows)
            self.draw()

    def action_refresh(self):
        self.fetch()
        self.draw()

    def action_manage(self):
        if self.fetching or not self.rows:
            return
        row = self.rows[self.selected]
        if row.owner == "model":
            self._manage_model(row)
        else:
            self._manage_mcp(row)

    def _manage_model(self, row):
        server = row.data
        name = server["name"]
        if server.get("auth"):
            choices = []
            values = []
            pending = server.get("pending_login")
            if pending:
                choices.append("Finish sign-in (paste callback URL)")
                values.append(("oauth_complete", pending["login_id"]))
                choices.append("Cancel pending sign-in")
                values.append(("oauth_cancel", pending["login_id"]))
            else:
                choices.append("Sign in / Add account")
                values.append(("oauth_start", None))
            for saved in server.get("accounts") or ():
                reg_id = saved["registration_id"]
                label = account_display(saved)
                if saved.get("signed_in") and not saved.get("active"):
                    choices.append(f"Use account: {label}")
                    values.append(("oauth_use", reg_id))
                if saved.get("signed_in") or saved.get("disconnect_pending"):
                    choices.append(f"Sign out: {label}")
                    values.append(("oauth_logout", reg_id))
            self.app.push_screen(
                ChoiceView(f"Model account · {row.title}", choices, values=values),
                lambda picked: picked is not None and self._run_model_oauth(name, picked),
            )
            return

        saved = bool(server.get("has_saved_key") or server.get("key_state") == "there")
        choices = ["Replace API key" if saved else "Set API key"]
        values = ["set_key"]
        if saved:
            choices.append("Remove saved key")
            values.append("remove_key")
        self.app.push_screen(
            ChoiceView(f"Model API key · {row.title}", choices, values=values),
            lambda picked: picked is not None and self._run_model_key(row, picked),
        )

    def _run_model_key(self, row, action):
        name = row.name
        if action == "remove_key":
            self.request(
                lambda: self.zero.connection.set_model_server_key(name, None),
                then=lambda _: (
                    self.notify(f"Removed saved key for {row.title}."),
                    self.fetch(),
                ),
            )
            return
        self.app.push_screen(
            PromptView(
                f"API key for {row.title} (write-only, masked):",
                secret=True,
                submit="Save key",
            ),
            lambda value: value and self.request(
                lambda: self.zero.connection.set_model_server_key(name, value),
                then=lambda _: (
                    self.notify(f"Saved key for {row.title}."),
                    self.fetch(),
                ),
            ),
        )

    def _emit_notice(self, message, severity="information"):
        self.last_notice = message
        self.notify(message, severity=severity)

    def _run_model_oauth(self, name, picked):
        action, arg = picked
        conn = self.zero.connection
        if action == "oauth_start":
            self.request(
                lambda: conn.login_start(name),
                then=lambda reply: (
                    self._emit_notice(
                        reply.get("auth_url") or reply.get("verification_uri") or "Sign-in started.",
                    ),
                    self.fetch(),
                ),
            )
        elif action == "oauth_complete":
            self.app.push_screen(
                PromptView("Paste OAuth callback URL:", secret=True, submit="Finish sign-in"),
                lambda cb: cb and self.request(
                    lambda: conn.login_complete(name, arg, cb.strip()),
                    then=lambda reply: (
                        self._emit_notice(
                            login_result_message(name, reply),
                            severity="information" if isinstance(reply, dict) and reply.get("status") == "completed" else "warning",
                        ),
                        self.fetch(),
                    ),
                ),
            )
        elif action == "oauth_cancel":
            self.request(
                lambda: conn.login_cancel(arg, name=name),
                then=lambda reply: (
                    self._emit_notice(login_result_message(name, reply)),
                    self.fetch(),
                ),
            )
        elif action == "oauth_use":
            self.request(
                lambda: conn.account_use(name, arg),
                then=lambda _: (self._emit_notice("Switched active account."), self.fetch()),
            )
        elif action == "oauth_logout":
            self.request(
                lambda: conn.logout(name, registration_id=arg),
                then=lambda reply: (
                    self._emit_notice(logout_result_message(name, reply)),
                    self.fetch(),
                ),
            )

    def _manage_mcp(self, row):
        server = row.data
        name = server["name"]
        choices = ["Set ${VAR} secret"]
        values = ["set_secret"]
        if server.get("auth") == "oauth":
            pending = self.mcp_pending_logins.get(name)
            if pending and pending.get("login_id"):
                choices.extend([
                    "Check sign-in status",
                    "Finish sign-in (paste callback URL)",
                    "Cancel pending sign-in",
                ])
                values.extend([
                    "mcp_login_status",
                    "mcp_login_complete",
                    "mcp_login_cancel",
                ])
            else:
                choices.append("Sign in (OAuth)")
                values.append("mcp_login_start")
            choices.append("Sign out (OAuth)")
            values.append("mcp_logout")
        self.app.push_screen(
            ChoiceView(f"MCP account · {name}", choices, values=values),
            lambda picked: picked is not None and self._run_mcp_action(row, picked),
        )

    def _record_mcp_login_state(self, name, reply):
        if not isinstance(reply, dict):
            return
        status = reply.get("status")
        if status in TERMINAL_LOGIN_STATUSES:
            self.mcp_pending_logins.pop(name, None)
        elif reply.get("login_id"):
            existing = self.mcp_pending_logins.get(name) or {}
            self.mcp_pending_logins[name] = {**existing, **reply}

    def _run_mcp_action(self, row, action):
        server = row.data
        name = server["name"]
        conn = self.zero.connection
        if action == "set_secret":
            suggested = [
                *(server.get("env") or ()),
                *(server.get("headers") or ()),
            ]
            default_var = suggested[0] if len(suggested) == 1 else ""

            def ask_secret(var_name):
                var_clean = (var_name or "").strip()
                if not var_clean:
                    return
                self.app.push_screen(
                    PromptView(
                        f"Secret value for {name} · ${{{var_clean}}} (write-only, masked):",
                        secret=True,
                        submit="Save secret",
                    ),
                    lambda secret_val: secret_val is not None and self.request(
                        lambda: conn.mcp_secret_set(name, var_clean, secret_val),
                        then=lambda _: (
                            self._emit_notice(f"Saved secret {var_clean} for {name}."),
                            self.fetch(),
                        ),
                    ),
                )

            self.app.push_screen(
                PromptView(
                    f"Environment/header variable name for MCP server {name}:",
                    text=default_var,
                    submit="Next",
                ),
                ask_secret,
            )
        elif action == "mcp_login_start":
            def started(reply):
                self._record_mcp_login_state(name, reply)
                msg = (
                    (reply.get("auth_url") or reply.get("verification_uri"))
                    if isinstance(reply, dict) else None
                )
                self._emit_notice(msg or f"Started sign-in for {name}.")
                self.fetch()

            self.request(lambda: conn.mcp_login_start(name), then=started)
        elif action == "mcp_login_status":
            pending = self.mcp_pending_logins.get(name)
            if not pending or not pending.get("login_id"):
                return
            expected_id = pending["login_id"]

            def checked(reply):
                current = self.mcp_pending_logins.get(name)
                if not current or current.get("login_id") != expected_id:
                    return
                self._record_mcp_login_state(name, reply)
                ok = isinstance(reply, dict) and reply.get("status") == "completed"
                self._emit_notice(
                    login_result_message(name, reply),
                    severity="information" if ok else "warning",
                )
                self.fetch()

            self.request(
                lambda: conn.mcp_login_status(name, expected_id),
                then=checked,
            )
        elif action == "mcp_login_complete":
            pending = self.mcp_pending_logins.get(name)
            if not pending or not pending.get("login_id"):
                return
            expected_id = pending["login_id"]

            def completed(reply):
                current = self.mcp_pending_logins.get(name)
                if not current or current.get("login_id") != expected_id:
                    return
                self._record_mcp_login_state(name, reply)
                ok = isinstance(reply, dict) and reply.get("status") == "completed"
                self._emit_notice(
                    login_result_message(name, reply),
                    severity="information" if ok else "warning",
                )
                self.fetch()

            self.app.push_screen(
                PromptView(
                    f"Paste OAuth callback URL for {name}:",
                    secret=True,
                    submit="Finish sign-in",
                ),
                lambda cb: cb and self.request(
                    lambda: conn.mcp_login_complete(name, expected_id, cb.strip()),
                    then=completed,
                ),
            )
        elif action == "mcp_login_cancel":
            pending = self.mcp_pending_logins.get(name)
            if not pending or not pending.get("login_id"):
                return
            expected_id = pending["login_id"]

            def cancelled(reply):
                current = self.mcp_pending_logins.get(name)
                if not current or current.get("login_id") != expected_id:
                    return
                self.mcp_pending_logins.pop(name, None)
                self._emit_notice(login_result_message(name, reply))
                self.fetch()

            self.request(
                lambda: conn.mcp_login_cancel(name, expected_id),
                then=cancelled,
            )
        elif action == "mcp_logout":
            def logged_out(reply):
                self.mcp_pending_logins.pop(name, None)
                self._emit_notice(logout_result_message(name, reply))
                self.fetch()

            self.request(lambda: conn.mcp_logout(name), then=logged_out)

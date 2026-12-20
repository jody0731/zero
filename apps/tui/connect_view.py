"""Welcome and Connections share the same server-side probe and test call."""

import re
from urllib.parse import urlparse

from rich.cells import cell_len
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Button, Static

from apps.tui.accounts_view import AccountsView, account_display, model_status_lines
from apps.tui.dialogs import ChoiceView, PromptView, TextView
from apps.tui.model_view import ModelsView
from apps.tui.panels import Panel, Picker
from apps.tui.widgets import ERRORS, Plain
from client import render

# The last row: a server the catalog doesn't know
OWN = "Remote server · SSH or LAN…"
# The model list's last choice
OTHER = "another model…"
CONNECT = "Connect a model…"
ADD_KEY = "Add API key"
REPLACE_KEY = "Replace saved key"
REMOVE_KEY = "Remove saved key"
MANAGE_MODELS = "Manage models"
TEST_MODEL = "Test model"
CONTEXT_WINDOW = "Context window"
CHECK_FEATURES = "Check features"
SIGN_OUT = "Sign out"
START_OVER = "Start over"
CANCEL_SIGN_IN = "Cancel sign-in"
URL_LABEL = "SSH host or API URL · ssh://alias or http://host.lan:8080"
SETUP = {
    "connected": "Your connections",
    "api_key": "Paste an API key",
    "sign_in": "Sign in",
    "local": "Automatic when running",
    "custom": "Other servers",
    "unverified": "Check connection",
}


def name_from(url):
    """A server's short name, suggested from its URL."""
    try:
        server = (urlparse(url).hostname or "").lower()
    except ValueError:
        return "server"
    if not server or server in ("localhost", "127.0.0.1", "::1"):
        return "local"
    if server.replace(".", "").isdigit():
        return "server"
    return re.sub(r"[^a-z0-9_-]", "-", server.split(".")[0]).strip("-") or "server"


def uses_oauth(row):
    return bool(row and row.get("auth"))


class LoginView(Panel):
    AUTO_FOCUS = ""
    BINDINGS = [Binding("escape", "back", show=False)]

    def __init__(self, servers, row, attempt):
        super().__init__()
        self.servers = servers
        self.row = row
        self.attempt = attempt
        self.checking = False
        self.changing = False

    def compose(self):
        yield Plain(f"Sign in with {self.row['auth_title']}", classes="view-title")
        with VerticalScroll(id="sign-in"):
            device = self.row["auth_flow"] == "device_code"
            intro = "Open this page and enter the code." if device else "Open the link to finish signing in."
            yield Plain(intro)
            yield Plain(self.sign_in_link(), id="sign-in-link")
            if device:
                yield Plain(self.device_code(), id="user-code")
            elif self.attempt.get("supports_manual_callback"):
                yield Button("Paste callback URL", id="paste-callback", compact=True)
            yield Button(START_OVER, id="start-over", compact=True)
            yield Button(CANCEL_SIGN_IN, id="cancel-sign-in", compact=True)
        yield Plain("Tab move · Enter choose · Esc back", classes="view-keys")

    def on_mount(self):
        self.set_interval(0.7, self.poll)

    def sign_in_link(self):
        field = "verification_uri" if self.row["auth_flow"] == "device_code" else "auth_url"
        return self.attempt[field]

    def device_code(self):
        return f"Enter code {self.attempt['user_code']}"

    def poll(self):
        if self.checking or self.changing or self.app.screen is not self:
            return
        self.checking = True
        login_id = self.attempt["login_id"]
        self.request(
            lambda: self.servers.zero.connection.login_status(login_id, name=self.row["name"]),
            then=self.checked, failed=self.failed,
        )

    def checked(self, reply):
        self.checking = False
        if (self.changing or reply["login_id"] != self.attempt["login_id"]
                or reply["status"] == "pending"):
            return
        if reply["status"] == "completed":
            self.finish("Sign-in completed.", connected=True)
        else:
            self.finish(reply.get("login_error") or f"{self.row['auth_title']} sign-in {reply['status']}.")

    def failed(self, error):
        self.checking = False
        if not self.changing:
            self.finish(str(error))

    def on_button_pressed(self, event):
        action = event.button.id
        if self.changing:
            return
        if action == "paste-callback":
            self.app.push_screen(PromptView("Paste callback URL", secret=True, submit="Finish sign-in"),
                                 self.complete_callback)
            return
        if action not in ("start-over", "cancel-sign-in"):
            return
        self.changing = True
        connection = self.servers.zero.connection
        if action == "start-over":
            self.request(
                lambda: connection.login_start(self.row["name"], replace=True),
                then=self.restarted, failed=self.change_failed,
            )
        else:
            login_id = self.attempt["login_id"]
            self.request(lambda: connection.login_cancel(login_id, name=self.row["name"]),
                         then=self.login_changed, failed=self.change_failed)

    def complete_callback(self, value):
        if not value or not value.strip():
            return
        self.changing = True
        connection = self.servers.zero.connection
        name, login_id = self.row["name"], self.attempt["login_id"]
        self.request(lambda: connection.login_complete(name, login_id, value.strip()),
                     then=self.login_changed, failed=self.change_failed)

    def restarted(self, attempt):
        self.changing = False
        self.attempt = attempt
        if self.app.screen is self:
            self.query_one("#sign-in-link", Plain).update(self.sign_in_link())
            if self.row["auth_flow"] == "device_code":
                self.query_one("#user-code", Plain).update(self.device_code())

    def login_changed(self, reply):
        self.changing = False
        self.checked(reply)

    def change_failed(self, error):
        self.changing = False
        if self.app.screen is self:
            self.notify(str(error), severity="error")

    def action_back(self):
        self.app.pop_screen()
        self.servers.fetch()

    def finish(self, message, connected=False):
        if self.app.screen is self:
            self.app.pop_screen()
            self.servers.notify(message)
            if connected and self.servers.first:
                self.servers.read_server(self.row, lambda row: Connecting(self.servers, row).list_models())
            else:
                self.servers.fetch()


def parse_context_window(text):
    """A context window typed as 32768, 32,768 or 32_768; None if it isn't one."""
    digits = re.sub(r"[,_ ]", "", text or "")
    if not digits.isascii() or not digits.isdecimal() or len(digits) > 16:
        return None
    tokens = int(digits)
    return tokens if 0 < tokens < 2**53 else None


def full_model_name(row, model):
    """A server's qualified model name, respecting servers without a prefix."""
    prefix = row.get("model_prefix")
    if prefix is None:
        prefix = f"{row['name']}/"
    if prefix and not model.startswith(prefix):
        return prefix + model
    return model


def format_features_text(reply):
    """Measured model API features and thinking efforts for TextView."""
    words = {True: "yes", False: "unavailable", None: "not measured"}
    lines = [f"{reply['model']} · {reply.get('api', '')}".strip()]
    if reply.get("measured_at"):
        lines.append(f"Measured: {reply['measured_at']}")
    lines.append("")
    for name, honoured in (reply.get("features") or {}).items():
        lines.append(f"  {name}: {words.get(honoured, str(honoured))}")
    if reply.get("thinking_effort"):
        shown = [render.effort_label(reply, value) for value in render.effort_values(reply)]
        lines.append(f"  Thinking effort · {', '.join(shown)}")
    if error := reply.get("tools_error"):
        lines.extend(("", error))
    return "\n".join(lines)


def with_model_window(zero, model, done, *, owner=None):
    """Continue a model selection when its endpoint's window is known."""
    request = owner.request if owner is not None else zero.request

    def resolved(window):
        if window["context_window"] is not None:
            done()
            return

        def remember(text):
            if text is None:
                return
            tokens = parse_context_window(text)
            if tokens is None:
                zero.notify("Enter a context window in whole tokens.",
                            severity="warning")
                resolved(window)
                return
            request(
                lambda: zero.connection.set_model_window(model, window["url"], tokens),
                then=lambda _: done(),
            )

        zero.push_screen(
            PromptView(f"{model}'s configured context window in tokens"), remember,
        )

    request(lambda: zero.connection.model_window(model), then=resolved)


class Connecting:
    """One connect, a step at a time, each a small view; the last the server's
    connect, run off the screen's thread, since a local server may first
    load the model. `row`: a server the server listed; None for one of the
    user's own, not yet known."""

    def __init__(self, view, row=None):
        self.view = view
        self.app = view.app
        self.connection = view.zero.connection
        self.row = row
        self.name = row["name"] if row else None
        self.title = row["title"] if row else "The server"
        # Only a new server's: a known one's stays where it is
        self.url = None
        # None: the saved one (or none); "": none at all
        self.key = None
        self.model = None
        self.listed = {}
        self.context_reported_on_load = set()

    def start(self):
        if self.row is None:
            self.app.push_screen(PromptView(URL_LABEL), self.url_given)
        elif uses_oauth(self.row) and self.row["key_state"] == "missing":
            self.view.sign_in(self.row)
        elif self.row["key_state"] == "missing":
            self.ask_key()
        else:
            self.list_models()

    def run_in_background(self, work, then):
        self.view.request(work, then=lambda answer: then(answer, None),
                          failed=lambda error: then(None, error), lane="lookup")

    def url_given(self, text):
        if not text or not text.strip():
            return
        self.url = text.strip()
        self.ask_key()

    def ask_key(self):
        if self.row and self.row["key_state"] in ("there", "environment"):
            empty = "keep the current key"
        elif self.row and self.row["needs_key"]:
            empty = None
        else:
            empty = "no key"
        label = f"{self.title}'s API key"
        if empty:
            label += f" (empty: {empty})"
        self.app.push_screen(PromptView(label, secret=True), self.key_given)

    def key_given(self, text):
        if text is None:
            return
        text = text.strip()
        if text:
            self.key = text
        elif self.row and self.row["key_state"] in ("there", "environment"):
            self.key = None
        elif self.row and self.row["needs_key"]:
            self.view.notify(f"{self.title} needs its API key.",
                             severity="warning")
            return
        else:
            self.key = ""
        self.list_models()

    def list_models(self):
        if self.url:
            fields = {"url": self.url}
        else:
            fields = {"name": self.name}
        if self.key is not None:
            fields["key"] = self.key
        self.view.notify(f"Asking {self.title} for its models…")
        self.run_in_background(lambda: self.connection.probe(**fields),
                               self.models_listed)

    def models_listed(self, result, error):
        found = []
        if error is not None:
            # The test call is the proof; a list that failed only leaves
            # fewer to pick from
            self.view.notify(str(error), severity="warning")
        else:
            url, found = result
            if self.url:
                self.url = url
        self.listed = {m["id"]: m["context_window"] for m in found}
        self.context_reported_on_load = {
            m["id"] for m in found if m.get("context_reported_on_load")
        }
        named = list(self.row["models"]) if self.row and not self.view.first else []
        directory = list(dict.fromkeys([*self.listed, *named]))
        choices = [m["id"] for m in found if m.get("in_picker", True)] if found else named
        if found and not choices:
            choices = list(self.listed)
        preferred = next((m["id"] for m in found if m.get("recommended")), None)
        if self.app.screen is not self.view:
            return
        self.app.push_screen(ChoiceView(f"{self.title}: which model?", choices, current=preferred,
                                        directory=directory, actions=(OTHER,)),
                             self.model_chosen)

    def model_chosen(self, choice):
        if choice is None:
            return
        if choice == OTHER:
            self.app.push_screen(
                PromptView("The model's name, as the server knows it"),
                self.model_typed,
            )
            return
        self.model = choice
        self.after_model()

    def model_typed(self, text):
        if text and text.strip():
            self.model = text.strip()
            self.after_model()

    def after_model(self):
        if self.name is None:
            self.app.push_screen(
                PromptView("A short name for the server (its models' names "
                           "start with it)", name_from(self.url)),
                self.name_given,
            )
        else:
            self.ask_context_window()

    def name_given(self, text):
        if not text or not text.strip():
            return
        self.name = text.strip().lower()
        self.ask_context_window()

    def ask_context_window(self):
        if self.listed.get(self.model) or self.model in self.context_reported_on_load:
            self.connect(None)
            return
        self.run_in_background(
            lambda: self.connection.model_window(self.model, name=self.name,
                                                 url=self.url),
            self.window_resolved,
        )

    def window_resolved(self, resolved, error):
        if error is not None:
            self.view.notify(str(error), severity="warning")
            return
        if resolved["context_window"]:
            self.connect(None)
            return
        self.app.push_screen(
            PromptView(f"{self.model}'s configured context window in tokens"),
            self.context_window_given,
        )

    def context_window_given(self, text):
        if text is None:
            return
        context_window = parse_context_window(text)
        if context_window is None:
            self.view.notify("A context window is a number of tokens, as 32768.",
                             severity="warning")
            self.window_resolved({"context_window": None}, None)
            return
        self.connect(context_window)

    def connect(self, context_window):
        fields = {"url": self.url, "key": self.key, "context_window": context_window}
        if self.view.first:
            fields["default"] = True
        self.view.notify(f"Testing {self.model}…")
        self.run_in_background(lambda: self.connection.connect(self.name, self.model,
                                                               **fields),
                               self.view.connected)


class ClientsView(TextView):
    """Inspect active callers and paired windows without requesting credentials."""

    def __init__(self, zero, target=None):
        super().__init__("Connections · Clients", "Reading connections…")
        self.zero = zero
        self.target = target

    def on_mount(self):
        def loaded(reply):
            sessions = [row for row in reply["extensions"] if row["page"] == "pairing"]
            sessions.sort(key=lambda row: row["id"] != self.target)
            lines = [f"{row['name']}  ·  {row['detail']}" for row in sessions]
            if self.target and not any(row["id"] == self.target for row in sessions):
                lines.insert(0, "This client has disconnected.")
            self.query_one("#help", Plain).update("\n".join(lines) or "No clients connected.")

        self.request(self.zero.connection.status, then=loaded,
                     failed=lambda error: self.query_one("#help", Plain).update(str(error)),
                     lane="status")


class ServersView(Picker):
    """Every server ZERO knows, a row each, then a remote connection.
    `first`: opened because new sessions' model can't start; Enter on a
    server connects it. From the settings, Enter offers what can be done
    with it: connect a model, a new key, a test, remove."""

    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("enter", "change", show=False, priority=True),
        Binding("a", "accounts", show=False),
        Binding("c", "clients", show=False),
    ]

    def __init__(self, zero, first=False, listed=None):
        super().__init__()
        self.zero = zero
        self.initial = listed
        self.first = first
        self.selected = 0
        self.rows = [None]
        self.default = None
        self.default_server = None
        self.not_ready_reason = None
        self.fetching = False

    def compose(self):
        if self.first:
            title = "Welcome to ZERO  ·  Connect a model"
        else:
            title = "Connections · Models"
        yield Plain(title, classes="view-title")
        if self.first:
            yield Plain("Choose a connection. Selecting a model runs a short, potentially billable test "
                        "before saving your default.", id="first")
        yield self.body()
        yield Plain("↑↓ choose · Enter open · A accounts & MCP · C clients · Esc back", classes="view-keys")

    def on_mount(self):
        if self.initial:
            self.fetched(self.initial)
            self.initial = None
        else:
            self.fetch()
            self.draw()
        self.set_interval(1, self.refresh_accounts)

    def action_accounts(self):
        self.app.push_screen(AccountsView(self.zero), lambda _: self.fetch())

    def action_clients(self):
        self.app.push_screen(ClientsView(self.zero))

    def refresh_accounts(self):
        if self.app.screen is self and any(uses_oauth(row) for row in self.rows):
            self.fetch(background=True)

    def fetch(self, *, background=False):
        """The servers, asked on the requests thread; drawn again once they
        come."""
        if self.fetching:
            return
        self.fetching = True

        def read(reply):
            self.fetching = False
            self.fetched(reply)

        def failed(error):
            self.fetching = False
            if not background:
                self.show_error(error)

        self.request(self.zero.connection.servers, then=read, failed=failed)

    def fetched(self, reply):
        if self.first and reply.get("readiness") == "ready" and self.app.screen is self:
            self.zero.defaults["model"] = reply["default"]
            self.app.pop_screen()
            self.zero.connected(reply["default"])
            return
        listed = reply["servers"]
        # The catalog's in its order, then the user's own
        ordered = ([r for r in listed if r["in_catalog"]]
                   + [r for r in listed if not r["in_catalog"]])
        if self.first:
            ordered = [row for setup in SETUP for row in ordered if row["setup"] == setup]
        previous = self.rows[self.selected] if self.selected < len(self.rows) else None
        self.rows = [*ordered, None]
        if previous:
            self.selected = next((i for i, row in enumerate(ordered) if row["name"] == previous["name"]), 0)
        self.default = reply["default"]
        # The server the default model goes to, as the server routes it
        self.default_server = reply.get("default_server")
        self.not_ready_reason = reply["not_ready_reason"]
        # A view closed before the answer came has nothing to draw into
        if self.query("#rows"):
            self.draw()

    def draw(self):
        self.selected = max(0, min(self.selected, len(self.rows) - 1))
        using = self.default_server
        menu = self.menu()
        if self.first:
            return self.welcome(menu)
        states = [model_status_lines(row, compact=True) if row else ("", "") for row in self.rows]
        # Align statuses without letting one long account name squeeze the whole catalog.
        status_width = min(24, max(cell_len(state) for state, _ in states))
        width = min(38, max(9, menu.width - 2 - status_width))
        for row, (state, account) in zip(self.rows, states):
            if row is None:
                menu.next_line()
                menu.item(OWN, mark=("+", "$foreground"))
                continue
            mark = ("●", "$accent") if row["name"] == using else ("○", "$text-muted")
            yours = row["user_added"] and not row["in_catalog"]
            title = row["title"] + (" (yours)" if yours else "")
            menu.item(title, state, mark=mark, width=width, subtitle=account)
        row = self.rows[self.selected]
        self.present(menu, self.preview(), category="Model server", title=row["title"] if row else OWN,
                     value=states[self.selected][0] if row and not uses_oauth(row) else "")

    def welcome(self, menu):
        section = None
        for row in self.rows:
            if row is None:
                menu.next_line()
                menu.item(OWN, mark=("+", "$accent"))
                continue
            if section != row["setup"]:
                section = row["setup"]
                menu.heading(SETUP[section])
            title = row["title"]
            if section == "sign_in":
                title = f"Sign in with {row['auth_title']} · {title}"
            menu.item(title, mark=("●", "$success") if section == "connected" else None)
        row = self.rows[self.selected]
        self.present(menu, self.preview(), category=SETUP[row["setup"]] if row else "Custom",
                     title=row["title"] if row else OWN)

    def preview(self):
        row = self.rows[self.selected]
        if row is None:
            return ("Use a trusted SSH alias (ssh://studio or ssh://studio/8080 for a custom "
                    "model port) or a LAN URL. Supply an API key only if the server needs it.")
        api_title = row.get("api_title")
        endpoint = f"{api_title} · {row['url']}" if api_title else row["url"]
        said = [endpoint] if self.wide else [row["title"], endpoint]
        if uses_oauth(row):
            said.extend(filter(None, model_status_lines(row)))
        if reason := row.get("not_ready_reason"):
            said.append(reason)
        if self.not_ready_reason and self.default:
            said.append(self.not_ready_reason)
        return "\n".join(said)

    def action_move(self, step):
        self.selected = (self.selected + step) % len(self.rows)
        self.draw()

    def action_change(self):
        row = self.rows[self.selected]
        if self.first and uses_oauth(row):
            if pending := row.get("pending_login"):
                self.follow_login(row, pending)
            else:
                Connecting(self, row).start()
            return
        if uses_oauth(row):
            self.read_server(row, self.account_actions)
            return
        if row is None or self.first:
            Connecting(self, row).start()
            return
        saved = row.get("has_saved_key", row["key_state"] == "there")
        actions = []
        if saved or row["needs_key"]:
            actions.append(REPLACE_KEY if saved else ADD_KEY)
        if saved:
            actions.append(REMOVE_KEY)
        actions.extend((
            MANAGE_MODELS, TEST_MODEL, CONTEXT_WINDOW, CHECK_FEATURES, CONNECT,
        ))
        if row["user_added"]:
            actions.append("Remove server")
        self.app.push_screen(ChoiceView(row["title"], actions),
                             lambda action: self.act(row, action))

    def read_server(self, row, then):
        def listed(reply):
            self.fetched(reply)
            if self.app.screen is self:
                current = next((item for item in reply["servers"] if item["name"] == row["name"]), None)
                if current is not None:
                    then(current)

        self.request(self.zero.connection.servers, then=listed, failed=self.show_error)

    def account_actions(self, row):
        attempt = row.get("pending_login")
        saved = row["accounts"]
        if attempt and not any(item["disconnect_pending"] for item in saved):
            self.follow_login(row, attempt)
            return
        account = row.get("account") or {}
        name, title = row["name"], row["auth_title"]
        actions = []
        if attempt:
            actions.append(("Resume sign-in", self.follow_login, (row, attempt)))
        elif account.get("inference_ready"):
            actions.extend((action, self.act, (row, action))
                           for action in (MANAGE_MODELS, TEST_MODEL, CONTEXT_WINDOW, CHECK_FEATURES, CONNECT))
        elif not saved or (account and not account["disconnect_pending"]):
            actions.append((f"Sign in with {title}", self.sign_in, (row, account.get("registration_id"))))
        if account.get("signed_in"):
            actions.append((SIGN_OUT, self.disconnect, (name, account["registration_id"], False)))
        if saved and not attempt:
            actions.append((f"Add {title} account", self.sign_in, (row, None, True)))
        for item in saved:
            identifier, label = item["registration_id"], account_display(item)
            if item["disconnect_pending"]:
                actions.extend((
                    (f"Retry disconnect · {label}", self.disconnect, (name, identifier, False)),
                    (f"Clear locally · {label}", self.disconnect, (name, identifier, True)),
                ))
            elif not item["active"] and item["signed_in"]:
                actions.append((f"Use {label}", self.use_account, (name, identifier)))
            elif not item["active"] and not attempt:
                actions.append((f"Sign in as {label}", self.sign_in, (row, identifier)))

        def chosen(index):
            if index is not None:
                _, action, arguments = actions[index]
                action(*arguments)

        heading = f"{row['title']} · {account_display(account)}" if account else row["title"]
        self.app.push_screen(ChoiceView(heading, [label for label, _, _ in actions],
                                        values=list(range(len(actions)))), chosen)

    def sign_in(self, row, registration_id=None, new_account=False):
        def failed(error):
            def listed(current):
                if attempt := current.get("pending_login"):
                    self.follow_login(current, attempt)
                else:
                    self.show_error(error)

            self.read_server(row, listed)

        self.request(
            lambda: self.zero.connection.login_start(
                row["name"], registration_id=registration_id, new_account=new_account,
            ),
            then=lambda attempt: self.follow_login(row, attempt),
            failed=failed,
        )

    def follow_login(self, row, attempt):
        if self.app.screen is self:
            self.app.push_screen(LoginView(self, row, attempt))

    def disconnect(self, name, registration_id, force_local):
        self.request(lambda: self.zero.connection.logout(name, registration_id, force_local),
                     then=self.signed_out, failed=self.account_error)

    def use_account(self, name, registration_id):
        self.request(lambda: self.zero.connection.account_use(name, registration_id),
                     then=lambda reply: self.fetch(), failed=self.account_error)

    def account_error(self, error):
        self.show_error(error)
        self.fetch()

    def signed_out(self, reply):
        self.notify(render.disconnect_text(reply["revocation"]))
        self.fetch()

    def act(self, row, action):
        if action in (ADD_KEY, REPLACE_KEY):
            self.app.push_screen(
                PromptView(f"{action} for {row['title']}", secret=True, submit="Save"),
                lambda key: key is not None and self.save_key(row, key),
            )
        elif action == REMOVE_KEY:
            self.app.push_screen(
                ChoiceView(f"Remove the saved key for {row['title']}?",
                           [REMOVE_KEY, "Cancel"]),
                lambda answer: answer == REMOVE_KEY and self.save_key(row, None),
            )
        elif action == MANAGE_MODELS:
            self.request(
                lambda: self.zero.connection.models(server=row["name"]),
                then=lambda reply: self.show_models(row, reply["servers"]),
                failed=self.show_error,
            )
        elif action == TEST_MODEL:
            self.pick_model(
                row, "Test model. The provider may charge for the test.",
                lambda model: self.test_model(row, model),
            )
        elif action == CONTEXT_WINDOW:
            self.pick_model(
                row, "Context window. Choose a model.",
                lambda model: self.edit_model_window(row, model),
            )
        elif action == CHECK_FEATURES:
            self.pick_model(
                row, "Check features. The provider may charge for the check.",
                lambda model: self.check_features(row, model),
            )
        elif action == CONNECT:
            self.app.push_screen(
                ChoiceView("Connecting makes a short test the provider may charge for.",
                           [CONNECT, "Cancel"]),
                lambda answer: answer == CONNECT and Connecting(self, row).start(),
            )
        elif action == "Remove server":
            self.app.push_screen(
                ChoiceView(f"Remove {row['title']}? Its key and your lines "
                           "for it go.", ["Remove", "Keep it"]),
                lambda answer: answer == "Remove" and self.take_back(row),
            )

    def show_error(self, error):
        failure = getattr(error, "model_failure", None)
        if failure is None:
            self.notify(str(error), severity="error")
            return
        self.failure_details(render.model_failure_heading(failure),
                             render.model_failure_details(failure))

    def failure_details(self, heading, detail, row=None):
        choices = ["Details", MANAGE_MODELS, "Close"] if row else ["Details", "Close"]

        def chosen(choice):
            if choice == "Details":
                self.app.push_screen(TextView(heading, detail))
            elif choice == MANAGE_MODELS:
                self.act(row, MANAGE_MODELS)

        self.app.push_screen(
            ChoiceView(heading, choices),
            chosen,
        )

    def save_key(self, row, key):
        def saved(reply):
            action = "Saved key for" if reply["has_saved_key"] else "Removed key for"
            message = f"{action} {row['title']}."
            directory = reply.get("directory")
            self.fetch()
            if reply["has_saved_key"] and directory is not None:
                if directory.get("error"):
                    self.failure_details(
                        f"Key saved. Couldn’t load {row['title']}’s model list.",
                        directory["error"], row,
                    )
                    return
                if not directory["models"]:
                    message += " No models listed."
            self.notify(message)

        self.request(
            lambda: self.zero.connection.set_model_server_key(row["name"], key),
            then=saved, failed=self.show_error,
        )

    def show_models(self, row, directories):
        directory = next((item for item in directories
                          if item["server"] == row["name"]), {})
        if not directory or (directory.get("error") and not directory.get("models")):
            self.show_error(directory.get("error") or "The model server is no longer available.")
            return
        self.app.push_screen(ModelsView(self.zero, row, directory, self.default), lambda _: self.fetch())

    def pick_model(self, row, label, done):
        def chosen(model):
            if model == OTHER:
                self.app.push_screen(
                    PromptView(label + " Enter the model name."),
                    lambda text: text and text.strip() and done(text.strip()),
                )
            elif model is not None:
                done(model)

        picker = row["picker"]
        enabled = picker["saved"] if picker["saved"] is not None else picker["suggested"]
        initial = [model.removeprefix(row["model_prefix"]) for model in enabled]
        self.app.push_screen(ChoiceView(label, initial, directory=list(row["models"]), actions=(OTHER,)), chosen)

    def test_model(self, row, model):
        self.request(
            lambda: self.zero.connection.test_model(row["name"], model),
            then=lambda reply: self.notify(f"{reply['model']} answered the test."),
            failed=self.show_error,
        )

    def edit_model_window(self, row, model):
        full = full_model_name(row, model)

        def prompt_tokens(info):
            url = info["url"]
            current = info.get("context_window")
            auto = info.get("automatic_window")
            label = f"{full}'s context window in tokens"
            if auto is not None:
                label += f" (automatic: {auto:,})"

            def save(text):
                if text is None:
                    return
                tokens = parse_context_window(text)
                if tokens is None:
                    self.notify(
                        "Enter a context window in whole tokens.",
                        severity="warning",
                    )
                    return

                def saved(_):
                    self.notify(f"Context window for {full} set to {tokens:,}.")
                    self.fetch()

                self.request(
                    lambda: self.zero.connection.set_model_window(full, url, tokens),
                    then=saved, failed=self.show_error,
                )

            self.app.push_screen(
                PromptView(label, "" if current is None else str(current)),
                save,
            )

        def resolved(info):
            source = info.get("source")
            auto = info.get("automatic_window")
            current = info.get("context_window")
            if source == "saved" and auto is not None:
                edit_choice = f"Edit ({current:,} tokens)"
                reset_choice = f"Reset to automatic ({auto:,} tokens)"

                def chosen(choice):
                    if choice == edit_choice:
                        prompt_tokens(info)
                    elif choice == reset_choice:
                        def cleared(_):
                            self.notify(
                                f"Context window for {full} reset to automatic "
                                f"({auto:,})."
                            )
                            self.fetch()

                        self.request(
                            lambda: self.zero.connection.set_model_window(
                                full, info["url"], None,
                            ),
                            then=cleared, failed=self.show_error,
                        )

                self.app.push_screen(
                    ChoiceView(f"Context window · {full}",
                               [edit_choice, reset_choice]),
                    chosen,
                )
                return
            prompt_tokens(info)

        self.request(
            lambda: self.zero.connection.model_window(full),
            then=resolved, failed=self.show_error,
        )

    def check_features(self, row, model):
        full = full_model_name(row, model)
        self.notify(f"Checking features for {full}…")
        self.request(
            lambda: self.zero.connection.features(full, test=True),
            then=lambda reply: self.app.push_screen(
                TextView(f"Features for {reply['model']}",
                         format_features_text(reply)),
            ),
            failed=self.show_error,
        )

    def take_back(self, row):
        self.zero.request(lambda: self.zero.connection.disconnect(row["name"]),
                          then=lambda reply: self.taken_back(row, reply))

    def taken_back(self, row, reply):
        said = f"Removed {row['title']}'s key and your lines for it."
        if reply["default_unset"]:
            said += " New sessions have no model: pick one in Default → Model."
            self.zero.defaults["model"] = None
        self.zero.notify(said)
        if self.is_attached:
            self.fetch()

    def connected(self, reply, error):
        """The server's answer to a connect (Connecting.connect)."""
        if error is not None:
            self.show_error(error)
            return
        model = reply["model"]
        said = f"Connected {model}: its test call answered."
        if reply["default"]:
            self.zero.defaults["model"] = model
            said += " New sessions use it."
        self.notify(said)
        self.fetch()
        self.draw()
        if self.first:
            self.app.pop_screen()
            self.zero.connected(model)

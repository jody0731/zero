"""Account metadata on open. An explicit check lists models without sending a prompt."""

from concurrent.futures import ThreadPoolExecutor

from custody import CustodyError, SignInError
from components.model import SERVICE_AUTO, SERVICE_OFF, directory, discovery, servers
from components.model.apis import select_utility_service, transport


TITLES = {
    "search": "Web Search", "stt": "Speech to text", "tts": "Text to speech",
    "image": "Image generation", "video": "Video generation",
}


def reasoning(model, detected):
    if not model:
        return None, "Choose a model", False
    table = servers.table()
    name, served = servers.model_address(model, table)
    entry = table[name]
    # A route needs metadata, without resolving its request API or opening secrets.
    server = servers.ModelServer(name, entry, refresh=False)
    if server.uses_oauth:
        if server.auth_kernel.not_ready_reason():
            return name, "Sign in to " + server.title, False
    elif server.key_env and servers.credential_stamp(server)[0] == "none":
        return name, "Connect " + server.title, False
    if (name in discovery.endpoints() and name not in servers.user_table()
            and served not in detected.get(name, {})):
        return name, "Start " + server.title, False
    limits = servers.model_limits(name, entry, served, refresh=False)[1]
    if limits.context_window is None:
        return name, "Set the context window", False
    return name, f"{server.title} · {served}", True


def connection(name):
    """Directory lookups use the reasoning credential, which can shadow a saved key."""
    server = servers.find(name)
    if not server:
        raise servers.ModelServerError("The model connection changed.")
    if server.uses_oauth:
        return name, "subscription"
    if servers.environment_key(server):
        return name, "environment"
    return name, "custody" if servers.credential_stamp(server)[0] == "custody" else "private"


def handshake(service, identity, selected):
    name, source = identity
    if source == "keyless":
        url = selected.url
        # Keyless search has no account directory. A HEAD never submits a search.
        with transport.client(url, timeout=3) as http:
            return http.head(url).status_code in (200, 204, 405)
    if identity != connection(name):
        # A utility's saved key can differ from the active chat key. Probe
        # that exact route without replacing the reasoning directory cache.
        entry = servers.table()[name]
        saved = servers.saved_entry(name, entry["url"], servers.read_keys())
        if not saved:
            return False
        return bool(servers.saved_directory(name, entry, saved, verify=True))
    reply = service.models_message({"server": name})
    return reply["ok"] and bool(reply["servers"]) and not reply["servers"][0].get("error")


def handshakes(service, checks):
    def ok(item):
        try:
            return handshake(service, *item)
        except Exception:
            # Provider responses are private and may echo credentials.
            return False

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="verify-model") as pool:
        return dict(zip(checks, pool.map(ok, checks.items())))


def add_rows(view, service, capabilities):
    model = view.values.get("model")
    verified = {}
    try:
        if view.verify:
            service.local.refresh(verify=True)
            if view.use_default:
                model = service.default()
        detected = service.local.snapshot()
        if view.verify:
            # Resolve all directory-backed routes before taking the snapshot
            # for the rows. The first Verify can add or withdraw any role.
            table = servers.table()
            chosen = servers.model_address(model, table)[0] if model else None
            keys = servers.read_keys()
            probes = {}
            for name, entry in table.items():
                if name in detected:
                    continue
                saved = servers.saved_entry(name, entry["url"], keys)
                if name == chosen or (transport.remote(entry["url"]) and name in servers.user_table()):
                    if name not in discovery.endpoints() or name in servers.user_table():
                        probes[connection(name)] = None
                if any(entry.get(kind + "_api") for kind in TITLES):
                    if saved:
                        probes[(name, "custody")] = None
                    elif servers.variable_key(entry.get("key_env")):
                        probes[(name, "environment")] = None
            if probes:
                verified = handshakes(service, probes)
        active, label, live = reasoning(model, detected)
        reasoning_key = connection(active) if view.verify and live and active not in detected else None
    except (servers.ModelServerError, CustodyError, SignInError):
        active, label, live = None, "Check the model connection", False
        detected = {}
        reasoning_key = None
    checks = {reasoning_key: None} if reasoning_key else {}
    selections = []
    for setting, kind in capabilities:
        choice = view.values.get(setting) or SERVICE_AUTO
        selected = None
        failed = False
        target = setting
        if choice == SERVICE_OFF:
            note = "Turn on in General"
        elif kind == "search" and view.values.get("network") == "off":
            note, target = "Network is off", "network"
        else:
            try:
                available = servers.utility_services(kind, refresh=False)
                selected, _ = select_utility_service(available, active, choice)
            except servers.ModelServerError:
                failed = True
            if selected:
                if view.verify and selected.url and selected.name not in detected:
                    checks.setdefault((selected.name, selected.source), selected)
                note = ("Auto · " if choice == SERVICE_AUTO else "") + selected.title
            elif failed or choice != SERVICE_AUTO:
                failed, note = True, "Check the selected source"
            else:
                note = "Connect a source"
        selections.append((kind, target, note, selected, failed))
    checks = {name: url for name, url in checks.items() if name not in verified}
    if view.verify and checks:
        verified.update(handshakes(service, checks))
    if live and not verified.get(reasoning_key, True):
        label, live = "Check the model connection", False
    view.add("reasoning", "Reasoning", label, "general", "model",
             live=live, failed=bool(model and not live), group="core")
    for kind, target, note, selected, failed in selections:
        if selected and not verified.get((selected.name, selected.source), True):
            failed, note = True, selected.title + " unreachable"
        view.add(kind, TITLES[kind], note, "general", target, live=bool(selected), failed=failed)

"""Ephemeral discovery of catalogued loopback endpoints, without inference or account writes."""

from concurrent.futures import ThreadPoolExecutor, wait
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from components.model import connect, directory, servers
from components.model.providers import local
from components.model.apis import transport
from operating_system import model_links


def endpoints():
    entries = servers.table()
    return {
        name: (row["url"], urlsplit(row["url"]).port)
        for name, row in servers.catalog().items()
        if row.get("local_discovery") and entries[name].get("local_discovery")
        and entries[name].get("url") == row["url"]
    }


def disconnect(url):
    if url.startswith("ssh://"):
        model_links.close_forwards(transport.ssh_target(url))


def read(name, url):
    server = servers.find(name)
    if server is None or server.url != url or server.key_env or server.uses_oauth:
        return {}
    rows = directory.listing(
        url, servers.NO_KEY, server=name, api=server.api, reply_only=False,
        fetch=lambda documents: local.listing(url, servers.NO_KEY, 1, local=True),
    )
    return {item["id"]: item.get("context_window") for item in rows if directory.is_reply_capable(item)}


class LocalServers:
    """Bound foreground discovery even when a port belongs to a slow or unrelated service."""

    def __init__(self):
        self.lock = Lock()
        self.pool = None
        self.pending = {}
        self.previous = {}
        self.last_scan = float("-inf")
        self.closed = False

    def refresh(self, *, verify=False, wait_for_models=True):
        started = monotonic()
        with self.lock:
            if self.closed or (not verify and started - self.last_scan < 2):
                return
            addresses = endpoints()
            self.last_scan = started
            try:
                online = model_links.listening(port for _, port in addresses.values())
            except OSError:
                online = set()
            completed = self._completed()
            pending = {}
            for name, url in self.pending:
                if name not in addresses or addresses[name][0] != url or addresses[name][1] not in online:
                    directory.forget_local(name, url)
            for name, (url, port) in addresses.items():
                if port not in online:
                    continue
                previous = self.pending.get((name, url))
                if previous is not None and not previous.done():
                    pending[name, url] = previous
                else:
                    if self.pool is None:
                        self.pool = ThreadPoolExecutor(len(addresses), thread_name_prefix="model-directory")
                    pending[name, url] = self.pool.submit(read, name, url)
            self.previous = {key: completed[key] for key in pending if key in completed}
            self.pending = pending
        if pending and (verify or wait_for_models):
            budget = 3 if verify else 0.011
            wait(pending.values(), timeout=max(0, budget - (monotonic() - started)))

    def incomplete(self):
        with self.lock:
            return {name for (name, _), job in self.pending.items()
                    if job.done() and not job.cancelled() and isinstance(job.exception(), local.MetadataTimeout)}

    def discovering(self):
        with self.lock:
            return any(not job.done() for job in self.pending.values())

    def _completed(self):
        """Under lock, retain the last directory only during a same-address refresh."""
        rows = {}
        for key, job in self.pending.items():
            if not job.done():
                if key in self.previous:
                    rows[key] = self.previous[key]
            elif not job.cancelled() and job.exception() is None:
                rows[key] = job.result()
        return rows

    def snapshot(self):
        with self.lock:
            completed = self._completed()
        if not completed:
            return {}
        addresses = endpoints()
        return {name: models for (name, url), models in completed.items()
                if models and name in addresses and addresses[name][0] == url}

    def preferred(self):
        try:
            routes = self.snapshot()
        except servers.ModelServerError:
            return None
        for name, models in routes.items():
            for model, window in models.items():
                if window:
                    return connect.full_name(name, model)
        return None

    def shutdown(self):
        with self.lock:
            self.closed = True
            self.pending.clear()
            self.previous.clear()
            pool = self.pool
        if pool:
            pool.shutdown(cancel_futures=True)
        model_links.close_forwards()

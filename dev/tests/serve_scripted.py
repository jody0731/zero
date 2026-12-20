"""A real server with a file-backed script, used by the SIGKILL and client tests."""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from paths import Paths
import settings
from server.main import build_runtime
from assembly import server_session
from components.prompt.instructions import user_instructions
from server.server import Server, take_lock
from dev.evalkit.scripted import ScriptedModel


def _install_fake_search(spec):
    from components.model.apis.search import (
        SearchResponse, SearchSuggestions, Source,
    )
    from components.web import tool as web_tool
    from components.web.search import SearchService

    class FakeSearchApi:
        NAME = "fake_search"
        MAX_RESULTS = 20

        def search(self, service, query, count, seconds, transport, check):
            sources = [
                Source(url=s["url"], title=s.get("title", ""))
                for s in spec.get("sources", ())
            ]
            suggestions = SearchSuggestions(
                web_search_queries=tuple(spec.get("queries", ())),
                rendered_content=spec.get("html", ""),
            )
            return SearchResponse(sources=sources, suggestions=suggestions)

    service = SearchService(
        name="tavily", title="Offline Search",
        url="https://example.test/search", api=FakeSearchApi(),
    )
    web_tool.available_services = lambda: {"tavily": service}


def main():
    config = json.loads(Path(sys.argv[1]).read_text())
    paths = Paths()
    if config.get("fake_search"):
        _install_fake_search(config["fake_search"])
    runtime_options = {}
    if config.get("simulate_chrome") or config.get("virtual_display"):
        from functools import partial
        from components.computer_use import service

        # A synthetic or nested display owns no lock on the physical desktop.
        service.ComputerUse = partial(service.ComputerUse, lock_dir=paths.home / "display-locks")
    if config.get("simulate_chrome"):
        from pytest import MonkeyPatch

        from dev.tests.computer_use.support import SimulatedChrome

        patches = MonkeyPatch()
        patches.setenv("DISPLAY", ":injected-sign-in")
        runtime_options["computer_browser_factory"] = SimulatedChrome(patches).browser
    shared_client = (
        ScriptedModel(config["script"]) if config.get("shared_script") else None
    )

    def session(sid, info, log=None, ask=None):
        client = shared_client or ScriptedModel(config["script"])
        create = client.create

        def gated(*args, **kwargs):
            if config.get("wait_for"):
                deadline = time.monotonic() + 15
                while not Path(config["wait_for"]).exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("the scripted test gate did not open")
                    time.sleep(0.02)
            return create(*args, **kwargs)

        client.create = gated
        # A linked checkout belongs to the scratch home. Preserve the server's
        # actual checkout instead of redirecting the model to the initial repo.
        folder = Path(info["workspace"])
        if not folder.is_relative_to(paths.worktrees):
            folder = Path(config["workspace"])
        return server_session(
            paths, sid, info, log=log, ask=ask,
            client=client,
            instructions=user_instructions() if config.get("user_files") else None,
            workspace=folder,
            workspace_writes=True,
        )

    cfg = (
        settings.Config(paths.home / "config.toml")
        if config.get("use_config") else None
    )
    with take_lock(paths) as lease:
        runtime = build_runtime(
            paths, session, config=cfg, model="scripted", default_model="scripted",
            **runtime_options,
        )
        idle = config.get("server_idle_minutes", 5)
        Server(runtime, paths, server_idle_minutes=idle, lock=lease).serve()


if __name__ == "__main__":
    main()

"""Session search's service in the server (server/services.py): the index,
each session's search, and the `session/search` message.

The index is the server's, one for its home, in a file of its own beside
the server's database (`INDEX_FILE`), so the database is never touched; the
session list it searches is the server's own. `session/search` only looks,
so ZERO's own commands may send it too (server/peers.py).
"""

from server import agent_scope
from server.services import Refused, Service
from components.session_search.index import Index, Unreadable
from components.session_search.search import SearchError, find

INDEX_FILE = "session_search.sqlite"


class SessionSearch:
    """What one session's tool gets as `search`: the server's search, the
    session that asks marked in its replies, under the session's limits as
    they stand."""

    def __init__(self, service, sid, limits):
        self.service = service
        self.sid = sid
        self.limits = limits

    def find(self, **request):
        return self.service.find(asking=self.sid, limits=self.limits,
                                 recover_discarded=False, **request)


class SessionSearchService(Service):
    name = "session_search"

    def attach(self, runtime):
        super().attach(runtime)
        self.index = Index(runtime.paths.state / INDEX_FILE, runtime.read_verified_records)

    def find(self, query=None, session=None, around=None, count=None,
             asking=None, limits=None, recover_discarded=True):
        """One search: under a session's `limits`, or the server's settings
        as they stand (a client's search)."""
        if limits is None:
            limits = self.runtime.live_settings()
        handoffs = ()
        visible = None
        if asking is not None:
            row = self.runtime.store.session(asking)
            if not row or row.get("started_by") == "zero" or "agent" in agent_scope.read_pins(row):
                visible = agent_scope.visible(self.runtime.store, agent_scope.agent(asking))
            handoffs = {sid for service in self.runtime.services.values() for sid in service.handoff_sessions()}
        return find(self.index, self.runtime.store.sessions(),
                    self.runtime.paths.sessions, query=query, session=session,
                    around=around, count=count, asking=asking, limits=limits,
                    recover_discarded=recover_discarded, handoffs=handoffs, visible=visible)

    def messages(self):
        return {"session/search": self.search_message}

    def search_message(self, request):
        """The user's or another agent's search: the tool's three uses."""
        fields = {name: request.get(name)
                  for name in ("query", "session", "around", "count")}
        try:
            return {"ok": True, **self.find(asking=None, recover_discarded=True, **fields)}
        except SearchError as error:
            raise Refused(str(error)) from None
        except Unreadable as error:
            raise Refused(f"FTS5 couldn't read the query ({error})") from None

    def session_built(self, sid, session):
        session.tool_context["search"] = SessionSearch(
            self, sid, session.tool_context.get("limits"))

    def shutdown(self):
        self.index.close()

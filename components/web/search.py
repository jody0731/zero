"""Search service discovery, Auto selection, and lookup binding."""

import hashlib
import json
from dataclasses import dataclass

from components.model import servers
from components.model.apis import UtilityService, eligible_utilities, select_utility_service


@dataclass(frozen=True)
class SearchService(UtilityService):
    def binding(self, query, count):
        """A stable identity for the destination and the search input."""
        fields = self.name, self.url, self.api.NAME, self.model, query, count
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def available_services():
    """Eligible services in preference order. Nothing is probed over the network."""
    discovered = servers.utility_services("search")
    return {
        name: SearchService(
            item.name, item.title, item.url, item.api, item.model,
            source=item.source,
        )
        for name, item in discovered.items()
    }


def eligible_services(services, model_server, saved):
    return eligible_utilities(services, model_server, saved)


def select(services, model_server, saved, requested=None):
    """The chosen service and the reason under Auto."""
    return select_utility_service(
        services, model_server, saved, requested, label="Search service",
    )

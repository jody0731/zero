"""Synthetic key slots and utility routes used by offline adapter tests."""

from components.model import servers
from components.model.apis import UtilityService
from custody import CustodyStore

utility_credentials = {}


def utility_service(name, title, url, api, model=None, key=None, *, keyless=False, live_model=None):
    source = "environment" if key else "keyless"
    item = UtilityService(name, title, url, api, model, source, live_model)
    if key is not None:
        utility_credentials[id(item)] = item, key
    return item


def fixture_key(service):
    pair = utility_credentials.get(id(service))
    return pair[1] if pair is not None and pair[0] is service else None


def seed_model_key(name, key, url=None, *, store=None):
    if url is None:
        url = servers.find(name).url
    if store is None:
        store = CustodyStore()
    labels = servers.credential_labels(name, url)
    action = "update" if labels["ref_id"] in store.entries() else "add"
    return store.save(action, labels, {"api_key": key})


def saved_model_key(name):
    parts = CustodyStore().get_secret(servers.credential_ref(name))
    return parts["api_key"] if parts else None

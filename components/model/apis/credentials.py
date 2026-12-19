"""Resolve a utility credential at the configured connector's send boundary."""


def utility_api_key(service, error_type):
    from components.model import servers

    try:
        return _configured_key(service)
    except servers.ModelServerError as error:
        raise error_type(str(error)) from None


def _configured_key(service):
    from components.model import servers
    from components.model.apis import UTILITY_CAPABILITIES

    entry = servers.utility_table().get(service.name)
    if (entry is None or not any(
        registry.get(entry.get(field)) is service.api
        for field, _, registry, _ in UTILITY_CAPABILITIES.values()
    ) or service.api.endpoint(servers.credential_url(entry["url"])) != service.url):
        raise servers.ModelServerError("The utility connection changed. Select the service again.")
    if adapter := servers.require_subscription_route(service.name, entry):
        raise servers.ModelServerError(f"This server uses sign-in with {adapter.title}.")
    if service.source == "custody":
        key = servers.saved_key(service.name, servers.credential_url(entry["url"]))
    elif service.source == "environment":
        key = servers.variable_key(entry.get("key_env"))
    elif service.source == "private" and servers.private_service(service.name, entry):
        return servers.NO_KEY
    else:
        key = None
    if not key or key == servers.NO_KEY:
        raise servers.ModelServerError(f"Save an API key for {service.title}.")
    return key

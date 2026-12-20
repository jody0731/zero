"""OpenRouter supplies architecture, parameters and per-token USD together."""

from decimal import Decimal, DecimalException
import math

from components.model.limits import model_id, token_count
from components.model.providers import compatible
from components.model.providers.source import items


def prices(pricing, *, cached=True):
    if not isinstance(pricing, dict):
        return None
    try:
        hit = "input_cache_read" if cached else "prompt"
        rates = [float(Decimal(str(pricing[key])) * 1_000_000)
                 for key in (hit, "prompt", "completion")]
        if all(math.isfinite(rate) and rate >= 0 for rate in rates):
            return rates
    except (DecimalException, KeyError, OverflowError, ValueError):
        pass
    return None


def describe(data):
    row = compatible.describe(data)
    provider = data.get("top_provider")
    if isinstance(provider, dict):
        if maximum := token_count(provider.get("max_completion_tokens")):
            row["max_output_tokens"] = maximum
    if rates := prices(data.get("pricing")):
        row["price"] = rates
    elif uncached := prices(data.get("pricing"), cached=False):
        row["uncached_price"] = uncached
    return row


def listing(client, url, documents):
    def parse(page):
        return [describe(item) for item in items(page, "data") if model_id(item.get("id"))]
    return documents.read(client, url + "/models", parse)[0]

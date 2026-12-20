"""Read bounded, non-redirecting first-party directory documents.

A validator belongs to one exact request on one connection. Only normalized
rows accompany the ETag on disk. Prompt templates and other provider-private
fields in the response stay out of the cache.
"""

import json
from hashlib import sha256

import httpx2

from core.llm import ModelAuthorizationError, ModelConnectionError, ModelHTTPError, ModelTimeoutError


class Documents:
    def __init__(self, previous=None):
        self.previous = previous or {}
        self.validators = {}

    def supplement(self, client, url, parse):
        """Join last verified detail to a fresh inventory during a partial outage."""
        try:
            rows, _ = self.read(client, url, parse, retain=True)
            return rows
        except (ModelTimeoutError, ModelConnectionError):
            pass
        except ModelHTTPError as error:
            if error.status_code < 500:
                raise
        key = sha256(url.encode()).hexdigest()
        if saved := self.saved(key):
            self.validators[key] = saved
            return saved["rows"]
        raise ModelConnectionError("Supplementary model metadata is unavailable.")

    def saved(self, key):
        record = self.previous.get(key)
        if isinstance(record, dict) and isinstance(record.get("rows"), list) and all(
            isinstance(row, dict) and isinstance(row.get("id"), str) for row in record["rows"]
        ):
            return record
        return {}

    def read(self, client, url, parse, *, headers=None, params=None, next_page=None, retain=False):
        options = dict(headers or {})
        address = str(httpx2.URL(url, params=params)) if params else url
        key = sha256(address.encode()).hexdigest()
        saved = self.saved(key)
        tag = saved.get("etag")
        if valid_tag(tag):
            options["If-None-Match"] = tag
        try:
            with client.stream("GET", address, headers=options) as response:
                if response.status_code == 304 and "If-None-Match" in options:
                    self.validators[key] = saved
                    return saved["rows"], None
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > 16 * 1024 * 1024:
                        raise ModelConnectionError("The model directory exceeds 16 MiB.")
        except ModelAuthorizationError:
            raise
        except httpx2.TimeoutException as error:
            raise ModelTimeoutError("The model directory timed out.") from error
        except httpx2.HTTPError as error:
            raise ModelConnectionError("Could not reach the model directory.") from error
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            payload = None
        if not response.is_success:
            raise ModelHTTPError(response.status_code, body=payload,
                                 retry_after=response.headers.get("Retry-After"))
        if not isinstance(payload, dict):
            raise ModelConnectionError("Invalid model directory response.")
        rows = parse(payload)
        cursor = next_page(payload) if next_page else None
        tag = response.headers.get("ETag")
        # Inspect the actual request, including bearer tokens installed by
        # sign-in hooks. A reflected credential cannot be a cache validator.
        if valid_tag(tag):
            sent = response.request.headers
            authorization = sent.get("authorization", "").split(maxsplit=1)
            credentials = (authorization[-1] if authorization else None,
                           sent.get("x-api-key"), sent.get("x-goog-api-key"))
            if any(value and value in tag for value in credentials):
                tag = None
        if not cursor and (retain or valid_tag(tag)):
            self.validators[key] = {"etag": tag if valid_tag(tag) else None, "rows": rows}
        return rows, cursor


def valid_tag(tag):
    return isinstance(tag, str) and 0 < len(tag) <= 512 and tag.isascii() and tag.isprintable()


def items(payload, field):
    rows = payload.get(field)
    if not isinstance(rows, list):
        raise ModelConnectionError("Missing model list in directory response.")
    return [row for row in rows if isinstance(row, dict)]


def pages(read):
    result = []
    seen = set()
    cursor = None
    for _ in range(100):
        rows, cursor = read(cursor)
        result.extend(rows)
        if not cursor:
            return result
        if not isinstance(cursor, str) or cursor in seen:
            raise ModelConnectionError("Invalid cursor in model directory.")
        seen.add(cursor)
    raise ModelConnectionError("The model directory exceeds 100 pages.")

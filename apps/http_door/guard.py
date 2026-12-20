"""The door's guard: every request is checked here before anything runs.

1. **Host** is the door's own (`127.0.0.1`, `localhost`, `zero.localhost`): a page of
   another site whose name was pointed at this machine (DNS rebinding) names
   its own host, and is refused.
2. **Origin**, where a browser sends one, is the door's own page, and a
   browser's `Sec-Fetch-Site` says same-origin or none (the user's own
   navigation): another site's page reaches nothing.
3. Each control request carries the signed cookie issued at pairing. A
   browser can restore it with its pairing key after the cookie expires.

The cookie and the sign-in link are values derived from the app token (an
HMAC of it), never the token itself, so the browser's store and its history
never hold it; a new token (its file removed, the server started again) ends
every sign-in.
"""

import hashlib
import hmac
import json
import secrets
import time
from typing import NamedTuple

import paths

from client.connection import read_token
from operating_system import home_lock

# The names the door answers to; the port is the door's own
LOOPBACK_NAMES = ("127.0.0.1", "localhost", "zero.localhost")
# What a browser's Sec-Fetch-Site may say: the door's own page, or the
# user's own navigation (typed, a bookmark, a link from the terminal)
FETCH_SITES = ("same-origin", "none")
# How long a sign-in link opens the door, once
SIGN_IN_SECONDS = 120
# Cookie lifetime; durable browser pairing renews it without a terminal
COOKIE_SECONDS = 30 * 24 * 3600
# Browser pairing has no clock. It restores the cookie after it expires.
BROWSER_PURPOSE = "zero web browser pairing"
# What each derived value is for, so one can't stand for the other
COOKIE_PURPOSE = "zero web ui cookie"
SIGN_IN_PURPOSE = "zero web ui sign-in"


class Refused(Exception):
    """A request the guard turns away: its HTTP status and why."""

    def __init__(self, status, why):
        super().__init__(why)
        self.status = status


def derived(token, purpose, text=""):
    """An HMAC of the token, for one purpose: what the browser holds."""
    return hmac.new(token.encode(), f"{purpose}\n{text}".encode(),
                    hashlib.sha256).hexdigest()


def same(given, expected):
    return (isinstance(given, str) and bool(given)
            and hmac.compare_digest(given.encode(), expected.encode()))


def sign_in_code(token, now=None, nonce=None):
    """A one-use sign-in code for the page's link: when it ends, a nonce,
    and their HMAC."""
    ends = int((now if now is not None else time.time()) + SIGN_IN_SECONDS)
    nonce = nonce or secrets.token_urlsafe(12)
    return f"{ends}.{nonce}.{derived(token, SIGN_IN_PURPOSE, f'{ends}.{nonce}')}"


def cookie_name(port):
    """The cookie's name: a browser keeps cookies by host, not port, so two
    homes' doors on one machine keep theirs apart."""
    return f"zero_web_{port}"


class Pairing(NamedTuple):
    cookie: str
    key: str


class Guard:
    """The checks, for the door on `port`. `token_file`: the app token's
    path; `make_token()` starts ZERO's server, which writes it, when a
    request needs it and it isn't there yet."""

    def __init__(self, port, token_file, make_token=None):
        self.port = port
        self.token_file = token_file
        self.make_token = make_token
        self.hosts = {f"{name}:{port}" for name in LOOPBACK_NAMES}
        if port == 80:
            self.hosts.update(LOOPBACK_NAMES)
        self.origins = {f"http://{host}" for host in self.hosts}
        # The door also pairs during maintenance, when the home is read-only.
        self.redeemed = home_lock.http_door_log_path(token_file.parent).with_suffix(".redeemed")

    def token(self, *, wake=True):
        """The app token's text. Wake the server to make it if requested."""
        found = read_token(self.token_file)
        if found is None and wake and self.make_token is not None:
            self.make_token()
            found = read_token(self.token_file)
        if found is None:
            raise Refused(503, f"no app token at {self.token_file}")
        return found

    def place(self, headers):
        """Check each browser boundary before reading credentials."""
        for name in ("Host", "Origin", "Sec-Fetch-Site"):
            if len(headers.get_all(name, [])) > 1:
                raise Refused(400, f"duplicate {name} header")
        host = headers.get("Host")
        if host not in self.hosts:
            raise Refused(421, f"this is ZERO's door on 127.0.0.1:{self.port}"
                          f"; Host {host!r} isn't it")
        origin = headers.get("Origin")
        if origin is not None and origin != f"http://{host}":
            raise Refused(403, f"requests from {origin} aren't taken here")
        site = headers.get("Sec-Fetch-Site")
        if site is not None and site not in FETCH_SITES:
            raise Refused(403, f"a {site} request isn't taken here")

    def authorize(self, headers, *, wake=True):
        self.place(headers)
        if headers.get("Authorization") is not None:
            raise Refused(403, "This browser needs a pairing cookie.")
        given = cookies(headers).get(cookie_name(self.port))
        if not given or not same(given, derived(self.token(wake=wake), COOKIE_PURPOSE)):
            raise Refused(401, "Open the page with zero web to sign in.")

    def sign_in(self, code, now=None):
        """Issue both browser values from the generation that verified this link."""
        now = time.time() if now is None else now
        try:
            ends_text, nonce, mac = code.split(".", 2)
            ends = int(ends_text)
        except (AttributeError, TypeError, ValueError):
            raise Refused(400, "that sign-in link is broken") from None
        token = self.token()
        if not same(mac, derived(token, SIGN_IN_PURPOSE, f"{ends}.{nonce}")):
            raise Refused(403, "that sign-in link isn't this door's")
        if ends < now or ends > now + SIGN_IN_SECONDS + 5:
            raise Refused(403, "that sign-in link is old: open the page "
                          "again with zero web")
        self.redeem(hashlib.sha256(mac.encode()).hexdigest(), ends, now)
        return Pairing(derived(token, COOKIE_PURPOSE), derived(token, BROWSER_PURPOSE))

    def redeem(self, fingerprint, ends, now):
        """Serialize redemption across door processes, pruning expired hashes."""
        file = self.redeemed
        try:
            with paths.changing(file):
                try:
                    seen = json.loads(file.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    seen = {}
                if not isinstance(seen, dict) or any(type(v) is not int for v in seen.values()):
                    raise ValueError(file.name)
                used = {key: until for key, until in seen.items() if until >= now}
                if fingerprint in used:
                    raise Refused(403, "that sign-in link was used: open the page again with zero web")
                used[fingerprint] = ends
                paths.write_whole_inside(file.parent, file.name, json.dumps(used), mode=0o600)
        except (OSError, ValueError) as error:
            raise Refused(503, "Could not record the sign-in. Please retry.") from error

    def restore_browser(self, key):
        """Exchange a paired browser's credential for its HttpOnly cookie."""
        token = self.token()
        if not same(key, derived(token, BROWSER_PURPOSE)):
            raise Refused(401, "This browser is not paired. Run zero web once.")
        return derived(token, COOKIE_PURPOSE)

    def set_cookie(self, value):
        """The Set-Cookie header's value: the page's alone, never sent by
        another site's request, unreadable by script."""
        return (f"{cookie_name(self.port)}={value}; Path=/; HttpOnly; "
                f"SameSite=Strict; Max-Age={COOKIE_SECONDS}")


def cookies(headers):
    found = {}
    for header in headers.get_all("Cookie") or ():
        for part in header.split(";"):
            name, _, value = part.strip().partition("=")
            if name:
                found[name] = value
    return found

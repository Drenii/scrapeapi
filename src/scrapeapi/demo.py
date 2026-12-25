"""scrapeapi demo: the studio as a public website, where the visitors are strangers.

    scrapeapi demo              # then open http://127.0.0.1:8000

What differs from the studio:

- every visitor has a studio of their own, kept in memory only and forgotten after an hour
- it connects to public internet addresses only, whatever a name or a redirect points at
- requests, pages, time and size are limited, per visitor and in total
- no headless browser, and specs can be downloaded but not edited

Everything is in the memory of one process, so run one worker.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
from collections import OrderedDict, deque
from importlib.resources import files
from urllib.parse import parse_qs, urlencode, urlsplit

import httpcore
import httpx
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse

from .client import Site
from .fetch import BlockedBySite, Fetcher, RateLimited, _has_http2, _HostGate, _verify
from .generate import GenerationError
from .learn import learn
from .spec import Settings
from .studio import GenerateRequest, Studio

KEEP_SECONDS = 3600
MAX_VISITORS = 100
MAX_APIS = 5
JOB_SECONDS = 45
JOB_REQUESTS = 40
LEARN_PAGES = 12
EXPORT_PAGES = 3
EXPORT_ITEMS = 200
MAX_BODY = 3_000_000
MAX_JOBS = 4
JOBS_PER_VISITOR = 40
"""Per KEEP_SECONDS and internet address."""
JOBS_IN_TOTAL = 600
MAX_CACHE = 40_000_000
MAX_WAIT = 8.0
"""Longest pause a website may ask for between requests before the demo gives up on it."""

FULL_VERSION = "The full version, which is free and runs on your own computer, has no such limit."


class LimitReached(RateLimited):
    """A limit of the demo, not of the website."""


class NotPublic(BlockedBySite):
    """The address is not on the public internet."""


# -- connections ------------------------------------------------------------------
def public_ip(host: str) -> str:
    """An address of `host`, if all of its addresses are public. IPv4 only: IPv6 has many ways to
    write a private IPv4 address."""
    try:
        found = {a[4][0] for a in socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)}
    except (OSError, UnicodeError) as e:
        raise httpcore.ConnectError(f"no such address: {host}") from e
    if not found:
        raise httpcore.ConnectError(f"no such address: {host}")
    for ip in map(ipaddress.IPv4Address, found):
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise NotPublic("The demo only reads websites on the public internet.")
    return sorted(found)[0]


class Budget:
    """What one job of a visitor may still use."""

    def __init__(self):
        self.lock = threading.Lock()
        self.restart()

    def restart(self) -> None:
        self.deadline = time.monotonic() + JOB_SECONDS
        self.requests = JOB_REQUESTS

    def check(self) -> None:
        if time.monotonic() > self.deadline:
            raise LimitReached(f"The demo stops after {JOB_SECONDS} seconds, and this site needs longer. {FULL_VERSION}")

    def spend(self) -> None:
        self.check()
        with self.lock:
            self.requests -= 1
            if self.requests < 0:
                raise LimitReached(f"The demo reads at most {JOB_REQUESTS} pages at a time, and this needs more. "
                                   f"{FULL_VERSION}")


class _Stream(httpcore.NetworkStream):
    """Checks the time on every read, so that a site cannot hold a job by answering very slowly."""

    def __init__(self, stream, budget: Budget):
        self.stream, self.budget = stream, budget

    def read(self, max_bytes, timeout=None):
        self.budget.check()
        return self.stream.read(max_bytes, timeout)

    def write(self, buffer, timeout=None):
        self.budget.check()
        self.stream.write(buffer, timeout)

    def close(self):
        self.stream.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return _Stream(self.stream.start_tls(ssl_context, server_hostname, timeout), self.budget)

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)


class PublicOnly(httpcore.NetworkBackend):
    """Looks the name up once, checks the address and connects to that same address. Checking the URL
    instead would miss redirects, and names that change their address between check and use."""

    def __init__(self, budget: Budget):
        self.budget = budget
        self.backend = httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.budget.check()
        if port not in (80, 443):
            raise NotPublic("The demo only reads websites on the usual ports, 80 and 443.")
        ip = public_ip(host)
        return _Stream(self.backend.connect_tcp(ip, port, timeout, local_address, socket_options), self.budget)

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise NotPublic("The demo only reads websites.")

    def sleep(self, seconds):
        self.backend.sleep(seconds)


def _public_client(settings: Settings, budget: Budget) -> httpx.Client:
    verify = _verify()
    transport = httpx.HTTPTransport(verify=verify)
    transport._pool.close()
    transport._pool = httpcore.ConnectionPool(
        ssl_context=httpx.create_ssl_context() if verify is True else verify,
        max_connections=4, max_keepalive_connections=2, keepalive_expiry=5,
        http2=_has_http2(), network_backend=PublicOnly(budget))

    def read_body(r: httpx.Response) -> None:
        if r.headers.get("content-encoding", "").strip().lower() not in ("", "identity", "gzip"):
            raise LimitReached(f"The site answered in a compressed format the demo does not read. {FULL_VERSION}")
        body = bytearray()
        for chunk in r.iter_bytes():
            body += chunk
            if len(body) > MAX_BODY:
                raise LimitReached(f"This page is larger than the demo reads ({MAX_BODY // 1_000_000} MB). {FULL_VERSION}")
        if body[:2] == b"\x1f\x8b":
            raise LimitReached(f"The demo does not read compressed files. {FULL_VERSION}")
        r._content = bytes(body)

    return httpx.Client(
        transport=transport, trust_env=False, follow_redirects=True, max_redirects=5, timeout=settings.timeout,
        event_hooks={"response": [read_body]},
        headers={"User-Agent": settings.user_agent, "Accept-Encoding": "gzip", "Accept-Language": "en-US,en;q=0.9",
                 "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"})


# -- shared by all visitors ---------------------------------------------------------
class _Gate(_HostGate):
    def wait_turn(self, gap: float) -> None:
        with self.lock:
            wait = self.next_start - time.monotonic()
        if wait > MAX_WAIT:
            raise LimitReached("This site was asked for a lot just now, and gets a pause. Try again in a minute, "
                               "or try another site.")
        super().wait_turn(gap)


class _Cache:
    """Pages read lately, for all visitors: many try the same examples."""

    def __init__(self):
        self.pages: OrderedDict = OrderedDict()
        self.size = 0
        self.lock = threading.Lock()

    @staticmethod
    def _weight(page) -> int:
        return len(page.html) + len(page.raw) + 1000

    def get(self, key):
        with self.lock:
            return self.pages.get(key)

    def __setitem__(self, key, entry):
        with self.lock:
            old = self.pages.pop(key, None)
            if old:
                self.size -= self._weight(old[1])
            self.pages[key] = entry
            self.size += self._weight(entry[1])
            while self.size > MAX_CACHE:
                self.size -= self._weight(self.pages.popitem(last=False)[1][1])


class Shared:
    """One pace per website, however many visitors ask for it."""

    def __init__(self):
        self.cache = _Cache()
        self.gates: OrderedDict[str, _Gate] = OrderedDict()
        self.lock = threading.Lock()

    def gate(self, host: str) -> _Gate:
        with self.lock:
            gate = self.gates.pop(host, None) or _Gate(2)
            self.gates[host] = gate
            if len(self.gates) > 2000:
                self.gates.popitem(last=False)
            return gate


class DemoFetcher(Fetcher):
    def __init__(self, shared: Shared, budget: Budget):
        super().__init__(Settings(concurrency=2, timeout=10, retries=0))
        self._client.close()
        self._client = _public_client(self.settings, budget)
        self._cache = shared.cache
        self.shared, self.budget = shared, budget

    def _gate(self, host):
        self.budget.spend()
        return self.shared.gate(host.lower())

    def _gap(self, url):
        gap = super()._gap(url)
        if gap > MAX_WAIT:
            raise LimitReached(f"This site asks for {gap:.0f} seconds between requests, which is too slow for the "
                               f"demo. {FULL_VERSION}")
        return gap

    def _render(self, url):
        raise LimitReached(f"The demo has no browser for JavaScript. {FULL_VERSION}")


class DemoSite(Site):
    def _sitemap(self, ep, values):
        if values.get("match"):  # a visitor's pattern could keep the regex engine busy forever
            values = {**values, "match": re.escape(str(values["match"]))}
        return super()._sitemap(ep, values)


class DemoStudio(Studio):
    site_class = DemoSite

    def _build(self, req: GenerateRequest, url, name, settings, fetcher):
        try:
            if req.whole_site:
                return learn(url, name=name, settings=settings, fetcher=fetcher, browser="never",
                             max_pages=LEARN_PAGES, max_seconds=JOB_SECONDS - 10).spec
            return super()._build(req, url, name, settings, fetcher)
        except GenerationError as e:
            if "until its JavaScript has run" in str(e):
                raise GenerationError("This site loads its data with JavaScript, which needs a browser, and the demo "
                                      "has none. The full version can read it: see the install guide on GitHub.") from e
            raise


# -- visitors -------------------------------------------------------------------------
class Visitor:
    def __init__(self, shared: Shared):
        self.id = secrets.token_urlsafe(24)
        self.key = secrets.token_urlsafe(16)
        """Part of the address of the visitor's APIs. It gives access to those only, not to the studio."""
        self.budget = Budget()
        self.busy = False
        self.used = time.monotonic()
        self.studio = DemoStudio(None, fetcher_factory=lambda settings: DemoFetcher(shared, self.budget), host=None)

    def drop_oldest(self) -> None:
        while len(self.studio.sites) > MAX_APIS:
            self.studio.remove(next(iter(self.studio.sites)))

    def close(self) -> None:
        for name in list(self.studio.sites):
            self.studio.remove(name)


class Rate:
    """Counts jobs over the last KEEP_SECONDS, by internet address and in total."""

    def __init__(self):
        self.by_address: dict[str, deque] = {}
        self.total: deque = deque()

    def allow(self, address: str) -> bool:
        now = time.monotonic()
        while self.total and now - self.total[0][0] > KEEP_SECONDS:
            _, old = self.total.popleft()
            times = self.by_address[old]
            times.popleft()
            if not times:
                del self.by_address[old]
        times = self.by_address.get(address, ())
        if len(self.total) >= JOBS_IN_TOTAL or len(times) >= JOBS_PER_VISITOR:
            return False
        self.total.append((now, address))
        self.by_address.setdefault(address, deque()).append(now)
        return True


NAME = r"[a-z0-9_]{1,64}"
STUDIO_ROUTES = [  # (method, path, is a job); everything else is refused
    ("GET", re.compile(r"/api/sites"), False),
    ("GET", re.compile(rf"/api/sites/{NAME}(/spec\.yaml)?"), False),
    ("DELETE", re.compile(rf"/api/sites/{NAME}"), False),
    ("GET", re.compile(rf"/api/sites/{NAME}/export"), True),
    ("POST", re.compile(r"/api/generate"), True),
]
LIVE = re.compile(rf"/t/([\w-]{{10,40}})(/sites/{NAME}(?:/([\w.-]*))?)")
NOT_A_JOB = {None, "", "docs", "openapi.json", "redoc"}
COOKIE = "visitor"
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "img-src http: https: data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
                               "frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


def demo_page() -> str:
    html = (files("scrapeapi") / "static" / "studio.html").read_text(encoding="utf-8")
    config = {"minutes": KEEP_SECONDS // 60, "exportPages": EXPORT_PAGES, "learnPages": LEARN_PAGES}
    html = html.replace("const DEMO = null;", f"const DEMO = {json.dumps(config)};")
    return html.replace("<body>", '<body class="demo">')


class Demo:
    """The ASGI app. It lets listed requests through to the visitor's own studio."""

    def __init__(self, address_header: str | None = None):
        self.address_header = address_header
        self.shared = Shared()
        self.rate = Rate()
        self.visitors: OrderedDict[str, Visitor] = OrderedDict()
        self.jobs = 0
        self.page = demo_page()

    # All of this runs in the event loop, one step at a time, so it needs no locks.
    def _forget_old(self) -> None:
        now = time.monotonic()
        for v in list(self.visitors.values()):
            if not v.busy and (now - v.used > KEEP_SECONDS or len(self.visitors) > MAX_VISITORS):
                del self.visitors[v.id]
                v.close()

    def _address(self, scope, headers: Headers) -> str:
        given = headers.get(self.address_header) if self.address_header else None
        return given or (scope.get("client") or ("?",))[0]

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                await send({"type": message["type"] + ".complete"})
                if message["type"] == "lifespan.shutdown":
                    return
        if scope["type"] != "http":
            return

        async def guarded_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers.setdefault("Cache-Control", "no-store")
            await send(message)
        response = await self._answer(scope, receive, guarded_send)
        if response is not None:
            await response(scope, receive, guarded_send)

    async def _answer(self, scope, receive, send):
        method, path, headers = scope["method"], scope["path"], Headers(scope=scope)
        if method in ("GET", "HEAD") and path == "/":
            return HTMLResponse(self.page, headers=PAGE_HEADERS)
        if method in ("GET", "HEAD") and path == "/healthz":
            return PlainTextResponse("ok")
        if method == "GET" and path == "/robots.txt":
            return PlainTextResponse("User-agent: *\nDisallow: /api/\nDisallow: /t/\n")
        self._forget_old()

        live = LIVE.fullmatch(path) if method == "GET" else None
        if live:
            visitor = next((v for v in self.visitors.values() if secrets.compare_digest(v.key, live[1])), None)
            if visitor is None:
                return _error(404, "This API has expired. The demo keeps them for an hour: generate it again.")
            return await self._forward({**scope, "root_path": f"/t/{live[1]}"}, receive, send, visitor,
                                       job=live[3] not in NOT_A_JOB, headers=headers)

        job = next((j for m, p, j in STUDIO_ROUTES if m == method and p.fullmatch(path)), None)
        if job is None:
            return _error(404, "The demo does not offer this.")
        if method != "GET":
            origin = headers.get("origin")
            if origin and urlsplit(origin).netloc.lower() != headers.get("host", "").lower():
                return _error(403, "Another website may not use the demo.")
        visitor = self.visitors.get(cookie_parser(headers.get("cookie", "")).get(COOKIE, ""))
        if path == "/api/generate":
            body = await _read(receive, 5000)
            try:
                asked = GenerateRequest.model_validate_json(body or b"")
            except ValueError:
                return _error(400, "That request is not valid.")
            if len(asked.url) > 1000 or len(asked.want or {}) > 20:
                return _error(400, "That is too long.")
            asked = asked.model_copy(update={"render_js": False, "browser": "never"})
            receive = _replay(asked.model_dump_json().encode())
            scope = {**scope, "headers": [(b"content-type", b"application/json"), (b"host", b"demo")]}
        elif visitor is None:
            return JSONResponse([]) if path == "/api/sites" else _error(404, "This has expired. Generate it again.")
        elif path.endswith("/export"):
            scope = {**scope, "query_string": _limited_export(scope["query_string"])}
        return await self._forward(scope, receive, send, visitor, job, headers)

    async def _forward(self, scope, receive, send, visitor: Visitor | None, job: bool, headers: Headers):
        if job:
            if visitor and visitor.busy:
                return _error(429, "Your last request is still running. Wait for it to finish.")
            if self.jobs >= MAX_JOBS:
                return _error(503, "The demo is busy right now. Try again in a few seconds.")
            if not self.rate.allow(self._address(scope, headers)):
                return _error(429, f"That is all the demo allows for now. Try again later. {FULL_VERSION}")
        new = visitor is None
        if new:
            visitor = Visitor(self.shared)
        visitor.used = time.monotonic()

        async def with_visitor(message):
            if message["type"] == "http.response.start" and not scope["root_path"]:
                out = MutableHeaders(scope=message)
                out["X-Demo-Base"] = f"/t/{visitor.key}"
                if new:
                    https = headers.get("x-forwarded-proto", scope["scheme"]).startswith("https")
                    out.append("Set-Cookie", f"{COOKIE}={visitor.id}; Path=/; Max-Age={KEEP_SECONDS * 6}; HttpOnly; "
                                             f"SameSite=Lax{'; Secure' if https else ''}")
            await send(message)

        if not job:
            await visitor.studio.app(scope, receive, with_visitor)
            return None
        if new:
            self.visitors[visitor.id] = visitor
        visitor.busy = True
        self.jobs += 1
        visitor.budget.restart()
        try:
            await visitor.studio.app(scope, receive, with_visitor)
        finally:
            visitor.busy = False
            self.jobs -= 1
            visitor.used = time.monotonic()
            self.visitors.move_to_end(visitor.id) if visitor.id in self.visitors else None
            visitor.drop_oldest()
        return None


def _error(status: int, text: str) -> JSONResponse:
    return JSONResponse({"detail": text}, status_code=status)


async def _read(receive, limit: int) -> bytes | None:
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if len(body) > limit or message["type"] == "http.disconnect":
            return None
        if not message.get("more_body"):
            return body


def _replay(body: bytes):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    return receive


def _limited_export(query: bytes) -> bytes:
    q = {k: v[0] for k, v in parse_qs(query.decode("latin-1")).items()}
    pages = q.get("max_pages", "")
    pages = min(int(pages), EXPORT_PAGES) if re.fullmatch(r"[0-9]{1,6}", pages) else EXPORT_PAGES
    return urlencode({"endpoint": q.get("endpoint", ""), "format": q.get("format", "json"), "max_pages": max(1, pages),
                      "max_items": EXPORT_ITEMS}).encode()


def create_demo() -> Demo:
    # Render puts the visitor's address in this header itself. Elsewhere a visitor could make it up.
    return Demo(address_header="cf-connecting-ip" if os.environ.get("RENDER") else None)

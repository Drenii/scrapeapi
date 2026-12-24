"""Fast, polite HTTP fetching.

Speed comes from: HTTP/2 and keep-alive (one connection, many requests), compressed
transfers (gzip/brotli), several requests in flight per host, and a cache. Politeness
comes from: robots.txt (including Crawl-delay), a minimum gap between requests to the
same host, and backing off when a site answers 429/503 with Retry-After.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .spec import Settings


class BlockedByRobots(Exception):
    """The site's robots.txt disallows fetching this URL."""


class BlockedBySite(Exception):
    """The site's bot protection (Cloudflare, DataDome, ...) refused an automated client."""


class RateLimited(Exception):
    """The site kept answering 429 'Too Many Requests' after backing off."""


def _bot_wall(r: httpx.Response) -> str | None:
    if r.status_code not in (401, 403, 429, 503):
        return None
    h = {k.lower(): v.lower() for k, v in r.headers.items()}
    head = r.text[:5000].lower() if r.content else ""
    if "cf-mitigated" in h or ("cloudflare" in h.get("server", "") and "challenge" in head):
        return "Cloudflare"
    if "x-datadome" in h or "datadome" in h.get("set-cookie", ""):
        return "DataDome"
    if "_abck" in h.get("set-cookie", "") or "akamai" in h.get("server", ""):
        return "Akamai"
    if "px-captcha" in head or "perimeterx" in head:
        return "PerimeterX"
    return None


@dataclass
class Page:
    url: str
    """Final URL after redirects."""
    html: str
    """The body as text (HTML or JSON)."""
    content_type: str = "text/html"
    status: int = 200
    elapsed: float = 0.0
    size: int = 0
    raw: bytes = b""
    """The body as bytes (for XML and gzip)."""

    @property
    def is_json(self) -> bool:
        if "json" in self.content_type:
            return True
        s = self.html.lstrip()[:1]
        return s in ("{", "[") and not self.html.lstrip().startswith("{%")

    def json(self):
        return json.loads(self.html)


def outside_event_loop(work):
    """Run `work()` where Playwright's simple interface is allowed: notebooks (Jupyter, Colab) already
    run an event loop in the main thread, so there it goes to a thread of its own."""
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return work()
    from concurrent.futures import ThreadPoolExecutor
    policy = None
    if sys.platform == "win32":  # Jupyter picks a kind of loop that cannot start programs such as a browser
        policy = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(work).result()
    finally:
        if policy is not None:
            asyncio.set_event_loop_policy(policy)


def _verify():
    """Certificates to trust: the system's own on Windows and macOS, so that HTTPS also works behind
    antivirus programs and company proxies that add a certificate there. Elsewhere httpx's default."""
    if sys.platform not in ("win32", "darwin"):
        return True
    try:
        import ssl

        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return True


def _has_http2() -> bool:
    try:
        import h2  # noqa: F401
        return True
    except ImportError:
        return False


class _HostGate:
    """Limits in-flight requests and spaces request starts for one host."""

    def __init__(self, concurrency: int):
        self.slots = threading.BoundedSemaphore(max(1, concurrency))
        self.lock = threading.Lock()
        self.next_start = 0.0
        self.min_gap = 0.0  # raised when the site asks us to slow down

    def wait_turn(self, gap: float) -> None:
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next_start)
            self.next_start = start + max(gap, self.min_gap)
        if start > now:
            time.sleep(start - now)

    def slow_down(self, gap: float, wait: float) -> None:
        """The site answered 429/503: space every later request further apart, and pause everyone."""
        with self.lock:
            self.min_gap = min(max(self.min_gap * 2, gap * 2, 1.0), 30.0)
            self.next_start = max(self.next_start, time.monotonic() + wait)


class Fetcher:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or Settings()
        self._client = httpx.Client(
            headers={
                "User-Agent": self.settings.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=self.settings.timeout,
            follow_redirects=True,
            http2=_has_http2(),
            verify=_verify(),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        self._robots: dict[str, RobotFileParser | None] = {}
        self._gates: dict[str, _HostGate] = {}
        self._cache: dict[str, tuple[float, Page]] = {}
        self._lock = threading.Lock()
        self.stats = {"requests": 0, "bytes": 0, "cache_hits": 0, "seconds": 0.0}

    # -- robots.txt -------------------------------------------------------
    def _robots_for(self, url: str) -> RobotFileParser | None:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            if origin in self._robots:
                return self._robots[origin]
        parser: RobotFileParser | None = None
        try:
            r = self._client.get(origin + "/robots.txt")
            if r.status_code == 200:
                parser = RobotFileParser()
                parser.parse(r.text.splitlines())
        except httpx.HTTPError:
            parser = None
        with self._lock:
            self._robots[origin] = parser
        return parser

    def allowed(self, url: str) -> bool:
        parser = self._robots_for(url)
        return parser is None or parser.can_fetch(self.settings.user_agent, url)

    def _gap(self, url: str) -> float:
        gap = self.settings.delay
        if self.settings.respect_robots:
            parser = self._robots_for(url)
            crawl_delay = parser.crawl_delay(self.settings.user_agent) if parser else None
            if crawl_delay:
                gap = max(gap, float(crawl_delay))
        return gap

    def _gate(self, host: str) -> _HostGate:
        with self._lock:
            gate = self._gates.get(host)
            if gate is None:
                gate = self._gates[host] = _HostGate(self.settings.concurrency)
            return gate

    # -- fetching ---------------------------------------------------------
    def get(self, url: str, *, method: str = "GET", body: str | None = None,
            headers: dict[str, str] | None = None, check_robots: bool = True) -> Page:
        ttl = self.settings.cache_ttl
        key = url if method == "GET" and not body else f"{method} {url} {body or ''}"
        hit = self._cache.get(key)
        if hit and ttl and time.monotonic() - hit[0] < ttl:
            self.stats["cache_hits"] += 1
            return hit[1]
        if check_robots and self.settings.respect_robots and not self.allowed(url):
            raise BlockedByRobots(f"robots.txt disallows {url}")
        gate = self._gate(urlsplit(url).netloc)
        with gate.slots:
            gap = self._gap(url)
            for attempt in range(self.settings.retries + 1):
                gate.wait_turn(gap)
                t0 = time.monotonic()
                if self.settings.render_js and method == "GET":
                    page = self._render(url)
                    break
                extra = dict(headers or {})
                if body is not None:
                    extra.setdefault("Content-Type", "application/json")
                r = self._client.request(method, url, content=body.encode() if body is not None else None,
                                         headers=extra or None)
                wall = _bot_wall(r)
                if wall:
                    raise BlockedBySite(
                        f"{urlsplit(url).netloc} blocks automated access ({wall} answered {r.status_code}). "
                        "The site has chosen to keep programs like this out, so it can't be turned into an "
                        "API. Check whether it offers an official API, a data feed or an affiliate "
                        "programme instead."
                    )
                if r.status_code in (429, 502, 503, 504):
                    if r.status_code in (429, 503):
                        gate.slow_down(gap, self._retry_after(r, attempt))
                    if attempt < self.settings.retries:
                        if r.status_code not in (429, 503):
                            time.sleep(self._retry_after(r, attempt))
                        continue
                    if r.status_code == 429:
                        raise RateLimited(
                            f"{urlsplit(url).netloc} is asking for fewer requests (429 Too Many Requests) and "
                            f"still refused after {self.settings.retries} slower retries. Wait a few minutes, "
                            "or lower 'concurrency' / raise 'delay' in the spec's settings."
                        )
                r.raise_for_status()
                page = self._to_page(r, time.monotonic() - t0)
                break
        with self._lock:
            self.stats["requests"] += 1
            self.stats["bytes"] += page.size
            self.stats["seconds"] += page.elapsed
        if ttl:
            self._cache[key] = (time.monotonic(), page)
        return page

    def try_get(self, url: str, **kwargs) -> Page | None:
        """get(), but None for 4xx/5xx answers and refused URLs (used when probing for APIs)."""
        try:
            return self.get(url, **kwargs)
        except (httpx.HTTPStatusError, BlockedByRobots):
            return None

    def robots_sitemaps(self, url: str) -> list[str]:
        parser = self._robots_for(url)
        return list(parser.site_maps() or []) if parser else []

    @staticmethod
    def _retry_after(r: httpx.Response, attempt: int) -> float:
        value = r.headers.get("retry-after", "")
        if value.isdigit():
            return min(float(value), 60.0)
        return min(2.0 ** (attempt + 1), 30.0)

    @staticmethod
    def _to_page(r: httpx.Response, elapsed: float) -> Page:
        ctype = r.headers.get("content-type", "").lower()
        if "charset" in ctype:
            text = r.text
        else:  # no declared charset: UTF-8 is far more likely than Latin-1
            try:
                text = r.content.decode("utf-8")
            except UnicodeDecodeError:
                text = r.text
        return Page(url=str(r.url), html=text, content_type=ctype or "text/html",
                    status=r.status_code, elapsed=elapsed, size=len(r.content), raw=r.content)

    def _render(self, url: str) -> Page:
        return outside_event_loop(lambda: self._render_page(url))

    def _render_page(self, url: str) -> Page:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "render_js needs Playwright: pip install 'scrapeapi[render]' && playwright install chromium"
            ) from e
        t0 = time.monotonic()
        with sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                page = browser.new_page(user_agent=self.settings.user_agent)
                page.goto(url, wait_until="networkidle", timeout=self.settings.timeout * 1000)
                html = page.content()
                return Page(url=page.url, html=html, elapsed=time.monotonic() - t0, size=len(html))
            finally:
                browser.close()

    def close(self) -> None:
        self._client.close()

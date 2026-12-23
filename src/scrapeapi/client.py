"""Python client: call a site's generated endpoints like functions."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any, Iterator, Union
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import httpx

from .extract import extract, extract_page, parse, parse_sitemap, select, set_path
from .fetch import Fetcher
from .spec import EndpointSpec, SiteSpec

PAGE_VARS = ("{page}", "{offset}", "{page0}")


def _host(url: str) -> str:
    h = (urlsplit(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


class _Blank(dict):
    def __missing__(self, key):
        return ""


def _drop_empty_query(url: str) -> str:
    """'?q=&page=2' -> '?page=2': optional params that were not given leave no trace."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    raw = [p for p in parts.query.split("&") if p and not p.endswith("=")]
    return urlunsplit(parts._replace(query="&".join(raw)))


class Site:
    """A website, used as an API.

    >>> site = Site.load("books.yaml")
    >>> site.products(page=2)          # -> list of dicts
    >>> site.product(url="https://...")  # -> dict
    """

    def __init__(self, spec: Union[SiteSpec, str, Path], fetcher: Fetcher | None = None):
        self.spec = spec if isinstance(spec, SiteSpec) else SiteSpec.load(spec)
        self.fetcher = fetcher or Fetcher(self.spec.settings)

    @classmethod
    def load(cls, path: Union[str, Path]) -> "Site":
        return cls(SiteSpec.load(path))

    @property
    def endpoints(self) -> list[str]:
        return list(self.spec.endpoints)

    def __getattr__(self, name: str):
        spec = self.__dict__.get("spec")
        if spec is not None and name in spec.endpoints:
            return partial(self.call, name)
        raise AttributeError(name)

    def __dir__(self):
        return list(super().__dir__()) + self.endpoints

    # -- calling -------------------------------------------------------------
    def resolve_params(self, ep: EndpointSpec, given: dict[str, Any]) -> dict[str, Any]:
        unknown = set(given) - set(ep.params)
        if unknown:
            raise ValueError(f"unknown parameter(s): {', '.join(sorted(unknown))}")
        values: dict[str, Any] = {}
        for name, p in ep.params.items():
            v = given.get(name, p.default)
            if v is None or v == "":
                if p.required:
                    raise ValueError(f"missing required parameter: {name}")
                continue
            if p.type == "int":
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    raise ValueError(f"{name} must be a whole number")
                if name == "page" and v < 1:
                    raise ValueError("page must be 1 or more")
            elif p.type == "url":
                v = urljoin(self.spec.base_url, str(v))
                if _host(v) != _host(self.spec.base_url):
                    raise ValueError(f"{name} must be a URL on {_host(self.spec.base_url)}")
            values[name] = v
        return values

    def _url(self, ep: EndpointSpec, values: dict[str, Any]) -> str:
        fmt = _Blank({k: quote(str(v), safe="") if ep.params[k].type == "str" else v for k, v in values.items()})
        if "page" in values:
            fmt["page0"] = values["page"] - 1
            fmt["offset"] = (values["page"] - 1) * (ep.page_size or 0)
        elif any(v in ep.url for v in PAGE_VARS):
            fmt.update(page=1, page0=0, offset=0)
        url = urljoin(self.spec.base_url, ep.url.format_map(fmt))
        return _drop_empty_query(url)

    def build_url(self, endpoint: str, **params) -> str:
        ep = self.spec.endpoints[endpoint]
        return self._url(ep, self.resolve_params(ep, params))

    def _body(self, ep: EndpointSpec, values: dict[str, Any]) -> str | None:
        if ep.body is None or not ep.body_page_path:
            return ep.body
        n = values.get("page", 1)
        number = {"page": n, "page0": n - 1, "offset": (n - 1) * (ep.page_size or 0)}[ep.body_page_kind]
        doc = json.loads(ep.body)
        set_path(doc, ep.body_page_path, number)
        return json.dumps(doc)

    def _sitemap(self, ep: EndpointSpec, values: dict[str, Any]) -> list[dict]:
        """All entries of the sitemap, following sitemap indexes (in parallel)."""
        entries: list[dict] = []
        todo, seen = [self._url(ep, {})], set()
        with ThreadPoolExecutor(max_workers=max(1, self.spec.settings.concurrency)) as pool:
            while todo and len(seen) < 500:
                batch = [u for u in dict.fromkeys(todo) if u not in seen][:50]
                seen.update(batch)
                todo = []
                for page in pool.map(lambda u: self.fetcher.try_get(u), batch):
                    if page is None:
                        continue
                    kind, found = parse_sitemap(page.raw or page.html)
                    if kind == "index":
                        todo += [e["url"] for e in found]
                    else:
                        entries += found
        match = values.get("match")
        if match:
            try:
                rx = re.compile(match)
                entries = [e for e in entries if rx.search(e["url"])]
            except re.error:
                entries = [e for e in entries if match in e["url"]]
        size = ep.page_size or 1000
        start = (values.get("page", 1) - 1) * size
        return entries[start:start + size]

    def call(self, endpoint: str, **params):
        if endpoint not in self.spec.endpoints:
            raise KeyError(f"no endpoint {endpoint!r}; available: {', '.join(self.endpoints)}")
        ep = self.spec.endpoints[endpoint]
        values = self.resolve_params(ep, params)
        if ep.source == "sitemap":
            return self._sitemap(ep, {**values, "match": params.get("match")})
        url = self._url(ep, values)
        page_no = values.get("page", 1)
        try:
            page = self.fetcher.get(url, method=ep.method, body=self._body(ep, values), headers=ep.headers or None)
        except httpx.HTTPStatusError as e:
            # past the last page many APIs answer 400/404 instead of an empty list
            if ep.items and page_no > 1 and e.response.status_code in (400, 404, 410):
                return []
            raise
        if ep.source == "html" and "page" in values and not any(v in ep.url for v in PAGE_VARS) and ep.next_page:
            doc = parse(page.html, page.url)
            for _ in range(page_no - 1):  # no {page} in the URL: walk "next" links instead
                nxt = self._next_url(ep, doc)
                if not nxt:
                    return []
                page = self.fetcher.get(nxt)
                doc = parse(page.html, page.url)
            return extract(ep, doc)
        return extract_page(ep, page)

    def iterate(self, endpoint: str, max_pages: int | None = None, **params) -> Iterator[dict]:
        """Yield the items of every page of a list endpoint.

        Page-numbered endpoints are fetched several pages at a time (up to the
        `concurrency` setting), still spaced by `delay` so the site isn't flooded.
        """
        ep = self.spec.endpoints[endpoint]
        if not ep.items:
            raise ValueError(f"{endpoint} is not a list endpoint")
        if any(v in ep.url for v in PAGE_VARS) or ep.body_page_path or ep.source == "sitemap":
            yield from self._iterate_numbered(endpoint, ep, max_pages, params)
            return
        if "page" in ep.params and ep.next_page:
            yield from self._iterate_next_links(endpoint, ep, max_pages, params)
            return
        yield from self.call(endpoint, **params)

    def _iterate_numbered(self, endpoint, ep, max_pages, params):
        start = int(params.pop("page", 1))
        width = max(1, self.spec.settings.concurrency)
        page, done, previous = start, 0, None
        with ThreadPoolExecutor(max_workers=width) as pool:
            while max_pages is None or done < max_pages:
                batch = [page + i for i in range(width if max_pages is None else min(width, max_pages - done))]
                results = list(pool.map(lambda p: self.call(endpoint, page=p, **params), batch))
                for rows in results:
                    if not rows or rows == previous:  # empty, or the site ignores the page number
                        return
                    previous = rows
                    yield from rows
                    if ep.page_size and len(rows) < ep.page_size:
                        return  # a short page is the last one
                page += len(batch)
                done += len(batch)

    def crawl(self, max_items: int | None = None, max_pages: int | None = None) -> Iterator[dict]:
        """Everything: walk the list (or the sitemap), then fetch every item's details in parallel.

        Each yielded record is the list item merged with its detail record.
        """
        c = self.spec.crawl
        if c is None:
            raise ValueError("this API has no crawl setup (no detail endpoint to fill in)")
        if c.list:
            rows: Iterator[dict] = self.iterate(c.list, max_pages=max_pages)
        elif c.sitemap:
            params = {"match": c.url_pattern} if c.url_pattern else {}
            rows = ({c.field: e["url"]} for e in self.iterate(c.sitemap, max_pages=max_pages, **params))
        else:
            raise ValueError("crawl needs a list endpoint or a sitemap")

        def detail(row):
            key = row.get(c.field) if isinstance(row, dict) else None
            if key in (None, ""):
                return row
            try:
                extra = self.call(c.detail, **{c.param: key})
            except Exception as e:  # one broken item must not stop the crawl
                return {**row, "_error": f"{type(e).__name__}: {e}"}
            if not isinstance(extra, dict):
                return {**row, "detail": extra}
            return {**row, **{k: v for k, v in extra.items() if v not in (None, [], {}, "")}}

        width = max(1, self.spec.settings.concurrency)
        done = 0
        with ThreadPoolExecutor(max_workers=width) as pool:
            batch: list = []
            for row in rows:
                batch.append(row)
                if len(batch) >= width * 4:
                    for out in pool.map(detail, batch):
                        yield out
                        done += 1
                        if max_items and done >= max_items:
                            return
                    batch = []
            for out in pool.map(detail, batch):
                yield out
                done += 1
                if max_items and done >= max_items:
                    return

    def _iterate_next_links(self, endpoint, ep, max_pages, params):
        params.pop("page", None)
        url = self._url(ep, self.resolve_params(ep, params))
        seen, visited = 0, set()
        while url and url not in visited and (max_pages is None or seen < max_pages):
            visited.add(url)
            page = self.fetcher.get(url)
            doc = parse(page.html, page.url)
            rows = extract(ep, doc)
            if not rows:
                return
            yield from rows
            seen += 1
            url = self._next_url(ep, doc)

    def _next_url(self, ep: EndpointSpec, doc) -> str | None:
        if not ep.next_page:
            return None
        got = select(doc.root, ep.next_page)
        href = got[0].get("href") if got else None
        return urljoin(doc.url, href) if href else None

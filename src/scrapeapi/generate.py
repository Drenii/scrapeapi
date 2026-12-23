"""Generate an API spec from nothing but a URL.

The generator finds every format the site serves its data in, and reads from the fastest:

    the site's own API (JSON URL / OpenAPI)
    > platform APIs (Shopify, WooCommerce, WordPress)
    > the hidden API a JavaScript page calls (found by watching it in a browser once)
    > JSON embedded in the page (Next.js, state variables, JSON-LD)
    > HTML scraping

The RSS/Atom feed and the sitemap are added as extra endpoints when the site has them,
and a crawl setup (list -> every item's details) is added when there is a detail endpoint.
"""
from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urljoin, urlsplit

from . import discover
from .detect import find_detail, find_listing, find_next_link, first_value, page_template
from .extract import parse, select
from .fetch import Fetcher, Page
from .spec import CrawlSpec, EndpointSpec, FormatInfo, ParamSpec, Settings, SiteSpec

PRIORITY = ["openapi", "json", "shopify", "woocommerce", "wordpress", "xhr", "nextjs", "embedded", "html"]


class GenerationError(Exception):
    """No usable data structure was found on the page."""


def _escape(url: str) -> str:
    return url.replace("{", "{{").replace("}", "}}")


def _site_name(url: str) -> str:
    host = (urlsplit(url).hostname or "site").lower()
    host = host[4:] if host.startswith("www.") else host
    return re.sub(r"[^a-z0-9]+", "_", host).strip("_")


def _add_pagination(ep: EndpointSpec, page: Page, doc) -> None:
    nxt = find_next_link(doc)
    if not nxt:
        return
    next_sel, next_url = nxt
    template = page_template(page.url, next_url)
    ep.params["page"] = ParamSpec(type="int", default=1, description="Page number, starting at 1")
    if template:
        ep.url = template
    elif ep.source == "html":
        ep.next_page = next_sel
    else:
        del ep.params["page"]


def _html_found(page: Page, doc, listing) -> discover.Found | None:
    if not listing:
        return None
    plural = "products" if "price" in listing.fields else "items"
    ep = EndpointSpec(description=f"{plural.capitalize()} ({listing.count} per page), read from the HTML of {page.url}",
                      url=_escape(page.url), items=listing.items_selector, fields=listing.fields)
    _add_pagination(ep, page, doc)
    parts = urlsplit(page.url)
    return discover.Found("html", {plural: ep}, "The HTML layout, read with CSS selectors.",
                          f"{parts.scheme}://{parts.netloc}", listing.count)


def _html_detail(doc, listing, fetcher: Fetcher, singular: str, plural: str) -> EndpointSpec | None:
    """Visit the first item's page and build a detail endpoint from it."""
    link_field = listing.fields.get("url") if listing else None
    if not link_field:
        return None
    detail_url = first_value(doc, listing.items_selector, link_field)
    if not detail_url:
        return None
    try:
        dpage = fetcher.get(detail_url)
    except Exception:
        return None
    fields, jsonld = find_detail(parse(dpage.html, dpage.url))
    if len(fields) < 2 and not jsonld:
        return None
    return EndpointSpec(
        description=f"One {singular} with all its details, by the 'url' value from /{plural}",
        url="{url}", params={"url": ParamSpec(type="url", required=True, description=f"Link to the {singular} page")},
        fields=fields, jsonld=jsonld,
    )


def _crawl_for(endpoints: dict[str, EndpointSpec], sitemap_ep: str | None, item_urls: list[str]) -> CrawlSpec | None:
    # feeds hold only the latest few entries and the sitemap is not a record list: neither is "everything"
    lists = {n: e for n, e in endpoints.items() if e.items and e.source not in ("sitemap", "feed")
             and not any(p.required for p in e.params.values())}
    for dname, d in endpoints.items():
        required = [p for p, s in d.params.items() if s.required]
        if d.items or len(required) != 1:
            continue
        param = required[0]
        for lname, l in lists.items():
            if param in l.fields and set(d.fields) - set(l.fields):
                return CrawlSpec(list=lname, detail=dname, param=param, field=param)
        if sitemap_ep and d.params[param].type == "url":
            return CrawlSpec(detail=dname, param=param, field="url", sitemap=sitemap_ep,
                             url_pattern=discover.url_pattern(item_urls))
    return None


def generate(
    url: str,
    *,
    name: str | None = None,
    settings: Settings | None = None,
    fetcher: Fetcher | None = None,
    follow_detail: bool = True,
    html_only: bool = False,
    browser: Literal["auto", "always", "never"] = "auto",
) -> SiteSpec:
    """Visit `url`, find every format the site serves its data in, and build an API on the fastest.

    `spec.kind` says which source was chosen, `spec.note` why, and `spec.formats` lists them all.
    `html_only=True` skips the search (useful to compare speeds). `browser` controls the
    headless-browser look for hidden APIs: 'auto' only when the page itself has no data.
    """
    settings = settings or Settings()
    fetcher = fetcher or Fetcher(settings)
    page = fetcher.get(url)
    parts = urlsplit(page.url)
    base_url = f"{parts.scheme}://{parts.netloc}"
    found: dict[str, discover.Found] = {}

    def add(f: discover.Found | None) -> None:
        if f and f.kind not in found:
            found[f.kind] = f

    # 1. the URL is an API already, or the site links its API description
    if not html_only:
        if page.is_json:
            add(discover.from_json_url(page))
        else:
            for spec_url in discover.find_openapi_url(page):
                sp = fetcher.try_get(spec_url)
                if sp is not None and sp.is_json:
                    add(discover.from_json_url(sp))
                    if "openapi" in found:
                        break

    doc = listing = None
    if not page.is_json:
        doc = parse(page.html, page.url)
        listing = find_listing(doc)
        add(_html_found(page, doc, listing))
        if not html_only:
            # 2. platform APIs (one request each, only when the page shows the platform)
            for finder in (discover.shopify, discover.woocommerce, discover.wordpress):
                f = finder(page, fetcher)
                add(f)
                if f:
                    break
            # 3. embedded JSON (no request: it is in the page we have)
            try:
                emb = discover.embedded(page, listing.count if listing else 0)
            except Exception:  # odd scripts must never stop generation
                emb = None
            if emb:
                ep = next(iter(emb.endpoints.values()))
                _add_pagination(ep, page, doc)
                add(emb)
            # 4. the hidden API of a JavaScript page
            nothing_on_page = not any(k in found for k in ("html", "nextjs", "embedded")) or \
                (listing is not None and listing.count < 3)
            fast_found = any(k in found for k in PRIORITY[:5])
            want_browser = browser == "always" or (browser == "auto" and nothing_on_page and not fast_found)
            if want_browser and discover.browser_available() and fetcher.allowed(page.url):
                try:
                    captured = discover.capture_requests(page.url, settings.user_agent, settings.timeout)
                    add(discover.from_captured(captured, page.url, fetcher))
                except Exception:
                    pass
            # extras: feed and sitemap
            add(discover.feed(page, fetcher))
            add(discover.sitemap(page, fetcher))

    chosen = next((found[k] for k in PRIORITY if k in found), None)
    if chosen is None and doc is not None:
        fields, jsonld = find_detail(doc)
        if len(fields) >= 2 or jsonld:
            chosen = discover.Found("html", {"page": EndpointSpec(
                description="Fields from a single page", url="{url}",
                params={"url": ParamSpec(type="url", default=page.url, description="Page to read")},
                fields=fields, jsonld=jsonld)}, "A single page: reading its title, price and details from the HTML.")
    if chosen is None:
        if "feed" in found or "sitemap" in found:
            chosen = found.get("feed") or found["sitemap"]
        else:
            hint = "" if discover.browser_available() else " If the page is built with JavaScript, install the " \
                "browser support (pip install playwright; playwright install chromium) and try again."
            raise GenerationError(f"Could not find any data on {page.url}.{hint}")

    endpoints = dict(chosen.endpoints)
    base_url = chosen.base_url or base_url
    note = chosen.note
    if chosen.kind == "html" and not any(k in found for k in PRIORITY[:-1]):
        note = "No API or data inside the page found: reading the HTML layout with CSS selectors."

    # a detail endpoint from the HTML item pages, when the chosen source has none
    has_detail = any(not e.items and any(p.required for p in e.params.values()) for e in endpoints.values())
    if follow_detail and not has_detail and listing and chosen.kind in ("html", "nextjs", "embedded"):
        plural = next(iter(endpoints))
        singular = "product" if plural == "products" else "item"
        d = _html_detail(doc, listing, fetcher, singular, plural)
        if d and singular not in endpoints:
            endpoints[singular] = d

    for extra in ("feed", "sitemap"):
        if extra == "feed" and chosen.kind == "wordpress":
            continue  # the REST API already has every post
        if extra in found and found[extra] is not chosen and extra not in endpoints:
            endpoints.update(found[extra].endpoints)

    item_urls = []
    if listing and doc is not None and "url" in listing.fields:
        for item in select(doc.root, listing.items_selector)[:20]:
            got = select(item, listing.fields["url"].selector)
            if got and got[0].get(listing.fields["url"].attr or "href"):
                item_urls.append(urljoin(doc.url, got[0].get(listing.fields["url"].attr or "href")))
    crawl = _crawl_for(endpoints, "sitemap" if "sitemap" in endpoints else None, item_urls)

    formats = [FormatInfo(kind=f.kind, note=f.note, items_per_request=f.items_per_request, used=f is chosen)
               for f in sorted(found.values(), key=lambda f: PRIORITY.index(f.kind) if f.kind in PRIORITY else 99)]
    if chosen.kind not in found:
        formats.insert(0, FormatInfo(kind=chosen.kind, note=chosen.note, used=True))
    return SiteSpec(name=name or _site_name(page.url), base_url=base_url, source=url, kind=chosen.kind,
                    note=note, formats=formats, crawl=crawl, settings=settings, endpoints=endpoints)

"""The API spec: a small, human-editable description of a website's "API".

A spec is generated automatically by :func:`scrapeapi.generate`, saved as YAML,
and can be hand-tuned afterwards. Both the Python client and the REST server
are driven entirely by it.

An endpoint reads one of these sources:

- ``html``: CSS/XPath selectors over the page (the fallback for any site)
- ``json``: a JSON API: the site's own, a platform API such as Shopify's, or the hidden
  API a JavaScript page calls (found by watching the page in a browser once)
- ``embedded``: JSON embedded in the page (Next.js ``__NEXT_DATA__``, JSON-LD, ...)
- ``feed``: an RSS/Atom feed
- ``sitemap``: the site's sitemap.xml: the address of every page
- ``csv``, ``jsonl``, ``xml``: a data file
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional, Union

import yaml
from pydantic import BaseModel, Field, model_validator

from ._version import __version__

DEFAULT_USER_AGENT = f"Mozilla/5.0 (compatible; scrapeapi/{__version__}; +https://github.com/Drenii/scrapeapi)"

FieldType = Literal["text", "url", "image", "price", "number", "rating", "table", "html", "raw"]
SourceType = Literal["html", "json", "embedded", "feed", "sitemap", "csv", "jsonl", "xml"]


class FieldSpec(BaseModel):
    """How to pull one value out of a page (or out of one list item)."""

    selector: Optional[str] = None
    """HTML sources: CSS selector, or XPath if it starts with './', '/' or '('."""
    attr: Optional[str] = None
    """HTML sources: attribute to read (e.g. 'href'). Omit to read the element's text."""
    path: Optional[str] = None
    """JSON sources: dotted path inside the item, e.g. 'variants.0.price' or 'images.*.src'."""
    type: FieldType = "text"
    many: bool = False
    """Return every match as a list instead of only the first."""
    template: Optional[str] = None
    """Format the value into a string first, e.g. '/products/{}' for a slug."""
    divide: Optional[int] = None
    """Divide numbers by this (prices in cents: 100)."""
    currency: Optional[str] = None
    """Currency code for prices that come without one."""
    currency_path: Optional[str] = None
    """JSON sources: path to the item's currency code."""

    @model_validator(mode="after")
    def _has_location(self):
        if self.selector is None and self.path is None:
            raise ValueError("a field needs a 'selector' (HTML) or a 'path' (JSON)")
        return self


class ParamSpec(BaseModel):
    type: Literal["int", "str", "url"] = "str"
    default: Optional[Union[int, str]] = None
    required: bool = False
    description: str = ""
    examples: Optional[list[str]] = None
    """Values that work, seen on the site."""


class EndpointSpec(BaseModel):
    description: str = ""
    source: SourceType = "html"
    url: str
    """URL template. {param} placeholders are filled from the call's params; list endpoints
    can also use {offset} = (page-1)*page_size and {page0} = page-1."""
    method: Literal["GET", "POST"] = "GET"
    body: Optional[str] = None
    """POST body (JSON text), sent as captured from the site's own page."""
    body_page_path: Optional[str] = None
    """Dotted path of the paging number inside the JSON body, e.g. 'variables.page'."""
    body_page_kind: Literal["page", "page0", "offset"] = "page"
    headers: dict[str, str] = Field(default_factory=dict)
    """Extra request headers the site's page sends (public keys only, never cookies)."""
    params: dict[str, ParamSpec] = Field(default_factory=dict)
    items: Optional[str] = None
    """List endpoints. HTML: selector of the repeated element. JSON: path to the list ('$' = root)."""
    root: Optional[str] = None
    """JSON object endpoints: path to the object (omit for the whole document)."""
    embedded: Optional[str] = None
    """Embedded sources: CSS selector of the <script> holding the JSON, or 'var:NAME' for
    `window.NAME = {...}` assignments."""
    fields: dict[str, FieldSpec] = Field(default_factory=dict)
    """No fields on a JSON source: items are returned as they are."""
    page_size: Optional[int] = None
    next_page: Optional[str] = None
    """HTML sources: selector of the 'next page' link, used when the URL has no {page}."""
    jsonld: Optional[str] = None
    """HTML sources: schema.org type (e.g. 'Product') whose JSON-LD is added as 'structured'."""


class CrawlSpec(BaseModel):
    """How to fetch everything: walk a list endpoint (or the sitemap), then each item's details."""

    list: Optional[str] = None
    """List endpoint to walk."""
    detail: str
    """Object endpoint called once per item."""
    param: str
    """The detail endpoint's parameter..."""
    field: str
    """...filled from this field of each list item."""
    sitemap: Optional[str] = None
    """Sitemap endpoint, used when there is no list endpoint."""
    url_pattern: Optional[str] = None
    """Regex that item URLs in the sitemap match."""


class FormatInfo(BaseModel):
    """A way the site serves its data, as found by the generator."""

    kind: str
    note: str = ""
    items_per_request: Optional[int] = None
    used: bool = False


class Settings(BaseModel):
    delay: float = 0.5
    """Minimum seconds between two requests to the same host (robots.txt Crawl-delay wins if larger)."""
    concurrency: int = 4
    """Requests allowed in flight at once to the same host."""
    timeout: float = 20.0
    retries: int = 3
    """Retries on 429/5xx answers, waiting as long as the site's Retry-After asks."""
    respect_robots: bool = True
    render_js: bool = False
    """Render pages in a headless browser (needs: pip install scrapeapi[render])."""
    user_agent: str = DEFAULT_USER_AGENT
    cache_ttl: int = 300
    """Seconds to reuse a fetched page. 0 disables the cache."""


class FieldBaseline(BaseModel):
    filled: float
    """Share of items that had a value, 0 to 1."""
    kind: Optional[str] = None
    varies: bool = False
    """Whether items had different values."""
    samples: Optional[list[str]] = None
    """A few of the values: `scrapeapi heal` recognises a moved field by them."""


class EndpointBaseline(BaseModel):
    items: int
    params: dict[str, Union[int, str]] = Field(default_factory=dict)
    """Parameters that worked, reused when no list endpoint can supply fresh ones."""
    fields: dict[str, FieldBaseline] = Field(default_factory=dict)


class Baseline(BaseModel):
    """What the endpoints returned when they were known to work. `scrapeapi check` compares with it."""

    date: str
    endpoints: dict[str, EndpointBaseline] = Field(default_factory=dict)


class SiteSpec(BaseModel):
    name: str
    base_url: str
    source: Optional[str] = None
    """The URL the API was generated from."""
    kind: str = "html"
    """How the data is read, e.g. 'shopify', 'woocommerce', 'wordpress', 'openapi', 'json',
    'nextjs', 'embedded', 'html'."""
    note: Optional[str] = None
    """Why this source was chosen."""
    formats: list[FormatInfo] = Field(default_factory=list)
    """Every way the site serves its data that the generator found."""
    crawl: Optional[CrawlSpec] = None
    settings: Settings = Field(default_factory=Settings)
    endpoints: dict[str, EndpointSpec]
    baseline: Optional[Baseline] = None

    @classmethod
    def load(cls, path: Union[str, Path]) -> "SiteSpec":
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(data)

    def to_yaml(self) -> str:
        data = self.model_dump(exclude_none=True)
        for ep in data["endpoints"].values():
            for key in ("description", "params", "fields"):
                if not ep.get(key):
                    ep.pop(key, None)
            if ep.get("source") == "html":
                ep.pop("source")
            if ep.get("method") == "GET":
                ep.pop("method")
            if ep.get("body_page_kind") == "page" and not ep.get("body_page_path"):
                ep.pop("body_page_kind")
            if not ep.get("headers"):
                ep.pop("headers", None)
            for p in ep.get("params", {}).values():
                if not p.get("required"):
                    p.pop("required", None)
                if not p.get("description"):
                    p.pop("description", None)
            for f in ep.get("fields", {}).values():
                if f.get("type") == "text":
                    f.pop("type")
                if not f.get("many"):
                    f.pop("many", None)
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120)

    def save(self, path: Union[str, Path]) -> None:
        Path(path).write_text(self.to_yaml(), encoding="utf-8")

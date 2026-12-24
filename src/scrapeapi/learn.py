"""Study a website and design an API for it.

`generate` looks at one page. `learn` looks at the site: it follows links to a small sample of
pages, sorts them by the shape of their addresses (/category/*, /product/*, /author/*), compares
the pages of each shape, and decides what each shape is:

- a list (its pages hold items that lead to other pages) becomes `products_by_category(category)`
- one thing (its pages share a layout, with different values in it) becomes `author(url)`. What
  differs between its pages is data; what is the same on all of them is just the template.

There is no AI model behind this: it learns from the site's own regularities.
"""
from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Literal
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

import httpx

from .detect import (
    BAD_LINK,
    SKIP_TAGS,
    _bad_context,
    _snake,
    article_fields,
    field_name,
    find_detail,
    find_listing,
    find_next_link,
    is_article,
    looks_like_price,
    unique_css,
)
from .extract import Document, extract_field, is_element, own_text, parse, select, text_of
from .fetch import BlockedByRobots, BlockedBySite, Fetcher, Page, RateLimited
from .generate import BrowserFailed, GenerationError, _add_pagination, _crawl_for, _escape, _site_name, generate, no_data_hint
from .spec import EndpointSpec, FieldSpec, FormatInfo, ParamSpec, Settings, SiteSpec

WHOLE_SITE = ("openapi", "shopify", "woocommerce", "wordpress")  # their APIs already cover the site
NOT_PAGES = re.compile(r"\.(?:jpe?g|png|gif|svg|webp|ico|css|js|pdf|zip|gz|mp[34]|avi|docx?|xlsx?|pptx?|exe|dmg|woff2?|xml|"
                       r"json|rss|atom)$", re.I)
# only ever read: never follow a link that could do something
ACTIONS = re.compile(r"log-?(?:in|out)|sign-?(?:in|out|up)|register|account|cart|basket|checkout|delete|remove|unsubscribe|"
                     r"subscribe|vote|flag|report|edit|admin|wp-login|password|download|share|print", re.I)
SAMPLES = 3  # pages compared per shape
MAX_SINGLE = 6  # pages without a pattern (/jobs, /phones) that are looked at
PAGE_NUMBER = re.compile(r"/(?:page|seite|pagina)[/_-]?\d+(?:\.\w+)?/?$", re.I)
KNOWN_GROUPS = {"category", "categories", "tag", "tags", "genre", "genres", "topic", "topics", "collection", "collections",
                "brand", "brands", "author", "authors", "user", "users", "section", "department", "location", "type",
                "year", "archive"}


@dataclass
class Shape:
    """Addresses that look alike: the same parts, with '*' where they differ."""

    parts: tuple[str, ...]
    urls: list[str] = field(default_factory=list)
    pages: list[Document] = field(default_factory=list)
    tried: int = 0

    @property
    def label(self) -> str:
        return "/" + "/".join(self.parts)


@dataclass
class LearnReport:
    spec: SiteSpec
    pages_read: int
    findings: list[tuple[str, int, str]] = field(default_factory=list)
    """(address shape, addresses seen, what it turned out to be)."""


def _segments(url: str) -> tuple[str, ...]:
    return tuple(unquote(s) for s in urlsplit(url).path.split("/") if s)


def _is_slug(s: str) -> bool:
    """Looks like one of many values (an id, a title) rather than a fixed part of the address."""
    stem = re.sub(r"\.\w{2,5}$", "", s)
    return bool(re.search(r"\d", stem)) or stem.count("-") + stem.count("_") >= 2 or len(stem) > 24


def shapes_of(urls: list[str]) -> list[Shape]:
    """Group addresses into shapes, most frequent first."""
    segs = {u: _segments(u) for u in urls}
    keys = {u: list(s) for u, s in segs.items() if s}
    # a part is variable if, with everything else the same, it takes many values
    for _ in range(2):
        varying: dict[tuple, set] = {}
        for u, k in keys.items():
            for i in range(len(k)):
                varying.setdefault((len(k), i, tuple(k[:i]), tuple("*" if _is_slug(x) else x for x in k[i + 1:])),
                                   set()).add(segs[u][i])
        for u, k in keys.items():
            for i in reversed(range(len(k))):
                ctx = (len(k), i, tuple(k[:i]), tuple("*" if _is_slug(x) else x for x in k[i + 1:]))
                n = len(varying.get(ctx, ()))
                # at the top level (/about, /jobs) different words are usually different kinds of pages
                if k[i] != "*" and n >= (3 if _is_slug(segs[u][i]) else 4 if i else 15):
                    k[i] = "*"
    out: dict[tuple, Shape] = {}
    for u, k in keys.items():
        out.setdefault(tuple(k), Shape(tuple(k))).urls.append(u)
    return sorted(out.values(), key=lambda s: -len(s.urls))


def _links(doc: Document, host: str) -> list[str]:
    out = {}
    for a in doc.root.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        try:
            url = urldefrag(urljoin(doc.url, href)).url
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or parts.netloc != host or parts.query:
            continue
        if PAGE_NUMBER.search(parts.path) or NOT_PAGES.search(parts.path) or ACTIONS.search(parts.path) or BAD_LINK.search(href):
            continue
        out[url] = None
    return list(out)


# -- comparing pages of one shape ------------------------------------------------
def template_fields(pages: list[Document]) -> dict[str, FieldSpec]:
    """The fields of a kind of page, learned from two or more examples of it."""
    first = pages[0]
    fields: dict[str, FieldSpec] = {}
    for doc in pages:  # what is recognised by meaning (title, price, ...); any example may have it
        for name, f in find_detail(doc)[0].items():
            fields.setdefault(name, f)
    article = is_article(first, None)
    if article is not None:
        fields.update({k: f for k, f in article_fields(first, article).items() if k not in fields})

    def values(f):
        return [extract_field(p.root, f, p.url) for p in pages]

    def usable(vals):
        present = [repr(v) for v in vals if v not in (None, "", [], {})]
        return len(present) >= max(2, 0.6 * len(pages))

    seen = set()
    for name, f in list(fields.items()):
        vals = values(f)
        varies = len({repr(v) for v in vals}) > 1
        if not usable(vals) or (not varies and name not in ("price", "availability")):
            del fields[name]  # the same on every page: part of the template
        else:
            seen.update(" ".join(str(v).split()) for v in vals)
            if f.selector and not f.attr:  # the plain text of a price, too
                seen.update(text_of(e) for p in pages for e in select(p.root, f.selector)[:1])
    checked, limit = 0, len(fields) + 10
    for el in first.root.iter():
        if len(fields) >= limit or checked >= 250:
            break
        if not is_element(el) or el.tag in SKIP_TAGS or el.tag in ("html", "body", "head", "title"):
            continue
        text = own_text(el)
        if not text or len(text) < 2 or len(el.xpath(".//*")) > 4 or _bad_context(el):
            continue
        if any(a.tag in ("table", "dl") for a in el.iterancestors()) and "specs" in fields:
            continue
        if text_of(el) in seen or _one_of_many(el):
            continue
        checked += 1
        f = FieldSpec(selector=unique_css(el, first.root))
        if f.selector.startswith("/") or f.selector.count("nth-of-type") > 1:
            continue  # only a position: it would point at something else on the next page
        vals = values(f)
        if not all(vals) or len(set(vals)) < 2:
            continue
        if all(looks_like_price(v) for v in vals if v):
            f = f.model_copy(update={"type": "price"})
        base = name = field_name(el)
        k = 2
        while name in fields:
            name, k = f"{base}_{k}", k + 1
        fields[name] = f
        seen.update(v for v in vals if v)
    return fields


def _one_of_many(el) -> bool:
    """Inside a repeated block (related items, comments, paragraphs): not a field of the page itself."""
    cur = el
    while cur is not None and cur.tag not in ("body", "html"):
        parent = cur.getparent()
        if parent is not None:
            same = [c for c in parent if is_element(c) and c.tag == cur.tag and c.get("class") == cur.get("class")]
            if len(same) >= 3:
                return True
        cur = parent
    return False


def _content_share(doc: Document, items_selector: str) -> float:
    """How much of the page's own text (without menus) the list makes up."""
    body = doc.root.find("body")
    total = len(text_of(body)) if body is not None else 0
    menus = sum(len(text_of(e)) for e in doc.root.iter("nav", "header", "footer", "aside"))
    listed = sum(len(text_of(i)) for i in select(doc.root, items_selector))
    return listed / max(1, total - menus)


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("sses") or word.endswith("xes"):
        return word[:-2]
    return word[:-1] if word.endswith("s") and not word.endswith("ss") else word


def _word(shape: Shape) -> str:
    """The word in the address that says what the '*' is: /shop/category/books/* -> category."""
    literals = [p for p in shape.parts if p != "*"]
    known = [p for p in literals if p.lower() in KNOWN_GROUPS]
    before = [p for p, nxt in zip(shape.parts, shape.parts[1:]) if nxt == "*" and p != "*"]
    word = (known or before or literals or [""])[-1]
    word = _snake(re.sub(r"\.\w+$", "", word)) if word else ""
    return "" if word in ("index", "f_", "p", "s", "c", "id", "wiki", "page", "pages", "view") or word.startswith("f_") else word


# -- the study -------------------------------------------------------------------
class _Study:
    def __init__(self, start: Document, fetcher: Fetcher, max_pages: int, max_seconds: float,
                 say: Callable[[str], None]):
        self.fetcher, self.max_pages, self.say = fetcher, max_pages, say
        self.deadline = time.monotonic() + max_seconds
        self.start = start
        self.scope = _segments(start.url)
        if self.scope and re.search(r"\.\w{2,5}$", self.scope[-1]):
            self.scope = self.scope[:-1]  # /shop/index.html is about /shop
        listing = find_listing(start)
        items = select(start.root, listing.items_selector) if listing else []
        self.main_links = {urldefrag(urljoin(start.url, a.get("href"))).url for i in items
                           for a in ([i] if i.tag == "a" else i.iter("a")) if a.get("href")}
        self.host = urlsplit(start.url).netloc
        self.pages: dict[str, Document] = {start.url: start}
        self.links: dict[str, None] = dict.fromkeys(_links(start, self.host))
        self.failed: set[str] = set()
        self.stopped = ""

    def read(self, url: str) -> None:
        if url in self.pages or url in self.failed:
            return
        try:
            page = self.fetcher.get(url)
        except (BlockedBySite, RateLimited) as e:
            self.stopped = str(e)
            return
        except (httpx.HTTPError, BlockedByRobots):
            self.failed.add(url)
            return
        if page.is_json or urlsplit(page.url).netloc != self.host or "html" not in page.content_type:
            self.failed.add(url)
            return
        self.say(f"  read {url}")
        doc = parse(page.html, page.url)
        self.pages[url] = doc
        self.links.update(dict.fromkeys(_links(doc, self.host)))

    def in_scope(self, s: Shape) -> bool:
        """Below the address we were given, or where its list leads to."""
        n = len(self.scope)
        return s.parts[:n] == self.scope or any(_segments(u)[:n] == self.scope for u in s.urls[:3]) \
            or any(u in self.main_links for u in s.urls)

    def explore(self) -> list[Shape]:
        """Read a few pages of every shape; what they link to can reveal more shapes."""
        while len(self.pages) < self.max_pages and not self.stopped and time.monotonic() < self.deadline:
            known = [s for s in shapes_of(list(self.links)) if self.in_scope(s)]
            shapes = [s for s in known if "*" in s.parts and len(s.urls) >= 2]
            # shapes with the fewest pages read first, then the most common
            todo = [(sum(u in self.pages for u in s.urls), -len(s.urls), s) for s in shapes]
            todo = [t for t in todo if t[0] < SAMPLES and any(u not in self.pages and u not in self.failed for u in t[2].urls)
                    and sum(u in self.failed for u in t[2].urls) < SAMPLES]
            if not todo:
                single = [s for s in known if s not in shapes and s.urls[0] not in self.failed]
                unread = [s for s in single if s.urls[0] not in self.pages]
                if not unread or len(single) - len(unread) >= MAX_SINGLE:
                    break
                self.read(unread[0].urls[0])
                continue
            shape = min(todo, key=lambda t: t[:2])[2]
            fresh = [u for u in shape.urls if u not in self.pages and u not in self.failed]
            self.read(fresh[len(fresh) // 2])  # not the first: menus put special pages there
        shapes = [s for s in shapes_of(list(self.links)) if self.in_scope(s)]
        for s in shapes:
            s.pages = [self.pages[u] for u in s.urls if u in self.pages]
        return shapes


def _list_endpoint(shape: Shape, name: str, listing, doc: Document, pages: list[Document]) -> EndpointSpec | None:
    """/category/*/index.html -> an endpoint with a `category` parameter."""
    stars = [i for i, p in enumerate(shape.parts) if p == "*"]
    values = [_segments(u) for u in shape.urls]
    word = _singular(_word(shape)) or "name"
    params: dict[str, ParamSpec] = {}
    path = []
    trailing = "/" if urlsplit(shape.urls[0]).path.endswith("/") else ""
    for i, part in enumerate(shape.parts):
        if i not in stars:
            path.append(_escape(part))
            continue
        pname = word if i == stars[-1] else f"{word}_{stars.index(i) + 1}"
        seen = list(dict.fromkeys(v[i] for v in values))
        endings = {re.search(r"(\.\w{2,5})?$", v).group(0) for v in seen}
        suffix = endings.pop() if len(endings) == 1 else ""
        seen = [v[: len(v) - len(suffix)] if suffix else v for v in seen]
        params[pname] = ParamSpec(type="str", required=True, examples=seen[:20],
                                  description=f"Part of the address, e.g. {', '.join(seen[:3])}")
        path.append("{" + pname + "}" + suffix)
    base = urlsplit(shape.urls[0])
    ep = EndpointSpec(url=f"{base.scheme}://{base.netloc}/{'/'.join(path)}{trailing}", params=params,
                      items=listing.items_selector, fields=listing.fields,
                      description=f"{name.replace('_', ' ').capitalize()} (read from {shape.label})")
    for d in pages:
        nxt = find_next_link(d)
        if nxt:
            ep.next_page = nxt[0]
            ep.params["page"] = ParamSpec(type="int", default=1, description="Page number, starting at 1")
            break
    return ep


def learn(
    url: str,
    *,
    name: str | None = None,
    settings: Settings | None = None,
    fetcher: Fetcher | None = None,
    max_pages: int = 25,
    max_seconds: float = 90,
    browser: Literal["auto", "always", "never"] = "auto",
    say: Callable[[str], None] = lambda text: None,
) -> LearnReport:
    """Read up to `max_pages` pages of the site at `url` and design an API with an endpoint per kind of page."""
    settings = settings or Settings()
    fetcher = fetcher or Fetcher(settings)
    page = fetcher.get(url)
    try:
        spec = generate(url, name=name, settings=settings, fetcher=fetcher, browser=browser)
    except BrowserFailed:
        raise
    except GenerationError:
        spec = None  # e.g. a start page with only links; the pages behind it may hold the data
    if spec and spec.kind in WHOLE_SITE:
        return LearnReport(spec, 1, [("/", 1, f"{spec.kind}: its API covers the whole site, no need to study pages")])
    if page.is_json or "html" not in page.content_type:
        if spec is None:
            raise GenerationError(f"Could not find any data on {url}.")
        return LearnReport(spec, 1, [("/", 1, "a data file or API: served as it is")])

    study = _Study(parse(page.html, page.url), fetcher, max_pages, max_seconds, say)
    shapes = study.explore()
    endpoints: dict[str, EndpointSpec] = dict(spec.endpoints) if spec else {}
    findings: list[tuple[str, int, str]] = []

    listings = {id(d): find_listing(d) for d in study.pages.values()}
    shape_of = {u: s for s in shapes for u in s.urls}

    def targets(doc) -> Shape | None:
        """The shape most items of the page's list lead to."""
        listing = listings.get(id(doc))
        if not listing or "url" not in listing.fields:
            return None
        found = Counter()
        for item in select(doc.root, listing.items_selector)[:40]:
            link = extract_field(item, listing.fields["url"], doc.url)
            s = shape_of.get(urldefrag(link).url) if isinstance(link, str) else None
            if s:
                found[s.parts] += 1
        best = found.most_common(1)
        return next((s for s in shapes if s.parts == best[0][0]), None) if best and best[0][1] >= 2 else None

    texts = {i: {text_of(e)[:200] for e in select(d.root, listings[i].items_selector)}
             for d in study.pages.values() if listings[i := id(d)]}

    def repeated(doc) -> bool:
        """Is this page's list also on other pages? Then it is a menu or a sidebar."""
        mine = texts[id(doc)]
        same = sum(len(mine & t) >= 0.9 * len(mine) for i, t in texts.items() if i != id(doc))
        return same >= max(2, 0.25 * len(texts))

    linked = {t.parts for d in study.pages.values() if not (listings[id(d)] and repeated(d)) and (t := targets(d))}

    def is_thing(s) -> bool:
        """The items of some list lead here, and the address does not say 'category'."""
        return s.parts in linked and _word(s) not in KNOWN_GROUPS

    def same_as_start(doc) -> bool:
        first = texts.get(id(study.start), set())
        return len(texts[id(doc)] & first) >= 0.9 * max(1, len(texts[id(doc)]))

    lists, things = [], []
    for s in shapes:
        if len(s.pages) < 2 or "*" not in s.parts:
            continue
        as_list = []
        for d in s.pages:
            listing = listings[id(d)]
            if listing is None or repeated(d) or is_article(d, listing) is not None:
                continue
            t = targets(d)
            share = _content_share(d, listing.items_selector)
            if (t is not None and t is not s and share > 0.3) or (t is None and share > 0.6 and listing.count >= 5):
                as_list.append((d, listing))
        def works_on(listing) -> int:
            return sum(bool(select(p.root, listing.items_selector)) for p in s.pages)
        best = max(as_list, key=lambda x: (works_on(x[1]), x[1].count), default=None)
        # one design must fit the pages it was learned from; '/*' alone says nothing about them
        if best and not is_thing(s) and set(s.parts) != {"*"} and works_on(best[1]) > 0.5 * len(s.pages):
            lists.append((s, *best))
        else:
            things.append(s)

    detail_name = next((n for n, e in endpoints.items() if not e.items and any(p.required for p in e.params.values())), None)
    main_target = targets(study.start)

    def free(wanted: str) -> str:
        n, k = wanted, 2
        while n in endpoints:
            n, k = f"{wanted}_{k}", k + 1
        return n

    made: dict[str, Shape] = {}
    for s in sorted(things, key=lambda s: (s.parts not in linked, -len(s.urls))):
        fields = template_fields(s.pages)
        jsonld = find_detail(s.pages[0])[1]
        if len(fields) < 2 and not jsonld:
            findings.append((s.label, len(s.urls), "no data found that differs between its pages"))
            continue
        if len(endpoints) >= 14:
            break
        word = _singular(_word(s)) or ("product" if "price" in fields else "article" if "content" in fields else "item")
        if detail_name and main_target is s:
            if detail_name == "item" and _word(s) and word not in endpoints:  # a better name: /author/* -> author
                endpoints = {word if k == "item" else k: e for k, e in endpoints.items()}
                if spec.crawl and spec.crawl.detail == "item":
                    spec.crawl.detail = word
                detail_name = word
            n = detail_name  # the page the main list leads to: learned from several examples instead of one
            old = endpoints[n]
            fields = {**{k: f for k, f in old.fields.items() if k in fields or k in ("price", "availability", "specs")},
                      **fields}
        else:
            n = free("product" if "price" in fields and word not in KNOWN_GROUPS else word)
        made[n] = s
        endpoints[n] = EndpointSpec(
            description=f"One {n.replace('_', ' ')}, by the address of its page ({s.label})", url="{url}", jsonld=jsonld,
            params={"url": ParamSpec(type="url", required=True, examples=s.urls[:5], description="Address of the page")},
            fields=fields)
        findings.append((s.label, len(s.urls), f"/{n}: {len(fields)} fields, learned from {len(s.pages)} pages"))

    kind_of = {s.parts: n for n, s in made.items()}
    for s, doc, listing in lists:
        if len(endpoints) >= 16:
            break
        target = targets(doc)
        thing = kind_of.get(target.parts) if target else None
        plural = "products" if "price" in listing.fields else f"{thing}s" if thing and thing != "item" and \
            _singular(_word(s)) != thing else "items"
        n = free(f"{plural}_by_{_singular(_word(s)) or 'name'}")
        endpoints[n] = _list_endpoint(s, n, listing, doc, [*s.pages, study.start])
        findings.append((s.label, len(s.urls), f"/{n}: a list, {listing.count} items on the page read"))

    # single pages in the menu that are lists of their own (/jobs, /authors)
    for s in shapes:
        for u, d in zip(s.urls, [study.pages.get(u) for u in s.urls]):
            if d is None or "*" in s.parts or _segments(u) == _segments(study.start.url):
                continue
            listing = listings.get(id(d))
            if listing and targets(d) and not repeated(d) and not same_as_start(d) and len(endpoints) < 16:
                n = free(_word(s) or "items")
                endpoints[n] = EndpointSpec(url=_escape(u), items=listing.items_selector, fields=listing.fields,
                                            description=f"The list at {u}")
                _add_pagination(endpoints[n], Page(url=d.url, html=""), d)
                findings.append((s.label, 1, f"/{n}: a list, {listing.count} items"))
    if not endpoints:
        n = len(study.pages)
        raise GenerationError(f"Read {n} page{'s' if n > 1 else ''} of {study.host}, but found no data that repeats. "
                              + no_data_hint(page, browser))
    note = f"Learned from {len(study.pages)} pages of the site."
    if study.stopped:
        note += f" Stopped early: {study.stopped}"
    parts = urlsplit(page.url)
    result = SiteSpec(
        name=name or (spec.name if spec else _site_name(page.url)), base_url=spec.base_url if spec else
        f"{parts.scheme}://{parts.netloc}", source=url, kind=spec.kind if spec else "html", note=note,
        formats=spec.formats if spec else [FormatInfo(kind="html", note=note, used=True)], settings=settings,
        endpoints=endpoints, crawl=(spec.crawl if spec else None) or _crawl_for(endpoints, None, []))
    return LearnReport(result, len(study.pages), findings)

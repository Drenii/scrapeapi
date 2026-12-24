"""Find the fastest source of a site's data, before falling back to scraping HTML.

In order of preference:

1. the site's own API: a JSON URL, or an OpenAPI/Swagger description
2. platform APIs that stores and blogs expose publicly: Shopify, WooCommerce, WordPress
3. JSON embedded in the page: Next.js __NEXT_DATA__, window.__INITIAL_STATE__, JSON-LD lists

Each finder returns a Found (endpoints + a note for the user) or None.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote, urljoin, urlsplit, urlunsplit

from lxml import html as lxml_html

from .extract import (
    csv_to_json,
    embedded_docs,
    feed_to_json,
    get_path,
    jsonl_to_json,
    parse,
    parse_sitemap,
    select,
    text_of,
    xml_to_json,
)
from .fetch import Fetcher, Page, outside_event_loop
from .spec import EndpointSpec, FieldSpec, ParamSpec


@dataclass
class Found:
    kind: str
    endpoints: dict[str, EndpointSpec]
    note: str
    base_url: str | None = None
    items_per_request: int | None = None
    extras: dict = field(default_factory=dict)


def _page_param() -> dict[str, ParamSpec]:
    return {"page": ParamSpec(type="int", default=1, description="Page number, starting at 1")}


def _snake(name: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)).strip("_").lower()
    return s if s and not s[0].isdigit() else f"f_{s}"


def _norm(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


# ---------------------------------------------------------------------------
# Generic JSON: find the list of records and map its fields
# ---------------------------------------------------------------------------
TITLE_KEYS = ["name", "title", "productname", "displayname", "headline", "label", "itemname"]
PRICE_KEYS = ["price", "currentprice", "saleprice", "finalprice", "pricevalue", "priceamount", "lowprice"]
OLD_PRICE_KEYS = ["compareatprice", "regularprice", "originalprice", "listprice", "wasprice", "oldprice", "msrp"]
CURRENCY_KEYS = ["currency", "currencycode", "pricecurrency"]
URL_KEYS = ["url", "href", "link", "permalink", "canonicalurl", "producturl", "weburl", "absoluteurl"]
IMAGE_KEYS = ["image", "images", "imageurl", "img", "thumbnail", "thumbnailurl", "featuredimage", "picture",
              "photo", "photos", "media", "src"]
RATING_KEYS = ["rating", "averagerating", "ratingvalue", "stars", "reviewrating"]
WRAPPER_KEYS = {"rendered", "text", "value", "en", "default", "raw"}


def find_item_lists(doc, max_depth: int = 8, min_keys: int = 3) -> list[tuple[str, list, float]]:
    """All lists of similar objects in a JSON document, best first: (path, list, score)."""
    out = []

    def walk(o, path, depth):
        if depth > max_depth:
            return
        if isinstance(o, list):
            dicts = [x for x in o if isinstance(x, dict)]
            if len(dicts) >= 2 and len(dicts) >= 0.8 * len(o):
                counts = Counter(k for x in dicts for k in x)
                common = [k for k, c in counts.items() if c >= 0.6 * len(dicts)]
                if len(common) >= min_keys:
                    keys = {_norm(k) for k in common}
                    score = len(dicts) ** 0.5 * len(common)
                    if keys & set(TITLE_KEYS):
                        score *= 3
                    if keys & set(PRICE_KEYS + ["offers", "prices"]):
                        score *= 2
                    if keys & set(URL_KEYS + ["slug", "handle"]):
                        score *= 1.5
                    out.append((path or "$", o, score))
            if o and isinstance(o[0], (dict, list)):
                walk(o[0], f"{path}.0" if path else "0", depth + 1)
        elif isinstance(o, dict):
            for k, v in o.items():
                if isinstance(k, str) and "." not in k and isinstance(v, (dict, list)):
                    walk(v, f"{path}.{k}" if path else k, depth + 1)

    walk(doc, "", 0)
    # a list found inside the first element of another list is a sub-list: fan its path out
    out.sort(key=lambda t: -t[2])
    return out


def _flatten(obj, prefix="", depth=0, out=None):
    out = {} if out is None else out
    if depth > 3:
        return out
    for k, v in obj.items():
        if not isinstance(k, str) or "." in k:
            continue
        p = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            _flatten(v, p, depth + 1, out)
        elif isinstance(v, list):
            if v and all(not isinstance(x, (dict, list)) for x in v):
                out[p] = v
            elif v and isinstance(v[0], dict):
                _flatten(v[0], f"{p}.0", depth + 1, out)
        elif v is not None and v != "":
            out[p] = v
    return out


def _is_numberish(v) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)) or \
        (isinstance(v, str) and re.fullmatch(r"\s*[^\d\s-]{0,3}\s?-?\d[\d,.]*\s?[^\d\s]{0,3}\s*", v) is not None)


def _is_urlish(v) -> bool:
    return isinstance(v, str) and (v.startswith(("http://", "https://", "/")) and " " not in v)


def map_json_fields(items: list[dict]) -> dict[str, FieldSpec]:
    """Name the useful fields of a list of JSON records (title, price, url, image, ...)."""
    flats = [_flatten(it) for it in items[:50] if isinstance(it, dict)]
    if not flats:
        return {}
    counts = Counter(k for f in flats for k in f)
    present = [k for k, c in counts.items() if c >= 0.5 * len(flats)]
    order = {k: i for i, k in enumerate(dict.fromkeys(k for f in flats for k in f))}
    present.sort(key=lambda k: (k.count("."), order[k]))

    def sample(k):
        return next((f[k] for f in flats if k in f), None)

    def segs(k):
        return [s for s in k.split(".") if not s.isdigit()]

    def key_of(k):  # the meaningful key name: 'title.rendered' -> title
        s = segs(k)
        return _norm(s[-2]) if len(s) >= 2 and s[-1] in WRAPPER_KEYS else _norm(s[-1])

    def own(k):  # the record's own value ('name', 'title.rendered', 'item.name'), not a sub-object's ('author.name')
        s = segs(k)
        if s and s[-1] in WRAPPER_KEYS:
            s = s[:-1]
        return len(s) == 1 or (len(s) == 2 and _norm(s[0]) in ("item", "product", "node", "attributes", "data", "content"))

    def pick(names, pred, own_only=False):
        best = [k for k in present if key_of(k) in names and pred(sample(k)) and (own(k) or not own_only)]
        best.sort(key=lambda k: (k.count("."), names.index(key_of(k))))
        return best[0] if best else None

    fields: dict[str, FieldSpec] = {}
    used: set[str] = set()

    def path_of(k):
        return k

    title = pick(TITLE_KEYS, lambda v: isinstance(v, str) and 1 < len(v) < 300, own_only=True)
    if title:
        fields["title"] = FieldSpec(path=title, type="html" if "<" in str(sample(title)) or "&" in str(sample(title)) else "text")
        used.add(title)

    currency = pick(CURRENCY_KEYS, lambda v: isinstance(v, str) and len(v) <= 5)
    minor = next((k for k in present if _norm(k.split(".")[-1]) == "currencyminorunit"), None)
    divide = 10 ** int(sample(minor)) if minor and str(sample(minor)).isdigit() else None
    for name, keys in (("price", PRICE_KEYS), ("old_price", OLD_PRICE_KEYS)):
        k = pick(keys, _is_numberish)
        if k and k not in used:
            fields[name] = FieldSpec(path=path_of(k), type="price", currency_path=currency, divide=divide)
            used.add(k)
    if currency:
        used.add(currency)

    url = pick(URL_KEYS, _is_urlish)
    if url:
        fields["url"] = FieldSpec(path=url, type="url")
        used.add(url)

    image = None
    for k in present:  # image fields: any segment named like an image, holding a URL
        if any(_norm(s) in IMAGE_KEYS for s in segs(k)) and _is_urlish(sample(k)) and k not in used:
            image = k
            break
    if image:
        fields["image"] = FieldSpec(path=image, type="image")
        used.add(image)

    rating = pick(RATING_KEYS, _is_numberish)
    if rating:
        fields["rating"] = FieldSpec(path=rating, type="number")
        used.add(rating)

    for k in present:  # named sub-objects: author.name -> author, brand.title -> brand
        s = segs(k)
        if len(s) == 2 and key_of(k) in TITLE_KEYS and k not in used and isinstance(sample(k), str):
            name = _snake(s[0])
            if name not in fields:
                fields[name] = FieldSpec(path=k)
                used.add(k)

    for k in present:  # other top-level values: id, sku, brand, ...
        if len(fields) >= 18 or k in used or "." in k:
            continue
        v = sample(k)
        name = _snake(k)
        if name in fields:
            continue
        if isinstance(v, list):
            fields[name] = FieldSpec(path=k, many=True)
        elif isinstance(v, str) and re.search(r"<[a-z][^>]*>", v):
            fields[name] = FieldSpec(path=k, type="html")
        else:
            fields[name] = FieldSpec(path=k)
    return fields


def list_quality(fields: dict[str, FieldSpec], n_items: int) -> float:
    core = sum(k in fields for k in ("title", "price", "url", "image"))
    return core * 2 + min(len(fields), 10) * 0.3 + min(n_items, 50) * 0.05


# ---------------------------------------------------------------------------
# 1. The site's own API
# ---------------------------------------------------------------------------
def _pagination_for_json_url(url: str, doc, n_items: int) -> tuple[str, int | None, bool]:
    """(url template, page_size, paginated?) for a JSON list URL."""
    parts = urlsplit(url)
    q = parse_qsl(parts.query, keep_blank_values=True)
    keys = {k.lower(): k for k, _ in q}

    def rebuild(pairs):
        qs = "&".join(f"{k}={v}" for k, v in pairs)
        return urlunsplit(parts._replace(query="")).replace("{", "{{").replace("}", "}}") + ("?" + qs if qs else "")

    def esc(pairs):  # URL-encode and brace-escape everything but our own placeholders
        def one(s):
            return s if s in ("{page}", "{offset}") else quote(s, safe="").replace("{", "{{").replace("}", "}}")
        return [(one(k), one(v)) for k, v in pairs]

    for pk in ("page", "p", "pagenumber", "page_number", "pageno"):
        if pk in keys:
            return rebuild(esc([(k, "{page}" if k == keys[pk] else v) for k, v in q])), None, True
    size_key = next((keys[k] for k in ("limit", "per_page", "perpage", "page_size", "pagesize", "size", "count", "rows")
                     if k in keys), None)
    size = next((int(v) for k, v in q if k == size_key and v.isdigit()), None) or n_items
    for ok in ("offset", "skip", "start", "from"):
        if ok in keys:
            return rebuild(esc([(k, "{offset}" if k == keys[ok] else v) for k, v in q])), size, True
    if isinstance(doc, dict):
        lower = {_norm(k): k for k in doc}
        if "skip" in lower and "limit" in lower:  # e.g. {"products": [...], "total": 194, "skip": 0, "limit": 30}
            limit = doc[lower["limit"]] if isinstance(doc[lower["limit"]], int) and doc[lower["limit"]] else n_items
            return rebuild(esc(q) + [("skip", "{offset}"), ("limit", str(limit))]), limit, True
        if "offset" in lower and "limit" in lower:
            limit = doc[lower["limit"]] if isinstance(doc[lower["limit"]], int) and doc[lower["limit"]] else n_items
            return rebuild(esc(q) + [("offset", "{offset}"), ("limit", str(limit))]), limit, True
        if "page" in lower and ({"totalpages", "pages", "lastpage", "pagecount"} & set(lower)):
            return rebuild(esc(q) + [("page", "{page}")]), None, True
    return rebuild(esc(q)), None, False


def from_json_url(page: Page) -> Found | None:
    try:
        doc = page.json()
    except ValueError:
        return None
    if isinstance(doc, dict) and ("openapi" in doc or "swagger" in doc) and "paths" in doc:
        return from_openapi(doc, page.url)
    lists = find_item_lists(doc) or find_item_lists(doc, min_keys=2)
    parts = urlsplit(page.url)
    base = f"{parts.scheme}://{parts.netloc}"
    if not lists:
        ep = EndpointSpec(source="json", url=page.url.replace("{", "{{").replace("}", "}}"),
                          description=f"The JSON document at {page.url}")
        return Found("json", {"data": ep}, "The URL is already a JSON API: it is served as it is.", base)
    path, rows, _ = lists[0]
    template, size, paginated = _pagination_for_json_url(page.url, doc, len(rows))
    name = _snake(path.split(".")[-1]) if path != "$" and not path.split(".")[-1].isdigit() else "items"
    ep = EndpointSpec(
        source="json", url=template, items=path, page_size=size,
        params=_page_param() if paginated else {},
        description=f"{name} from the site's own JSON API ({len(rows)} per request)",
    )
    return Found("json", {name: ep}, "The URL is already a JSON API: records are returned as the site sends "
                 "them, with pagination added.", base, len(rows))


def from_file(page: Page) -> Found | None:
    """The URL is a data file: CSV, TSV, JSON Lines, XML, or a feed or sitemap opened directly."""
    path = urlsplit(page.url).path.lower()
    text = page.html.lstrip("\ufeff \r\n\t")
    parts = urlsplit(page.url)
    base = f"{parts.scheme}://{parts.netloc}"
    url = page.url.replace("{", "{{").replace("}", "}}")
    kind, name, path_to_items, rows = None, "rows", "$", []
    if text.startswith("{") and (path.endswith((".jsonl", ".ndjson")) or "ndjson" in page.content_type):
        try:
            kind, rows = "jsonl", jsonl_to_json(page.html)
        except ValueError:
            return None
    elif not text.startswith(("<", "{", "[")) and (path.endswith((".csv", ".tsv")) or "csv" in page.content_type
                                                  or "tab-separated" in page.content_type):
        kind, rows = "csv", csv_to_json(page.html)
    elif text.startswith("<") and not re.search(r"<html|<!doctype html", text[:3000], re.I) and \
            (text.startswith("<?xml") or "xml" in page.content_type or path.endswith(".xml")):
        data = page.raw or page.html
        if re.search(r"<(rss|feed|rdf:RDF)\b", text[:2000]):
            return _feed_found(page.url, feed_to_json(data))
        if re.search(r"<(urlset|sitemapindex)\b", text[:2000]):
            return _sitemap_found(page.url, *parse_sitemap(data))
        doc = xml_to_json(data)
        lists = find_item_lists(doc) or find_item_lists(doc, min_keys=2)
        if not lists:
            ep = EndpointSpec(source="xml", url=url, description=f"The XML document at {page.url}")
            return Found("xml", {"data": ep}, "The URL is an XML document: it is served as JSON.", base) if doc else None
        path_to_items, rows, _ = lists[0]
        kind, name = "xml", _snake(path_to_items.split(".")[-1])
    if not kind or not rows:
        return None
    label = {"csv": "a table file (CSV)", "jsonl": "a JSON Lines file", "xml": "an XML document"}[kind]
    ep = EndpointSpec(source=kind, url=url, items=path_to_items, description=f"The {len(rows)} records of {page.url}")
    return Found(kind, {name: ep}, f"The URL is {label}: its records are served as they are.", base, len(rows))


# OpenAPI / Swagger -----------------------------------------------------------
SPEC_LINK_RE = re.compile(r"""["'(]([^"'()\s]*(?:openapi|swagger|api-docs)[^"'()\s]*?(?:\.json|\.ya?ml)?)["')]""", re.I)


def find_openapi_url(page: Page) -> list[str]:
    if "swagger" not in page.html.lower() and "openapi" not in page.html.lower() and "redoc" not in page.html.lower():
        return []
    urls = []
    for m in SPEC_LINK_RE.finditer(page.html):
        u = m.group(1)
        if u.lower().endswith((".js", ".css", ".png", ".html")) or "swagger-ui" in u.lower():
            continue
        urls.append(urljoin(page.url, u))
    return list(dict.fromkeys(urls))[:5]


def _resolve(doc, obj):
    ref = obj.get("$ref") if isinstance(obj, dict) else None
    if not ref or not ref.startswith("#/"):
        return obj
    return get_path(doc, ".".join(ref[2:].split("/"))) or {}


def from_openapi(doc: dict, spec_url: str) -> Found | None:
    if "servers" in doc and doc["servers"]:
        server = urljoin(spec_url, doc["servers"][0].get("url", "/"))
    elif "host" in doc:
        scheme = (doc.get("schemes") or [urlsplit(spec_url).scheme])[0]
        server = f"{scheme}://{doc['host']}{doc.get('basePath', '')}"
    else:
        server = urljoin(spec_url, "/")
    server = server.rstrip("/")
    global_security = doc.get("security") or []
    endpoints: dict[str, EndpointSpec] = {}
    skipped_auth = 0
    for path, ops in (doc.get("paths") or {}).items():
        op = ops.get("get") if isinstance(ops, dict) else None
        if not op:
            continue
        security = op.get("security", global_security)
        if security and all(req for req in security):  # [] or [{}] means auth is optional
            skipped_auth += 1
            continue
        params: dict[str, ParamSpec] = {}
        url_path, query = path, []
        for p in (ops.get("parameters") or []) + (op.get("parameters") or []):
            p = _resolve(doc, p)
            if p.get("in") not in ("path", "query") or not p.get("name"):
                continue
            pname = _snake(p["name"])
            schema = _resolve(doc, p.get("schema") or p)
            ptype = "int" if schema.get("type") == "integer" else "str"
            required = p.get("in") == "path" or bool(p.get("required"))
            params[pname] = ParamSpec(type=ptype, required=required, default=schema.get("default"),
                                      description=(p.get("description") or "")[:200])
            if p["in"] == "path":
                url_path = url_path.replace("{" + p["name"] + "}", "{" + pname + "}")
            else:
                query.append(f"{p['name']}={{{pname}}}")
        ok = (op.get("responses") or {}).get("200") or (op.get("responses") or {}).get(200) or {}
        ok = _resolve(doc, ok)
        schema = get_path(ok, "content.application/json.schema") if "content" in ok else ok.get("schema")
        schema = _resolve(doc, schema or {})
        name = _snake(op.get("operationId") or re.sub(r"\{([^}]+)\}", r"by_\1", path).strip("/") or "root")
        while name in endpoints:
            name += "_"
        endpoints[name] = EndpointSpec(
            source="json",
            url=server.replace("{", "{{").replace("}", "}}") + url_path + ("?" + "&".join(query) if query else ""),
            params=params,
            items="$" if schema.get("type") == "array" else None,
            description=(op.get("summary") or op.get("description") or f"GET {path}")[:200],
        )
        if len(endpoints) >= 40:
            break
    if not endpoints:
        return None
    note = f"The site publishes an OpenAPI description: {len(endpoints)} GET operations are served as they are."
    if skipped_auth:
        note += f" {skipped_auth} operations need an API key and were left out."
    parts = urlsplit(server)
    return Found("openapi", endpoints, note, f"{parts.scheme}://{parts.netloc}")


# ---------------------------------------------------------------------------
# 2. Platform APIs
# ---------------------------------------------------------------------------
def _json(fetcher: Fetcher, url: str):
    page = fetcher.try_get(url)
    if page is None or not page.is_json:
        return None
    try:
        return page.json()
    except ValueError:
        return None


def shopify(page: Page, fetcher: Fetcher) -> Found | None:
    html = page.html
    if "cdn.shopify.com" not in html and "Shopify.shop" not in html and "myshopify.com" not in html:
        return None
    parts = urlsplit(page.url)
    base = f"{parts.scheme}://{parts.netloc}"
    doc = _json(fetcher, f"{base}/products.json?limit=1")
    if not isinstance(doc, dict) or "products" not in doc:
        return None
    m = re.search(r'Shopify\.currency\s*=\s*\{"active":"([A-Z]{3})"', html) or \
        re.search(r'property="og:price:currency"\s+content="([A-Z]{3})"', html) or \
        re.search(r'"currencyCode":"([A-Z]{3})"', html)
    currency = m.group(1) if m else None

    def product_fields(many_images: bool):
        return {
            "id": FieldSpec(path="id"),
            "title": FieldSpec(path="title"),
            "handle": FieldSpec(path="handle"),
            "url": FieldSpec(path="handle", template="/products/{}", type="url"),
            "price": FieldSpec(path="variants.0.price", type="price", currency=currency),
            "old_price": FieldSpec(path="variants.0.compare_at_price", type="price", currency=currency),
            "available": FieldSpec(path="variants.0.available"),
            "image": FieldSpec(path="images.0.src", type="image"),
            **({"images": FieldSpec(path="images.*.src", type="image", many=True)} if many_images else {}),
            "vendor": FieldSpec(path="vendor"),
            "product_type": FieldSpec(path="product_type"),
            "tags": FieldSpec(path="tags", many=True),
            "description": FieldSpec(path="body_html", type="html"),
            "variants": FieldSpec(path="variants", type="raw"),
            "updated_at": FieldSpec(path="updated_at"),
        }

    collection = re.match(r"/collections/([^/?#]+)", parts.path)
    list_url = f"{base}/collections/{collection.group(1)}/products.json" if collection else f"{base}/products.json"
    endpoints = {
        "products": EndpointSpec(
            source="json", url=list_url + "?limit=250&page={page}", items="products", page_size=250,
            params=_page_param(), fields=product_fields(False),
            description=("Products of the collection " + collection.group(1) if collection else "All products")
            + " from Shopify's products.json (250 per request)"),
        "product": EndpointSpec(
            source="json", url=base + "/products/{handle}.json", root="product",
            params={"handle": ParamSpec(required=True, description="The product's 'handle' from /products")},
            fields=product_fields(True), description="One product, by handle"),
        "collection_products": EndpointSpec(
            source="json", url=base + "/collections/{collection}/products.json?limit=250&page={page}",
            items="products", page_size=250,
            params={"collection": ParamSpec(required=True, description="A collection 'handle' from /collections"),
                    **_page_param()},
            fields=product_fields(False), description="Products of one collection"),
        "collections": EndpointSpec(
            source="json", url=base + "/collections.json?limit=250&page={page}", items="collections",
            page_size=250, params=_page_param(),
            fields={"id": FieldSpec(path="id"), "title": FieldSpec(path="title"),
                    "handle": FieldSpec(path="handle"),
                    "url": FieldSpec(path="handle", template="/collections/{}", type="url"),
                    "products_count": FieldSpec(path="products_count"),
                    "image": FieldSpec(path="image.src", type="image")},
            description="All collections (categories)"),
    }
    return Found("shopify", endpoints, "Shopify store: reading its public products.json API "
                 "(JSON, 250 products per request) instead of HTML pages.", base, 250)


def _wp_api_root(page: Page) -> str:
    m = re.search(r'<link[^>]+rel=["\']https://api\.w\.org/["\'][^>]*href=["\']([^"\']+)', page.html) or \
        re.search(r'<link[^>]+href=["\']([^"\']+)["\'][^>]*rel=["\']https://api\.w\.org/', page.html)
    if m:
        return m.group(1).rstrip("/") + "/"
    parts = urlsplit(page.url)
    return f"{parts.scheme}://{parts.netloc}/wp-json/"


def woocommerce(page: Page, fetcher: Fetcher) -> Found | None:
    if "woocommerce" not in page.html.lower():
        return None
    root = _wp_api_root(page)
    for store in ("wc/store/v1", "wc/store"):
        doc = _json(fetcher, f"{root}{store}/products?per_page=1")
        if isinstance(doc, list):
            break
    else:
        return None
    minor = get_path(doc, "0.prices.currency_minor_unit") if doc else 2
    divide = 10 ** int(minor) if isinstance(minor, int) else 100
    api = f"{root}{store}"

    def fields():
        return {
            "id": FieldSpec(path="id"),
            "title": FieldSpec(path="name", type="html"),
            "url": FieldSpec(path="permalink", type="url"),
            "price": FieldSpec(path="prices.price", type="price", divide=divide, currency_path="prices.currency_code"),
            "old_price": FieldSpec(path="prices.regular_price", type="price", divide=divide,
                                   currency_path="prices.currency_code"),
            "on_sale": FieldSpec(path="on_sale"),
            "in_stock": FieldSpec(path="is_in_stock"),
            "image": FieldSpec(path="images.0.src", type="image"),
            "rating": FieldSpec(path="average_rating", type="number"),
            "review_count": FieldSpec(path="review_count"),
            "sku": FieldSpec(path="sku"),
            "categories": FieldSpec(path="categories.*.name", many=True),
            "short_description": FieldSpec(path="short_description", type="html"),
        }

    endpoints = {
        "products": EndpointSpec(source="json", url=api + "/products?per_page=100&page={page}", items="$",
                                 page_size=100, params=_page_param(), fields=fields(),
                                 description="All products from the WooCommerce Store API (100 per request)"),
        "search": EndpointSpec(source="json", url=api + "/products?search={q}&per_page=100&page={page}", items="$",
                               page_size=100, params={"q": ParamSpec(required=True, description="Search words"),
                                                      **_page_param()},
                               fields=fields(), description="Search products"),
        "product": EndpointSpec(source="json", url=api + "/products/{id}",
                                params={"id": ParamSpec(type="int", required=True, description="Product id")},
                                fields={**fields(), "description": FieldSpec(path="description", type="html"),
                                        "images": FieldSpec(path="images.*.src", type="image", many=True)},
                                description="One product, by id"),
        "categories": EndpointSpec(source="json", url=api + "/products/categories", items="$",
                                   fields={"id": FieldSpec(path="id"), "name": FieldSpec(path="name", type="html"),
                                           "slug": FieldSpec(path="slug"), "count": FieldSpec(path="count"),
                                           "url": FieldSpec(path="permalink", type="url")},
                                   description="Product categories"),
    }
    parts = urlsplit(page.url)
    return Found("woocommerce", endpoints, "WooCommerce store: reading its public Store API "
                 "(JSON, 100 products per request) instead of HTML pages.", f"{parts.scheme}://{parts.netloc}", 100)


def wordpress(page: Page, fetcher: Fetcher) -> Found | None:
    if "wp-content" not in page.html and "api.w.org" not in page.html:
        return None
    root = _wp_api_root(page)
    doc = _json(fetcher, f"{root}wp/v2/posts?per_page=1")
    if not isinstance(doc, list):
        return None
    post_fields = {
        "id": FieldSpec(path="id"),
        "title": FieldSpec(path="title.rendered", type="html"),
        "url": FieldSpec(path="link", type="url"),
        "date": FieldSpec(path="date"),
        "excerpt": FieldSpec(path="excerpt.rendered", type="html"),
        "author": FieldSpec(path="author"),
        "categories": FieldSpec(path="categories", many=True),
        "image": FieldSpec(path="yoast_head_json.og_image.0.url", type="image"),
    }
    api = root + "wp/v2"
    # _fields: WordPress sends only what we read (posts otherwise carry their whole text: ~20x more data)
    only = "&_fields=id,title,link,date,excerpt,author,categories,yoast_head_json.og_image"
    endpoints = {
        "posts": EndpointSpec(source="json", url=api + "/posts?per_page=100&page={page}" + only, items="$",
                              page_size=100, params=_page_param(), fields=post_fields,
                              description="Posts from the WordPress REST API (100 per request)"),
        "search": EndpointSpec(source="json", url=api + "/posts?search={q}&per_page=100&page={page}" + only,
                               items="$", page_size=100, params={"q": ParamSpec(required=True), **_page_param()},
                               fields=post_fields, description="Search posts"),
        "post": EndpointSpec(source="json", url=api + "/posts/{id}",
                             params={"id": ParamSpec(type="int", required=True)},
                             fields={**post_fields, "content": FieldSpec(path="content.rendered", type="html")},
                             description="One post with its full text"),
        "pages": EndpointSpec(source="json", url=api + "/pages?per_page=100&page={page}" + only, items="$",
                              page_size=100, params=_page_param(),
                              fields={k: v for k, v in post_fields.items() if k != "categories"},
                              description="Pages"),
        "categories": EndpointSpec(source="json", url=api + "/categories?per_page=100&page={page}", items="$",
                                   page_size=100, params=_page_param(),
                                   fields={"id": FieldSpec(path="id"), "name": FieldSpec(path="name", type="html"),
                                           "slug": FieldSpec(path="slug"), "count": FieldSpec(path="count"),
                                           "url": FieldSpec(path="link", type="url")},
                                   description="Categories"),
    }
    parts = urlsplit(page.url)
    return Found("wordpress", endpoints, "WordPress site: reading its public REST API (JSON, 100 posts per "
                 "request) instead of HTML pages.", f"{parts.scheme}://{parts.netloc}", 100)


# ---------------------------------------------------------------------------
# 3. JSON embedded in the page
# ---------------------------------------------------------------------------
STATE_VARS = ("__INITIAL_STATE__", "__PRELOADED_STATE__", "__APOLLO_STATE__", "__INITIAL_DATA__",
              "__DATA__", "__STATE__", "__SERVER_DATA__")


def embedded_candidates(page: Page) -> list[tuple[str, str]]:
    """(kind, where) pairs for every embedded JSON source on the page."""
    html = page.html
    out = []
    if 'id="__NEXT_DATA__"' in html:
        out.append(("nextjs", "script#__NEXT_DATA__"))
    if "application/ld+json" in html:
        out.append(("jsonld", 'script[type="application/ld+json"]'))
    if 'type="application/json"' in html:
        root = lxml_html.document_fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", html))
        for el in select(root, 'script[type="application/json"]'):
            sid = el.get("id")
            if sid and sid != "__NEXT_DATA__" and '"' not in sid and "\\" not in sid and len(el.text or "") > 200:
                out.append(("embedded", f'script[id="{sid}"]'))  # ids like "data-@wp/x" are not valid #id selectors
        if any(not el.get("id") and len(el.text or "") > 200 for el in select(root, 'script[type="application/json"]')):
            out.append(("embedded", 'script[type="application/json"]'))
    names = [v for v in STATE_VARS if re.search(re.escape(v) + r"\s*=\s*[\[{]", html)]
    # any other `var data = [...]` / `window.products = {...}` holding a big literal
    for m in re.finditer(r"(?:\b(?:var|let|const)\s+|window\.)([A-Za-z_$][\w$]*)\s*=\s*[\[{]", html):
        if m.group(1) not in names and len(names) < 12:
            names.append(m.group(1))
    out += [("embedded", f"var:{n}") for n in names]
    return out


def embedded(page: Page, html_item_count: int = 0) -> Found | None:
    best = None
    for kind, where in embedded_candidates(page):
        for doc in embedded_docs(page.html, where):
            for path, rows, _ in find_item_lists(doc)[:3]:
                fields = map_json_fields(rows)
                if len(rows) < 3 or len(fields) < 3:
                    continue
                q = list_quality(fields, len(rows))
                if html_item_count and abs(len(rows) - html_item_count) <= max(2, html_item_count * 0.2):
                    q += 3  # the same records the page shows
                if best is None or q > best[0]:
                    best = (q, kind, where, path, rows, fields)
    if not best:
        return None
    _, kind, where, path, rows, fields = best
    plural = "products" if "price" in fields else "items"
    label = {"nextjs": "Next.js page data (__NEXT_DATA__)", "jsonld": "schema.org JSON-LD"}.get(kind, f"embedded JSON ({where})")
    ep = EndpointSpec(source="embedded", embedded=where, url=page.url.replace("{", "{{").replace("}", "}}"),
                      items=path, fields=fields,
                      description=f"{plural.capitalize()} from the page's {label}: complete records, no CSS selectors")
    parts = urlsplit(page.url)
    return Found(kind if kind != "jsonld" else "embedded", {plural: ep},
                 f"The page carries its data as {label}: reading that instead of the HTML layout.",
                 f"{parts.scheme}://{parts.netloc}", len(rows))


# ---------------------------------------------------------------------------
# 4. Feeds and sitemaps: extra ways in, found next to whatever else the site has
# ---------------------------------------------------------------------------
FEED_LINK_RE = re.compile(
    r"<link[^>]+type=[\"']application/(?:rss|atom)\+xml[\"'][^>]*>", re.I)


def feed(page: Page, fetcher: Fetcher) -> Found | None:
    for tag in FEED_LINK_RE.findall(page.html)[:3]:
        href = re.search(r"href=[\"']([^\"']+)", tag)
        if not href:
            continue
        url = urljoin(page.url, href.group(1))
        fp = fetcher.try_get(url)
        if fp is None:
            continue
        try:
            doc = feed_to_json(fp.raw or fp.html)
        except Exception:
            continue
        if doc["items"]:
            return _feed_found(url, doc)
    return None


def _feed_found(url: str, doc: dict) -> Found | None:
    if not doc["items"]:
        return None
    ep = EndpointSpec(
        source="feed", url=url.replace("{", "{{").replace("}", "}}"), items="items",
        fields={"title": FieldSpec(path="title", type="html"), "url": FieldSpec(path="link", type="url"),
                "date": FieldSpec(path="date"), "summary": FieldSpec(path="summary", type="html"),
                "author": FieldSpec(path="author"), "categories": FieldSpec(path="categories", many=True),
                "image": FieldSpec(path="image", type="image")},
        description=f"The site's RSS/Atom feed: the {len(doc['items'])} latest entries")
    parts = urlsplit(url)
    return Found("feed", {"feed": ep}, f"RSS/Atom feed with the {len(doc['items'])} latest entries.",
                 f"{parts.scheme}://{parts.netloc}", len(doc["items"]))


def sitemap(page: Page, fetcher: Fetcher) -> Found | None:
    parts = urlsplit(page.url)
    base = f"{parts.scheme}://{parts.netloc}"
    candidates = fetcher.robots_sitemaps(page.url) or [f"{base}/sitemap.xml", f"{base}/sitemap_index.xml"]
    for url in candidates[:3]:
        sp = fetcher.try_get(url)
        if sp is None:
            continue
        try:
            kind, entries = parse_sitemap(sp.raw or sp.html)
        except Exception:
            continue
        if entries:
            return _sitemap_found(url, kind, entries)
    return None


def _sitemap_found(url: str, kind: str, entries: list[dict]) -> Found | None:
    if not entries:
        return None
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    what = f"an index of {len(entries)} sitemaps" if kind == "index" else f"{len(entries)} page addresses"
    ep = EndpointSpec(
        source="sitemap", url=url.replace("{", "{{").replace("}", "}}"), items="$", page_size=1000,
        params={"match": ParamSpec(description="Only addresses containing this text (or matching this regex)"),
                **_page_param()},
        description="Every page address the site lists in its sitemap.xml (1000 per page)")
    return Found("sitemap", {"sitemap": ep}, f"sitemap.xml: {what}.", base)


def url_pattern(urls: list[str]) -> str | None:
    """A regex matching item URLs like these: '/catalogue/a_1/index.html', '/catalogue/b_2/index.html'."""
    paths = [urlsplit(u).path for u in urls if u]
    if len(paths) < 2:
        return None
    split = [p.strip("/").split("/") for p in paths]
    depth = {len(s) for s in split}
    if len(depth) != 1:
        return None
    n = depth.pop()
    parts = []
    for i in range(n):
        values = {s[i] for s in split}
        parts.append(re.escape(values.pop()) if len(values) == 1 else r"[^/]+")
    if all(p == r"[^/]+" for p in parts):
        return None
    return "^https?://[^/]+/" + "/".join(parts) + "/?$"


# ---------------------------------------------------------------------------
# 5. Pages built by JavaScript: watch the page in a browser once, then call its hidden API
# ---------------------------------------------------------------------------
SAFE_HEADER = re.compile(r"^(accept|content-type|x-(?!.*(csrf|xsrf|session|auth|token)).*)$", re.I)


def _flat_numbers(obj, prefix="") -> dict[str, int]:
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(_flat_numbers(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:5]):
            out.update(_flat_numbers(v, f"{prefix}.{i}" if prefix else str(i)))
    elif isinstance(obj, int) and not isinstance(obj, bool):
        out[prefix] = obj
    elif isinstance(obj, str) and obj.isdigit() and len(obj) < 7:
        out[prefix] = int(obj)
    return out


def _paging_kind(a: int, b: int, page_size: int) -> str | None:
    lo, hi = sorted((a, b))
    if hi - lo == 1:
        return "page0" if lo == 0 else "page"
    if page_size and hi - lo == page_size:
        return "offset"
    return None


def browser_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def needs_javascript(page: Page) -> bool:
    """The page is a shell: scripts, but hardly any text until they have run."""
    if "<script" not in page.html.lower():
        return False
    try:
        body = parse(page.html, page.url).root.find("body")
    except Exception:
        return False
    return body is None or len(text_of(body)) < 400


def capture_requests(url: str, user_agent: str, timeout: float = 30.0, scrolls: int = 3) -> list[dict]:
    return outside_event_loop(lambda: _capture_requests(url, user_agent, timeout, scrolls))


def _capture_requests(url: str, user_agent: str, timeout: float, scrolls: int) -> list[dict]:
    """Open the page in a headless browser and record the JSON its scripts load."""
    from playwright.sync_api import sync_playwright

    captured: list[dict] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            context = browser.new_context(user_agent=user_agent)
            page = context.new_page()

            def on_response(resp):
                req = resp.request
                if req.resource_type not in ("xhr", "fetch") or req.method not in ("GET", "POST"):
                    return
                if "json" not in (resp.headers.get("content-type") or ""):
                    return
                try:
                    body = resp.json()
                except Exception:
                    return
                captured.append({"method": req.method, "url": req.url, "body": req.post_data,
                                 "headers": req.headers, "json": body})

            page.on("response", on_response)
            page.goto(url, wait_until="networkidle", timeout=timeout * 1000)
            for _ in range(scrolls):  # infinite scroll / lazy loading fires the next page's request
                page.mouse.wheel(0, 30000)
                page.wait_for_timeout(1500)
        finally:
            browser.close()
    return captured


def from_captured(captured: list[dict], page_url: str, fetcher: Fetcher) -> Found | None:
    best = None
    for i, c in enumerate(captured):
        lists = find_item_lists(c["json"])
        if not lists:
            continue
        path, rows, _ = lists[0]
        fields = map_json_fields(rows)
        if len(rows) < 2 or len(fields) < 2:
            continue
        q = list_quality(fields, len(rows))
        if best is None or q > best[0]:
            best = (q, i, path, rows, fields)
    if best is None:
        return None
    _, i, path, rows, fields = best
    c = captured[i]
    parts = urlsplit(c["url"])
    headers = {k: v for k, v in (c["headers"] or {}).items() if SAFE_HEADER.match(k) and not k.startswith(":")}
    ep = EndpointSpec(source="json", url=c["url"].replace("{", "{{").replace("}", "}}"), method=c["method"],
                      body=c["body"], headers=headers, items=path, fields=fields)

    # pagination: compare with the other captured calls to the same API (scrolling fires them)
    siblings = [o for o in captured if o is not c and o["method"] == c["method"]
                and urlsplit(o["url"]).path == parts.path]
    paged = False
    if c["method"] == "GET":
        q0 = dict(parse_qsl(parts.query))
        for o in siblings:
            q1 = dict(parse_qsl(urlsplit(o["url"]).query))
            for k in q0:
                if k in q1 and q0[k].isdigit() and q1[k].isdigit() and q0[k] != q1[k]:
                    kind = _paging_kind(int(q0[k]), int(q1[k]), len(rows))
                    if kind:
                        pairs = [(kk, "{" + kind + "}" if kk == k else vv) for kk, vv in parse_qsl(parts.query)]
                        qs = "&".join(f"{quote(kk, safe='')}=" + (vv if vv.startswith("{") else
                                      quote(vv, safe="").replace("{", "{{").replace("}", "}}")) for kk, vv in pairs)
                        base = urlunsplit(parts._replace(query="")).replace("{", "{{").replace("}", "}}")
                        ep.url = base + "?" + qs
                        ep.page_size = len(rows) if kind == "offset" else ep.page_size
                        paged = True
                        break
            if paged:
                break
        if not paged:
            template, size, paged = _pagination_for_json_url(c["url"], c["json"], len(rows))
            ep.url, ep.page_size = template, size
    elif c["body"]:
        try:
            body0 = json.loads(c["body"])
        except ValueError:
            body0 = None
        if body0 is not None:
            n0 = _flat_numbers(body0)
            for o in siblings:
                try:
                    n1 = _flat_numbers(json.loads(o["body"] or ""))
                except ValueError:
                    continue
                for k, v in n0.items():
                    if k in n1 and n1[k] != v:
                        kind = _paging_kind(v, n1[k], len(rows))
                        if kind:
                            ep.body_page_path, ep.body_page_kind, paged = k, kind, True
                            ep.page_size = len(rows)
                            break
                if paged:
                    break
            if not paged:
                for k in n0:
                    leaf = _norm(k.split(".")[-1])
                    if leaf in ("page", "pagenumber", "pageindex"):
                        ep.body_page_path, ep.body_page_kind, paged = k, "page0" if n0[k] == 0 else "page", True
                    elif leaf in ("offset", "from", "skip", "start"):
                        ep.body_page_path, ep.body_page_kind, paged = k, "offset", True
                        ep.page_size = len(rows)
                    if paged:
                        break
    if paged:
        ep.params = _page_param()

    # it must work without the browser, or it is no use
    try:
        replay = fetcher.get(c["url"], method=c["method"], body=c["body"], headers=headers)
        if not replay.is_json or not isinstance(get_path(replay.json(), path), list):
            return None
    except Exception:
        return None

    plural = "products" if "price" in fields else "items"
    ep.description = (f"{plural.capitalize()} from the hidden API the page calls "
                      f"({parts.netloc}{parts.path}), {len(rows)} per request, no browser needed")
    page_parts = urlsplit(page_url)
    return Found("xhr", {plural: ep},
                 f"The page is built by JavaScript from a hidden JSON API ({parts.netloc}{parts.path}). "
                 "Found it by watching the page in a browser once; the API is now called directly, "
                 "without a browser.", f"{page_parts.scheme}://{page_parts.netloc}", len(rows))

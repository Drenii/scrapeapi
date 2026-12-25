"""Parse HTML and apply a spec's selectors to it."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any
from urllib.parse import urljoin

from lxml import html as lxml_html
from lxml.cssselect import CSSSelector

from .spec import EndpointSpec, FieldSpec

CURRENCY = r"(?:US\$|R\$|[$€£¥₹₽₩₺]|\b(?:USD|EUR|GBP|CHF|CAD|AUD|ALL|Lek[eë]?|kr|zł)\b)"
NUMBER = r"\d{1,3}(?:[.,\s]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
PRICE_RE = re.compile(rf"{CURRENCY}\s?(?:{NUMBER})|(?:{NUMBER})\s?{CURRENCY}", re.I)

RATING_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
IMAGE_ATTRS = ("src", "data-src", "data-lazy-src", "data-original", "srcset", "data-srcset")


@dataclass
class Document:
    root: Any
    url: str
    jsonld: list[dict] = field(default_factory=list)


def parse(html: str, url: str) -> Document:
    html = re.sub(r"^\s*<\?xml[^>]*\?>", "", html)
    root = lxml_html.document_fromstring(html or "<html></html>")
    base = root.xpath("//base/@href")
    base_url = urljoin(url, base[0]) if base else url
    jsonld = _read_jsonld(root)
    for bad in root.xpath("//script|//style|//noscript|//template"):
        bad.drop_tree()
    return Document(root=root, url=base_url, jsonld=jsonld)


def _read_jsonld(root) -> list[dict]:
    found: list[dict] = []

    def walk(obj):
        if isinstance(obj, list):
            for o in obj:
                walk(o)
        elif isinstance(obj, dict):
            found.append(obj)
            if "@graph" in obj:
                walk(obj["@graph"])

    for script in root.xpath('//script[@type="application/ld+json"]'):
        try:
            walk(json.loads(script.text or "", strict=False))
        except ValueError:
            continue
    return found


def jsonld_of_type(doc: Document, type_name: str) -> list[dict]:
    want = type_name.lower()
    out = []
    for obj in doc.jsonld:
        t = obj.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(isinstance(x, str) and x.lower() == want for x in types):
            out.append(obj)
    return out


# -- small helpers shared with detection ----------------------------------
def text_of(el) -> str:
    return " ".join(el.text_content().split())


def own_text(el) -> str:
    parts = [el.text or ""] + [c.tail or "" for c in el]
    return " ".join("".join(parts).split())


def is_element(node) -> bool:
    return isinstance(node.tag, str)


@lru_cache(maxsize=1024)
def _css(selector: str) -> CSSSelector:
    return CSSSelector(selector)


def select(scope, selector: str) -> list:
    if selector in ("", "."):
        return [scope]
    if selector.startswith(("./", "/", "(")):
        return [n for n in scope.xpath(selector) if hasattr(n, "tag")]
    return _css(selector)(scope)


# -- value conversion -----------------------------------------------------
def parse_price(raw: str) -> dict | None:
    m = PRICE_RE.search(raw)
    if not m:
        return None
    token = m.group(0)
    cur = re.search(CURRENCY, token, re.I)
    num = re.search(NUMBER, token).group(0).replace(" ", "")
    if "," in num and "." in num:
        dec = "," if num.rfind(",") > num.rfind(".") else "."
    elif "," in num or "." in num:
        sep = "," if "," in num else "."
        dec = sep if len(num) - num.rfind(sep) - 1 in (1, 2) else None
    else:
        dec = None
    digits = "".join(ch for ch in (num if dec is None else num.replace(dec, "#")) if ch.isdigit() or ch == "#")
    amount = float(digits.replace("#", "."))
    return {"amount": amount, "currency": cur.group(0) if cur else None}


def parse_number(raw: str):
    m = re.search(r"-?\d+(?:[.,]\d+)?", raw)
    if not m:
        return None
    v = float(m.group(0).replace(",", "."))
    return int(v) if v.is_integer() else v


def parse_rating(raw: str):
    for word in re.findall(r"[a-z]+", raw.lower()):
        if word in RATING_WORDS:
            return RATING_WORDS[word]
    return parse_number(raw)


def table_to_dict(el) -> dict[str, str]:
    out: dict[str, str] = {}
    for tr in el.xpath(".//tr"):
        cells = [c for c in tr if is_element(c) and c.tag in ("th", "td")]
        if len(cells) >= 2:
            out[text_of(cells[0])] = text_of(cells[1])
    for dt in el.xpath(".//dt"):
        dd = dt.xpath("following-sibling::dd[1]")
        if dd:
            out[text_of(dt)] = text_of(dd[0])
    return out


def convert(raw: str | None, ftype: str, base_url: str):
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    if ftype in ("url", "image"):
        if ftype == "image" and ("," in raw or " " in raw):  # srcset: take the first candidate
            raw = raw.split(",")[0].split()[0]
        return urljoin(base_url, raw)
    if ftype == "price":
        return parse_price(raw)
    if ftype == "number":
        return parse_number(raw)
    if ftype == "rating":
        return parse_rating(raw)
    return raw


def read_raw(el, attr: str | None) -> str | None:
    if attr is None:
        return text_of(el)
    if attr == "src" and el.tag == "img":  # lazy-loaded images keep the real URL elsewhere
        for a in IMAGE_ATTRS:
            v = el.get(a)
            if v and not v.startswith("data:"):
                return v
        return None
    return el.get(attr)


def extract_field(scope, spec: FieldSpec, base_url: str):
    elements = select(scope, spec.selector)
    values = []
    for el in elements:
        if spec.type == "table":
            v = table_to_dict(el) or None
        else:
            raw = read_raw(el, spec.attr)
            if raw is not None and spec.template:
                raw = spec.template.format(raw.strip())
            v = convert(raw, spec.type, base_url)
            if spec.type == "price" and v and not v["currency"] and spec.currency:
                v["currency"] = spec.currency
        if v is not None:
            if not spec.many:
                return v
            values.append(v)
    return values if spec.many else None


# -- JSON sources ---------------------------------------------------------
def get_path(obj, path: str | None):
    """Dotted path lookup: 'a.b', 'items.0.name', 'images.*.src' ('*' fans out into a list)."""
    if path in (None, "", "$"):
        return obj
    current, fanned = [obj], False
    for seg in path.split("."):
        nxt = []
        for c in current:
            if seg == "*":
                if isinstance(c, list):
                    nxt.extend(c)
                elif isinstance(c, dict):
                    nxt.extend(c.values())
                fanned = True
            elif isinstance(c, list):
                if seg.lstrip("-").isdigit() and -len(c) <= int(seg) < len(c):
                    nxt.append(c[int(seg)])
            elif isinstance(c, dict) and seg in c:
                nxt.append(c[seg])
        current = nxt
    if fanned:
        return current
    return current[0] if current else None


_NUMERIC = re.compile(r"\s*-?\d+(?:\.\d+)?\s*")


def html_to_text(s: str) -> str:
    if "<" not in s and "&" not in s:
        return " ".join(s.split())
    try:
        return text_of(lxml_html.fragment_fromstring(s, create_parent="div"))
    except Exception:
        return " ".join(re.sub(r"<[^>]+>", " ", s).split())


def convert_json(v, f: FieldSpec, item, base_url: str):
    if v is None or v == "" or f.type == "raw":
        return None if v == "" else v
    if isinstance(v, (dict, list)):
        return v
    if f.template is not None:
        v = f.template.format(v)
    numeric = isinstance(v, (int, float)) and not isinstance(v, bool) or (isinstance(v, str) and _NUMERIC.fullmatch(v))
    if f.type == "price":
        cur = f.currency or (get_path(item, f.currency_path) if f.currency_path else None)
        if numeric:
            amount = float(v) / (f.divide or 1)
            return {"amount": round(amount, 4), "currency": cur}
        p = parse_price(str(v))
        if p and not p["currency"]:
            p["currency"] = cur
        return p
    if f.type in ("number", "rating") and numeric:
        n = float(v) / (f.divide or 1)
        return int(n) if n.is_integer() else n
    if f.type == "html":
        return html_to_text(str(v)) or None
    if isinstance(v, (bool, int, float)) and f.type == "text":
        return v
    return convert(str(v), f.type, base_url)


def json_field(item, f: FieldSpec, base_url: str):
    v = get_path(item, f.path)
    if isinstance(v, list) and (f.many or "*" in (f.path or "")):
        out = [c for x in v if (c := convert_json(x, f, item, base_url)) is not None]
        return out if f.many else (out[0] if out else None)
    return convert_json(v, f, item, base_url)


def embedded_docs(html: str, where: str):
    """Yield the JSON documents embedded in a page: a <script> by selector, or 'var:NAME'."""
    if where.startswith("var:"):
        decoder = json.JSONDecoder(strict=False)
        for m in re.finditer(r"(?<![\w$])" + re.escape(where[4:]) + r"\s*=\s*(?=[\[{])", html):
            try:
                yield decoder.raw_decode(html, m.end())[0]
            except ValueError:
                continue
        return
    root = lxml_html.document_fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", html) or "<html></html>")
    try:
        elements = select(root, where)
    except Exception:  # a selector edited by hand into something invalid
        return
    for el in elements:
        try:
            yield json.loads(el.text or "", strict=False)
        except ValueError:
            continue


def extract_json(endpoint: EndpointSpec, doc, base_url: str):
    """None if `doc` does not hold what the endpoint expects."""
    if endpoint.items:
        rows = get_path(doc, endpoint.items)
        if not isinstance(rows, list):
            return None
        if not endpoint.fields:
            return rows
        return [
            {n: json_field(it, f, base_url) for n, f in endpoint.fields.items()} if isinstance(it, dict) else it
            for it in rows
        ]
    obj = get_path(doc, endpoint.root) if endpoint.root else doc
    if obj is None:
        return None
    if not endpoint.fields or not isinstance(obj, dict):
        return obj
    return {n: json_field(obj, f, base_url) for n, f in endpoint.fields.items()}


def set_path(obj, path: str, value) -> None:
    *head, last = path.split(".")
    for seg in head:
        obj = obj[int(seg)] if isinstance(obj, list) else obj.setdefault(seg, {})
    if isinstance(obj, list):
        obj[int(last)] = value
    else:
        obj[last] = value


# -- XML: feeds and sitemaps ----------------------------------------------
def _xml_root(data: bytes | str):
    from lxml import etree

    if isinstance(data, str):
        data = data.encode("utf-8")
    if data[:2] == b"\x1f\x8b":  # sitemap.xml.gz
        import zlib
        # 50 MB is the largest a sitemap may be; a tiny file can unpack to gigabytes
        data = zlib.decompressobj(31).decompress(data, 50_000_000)
    parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=False)
    return etree.fromstring(data.lstrip(), parser=parser)


def _child_text(el, *names) -> str | None:
    for name in names:
        got = el.xpath(f"./*[local-name()='{name}']")
        if got and (got[0].text or "").strip():
            return got[0].text.strip()
    return None


def feed_to_json(data: bytes | str) -> dict:
    """RSS 2.0 / RSS 1.0 / Atom -> {'title': ..., 'items': [{title, link, date, summary, ...}]}"""
    root = _xml_root(data)
    if root is None:
        return {"items": []}
    entries = root.xpath("//*[local-name()='item' or local-name()='entry']")
    items = []
    for e in entries:
        link = e.xpath("./*[local-name()='link'][not(@rel) or @rel='alternate']/@href")
        link = link[0] if link else _child_text(e, "link", "guid")
        summary = _child_text(e, "description", "summary")
        content = _child_text(e, "encoded", "content")
        image = (e.xpath("./*[local-name()='enclosure'][starts-with(@type,'image')]/@url")
                 or e.xpath(".//*[local-name()='content' or local-name()='thumbnail'][@url]/@url"))
        if not image:
            m = re.search(r"<img[^>]+src=[\"']([^\"']+)", summary or content or "")
            image = [m.group(1)] if m else []
        author = _child_text(e, "creator", "author")
        if author is None:
            name = e.xpath("./*[local-name()='author']/*[local-name()='name']/text()")
            author = name[0].strip() if name else None
        items.append({
            "title": _child_text(e, "title"),
            "link": link,
            "date": _child_text(e, "pubDate", "published", "updated", "date"),
            "summary": summary,
            "content": content,
            "author": author,
            "categories": [c for c in (e.xpath("./*[local-name()='category']/text()")
                                       + e.xpath("./*[local-name()='category']/@term")) if c.strip()],
            "image": image[0] if image else None,
            "id": _child_text(e, "guid", "id"),
        })
    return {"title": _child_text(root, "title") or _child_text(root.xpath("./*")[0], "title") if len(root) else None,
            "items": items}


def parse_sitemap(data: bytes | str) -> tuple[str, list[dict]]:
    """('index', [{'url'}]) for a sitemap index, ('urls', [{'url', 'lastmod'}]) for a urlset."""
    root = _xml_root(data)
    if root is None:
        return "urls", []
    kind = "index" if etree_localname(root) == "sitemapindex" else "urls"
    out = []
    for el in root.xpath("./*[local-name()='sitemap' or local-name()='url']"):
        loc = _child_text(el, "loc")
        if loc:
            entry = {"url": loc}
            lastmod = _child_text(el, "lastmod")
            if lastmod:
                entry["lastmod"] = lastmod
            out.append(entry)
    return kind, out


def csv_to_json(text: str) -> list[dict]:
    """CSV/TSV with a header row -> one dict per row. Finds the delimiter itself."""
    import csv
    import io

    text = text.lstrip("\ufeff")
    sample = "\n".join(text.splitlines()[:20])
    delimiter = max(",;\t|", key=lambda d: min((len(r) for r in csv.reader(io.StringIO(sample), delimiter=d) if r),
                                               default=0))
    rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), delimiter=delimiter, skipinitialspace=True)]
    rows = [r for r in rows if any(r)]
    if not rows:
        return []
    names: list[str] = []
    for i, h in enumerate(rows[0]):
        h = h or f"column_{i + 1}"
        names.append(h if h not in names else f"{h}_{i + 1}")
    return [{n: (r[i] if i < len(r) and r[i] != "" else None) for i, n in enumerate(names)} for r in rows[1:]]


def jsonl_to_json(text: str) -> list:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def xml_to_json(data: bytes | str) -> dict:
    """Any XML -> nested dicts: attributes and child elements become keys, repeated children a list."""
    def convert_el(el):
        out: dict[str, Any] = {etree_localname_of(k): v for k, v in el.attrib.items()}
        for c in el:
            if not is_element(c):
                continue
            name, value = etree_localname(c), convert_el(c)
            if name in out:
                if not isinstance(out[name], list):
                    out[name] = [out[name]]
                out[name].append(value)
            else:
                out[name] = value
        text = " ".join((el.text or "").split())
        if not out:
            return text or None
        if text:
            out["text"] = text
        return out

    root = _xml_root(data)
    return {} if root is None else {etree_localname(root): convert_el(root)}


def etree_localname_of(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def etree_localname(el) -> str:
    tag = el.tag if isinstance(el.tag, str) else ""
    return tag.rsplit("}", 1)[-1]


def extract_page(endpoint: EndpointSpec, page) -> Any:
    """Apply an endpoint to a fetched Page, whatever its source type."""
    if endpoint.source == "html":
        return extract(endpoint, parse(page.html, page.url))
    if endpoint.source == "feed":
        docs = [feed_to_json(page.raw or page.html)]
    elif endpoint.source == "csv":
        docs = [csv_to_json(page.html)]
    elif endpoint.source == "jsonl":
        docs = [jsonl_to_json(page.html)]
    elif endpoint.source == "xml":
        docs = [xml_to_json(page.raw or page.html)]
    elif endpoint.source == "json":
        docs = [page.json()]
    else:
        docs = embedded_docs(page.html, endpoint.embedded or "")
    for doc in docs:
        result = extract_json(endpoint, doc, page.url)
        if result is not None:
            return result
    return [] if endpoint.items else {}


def extract(endpoint: EndpointSpec, doc: Document):
    if endpoint.items:
        rows = []
        for item in select(doc.root, endpoint.items):
            row = {name: extract_field(item, f, doc.url) for name, f in endpoint.fields.items()}
            if any(v not in (None, [], {}) for v in row.values()):
                rows.append(row)
        return rows
    obj = {name: extract_field(doc.root, f, doc.url) for name, f in endpoint.fields.items()}
    if endpoint.jsonld:
        found = jsonld_of_type(doc, endpoint.jsonld)
        if found:
            obj["structured"] = found[0]
    return obj

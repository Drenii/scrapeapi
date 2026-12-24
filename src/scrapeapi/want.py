"""Find the content a person asks for, by an example of it.

`want={"title": "A Light in the Attic", "price": "51.77", "rating": None}` says: the record I mean
has these values. Every list of records on the page (HTML blocks, tables, JSON) is searched for
them; the one that holds the most examples is the list, and the places the examples were found in
are the fields. A name without an example picks a detected field by its name.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from .detect import _field_candidates, find_lists, find_tables, item_selector, looks_like_price, name_fields, unique_css
from .discover import _flatten, map_json_fields
from .extract import extract_field, is_element, json_field, parse_price, select, text_of
from .spec import FieldSpec

SYNONYMS = [{"title", "name", "headline", "heading", "label"}, {"price", "cost", "amount"},
            {"image", "img", "picture", "photo", "thumbnail"}, {"url", "link", "href", "address"},
            {"description", "summary", "excerpt", "body", "text", "content"}, {"rating", "stars", "score", "review"},
            {"availability", "stock", "available"}, {"date", "published", "posted", "time", "created"},
            {"author", "writer", "by", "creator"}, {"tags", "categories", "category", "labels", "topics"},
            {"company", "brand", "vendor", "manufacturer"}, {"location", "place", "city"}]


# -- everything that could be a field ------------------------------------------
def html_pool(items: list) -> dict[str, FieldSpec]:
    """Detected fields by name, then every other varying value under a '~' name."""
    if not items:
        return {}
    cands = _field_candidates(items)
    pool = dict(name_fields(cands))
    pool.update({f"~{i}": FieldSpec(selector=c.selector, attr=c.attr, many=c.many) for i, c in enumerate(cands)})
    return pool


def json_pool(rows: list) -> dict[str, FieldSpec]:
    records = [r for r in rows if isinstance(r, dict)]
    pool = map_json_fields(records)
    leaves = {k: v for r in records[:20] for k, v in _flatten(r).items()}
    pool.update({f"~{k}": FieldSpec(path=k, many=isinstance(v, list)) for k, v in leaves.items()})
    return pool


# -- comparing -------------------------------------------------------------------
def _norm(v) -> str:
    return " ".join(str(v).split()).casefold().strip("\"'“”‘’")


def closeness(value, example: str, base_url: str = "") -> int:
    """3 = the same, 2 = the same price or address, 1 = contains the example, 0 = something else."""
    if value in (None, "", [], {}):
        return 0
    if isinstance(value, list):
        return max((closeness(v, example, base_url) for v in value), default=0)
    want = _norm(example)
    if isinstance(value, dict):
        amount = value.get("amount")
        p = parse_price(example)
        number = p["amount"] if p else _number(example)
        return 2 if amount is not None and number is not None and abs(float(amount) - number) < 0.005 else 0
    got = _norm(value)
    if got == want:
        return 3
    if base_url and re.match(r"^(https?:/)?/\S+$", example.strip()) and \
            urljoin(base_url, str(value)) == urljoin(base_url, example.strip()):
        return 2
    return 1 if len(want) >= 4 and want in got else 0


def _number(s: str) -> float | None:
    s = s.strip()
    return float(s.replace(",", ".")) if re.fullmatch(r"\d+(?:[.,]\d+)?", s) else None


def name_match(wanted: str, names: list[str]) -> str | None:
    """The detected field a person most likely means by `wanted`."""
    w = wanted.lower()
    if w in names:
        return w
    group = next((g for g in SYNONYMS if w in g), {w})
    for test in (lambda n: n in group,
                 lambda n: bool(set(n.split("_")) & (group | {w}))):
        for n in names:
            if test(n):
                return n
    return None


@dataclass
class Matched:
    fields: dict[str, FieldSpec]
    score: tuple = (0, 0, 0)
    items: str | None = None
    rows: list = field(default_factory=list)
    pool: dict[str, FieldSpec] = field(default_factory=dict)
    """Every field of the same records."""


def _pick(pool: dict[str, FieldSpec], read, rows: list, examples: dict[str, str], base_url: str) -> Matched:
    """For each example the closest field; an example found in the same row as the others counts most."""
    values = {k: [read(r, f) for r in rows] for k, f in pool.items()}
    chosen, exact, hit_rows = {}, 0, []
    for name, ex in examples.items():
        best = None
        for k, vals in values.items():
            for i, v in enumerate(vals):
                c = closeness(v, ex, base_url)
                if not c:
                    continue
                filled = sum(x not in (None, "", [], {}) for x in vals) / len(vals)
                s = (c, k == name, not k.startswith("~"), filled, -i)
                if best is None or s > best[0]:
                    best = (s, k, i)
        if best:
            chosen[name] = best[1]
            exact += best[0][0]
            hit_rows.append(best[2])
    together = max((hit_rows.count(i) for i in hit_rows), default=0)
    fields = {}
    for name, k in chosen.items():
        f = pool[k]
        if k.startswith("~") and f.type == "text":
            kind = {"href": "url", "src": "image"}.get(f.attr or "", None) or (
                "price" if looks_like_price(examples[name]) else "text")
            f = f.model_copy(update={"type": kind})
        fields[name] = f
    return Matched(fields, (len(chosen), together, exact), pool={k: f for k, f in pool.items() if not k.startswith("~")})


def in_json(rows: list, examples: dict[str, str], base_url: str) -> Matched:
    rows = [r for r in rows if isinstance(r, dict)][:300]
    if not rows:
        return Matched({})
    return _pick(json_pool(rows), lambda r, f: json_field(r, f, base_url), rows, examples, base_url)


def in_html(doc, examples: dict[str, str]) -> Matched:
    """The best list on the page for these examples."""
    best = Matched({})
    options = [(t.items_selector, t.fields) for t in find_tables(doc)[:6]]
    options += [(item_selector(doc.root, c), None) for c in find_lists(doc.root)[:25]]
    needles = [_norm(e) for e in examples.values()]
    for selector, known in options:
        items = select(doc.root, selector)[:300]
        text = _norm(" ".join(text_of(i) for i in items))
        attrs = [k for k in needles if k not in text]
        if len(attrs) == len(needles) and not any("/" in k or "." in k for k in needles):
            continue  # none of the examples is anywhere in this list
        pool = {**html_pool(items), **(known or {})}
        m = _pick(pool, lambda r, f: extract_field(r, f, doc.url), items, examples, doc.url)
        if m.score > best.score:
            m.items = selector
            if "url" not in m.fields and "url" in pool:
                m.fields["url"] = pool["url"]  # needed to open the items' own pages
            best = m
            best.rows = items
    return best


def in_page(doc, examples: dict[str, str]) -> Matched:
    """Single values anywhere on the page (for a page about one thing)."""
    fields, exact = {}, 0
    for name, ex in examples.items():
        best = None
        for el in doc.root.iter():
            if not is_element(el) or el.tag in ("script", "style", "html", "body", "head", "title"):
                continue
            size = len(el.xpath(".//*"))
            options = [(None, text_of(el))] if size <= 8 else []
            options += [(a, urljoin(doc.url, el.get(a)) if a in ("href", "src") else el.get(a))
                        for a in ("href", "src", "content", "datetime", "title", "alt") if el.get(a)]
            for attr, v in options:
                c = closeness({"amount": p["amount"]}, ex) if looks_like_price(ex) and (p := parse_price(v or "")) \
                    and len(v) < 40 else closeness(v, ex, doc.url)
                s = (c, attr is None, -size)
                if c and (best is None or s > best[0]):
                    best = (s, el, attr)
        if best:
            (c, *_), el, attr = best
            kind = {"href": "url", "src": "image"}.get(attr or "", "price" if looks_like_price(ex) else "text")
            fields[name] = FieldSpec(selector=unique_css(el, doc.root), attr=attr, type=kind)
            exact += c
    return Matched(fields, (len(fields), len(fields), exact))

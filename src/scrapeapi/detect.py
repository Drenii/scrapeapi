"""Heuristics that look at a page and work out what data it holds.

- find_listing: the repeated block (product cards, search results, ...) and its fields
- find_pagination: how to reach page 2, 3, ...
- find_detail: title / price / image / description / specs of a single-item page
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import mean
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

from .extract import (
    PRICE_RE,
    Document,
    convert,
    is_element,
    jsonld_of_type,
    own_text,
    parse_rating,
    read_raw,
    select,
    text_of,
)
from .spec import FieldSpec

SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "head", "iframe", "link", "meta",
             "br", "hr", "path", "option", "source", "input", "button", "select", "form"}
BAD_CONTEXT = re.compile(r"\b(nav|navbar|menu|footer|header|breadcrumbs?|pagination|pager|sidebar|cookie|social|share)\b", re.I)
GOOD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
GENERATED = re.compile(r"\d{3,}|^(css|sc|jsx|svelte|emotion|tw)-|__[A-Za-z0-9-]{5,}$")
AVAILABILITY_RE = re.compile(r"\b(in stock|out of stock|sold out|available|unavailable|pre-?order)\b", re.I)
RATING_TEXT_RE = re.compile(r"^\s*(rated\s*)?\d(?:[.,]\d+)?\s*(?:/\s*(?:5|10)|out of (?:5|10)|stars?)?\s*$", re.I)
NEXT_TEXT_RE =re.compile(r"^(next( page)?|›|»|>|→|next ›|next »|next →|weiter|suivant|siguiente|avanti|para)$", re.I)


# -- selector building ------------------------------------------------------
def good_classes(el) -> list[str]:
    return [c for c in (el.get("class") or "").split() if GOOD_NAME.match(c) and not GENERATED.search(c)]


def _good_id(el) -> str | None:
    i = el.get("id")
    return i if i and GOOD_NAME.match(i) and not GENERATED.search(i) else None


def _nth_of_type(el) -> tuple[int, int]:
    parent = el.getparent()
    if parent is None:
        return 1, 1
    same = [c for c in parent if is_element(c) and c.tag == el.tag]
    return same.index(el) + 1, len(same)


def _segment(el, classes: list[str] | None = None, force_nth: bool = False) -> str:
    classes = good_classes(el) if classes is None else classes
    seg = el.tag + "".join("." + c for c in classes)
    idx, total = _nth_of_type(el)
    if total > 1 and (force_nth or not classes):
        seg += f":nth-of-type({idx})"
    return seg


def unique_css(el, root) -> str:
    """A CSS selector whose first match in `root` is `el`, as short as it can be."""
    parts: list[str] = []
    cur = el
    while cur is not None and is_element(cur) and cur.tag not in ("html", "body"):
        ident = _good_id(cur)
        if ident:
            parts.insert(0, "#" + ident)
        else:
            parts.insert(0, _segment(cur))
        sel = " > ".join(parts)
        try:
            got = select(root, sel)
        except Exception:
            got = []
        if got and got[0] is el and (len(got) == 1 or ident):
            return sel
        cur = cur.getparent()
    sel = " > ".join(parts)
    got = select(root, sel)
    if got and got[0] is el:
        return sel
    return root.getroottree().getpath(el)  # absolute XPath as a last resort


def _bad_context(el) -> bool:
    cur, depth = el, 0
    while cur is not None and depth < 12:
        if cur.tag in ("nav", "header", "footer", "aside"):
            return True
        label = f"{cur.get('id') or ''} {cur.get('class') or ''} {cur.get('role') or ''}"
        if BAD_CONTEXT.search(label.replace("-", " ").replace("_", " ")):
            return True
        cur, depth = cur.getparent(), depth + 1
    return False


# -- listing detection ------------------------------------------------------
@dataclass
class ListCandidate:
    tag: str
    classes: list[str]
    items: list
    score: float


def _structure(el, max_depth: int = 4) -> set[str]:
    out = set()

    def walk(node, path, depth):
        for c in node:
            if is_element(c) and c.tag not in SKIP_TAGS:
                p = f"{path}/{c.tag}"
                out.add(p)
                if depth < max_depth:
                    walk(c, p, depth + 1)

    walk(el, "", 1)
    return out


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 1.0


def _score(members: list) -> float:
    sample = members[:40]
    texts, rich, structs = [], [], []
    has_img = False
    for m in sample:
        t = text_of(m)
        texts.append(t)
        links = bool(m.xpath(".//a[@href]")) or (m.tag == "a" and m.get("href"))
        imgs = bool(m.xpath(".//img"))
        has_img |= imgs
        price = len(t) < 2000 and bool(PRICE_RE.search(t))
        rich.append(1.0 * bool(links) + 1.5 * imgs + 2.5 * price + min(len(t), 300) / 150)
        structs.append(_structure(m))
    avg_len = mean(len(t) for t in texts)
    if avg_len < 3 and not has_img:
        return 0.0
    pairs = [(i, j) for i in range(min(6, len(structs))) for j in range(i + 1, min(7, len(structs)))]
    similarity = mean(_jaccard(structs[i], structs[j]) for i, j in pairs) if pairs else 1.0
    penalty = 1.0
    if avg_len > 1500:
        penalty *= 0.2
    if avg_len < 25 and not has_img:
        penalty *= 0.3
    if len(set(texts)) < 0.5 * len(texts):
        penalty *= 0.3
    if _bad_context(members[0]):
        penalty *= 0.3
    return len(members) ** 0.5 * mean(rich) * (0.2 + similarity) * penalty


def find_lists(root) -> list[ListCandidate]:
    groups: dict[tuple, list] = {}
    for parent in root.iter():
        if not is_element(parent) or parent.tag in SKIP_TAGS:
            continue
        by_tag: dict[str, list] = defaultdict(list)
        for c in parent:
            if is_element(c) and c.tag not in SKIP_TAGS:
                by_tag[c.tag].append(c)
        for tag, group in by_tag.items():
            if len(group) < 3:
                continue
            counts = Counter(c for g in group for c in set(good_classes(g)))
            core = sorted(c for c, n in counts.items() if n >= 0.6 * len(group))
            members = [g for g in group if set(core) <= set(good_classes(g))]
            if len(members) < 3:
                continue
            # Grids split over several rows share tag+classes: merge them into one list.
            key = (tag, tuple(core)) if core else (tag, id(parent))
            groups.setdefault(key, []).extend(members)
    out = []
    for (tag, core), members in groups.items():
        s = _score(members)
        if s > 0:
            out.append(ListCandidate(tag, list(core) if isinstance(core, tuple) else [], members, s))
    out.sort(key=lambda c: -c.score)
    return out


def item_selector(root, cand: ListCandidate) -> str:
    members = set(cand.items)
    if cand.classes:
        sel = cand.tag + "".join("." + c for c in cand.classes)
        got = select(root, sel)
        if members <= set(got) and len(got) <= 1.5 * len(members):
            return sel
    parent = cand.items[0].getparent()
    sel = unique_css(parent, root) + " > " + cand.tag + "".join("." + c for c in cand.classes)
    if sel.startswith("/"):  # parent needed an XPath
        return sel + "/" + cand.tag
    return sel


# -- fields inside an item ---------------------------------------------------
@dataclass
class _FieldCand:
    selector: str
    attr: str | None
    values: list  # raw string per item (None = missing)
    el: object  # a sample element
    kind: str  # text / href / title / src / alt / rating / content
    many: bool = False


def _repeatable(el) -> bool:
    """Is `el` one of several identical siblings (tags, colour swatches, ...)?"""
    classes = frozenset(good_classes(el))
    if not classes and el.tag not in ("li", "a"):
        return False
    parent = el.getparent()
    if parent is None:
        return False
    same = [c for c in parent if is_element(c) and c.tag == el.tag and frozenset(good_classes(c)) == classes]
    return len(same) > 1


def _rel_selector(item, el, sample_els: list, many: bool = False) -> str:
    """Selector from `item` down to `el`, keeping only classes shared by all samples."""
    chain = []
    cur = el
    while cur is not None and cur is not item:
        chain.insert(0, cur)
        cur = cur.getparent()
    parts = []
    for depth, node in enumerate(chain):
        # classes shared by the node at this depth across the sample items
        peers = []
        for s in sample_els:
            anc = s
            for _ in range(len(chain) - 1 - depth):
                anc = anc.getparent() if anc is not None else None
            if anc is not None:
                peers.append(set(good_classes(anc)))
        common = [c for c in good_classes(node) if all(c in p for p in peers)]
        if many and node is el:
            parts.append(node.tag + "".join("." + c for c in common))
        else:
            parts.append(_segment(node, common))
    return " > ".join(parts)


def _xpath_rel(item, el) -> str:
    chain = []
    cur = el
    while cur is not None and cur is not item:
        idx, _ = _nth_of_type(cur)
        chain.insert(0, f"{cur.tag}[{idx}]")
        cur = cur.getparent()
    return "./" + "/".join(chain)


def _pos_key(item, el) -> tuple:
    key = []
    cur = el
    while cur is not None and cur is not item:
        key.append((cur.tag, _nth_of_type(cur)[0]))
        cur = cur.getparent()
    return tuple(reversed(key))


def _field_candidates(items: list) -> list[_FieldCand]:
    n = len(items)
    occurrences: dict[tuple, list] = defaultdict(list)
    order: dict[tuple, int] = {}
    many_keys: set[tuple] = set()
    for i, item in enumerate(items):
        inside_repeated: set = set()
        for el in item.iter():
            if el is item or not is_element(el) or el.tag in SKIP_TAGS:
                continue
            parent = el.getparent()
            if parent in inside_repeated:  # children of a repeated element: covered by it
                inside_repeated.add(el)
                continue
            key = _pos_key(item, el)
            if _repeatable(el):
                inside_repeated.add(el)
                key = key[:-1] + ((el.tag, "*", frozenset(good_classes(el))),)
                many_keys.add(key)
            if not occurrences[key] or occurrences[key][-1][0] != i:
                occurrences[key].append((i, el))
            order.setdefault(key, len(order))
    out: list[_FieldCand] = []
    for key in sorted(occurrences, key=order.get):
        occ = occurrences[key]
        if len(occ) < max(2, 0.5 * n):
            continue
        many = key in many_keys
        sample_item, sample_el = items[occ[0][0]], occ[0][1]
        sel = _rel_selector(sample_item, sample_el, [e for _, e in occ], many)
        hits = sum(1 for i, e in occ if (r := select(items[i], sel)) and r[0] is e)
        if hits < 0.8 * len(occ):
            if many:
                continue
            sel = _xpath_rel(sample_item, sample_el)
        found = [select(item, sel) for item in items]

        def collect(attr):
            out_vals = []
            for els in found:
                raws = [r for r in (read_raw(e, attr) for e in els[: None if many else 1]) if r]
                out_vals.append(" | ".join(raws) if raws else None)
            return out_vals

        el = sample_el
        kinds: list[tuple[str | None, str]] = []
        small = len(el.xpath(".//*")) <= 6
        full = text_of(el)
        # own text, or a small wrapper whose pieces only make sense together: <span>€</span><span>49</span>
        if small and (own_text(el) or looks_like_price(full)):
            kinds.append((None, "text"))
        if el.tag == "a" and el.get("href"):
            kinds.append(("href", "href"))
        if el.get("title"):
            kinds.append(("title", "title"))
        if el.tag == "img":
            kinds += [("src", "src"), ("alt", "alt")]
        if el.get("data-rating") or re.search(r"rating|stars?\b", el.get("class") or "", re.I):
            for attr in ("data-rating", "aria-label", "title", "class", None):
                if attr is None or el.get(attr):
                    kinds.append((attr, "rating"))
        if el.get("itemprop") and el.get("content"):
            kinds.append(("content", "content"))
        rating_found = False
        for attr, kind in kinds:
            if kind == "rating" and rating_found:
                continue
            values = collect(attr)
            present = [v for v in values if v and v.strip()]
            if len(present) < max(2, 0.5 * n):
                continue
            if kind == "rating":
                ok = (lambda v: RATING_TEXT_RE.match(v)) if attr is None else (lambda v: parse_rating(v) is not None)
                if sum(bool(ok(v)) for v in present) < 0.8 * len(present):
                    continue
                rating_found = True
            elif len(present) >= 3 and len(set(present)) == 1:
                continue  # same on every item ("Add to basket"): not data
            out.append(_FieldCand(sel, attr, values, el, kind, many))
    return out


def _snake(name: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", re.sub(r"([a-z])([A-Z])", r"\1_\2", name)).strip("_").lower()
    return s if s and not s[0].isdigit() else f"field_{s}"


def looks_like_price(v: str) -> bool:
    """Mostly a price ('£63.00', 'From $10'), not text that contains one ('Bulbasaur £63.00')."""
    m = PRICE_RE.search(v)
    return bool(m) and len(v) < 40 and len(m.group(0)) >= 0.5 * len(v.strip())


def _is_price(c: _FieldCand) -> bool:
    vals = [v for v in c.values if v]
    return c.kind in ("text", "content") and bool(vals) and \
        sum(1 for v in vals if looks_like_price(v)) >= 0.6 * len(vals)


def name_fields(cands: list[_FieldCand]) -> dict[str, FieldSpec]:
    fields: dict[str, FieldSpec] = {}
    used: list[tuple] = []  # value signatures already taken

    def sig(c):
        return tuple((v or "").strip().lower() for v in c.values)

    taken_many: list = []  # sample elements of list fields

    def take(name, c, ftype="text"):
        base, k = name, 2
        while name in fields:
            name, k = f"{base}_{k}", k + 1
        fields[name] = FieldSpec(selector=c.selector, attr=c.attr, type=ftype, many=c.many)
        used.append(sig(c))
        if c.many:
            taken_many.append(c.el)

    def truncated_copy(a: str, b: str) -> bool:
        a = re.sub(r"(\.\.\.|…)$", "", a).strip()
        return bool(a) and a != b and b.startswith(a)

    def free(c):
        s = sig(c)
        if s in used:
            return False
        for u in used:  # "A Light in the ..." duplicates "a light in the attic"
            pairs = [(x, y) for x, y in zip(s, u) if x and y]
            if pairs and sum(x == y or truncated_copy(x, y) for x, y in pairs) >= 0.8 * len(pairs):
                return False
        # "Bulbasaur £63.00" is just title + price glued together
        leftovers = []
        for i, x in enumerate(s):
            if len(x) <= 8 or c.kind != "text":
                continue
            for u in used:
                if u[i] and len(u[i]) > 1:
                    x = x.replace(u[i], " ")
            leftovers.append(len(x.strip()) <= 3)
        if leftovers and len(used) >= 2 and sum(leftovers) >= 0.8 * len(leftovers):
            return False
        return True

    # title: prefer link titles and headings, then link text, then image alt
    def title_score(c):
        vals = [v for v in c.values if v]
        avg = mean(len(v) for v in vals) if vals else 0
        if c.many or not (4 <= avg <= 200) or _is_price(c):
            return 0
        s = {"title": 3, "text": 1, "alt": 1.5}.get(c.kind, 0)
        if c.kind == "text" and re.match(r"h[1-6]$", c.el.tag):
            s += 3
        if c.kind == "text" and c.el.tag == "a":
            s += 2
        if c.kind == "text" and re.search(r"title|name", c.el.get("class") or "", re.I):
            s += 2
        if c.el.get("itemprop") == "name":
            s += 3
        return s + min(avg, 80) / 80

    ranked = sorted(cands, key=title_score, reverse=True)
    if ranked and title_score(ranked[0]) > 0:
        take("title", ranked[0])

    single = [c for c in cands if not c.many]
    prices = [c for c in single if _is_price(c) and free(c)]
    for c in prices:
        if not free(c):
            continue
        struck = c.el.tag in ("del", "s", "strike") or re.search(
            r"old|was|regular|compare|original|before|strike", c.el.get("class") or "", re.I)
        take("old_price" if struck else "price", c, "price")

    for kind, name, ftype in (("href", "url", "url"), ("src", "image", "image"), ("rating", "rating", "rating")):
        for c in sorted(single, key=lambda c: c.attr is None):  # attributes before text
            if c.kind == kind and free(c):
                take(name, c, ftype)
                break

    # list fields (tags, colours, sizes...)
    for c in cands:
        if c.many and c.kind == "text" and free(c):
            classes = good_classes(c.el)
            base = _snake(classes[0]) if classes else c.el.tag
            take(base if base.endswith("s") else base + "s", c)

    def contains_list(c):
        return any(c.el in m.iterancestors() for m in taken_many)

    extras = 0
    for c in single:
        if extras >= 8 or not free(c) or c.kind in ("href", "src", "alt", "rating") or contains_list(c):
            continue
        if c.kind == "title" and "title" in fields:
            continue
        vals = [v for v in c.values if v]
        if c.el.get("itemprop"):
            name = _snake(c.el.get("itemprop"))
        elif any(AVAILABILITY_RE.search(v) for v in vals):
            name = "availability"
        elif mean(len(v) for v in vals) > 150:
            name = "description"
        else:
            classes = good_classes(c.el) or good_classes(c.el.getparent())
            name = _snake(classes[0]) if classes else c.el.tag
        take(name, c)
        extras += 1
    return fields


@dataclass
class Listing:
    items_selector: str
    fields: dict[str, FieldSpec]
    count: int
    score: float


def find_listing(doc: Document) -> Listing | None:
    for cand in find_lists(doc.root)[:5]:
        fields = name_fields(_field_candidates(cand.items))
        if len(fields) >= 2:
            sel = item_selector(doc.root, cand)
            return Listing(sel, fields, len(select(doc.root, sel)), cand.score)
    return None


# -- pagination ---------------------------------------------------------------
def _escape_braces(s: str) -> str:
    return s.replace("{", "{{").replace("}", "}}")


def find_next_link(doc: Document) -> tuple[str, str] | None:
    """Returns (selector, absolute href) of the 'next page' link."""
    root = doc.root
    for sel in ('link[rel="next"]', 'a[rel="next"]', 'a[rel~="next"]'):
        got = select(root, sel)
        if got and got[0].get("href"):
            return sel, urljoin(doc.url, got[0].get("href"))
    for a in root.iter("a"):
        href = a.get("href") or ""
        if not href or href.startswith(("#", "javascript:")):
            continue
        label = " ".join(f"{a.get('aria-label') or ''} {a.get('title') or ''}".split())
        txt = text_of(a)
        cls = f"{a.get('class') or ''} {(a.getparent().get('class') or '') if a.getparent() is not None else ''}"
        if NEXT_TEXT_RE.match(txt) or re.search(r"\bnext\b", label, re.I) or re.search(r"\bnext\b", cls, re.I):
            return unique_css(a, root), urljoin(doc.url, href)
    return None


def page_template(current: str, nxt: str) -> str | None:
    """Turn the next-page URL into a template with a {page} placeholder, if possible."""
    cu, nu = urlsplit(current), urlsplit(nxt)
    cq, nq = dict(parse_qsl(cu.query)), parse_qsl(nu.query, keep_blank_values=True)
    for k, v in nq:
        if v.isdigit() and (int(v) == 2 or (cq.get(k, "").isdigit() and int(cq[k]) + 1 == int(v))):
            query = "&".join(
                f"{quote(kk, safe='')}=" + ("{page}" if kk == k else _escape_braces(quote(vv, safe="")))
                for kk, vv in nq
            )
            return _escape_braces(urlunsplit(nu._replace(query=""))) + "?" + query
    for m in reversed(list(re.finditer(r"\d+", nu.path))):
        before, after = nu.path[: m.start()], nu.path[m.end():]
        cur_match = re.fullmatch(re.escape(before) + r"(\d+)" + re.escape(after), cu.path)
        if int(m.group()) == 2 or (cur_match and int(cur_match.group(1)) + 1 == int(m.group())):
            path = _escape_braces(before) + "{page}" + _escape_braces(after)
            rest = _escape_braces(urlunsplit(nu._replace(path="")))
            scheme_host, _, query = rest.partition("?")
            return scheme_host + path + (("?" + query) if query else "")
    return None


# -- single-item (detail) pages ------------------------------------------------
def find_detail(doc: Document) -> tuple[dict[str, FieldSpec], str | None]:
    root = doc.root
    fields: dict[str, FieldSpec] = {}

    def meta(sel):
        got = select(root, sel)
        return got[0] if got and (got[0].get("content") or "").strip() else None

    h1 = next((h for h in root.iter("h1") if text_of(h)), None)
    if h1 is not None:
        fields["title"] = FieldSpec(selector=unique_css(h1, root))
    elif meta('meta[property="og:title"]') is not None:
        fields["title"] = FieldSpec(selector='meta[property="og:title"]', attr="content")

    price_meta = select(root, '[itemprop="price"]')
    if price_meta:
        el = price_meta[0]
        attr = "content" if el.get("content") else None
        fields["price"] = FieldSpec(selector='[itemprop="price"]', attr=attr, type="price" if attr is None else "number")
    else:
        started = h1 is None
        for el in root.iter():
            if el is h1:
                started = True
            if not started or not is_element(el) or el.tag in SKIP_TAGS:
                continue
            # "£<span>63.00</span>" is split over elements: test the whole text of small elements
            t = text_of(el)
            if t and len(el.xpath(".//*")) <= 4 and looks_like_price(t) and not _bad_context(el):
                fields["price"] = FieldSpec(selector=unique_css(el, root), type="price")
                break

    if meta('meta[property="og:image"]') is not None:
        fields["image"] = FieldSpec(selector='meta[property="og:image"]', attr="content", type="image")
    elif h1 is not None:
        anc = h1.getparent()
        for _ in range(5):
            if anc is None:
                break
            imgs = [i for i in anc.iter("img") if (read_raw(i, "src") or "").split("?")[0][-4:] != ".svg"]
            if imgs:
                fields["image"] = FieldSpec(selector=unique_css(imgs[0], root), attr="src", type="image")
                break
            anc = anc.getparent()

    for sel in ('meta[name="description"]', 'meta[property="og:description"]'):
        if meta(sel) is not None:
            fields["description"] = FieldSpec(selector=sel, attr="content")
            break
    else:
        for el in root.iter():
            if not is_element(el) or el.tag in SKIP_TAGS:
                continue
            label = f"{el.get('id') or ''} {el.get('class') or ''} {el.get('itemprop') or ''}"
            if re.search(r"description", label, re.I) and len(text_of(el)) > 50 and not _bad_context(el):
                fields["description"] = FieldSpec(selector=unique_css(el, root))
                break

    for el in root.iter():
        if not is_element(el) or el.tag in SKIP_TAGS or el is h1:
            continue
        t = own_text(el)
        if t and len(t) < 60 and AVAILABILITY_RE.search(t) and not _bad_context(el):
            fields["availability"] = FieldSpec(selector=unique_css(el, root))
            break

    for el in root.iter("table", "dl"):
        rows = el.xpath(".//tr[count(th|td)>=2]") if el.tag == "table" else el.xpath("./dt")
        if len(rows) >= 2 and not _bad_context(el):
            fields["specs"] = FieldSpec(selector=unique_css(el, root), type="table")
            break

    jsonld_type = "Product" if jsonld_of_type(doc, "Product") else None
    return fields, jsonld_type


def first_value(doc: Document, items_selector: str, f: FieldSpec):
    for item in select(doc.root, items_selector):
        got = select(item, f.selector)
        if got:
            v = convert(read_raw(got[0], f.attr), f.type, doc.url)
            if v:
                return v
    return None

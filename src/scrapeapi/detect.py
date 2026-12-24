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
BAD_CONTEXT = re.compile(r"\b(nav|navbar|menu|footer|header|breadcrumbs?|pagination|pager|prevnext|sidebar|cookie|social|share)\b", re.I)
GOOD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
GENERATED = re.compile(r"\d{3,}|^(css|sc|jsx|svelte|emotion|tw)-|__[A-Za-z0-9-]{5,}$")
AVAILABILITY_RE = re.compile(r"\b(in stock|out of stock|sold out|available|unavailable|pre-?order)\b", re.I)
RATING_TEXT_RE = re.compile(r"^\s*(rated\s*)?\d(?:[.,]\d+)?\s*(?:/\s*(?:5|10)|out of (?:5|10)|stars?)?\s*$", re.I)
NEXT_TEXT_RE =re.compile(r"^(next( page)?|›|»|>|→|next ›|next »|next →|weiter|suivant|siguiente|avanti|para)$", re.I)


# classes that say how something looks, not what it is
STYLE_CLASS = re.compile(
    r"^(?:[a-z]{1,2}|f\d|tmp|is|has|js|col|row|flex|inline|block|text|font|color|fg|bg|btn|button|float|pull|small|large|"
    r"big|muted|lead|clearfix|container|wrapper|grid|nowrap|active|first|last|odd|even|link|icon|badge|right|left|center|"
    r"hidden|visible|show|no|sr|w|h|mb|mt|pt|pb|px|py|mx|my|border|rounded|shadow|align|d|display|position|card|item|"
    r"panel|box|content|inner|outer|details?|mw|octicon|span|div)(?:[-_].*|\d+)?$", re.I)
TAG_NAMES = {"a": "link", "p": "text", "span": "text", "div": "text", "time": "date", "small": "note", "b": "label",
             "strong": "label", "em": "note", "i": "note", "li": "entry", "dd": "value", "dt": "label", "td": "value"}
BAD_LINK = re.compile(r"log-?in|sign-?in|sign-?up|register|return_to|/share|mailto:|javascript:|#", re.I)
JSONLD_TYPES = ("Product", "Article", "NewsArticle", "BlogPosting", "JobPosting", "Recipe", "Event", "Book", "Movie",
                "Course", "SoftwareApplication", "LocalBusiness", "Restaurant", "RealEstateListing", "Vehicle")


def field_name(el) -> str:
    """A name for what `el` holds, from the page's own labels."""
    if el.get("itemprop"):
        return _snake(el.get("itemprop"))
    if el.tag == "time":
        return "date"
    for node in (el, el.getparent()):
        if node is None:
            continue
        for c in good_classes(node):
            if not STYLE_CLASS.match(c):
                return _snake(re.sub(r"[-_](text|label|value|wrapper|container)$", "", c))
    if re.match(r"h[1-6]$", el.tag):
        return "heading"
    return TAG_NAMES.get(el.tag, el.tag)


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
    while cur is not None and depth < 12 and cur.tag not in ("body", "html"):  # those carry theme settings as classes
        if cur.tag in ("nav", "header", "footer", "aside"):
            return True
        # 'with-sidebar' says something about the neighbours, not about this element
        classes = re.sub(r"\b(?:with|has|no|js|is)-\S+", "", cur.get("class") or "")
        label = f"{cur.get('id') or ''} {classes} {cur.get('role') or ''}"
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
    path = unique_css(parent, root)
    if path.startswith("/"):  # parent needed an XPath
        return path + "/" + cand.tag
    if not path:  # directly in <body>
        path = parent.tag
    return path + " > " + cand.tag + "".join("." + c for c in cand.classes)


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
        if el.tag == "time" and el.get("datetime"):
            kinds.insert(0, ("datetime", "date"))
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
    title_el = None
    if ranked and title_score(ranked[0]) > 0:
        take("title", ranked[0])
        title_el = ranked[0].el

    single = [c for c in cands if not c.many]
    prices = [c for c in single if _is_price(c) and free(c)]
    for c in prices:
        if not free(c):
            continue
        struck = c.el.tag in ("del", "s", "strike") or re.search(
            r"old|was|regular|compare|original|before|strike", c.el.get("class") or "", re.I)
        take("old_price" if struck else "price", c, "price")

    for kind, name, ftype in (("href", "url", "url"), ("src", "image", "image"), ("rating", "rating", "rating")):
        def order(c):  # attributes before text; for links, the one on the title, never "log in"
            bad = kind == "href" and sum(bool(BAD_LINK.search(v)) for v in c.values if v) > 0.5 * len(c.values)
            on_title = title_el is not None and (c.el is title_el or c.el in title_el.iterancestors()
                                                 or title_el in c.el.iterancestors())
            return bad, c.attr is None, not (kind == "href" and on_title)
        for c in sorted(single, key=order):
            if c.kind == kind and free(c):
                take(name, c, ftype)
                break

    # list fields (tags, colours, sizes...)
    for c in cands:
        if c.many and c.kind == "text" and free(c):
            base = field_name(c.el)
            take(base if base.endswith("s") else base + "s", c)

    def contains_list(c):
        return any(c.el in m.iterancestors() for m in taken_many)

    extras = 0
    for c in single:
        if extras >= 8 or not free(c) or c.kind in ("href", "src", "alt", "rating") or contains_list(c):
            continue
        if c.kind == "title" and "title" in fields:
            continue
        if c.kind == "text" and c.el.tag == "time" and c.el.get("datetime"):
            continue  # the machine-readable date is used instead
        vals = [v for v in c.values if v]
        if c.el.get("itemprop") or c.kind == "date":
            name = field_name(c.el)
        elif any(len(v) < 60 and AVAILABILITY_RE.search(v) for v in vals):
            name = "availability"
        elif mean(len(v) for v in vals) > 150:
            name = "description"
        else:
            name = field_name(c.el)
        take(name, c)
        extras += 1
    return fields


@dataclass
class Listing:
    items_selector: str
    fields: dict[str, FieldSpec]
    count: int
    score: float


# -- tables --------------------------------------------------------------------
def _cells(tr) -> list:
    return [c for c in tr if is_element(c) and c.tag in ("td", "th")]


def _span(cell, attr: str) -> int:
    v = cell.get(attr) or "1"
    return max(1, min(int(v), 50)) if v.isdigit() else 1


def _header(rows: list) -> list[str]:
    """Column names from one or more header rows, following colspan and rowspan."""
    grid: dict[tuple[int, int], str] = {}
    for r, tr in enumerate(rows):
        c = 0
        for cell in _cells(tr):
            while (r, c) in grid:
                c += 1
            text = re.sub(r"\[[^\]]*\]", "", text_of(cell)).strip()  # footnote marks
            for dr in range(_span(cell, "rowspan")):
                for dc in range(_span(cell, "colspan")):
                    grid[(r + dr, c + dc)] = text
            c += _span(cell, "colspan")
    width = max((c for _, c in grid), default=-1) + 1
    return [" ".join(dict.fromkeys(t for r in range(len(rows)) if (t := grid.get((r, c), "")))) for c in range(width)]


def _table_path(table, root) -> str:
    ident = table.get("id")
    if ident and '"' not in ident:
        return f'//table[@id="{ident}"]'
    for c in good_classes(table):
        path = f'//table[contains(concat(" ", normalize-space(@class), " "), " {c} ")]'
        same = root.xpath(path)
        if table in same:
            return f"({path})[{same.index(table) + 1}]"
    return f"(//table)[{root.xpath('//table').index(table) + 1}]"


def find_tables(doc: Document) -> list[Listing]:
    """Data tables with a header row, best first. The columns are named after their headers."""
    out = []
    for table in doc.root.iter("table"):
        if table.xpath(".//table"):
            continue  # layout
        rows = [tr for tr in table.iter("tr") if _cells(tr)]
        head = []
        for tr in rows:
            if all(c.tag == "th" for c in _cells(tr)) or tr.getparent().tag == "thead":
                head.append(tr)
            else:
                break
        body = rows[len(head):]
        if not head and len(rows) > 3:  # a header made of ordinary cells
            first = [text_of(c) for c in _cells(rows[0])]
            if len(first) > 1 and len(set(first)) == len(first) and all(
                    f and len(f) < 40 and not re.search(r"\d", f) for f in first):
                head, body = rows[:1], rows[1:]
        if not head or len(body) < 2:
            continue
        header = _header(head)
        width = Counter(len(_cells(tr)) for tr in body).most_common(1)[0][0]
        if width < 2 or abs(len(header) - width) > 1:
            continue
        good = [tr for tr in body if len(_cells(tr)) == width and tr.xpath("./td")]
        if len(good) < 2:
            continue
        path = _table_path(table, doc.root)
        selector = f"{path}//tr[td][count(td|th)={width}]"
        if head and any(_cells(tr) and len(_cells(tr)) == width and tr.xpath("./td") for tr in head):
            selector = f"({selector})[position()>{sum(bool(tr.xpath('./td')) for tr in head)}]"
        fields: dict[str, FieldSpec] = {}
        for i in range(min(width, 40)):
            cells = [_cells(tr)[i] for tr in good]
            texts = [text_of(c) for c in cells]
            label = header[i] if i < len(header) else ""
            name = _snake(label)[:50].strip("_") if re.search(r"[A-Za-z]", label) else f"column_{i + 1}"
            base, k = name, 2
            while name in fields:
                name, k = f"{base}_{k}", k + 1
            sel = f"./*[self::td or self::th][{i + 1}]"
            filled = [t for t in texts if t]
            is_price = filled and sum(looks_like_price(t) for t in filled) >= 0.6 * len(filled)
            if filled:
                fields[name] = FieldSpec(selector=sel, type="price" if is_price else "text")
            if "url" not in fields and sum(bool(c.xpath(".//a[@href]")) for c in cells) >= 0.7 * len(cells):
                hrefs = [c.xpath(".//a/@href")[0] for c in cells if c.xpath(".//a/@href")]
                if len(set(hrefs)) > 0.5 * len(hrefs) and not BAD_LINK.search(hrefs[0]):
                    fields["url"] = FieldSpec(selector=sel + "//a[@href]", attr="href", type="url")
            if not filled and "image" not in fields and all(c.xpath(".//img") for c in cells):
                fields["image"] = FieldSpec(selector=sel + "//img", attr="src", type="image")
        if len(fields) >= 2:
            out.append(Listing(selector, fields, len(select(doc.root, selector)), sum(len(text_of(t)) for t in good)))
    out.sort(key=lambda t: -t.score)
    return out


# -- articles --------------------------------------------------------------------
def find_article(doc: Document):
    """(element holding the text, length of its paragraphs) if the page is mostly one text."""
    body = doc.root.find("body")
    if body is None:
        return None, 0
    lengths = {p: len(text_of(p)) for p in body.iter("p") if not _bad_context(p)}
    total = sum(lengths.values())
    if total < 1500:
        return None, 0

    def inside(el):
        return sum(n for p, n in lengths.items() if el is p or el in p.iterancestors())

    el = body
    while True:
        down = next((c for c in el if is_element(c) and c.tag != "p" and inside(c) >= 0.8 * total), None)
        if down is None:
            return el, inside(el)
        el = down


def article_fields(doc: Document, el) -> dict[str, FieldSpec]:
    root = doc.root
    fields = {k: f for k, f in find_detail(doc)[0].items() if k in ("title", "description", "image")}
    for name, options in (
        ("author", (('meta[name="author"]', "content"), ('[itemprop="author"]', None), ('a[rel="author"]', None))),
        ("date", (('meta[property="article:published_time"]', "content"), ('[itemprop="datePublished"]', "datetime"),
                  ("time[datetime]", "datetime"))),
    ):
        for sel, attr in options:
            got = select(root, sel)
            if got and (got[0].get(attr) if attr else text_of(got[0])):
                fields[name] = FieldSpec(selector=sel, attr=attr)
                break
    sel = unique_css(el, root)
    fields["content"] = FieldSpec(selector=f"{sel}//p" if sel.startswith("/") else f"{sel} p", many=True)
    return fields


def is_article(doc: Document, listing: Listing | None):
    """The element with the text, if the page is about one text rather than about a list."""
    el, length = find_article(doc)
    if el is None or listing is None:
        return el
    items = select(doc.root, listing.items_selector)
    in_items = sum(len(text_of(p)) for i in items for p in i.iter("p"))
    rest = length - in_items
    return el if rest >= max(1500, 0.5 * sum(len(text_of(i)) for i in items)) else None


def find_listing(doc: Document) -> Listing | None:
    cards = _find_cards(doc)
    table = next(iter(find_tables(doc)), None)
    if table is None:
        return cards
    if cards is None:
        return table
    items, rows = select(doc.root, cards.items_selector), select(doc.root, table.items_selector)
    inside = any(rows[0] is i or rows[0] in i.iter() or i in rows[0].iter() for i in items) or \
        any(a.tag == "table" for a in items[0].iterancestors())
    if inside or _bad_context(items[0]) or table.score >= sum(len(text_of(i)) for i in items):
        return table
    return cards


def _find_cards(doc: Document) -> Listing | None:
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

    jsonld_type = next((t for t in JSONLD_TYPES if jsonld_of_type(doc, t)), None)
    return fields, jsonld_type


def first_value(doc: Document, items_selector: str, f: FieldSpec):
    for item in select(doc.root, items_selector):
        got = select(item, f.selector)
        if got:
            v = convert(read_raw(got[0], f.attr), f.type, doc.url)
            if v:
                return v
    return None

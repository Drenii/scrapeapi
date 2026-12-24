"""Repair a spec after a website changed: find where the data went, keep the field names.

For every endpoint that `check` calls broken, the page is analysed again and each lost field is
matched with what is there now:

- confirmed: the new place holds the values saved in the baseline when the spec last worked
- likely: the same kind of field was detected under the same name, but the values differ
  (prices change), so a person should have a look

Anything else is left as it was and reported. Every repair is checked before it is proposed, and
dropped if the endpoint does not work better with it.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Literal, Union

import httpx

from .check import EMPTY, CheckReport, EndpointReport, _call, _kind, _Sample, accept, check, sample_text
from .client import Site
from .detect import find_detail, find_lists, find_tables, item_selector, unique_css
from .discover import find_item_lists
from .extract import is_element, parse, select, text_of
from .fetch import BlockedByRobots, BlockedBySite, Fetcher, RateLimited
from .generate import GenerationError, generate
from .spec import EndpointSpec, FieldBaseline, FieldSpec, SiteSpec
from .want import html_pool, json_pool

JSON_SOURCES = ("json", "embedded", "feed", "csv", "jsonl", "xml")
CHANGING_TYPES = ("price", "number", "rating", "url", "image")  # new values are normal for these
FETCH_ERRORS = (GenerationError, BlockedByRobots, BlockedBySite, RateLimited, httpx.HTTPError)


@dataclass
class FieldChange:
    endpoint: str
    field: str
    before: str
    after: str
    confidence: Literal["confirmed", "likely"]
    reason: str
    example: str = ""


@dataclass
class HealReport:
    spec: SiteSpec
    """The repaired spec (the original one if nothing could be repaired)."""
    before: CheckReport
    after: CheckReport
    changes: list[FieldChange] = field(default_factory=list)
    endpoint_changes: list[tuple[str, str]] = field(default_factory=list)
    """(endpoint, what changed) for addresses and item selectors."""

    @property
    def changed(self) -> bool:
        return bool(self.changes or self.endpoint_changes)

    @property
    def remaining(self) -> list[tuple[str, str]]:
        """(endpoint, problem) for everything that is still broken."""
        return [(e.name, p) for e in self.after.endpoints for p in _issues(e)]

    @property
    def status(self) -> Literal["ok", "unchecked", "repaired", "partly repaired", "not repaired"]:
        if not any(_issues(e) for e in self.before.endpoints):
            return "unchecked" if self.before.status == "unchecked" else "ok"
        if not self.changed:
            return "not repaired"
        return "partly repaired" if self.remaining or not self.after.ok else "repaired"


def _issues(e: EndpointReport) -> list[str]:
    # without a baseline, a field that is empty everywhere is only a warning
    return e.problems + [w for w in e.warnings if w.endswith("is empty on every item")]


def _where(f: FieldSpec) -> str:
    return (f.path or "") if f.selector is None else f.selector + (f" @{f.attr}" if f.attr else "")


@dataclass
class _Match:
    spec: FieldSpec
    confidence: str
    reason: str
    example: str
    score: tuple


@dataclass
class _Repair:
    endpoint: EndpointSpec
    matches: dict[str, _Match]
    rows: int

    @property
    def confirmed(self) -> int:
        return sum(m.confidence == "confirmed" for m in self.matches.values())


class _Healer:
    def __init__(self, spec: SiteSpec, fetcher: Fetcher, browser: str):
        self.spec, self.fetcher, self.browser = spec, fetcher, browser
        self._fresh: dict[str, SiteSpec | None] = {}

    # -- trying things out (pages come from the fetcher's cache) ---------------
    def _try(self, name: str, ep: EndpointSpec) -> _Sample:
        """Call `ep` in place of the endpoint `name`."""
        site = Site(self.spec.model_copy(update={"endpoints": {**self.spec.endpoints, name: ep}}), self.fetcher)
        baseline = self.spec.baseline.endpoints if self.spec.baseline else {}
        samples: dict[str, _Sample] = {}
        if any(p.required for p in ep.params.values()):  # needs item addresses from the lists
            for n, e in self.spec.endpoints.items():
                if n != name and e.items and not any(p.required for p in e.params.values()):
                    samples[n] = _call(site, n, e, samples, baseline.get(n))
        return _call(site, name, ep, samples, baseline.get(name))

    def _page(self, name: str, ep: EndpointSpec, params: dict):
        site = Site(self.spec.model_copy(update={"endpoints": {**self.spec.endpoints, name: ep}}), self.fetcher)
        return self.fetcher.get(site.build_url(name, **params), headers=ep.headers or None)

    def _generated(self, url: str) -> SiteSpec | None:
        if url not in self._fresh:
            try:
                self._fresh[url] = generate(url, settings=self.spec.settings, fetcher=self.fetcher,
                                            browser=self.browser)
            except FETCH_ERRORS:
                self._fresh[url] = None
        return self._fresh[url]

    # -- matching --------------------------------------------------------------
    def match(self, name: str, ep: EndpointSpec, pool: dict[str, FieldSpec], wanted: list[str]) -> _Repair:
        """Look for the `wanted` fields of endpoint `name` among `pool`, read through `ep`.

        Names starting with '~' are places without a detected meaning: only saved values can pick them.
        """
        old_ep = self.spec.endpoints[name]
        old_base = self.spec.baseline.endpoints.get(name) if self.spec.baseline else None
        trial, origin = {}, {}
        for f in wanted:
            old = old_ep.fields[f]
            options = dict(pool)
            if (old.selector is None) == (ep.source in JSON_SOURCES):
                options = {"=": old, **options}  # the old place may still work inside a new item selector
            for key, cand in options.items():
                if cand.many != old.many:
                    continue
                # read it the way the old field was read, so the values keep their form
                spec = old.model_copy(update={"selector": cand.selector, "attr": cand.attr, "path": cand.path})
                k = f"f{len(trial)}"
                trial[k], origin[k] = spec, (f, key, cand.type)
        got = self._try(name, ep.model_copy(update={"fields": trial, "jsonld": None})) if trial else _Sample()
        rows = [r for r in got.rows or [] if isinstance(r, dict)]
        found: dict[str, list[_Match]] = {f: [] for f in wanted}
        for k, spec in trial.items():
            f, key, ctype = origin[k]
            m = self._judge(f, key, ctype, spec, [r.get(k) for r in rows],
                            old_base.fields.get(f) if old_base else None)
            if m:
                found[f].append(m)
        best = {f: max(ms, key=lambda m: m.score) for f, ms in found.items() if ms}
        # Known items are on the page, yet this text is different from what those items had: a
        # coincidence of names, not the lost field.
        if any(m.confidence == "confirmed" for m in best.values()) or self._known_items(name, ep, old_base):
            for f, m in list(best.items()):
                saved = old_base.fields.get(f) if old_base else None
                if m.confidence == "likely" and saved and saved.samples and saved.varies \
                        and m.spec.type not in CHANGING_TYPES and f != "availability":
                    del best[f]
        return _Repair(ep.model_copy(update={"fields": {f: best[f].spec if f in best else s
                                                        for f, s in old_ep.fields.items()}}), best, len(rows))

    def _known_items(self, name: str, ep: EndpointSpec, old_base) -> bool:
        """Do the fields that still work show items we saved?"""
        if not old_base:
            return False
        rows = [r for r in self._try(name, ep.model_copy(update={"fields": self.spec.endpoints[name].fields})).rows or []
                if isinstance(r, dict)]
        for f, b in old_base.fields.items():
            if b.samples and b.varies and len(set(b.samples)) >= 2 and max(map(len, b.samples)) >= 4:
                now = {sample_text(r.get(f)) for r in rows}
                if sum(s in now for s in b.samples) >= 0.6 * len(b.samples):
                    return True
        return False

    @staticmethod
    def _judge(name: str, key: str, ctype: str, spec: FieldSpec, values: list,
               old: FieldBaseline | None) -> _Match | None:
        present = [v for v in values if v not in EMPTY]
        if not present or len(present) < 0.5 * (old.filled if old else 1) * len(values):
            return None
        if old and old.kind and _kind(present[0]) != old.kind:
            return None
        same_name = key in (name, "=")
        texts = {t for v in present if (t := sample_text(v))}
        samples = (old.samples if old else None) or []
        hits = sum(s in texts for s in samples)
        ratio = hits / len(samples) if samples else 0
        # short or repeated values ("4", "In stock") also turn up in unrelated places, unless both are prices
        telling = old is not None and old.varies and len(set(samples)) >= max(2, min(3, len(values))) \
            and (sum(map(len, samples)) >= 4 * len(samples) or ctype == spec.type == "price")
        example = next((t for v in present if (t := sample_text(v))), "")
        score = (round(ratio, 2), same_name, key == "=", not key.startswith("~"), ctype == spec.type)
        if ratio >= 0.6 and (same_name or telling):
            return _Match(spec, "confirmed", f"has {hits} of {len(samples)} saved values", example, (1, *score))
        if same_name and (ctype == spec.type or key == "="):
            why = "same name and kind, but not the saved values" if samples else "same name and kind"
            return _Match(spec, "likely", why, example, (0, *score))
        return None

    # -- where the data could be now ---------------------------------------------
    def in_place(self, name: str, wanted: list[str]) -> _Repair | None:
        """The items are still found, some of their fields are not."""
        ep = self.spec.endpoints[name]
        got = self._try(name, ep.model_copy(update={"fields": {}}))
        if got.rows is None:
            return None
        if ep.source in JSON_SOURCES:
            pool = json_pool(got.rows)
        else:
            page = self._page(name, ep, got.params)
            doc = parse(page.html, page.url)
            pool = html_pool(select(doc.root, ep.items)) if ep.items else self._detail_pool(name, doc)
        return self.match(name, ep, pool, wanted)

    def _detail_pool(self, name: str, doc) -> dict[str, FieldSpec]:
        pool = dict(find_detail(doc)[0])
        base = self.spec.baseline.endpoints.get(name) if self.spec.baseline else None
        saved = {s for b in (base.fields.values() if base else ()) for s in b.samples or [] if len(s) >= 4}
        for el in doc.root.iter():  # elements that show exactly a saved value
            if len(pool) >= 60:
                break
            if saved and is_element(el) and el.tag not in ("script", "style") and len(el.xpath(".//*")) <= 4 \
                    and sample_text(text_of(el)) in saved:
                pool[f"~{len(pool)}"] = FieldSpec(selector=unique_css(el, doc.root))
        return pool

    def new_items(self, name: str) -> Iterator[_Repair]:
        """The same address answers, but the items are elsewhere in it."""
        ep = self.spec.endpoints[name]
        fields = list(ep.fields)
        if not ep.items or not fields:
            return
        if ep.source in JSON_SOURCES:
            whole = self._try(name, ep.model_copy(update={"items": None, "root": None, "fields": {}}))
            for doc in (whole.rows or [])[:1]:
                for path, rows, _ in find_item_lists(doc)[:3]:
                    yield self.match(name, ep.model_copy(update={"items": path}), json_pool(rows), fields)
            return
        try:
            page = self._page(name, ep, self._try(name, ep).params)
        except (*FETCH_ERRORS, ValueError):  # ValueError: no example for a required parameter
            return
        doc = parse(page.html, page.url)
        for table in find_tables(doc)[:3]:
            new = ep.model_copy(update={"items": table.items_selector})
            yield self.match(name, new, {**html_pool(select(doc.root, table.items_selector)), **table.fields}, fields)
        for cand in find_lists(doc.root)[:5]:
            new = ep.model_copy(update={"items": item_selector(doc.root, cand)})
            yield self.match(name, new, html_pool(cand.items), fields)

    def regenerated(self, name: str) -> Iterator[_Repair]:
        """The address or the whole technique changed: analyse the site from the start."""
        old = self.spec.endpoints[name]
        needs = {p for p, s in old.params.items() if s.required}
        for url in dict.fromkeys(u for u in (self.spec.source, self.spec.base_url) if u):
            fresh = self._generated(url)
            if fresh is None:
                continue
            for n, ep in sorted(fresh.endpoints.items(), key=lambda kv: kv[0] != name):
                special = ("feed", "sitemap")
                if bool(ep.items) != bool(old.items) or {p for p, s in ep.params.items() if s.required} != needs \
                        or (ep.source in special or old.source in special) and ep.source != old.source:
                    continue
                if not old.fields:  # raw records: checked as a whole afterwards
                    if not ep.fields:
                        yield _Repair(ep, {}, 0)
                    continue
                pool = dict(ep.fields)
                if ep.source in JSON_SOURCES:
                    raw = self._try(name, ep.model_copy(update={"fields": {}}))
                    pool = {**json_pool(raw.rows or []), **pool}
                r = self.match(name, ep, pool, list(old.fields))
                if url == self.spec.source or r.confirmed:  # another page may list other things
                    yield r

    def usable(self, name: str, r: _Repair) -> bool:
        """Is a new item list really the old one?"""
        old = self.spec.endpoints[name]
        if not old.fields:
            return True
        if (r.endpoint.source in JSON_SOURCES) != (old.source in JSON_SOURCES) and len(r.matches) < len(old.fields):
            return False  # selectors cannot stay in a JSON endpoint, nor the other way round
        base = self.spec.baseline.endpoints.get(name) if self.spec.baseline else None
        enough = not base or r.rows >= 0.5 * base.items
        return bool(r.matches) and (r.confirmed > 0 or (enough and len(r.matches) >= 0.5 * len(old.fields)))


def _describe(name: str, old: EndpointSpec, new: EndpointSpec, matches: dict[str, _Match]):
    ends = [(name, f"{label}: {a or '(none)'}  ->  {b or '(none)'}") for label, a, b in (
        ("address", old.url, new.url), ("read from", old.source, new.source), ("items", old.items, new.items),
        ("next page", old.next_page, new.next_page)) if a != b]
    fields = [FieldChange(name, f, _where(old.fields[f]), _where(m.spec), m.confidence, m.reason, m.example)
              for f, m in matches.items() if m.spec != old.fields[f]]
    return ends, fields


# -- public ------------------------------------------------------------------
def heal(spec: Union[SiteSpec, str, Path], fetcher: Fetcher | None = None,
         browser: Literal["auto", "always", "never"] = "auto") -> HealReport:
    """Propose a repaired spec. Nothing is saved: see `save_healed`.

    >>> report = heal("books.yaml")
    >>> report.status     # 'ok', 'repaired', 'partly repaired', 'not repaired' or 'unchecked'
    >>> report.changes    # what was found where, and how sure it is
    """
    spec = spec if isinstance(spec, SiteSpec) else SiteSpec.load(spec)
    own = fetcher is None
    # the same pages are read several times while trying repairs: always cache them
    fetcher = fetcher or Fetcher(spec.settings.model_copy(update={"cache_ttl": max(600, spec.settings.cache_ttl)}))
    try:
        before = current = check(spec, fetcher)
        healer = _Healer(spec.model_copy(deep=True), fetcher, browser)
        ends, changes = [], []
        # lists first: they supply the item addresses the other endpoints are tested with
        for name in sorted(spec.endpoints, key=lambda n: any(p.required for p in spec.endpoints[n].params.values())):
            report = next(e for e in current.endpoints if e.name == name)
            issues = _issues(report)
            if not issues:
                continue
            result = _repair(healer, name, report)
            if result is None:
                continue
            new, after, matches = result
            e, f = _describe(name, healer.spec.endpoints[name], new, matches)
            ends, changes = ends + e, changes + f
            healer.spec.endpoints[name], current = new, after
        return HealReport(healer.spec, before, current, changes, ends)
    finally:
        if own:
            fetcher.close()


def _repair(healer: _Healer, name: str, report: EndpointReport):
    """The best repair of one endpoint that really has fewer problems, or None."""
    spec = healer.spec
    ep = spec.endpoints[name]
    lost = [f for f in ep.fields if any(i.startswith((f"{f} was filled", f"{f} is empty")) for i in _issues(report))]

    def proposals():
        if lost:
            r = healer.in_place(name, lost)
            yield [r] if r and r.matches else []
        else:
            if not ep.items and ep.fields and report.items:  # a detail page whose fields are all gone
                r = healer.in_place(name, list(ep.fields))
                yield [r] if r and r.matches else []
            yield [r for r in healer.new_items(name) if healer.usable(name, r)]
        yield [r for r in healer.regenerated(name) if healer.usable(name, r)]

    best = None
    for group in proposals():
        for r in sorted(group, key=lambda r: (-r.confirmed, -len(r.matches))):
            trial = spec.model_copy(update={"endpoints": {**spec.endpoints, name: r.endpoint}})
            after = check(trial, healer.fetcher)
            result = next(e for e in after.endpoints if e.name == name)
            if result.items is None:
                continue
            left = len(_issues(result))
            # "no items" is one problem but hides all the others
            limit = len(_issues(report)) if lost else len(ep.fields) + 1
            if left < limit and (best is None or left < best[0]) and not (left and not any(
                    f in r.matches for f in ep.fields)):
                best = (left, (r.endpoint, after, r.matches))
            if left == 0:
                return best[1]
        if best:
            return best[1]  # keep the smaller change rather than rebuilding the endpoint
    return None


def save_healed(path: Union[str, Path], report: HealReport) -> Path:
    """Write the repaired spec and return the path of the backup of the old file."""
    path = Path(path)
    spec = report.spec.model_copy(deep=True)
    if not report.remaining:
        try:
            spec.baseline = accept(spec, report.after)
        except ValueError:
            pass  # some endpoint could not be reached: keep comparing with the old baseline
    n, backup = 1, path.with_name(path.name + ".bak")
    while backup.exists():
        n += 1
        backup = path.with_name(f"{path.name}.bak{n}")
    shutil.copy2(path, backup)
    spec.save(path)
    return backup

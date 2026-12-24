"""Does a saved API still work? Call every endpoint once and compare with the spec's baseline.

The baseline is a small summary of what each endpoint returned when it was known to work: how
many items, and for each field how often it was filled and with what kind of value. A website
redesign rarely gives an error: a selector just stops matching. Comparing with the baseline
is what makes that visible.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal, Union

import httpx
import yaml

from .client import Site
from .extract import parse_sitemap
from .fetch import BlockedByRobots, BlockedBySite, Fetcher, RateLimited
from .spec import Baseline, EndpointBaseline, EndpointSpec, FieldBaseline, SiteSpec

Status = Literal["ok", "warning", "broken", "unchecked", "skipped"]

DETAIL_SAMPLES = 3  # item pages opened per detail endpoint
MAX_RAW_FIELDS = 40  # endpoints without a field list: keys of the raw records to watch
EMPTY = (None, "", [], {})
SAVED_VALUES = 5  # values kept per field, for `heal`


@dataclass
class EndpointReport:
    name: str
    status: Status = "ok"
    items: int | None = None
    """Items found (list endpoints) or item pages read (detail endpoints)."""
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    note: str = ""
    """Why the endpoint could not be checked."""


@dataclass
class CheckReport:
    name: str
    endpoints: list[EndpointReport]
    has_baseline: bool
    observed: Baseline
    """What the site returned this time."""

    @property
    def status(self) -> Status:
        found = {e.status for e in self.endpoints}
        for s in ("broken", "unchecked", "warning", "ok"):
            if s in found:
                return s
        return "unchecked"  # nothing could be called at all

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "warning")

    def to_dict(self) -> dict:
        return {
            "name": self.name, "status": self.status, "has_baseline": self.has_baseline,
            "endpoints": [{"name": e.name, "status": e.status, "items": e.items, "problems": e.problems,
                           "warnings": e.warnings, "note": e.note} for e in self.endpoints],
        }


# -- calling the endpoints ---------------------------------------------------
@dataclass
class _Sample:
    rows: list | None = None
    params: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    broken: bool = False
    """The error means the spec no longer fits the site (not that the site is unreachable)."""
    skipped: bool = False


def _explain(e: Exception) -> tuple[str, bool]:
    """(message, whether the spec is to blame)."""
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        return f"{e.request.url} answered {code}", code in (400, 404, 405, 410)
    if isinstance(e, httpx.HTTPError):
        return f"could not reach the site: {e}", False
    if isinstance(e, (BlockedByRobots, BlockedBySite, RateLimited, RuntimeError)):
        return str(e), False
    return f"the answer could not be read ({type(e).__name__}: {e})", True


def _detail_values(site: Site, name: str, ep: EndpointSpec, param: str, samples: dict[str, _Sample]) -> list:
    """Values for a detail endpoint's parameter, taken from what the list endpoints returned just now."""
    sources = []
    crawl = site.spec.crawl
    if crawl and crawl.detail == name and crawl.param == param:
        sources.append((crawl.list or crawl.sitemap, crawl.field, None if crawl.list else crawl.url_pattern))
    sources += [(n, param, None) for n, e in site.spec.endpoints.items()
                if e.items and e.source not in ("feed", "sitemap") and param in e.fields]
    seen = ep.params[param].examples
    if seen and not (crawl and crawl.detail == name and crawl.param == param):
        return list(seen[:DETAIL_SAMPLES])  # other lists may lead to another kind of page
    for source, key, pattern in sources:
        sample = samples.get(source)
        values = [r[key] for r in (sample.rows if sample else None) or []
                  if isinstance(r, dict) and isinstance(r.get(key), (str, int)) and r[key] != ""]
        if pattern:
            values = [v for v in values if re.search(pattern, str(v))]
        if values:
            return list(dict.fromkeys(values))[:DETAIL_SAMPLES]
    return list((seen or [])[:DETAIL_SAMPLES])


def _call(site: Site, name: str, ep: EndpointSpec, samples: dict[str, _Sample],
          before: EndpointBaseline | None) -> _Sample:
    if ep.source == "sitemap":  # only the first file: an index can point to hundreds
        try:
            page = site.fetcher.get(site.build_url(name))
            return _Sample(rows=parse_sitemap(page.raw or page.html)[1])
        except Exception as e:
            error, broken = _explain(e)
            return _Sample(error=error, broken=broken)

    required = [p for p, s in ep.params.items() if s.required]
    saved = before.params if before else {}
    from_saved = False
    if not required:
        calls = [{}]
    else:
        values = _detail_values(site, name, ep, required[0], samples) if len(required) == 1 else []
        calls = [{required[0]: v} for v in values]
        examples = {p: ep.params[p].examples[0] for p in required if ep.params[p].examples}
        saved = {**examples, **saved}
        if not calls and all(p in saved for p in required):
            calls, from_saved = [{p: saved[p] for p in required}], True
        if not calls:
            return _Sample(skipped=True, error=f"needs a value for: {', '.join(required)}")

    rows, good, errors = [], None, []
    for params in calls:
        try:
            result = site.call(name, **params)
        except Exception as e:
            errors.append(_explain(e))
            if not errors[-1][1]:
                break  # unreachable or refused: asking again will not help
            continue
        rows += result if isinstance(result, list) else [result]
        good = params if good is None else good
    if good is not None:
        return _Sample(rows=rows, params=good)
    error, broken = errors[-1]
    if from_saved and broken:  # the one item we remember may simply have been removed
        return _Sample(error=f"the saved example is gone and no list gave a new one ({error})")
    return _Sample(error=error, broken=broken)


# -- summarising -------------------------------------------------------------
def _kind(v) -> str:
    if isinstance(v, bool):
        return "yes/no"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "text"
    return "list" if isinstance(v, list) else "object"


def sample_text(v) -> str | None:
    """A value as comparable text; None for values that are no help in recognising a field."""
    if isinstance(v, dict):
        v = v.get("amount")  # prices
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        v = " | ".join(v)
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return None
    return (f"{v:g}" if isinstance(v, float) and abs(v) < 1e5 else " ".join(str(v).split()))[:120] or None


def _summarise(ep: EndpointSpec, rows: list) -> dict[str, FieldBaseline]:
    records = [r for r in rows if isinstance(r, dict)]
    if not records:
        return {}
    if ep.fields:
        names = list(ep.fields) + (["structured"] if ep.jsonld else [])
    elif ep.source == "sitemap":
        names = ["url"]
    else:
        names = list(dict.fromkeys(k for r in records for k in r))[:MAX_RAW_FIELDS]
    out = {}
    for n in names:
        values = [r[n] for r in records if r.get(n) not in EMPTY]
        out[n] = FieldBaseline(
            filled=round(len(values) / len(records), 2),
            kind=Counter(map(_kind, values)).most_common(1)[0][0] if values else None,
            varies=len({repr(v) for v in values}) > 1,
            samples=[t for v in values[:SAVED_VALUES] if (t := sample_text(v))] or None if ep.fields else None,
        )
    return out


def _compare(ep: EndpointSpec, rows: list, now: dict[str, FieldBaseline],
             before: EndpointBaseline | None, report: EndpointReport) -> None:
    if not rows:
        if before is None or before.items:
            report.problems.append("no items found" + (f" (was {before.items})" if before else ""))
        return
    if ep.items and before and len(rows) < before.items * 0.5:
        report.warnings.append(f"only {len(rows)} items (was {before.items})")
    if now and all(f.filled == 0 for f in now.values()):
        report.problems.append("every field is empty")
        return
    old_fields = before.fields if before else {}
    names = list(now)
    if not ep.fields:  # raw records: a key that disappeared is a field that is now empty
        names += [n for n in old_fields if n not in now]
    for n in names:
        new, old = now.get(n) or FieldBaseline(filled=0), old_fields.get(n)
        if old is None:
            if new.filled == 0:
                report.warnings.append(f"{n} is empty on every item")
            continue
        was, is_ = f"{old.filled:.0%}", f"{new.filled:.0%}"
        if new.filled == 0 and old.filled >= 0.8:
            report.problems.append(f"{n} was filled on {was} of items, now {is_}")
        elif (new.filled == 0 and old.filled > 0) or old.filled - new.filled >= 0.4:
            report.warnings.append(f"{n} was filled on {was} of items, now {is_}")
        elif old.kind and new.kind and old.kind != new.kind:
            report.warnings.append(f"{n} was a {old.kind} value, now {new.kind}")
        elif old.varies and not new.varies and new.filled * len(rows) >= 5:
            report.warnings.append(f"{n} is now the same on every item")


# -- public ------------------------------------------------------------------
def check(spec: Union[SiteSpec, str, Path], fetcher: Fetcher | None = None) -> CheckReport:
    """Call every endpoint of `spec` once and report what no longer works.

    >>> report = check("books.yaml")
    >>> report.status        # 'ok', 'warning', 'broken' or 'unchecked' (site unreachable or refusing)
    """
    site = Site(spec, fetcher=fetcher)
    try:
        baseline = site.spec.baseline
        samples: dict[str, _Sample] = {}
        reports: dict[str, EndpointReport] = {}
        observed = Baseline(date=date.today().isoformat(), endpoints={})
        # endpoints callable as they are go first: they supply the item addresses for the others
        order = sorted(site.spec.endpoints.items(), key=lambda kv: any(p.required for p in kv[1].params.values()))
        for name, ep in order:
            before = baseline.endpoints.get(name) if baseline else None
            sample = samples[name] = _call(site, name, ep, samples, before)
            report = reports[name] = EndpointReport(name)
            if sample.rows is None:
                if sample.broken:
                    report.status, report.problems = "broken", [sample.error]
                else:
                    report.status, report.note = ("skipped" if sample.skipped else "unchecked"), sample.error
                continue
            now = _summarise(ep, sample.rows)
            report.items = len(sample.rows)
            _compare(ep, sample.rows, now, before, report)
            report.status = "broken" if report.problems else "warning" if report.warnings else "ok"
            observed.endpoints[name] = EndpointBaseline(items=len(sample.rows), params=sample.params, fields=now)
        return CheckReport(site.spec.name, [reports[n] for n in site.spec.endpoints], baseline is not None, observed)
    finally:
        if fetcher is None:
            site.fetcher.close()


def accept(spec: SiteSpec, report: CheckReport) -> Baseline:
    """The baseline that makes what `report` saw the new normal.

    Endpoints that could not be called keep their old baseline. An endpoint that returned nothing
    at all is refused: saving that would hide the breakage from every later check.
    """
    bad = [e.name for e in report.endpoints
           if e.status == "unchecked" or (e.status == "broken" and (not e.items or "every field is empty" in e.problems))]
    if bad or not report.observed.endpoints:
        raise ValueError("baseline not saved, no usable data from: " + ", ".join(bad or list(spec.endpoints)))
    old = spec.baseline.endpoints if spec.baseline else {}
    kept = {n: b for n, b in old.items() if n in spec.endpoints}
    return Baseline(date=report.observed.date, endpoints={**kept, **report.observed.endpoints})


def write_baseline(path: Union[str, Path], baseline: Baseline) -> None:
    """Replace only the 'baseline' part of a spec file, so comments and hand edits survive."""
    path = Path(path)
    text = re.sub(r"(?m)^baseline:.*\n?(?:[ \t]+.*\n?)*", "", path.read_text(encoding="utf-8"))
    block = yaml.safe_dump({"baseline": baseline.model_dump(exclude_none=True)},
                           sort_keys=False, allow_unicode=True, width=120)
    text = text.rstrip("\n") + "\n" + block
    SiteSpec.model_validate(yaml.safe_load(text))  # never leave an unreadable file behind
    path.write_text(text, encoding="utf-8")

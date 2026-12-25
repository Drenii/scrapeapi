"""Command line: scrapeapi generate | learn | run | check | heal | crawl | bench | serve | studio."""
from __future__ import annotations

import argparse
import glob
import json
import re
import sys
import time
from pathlib import Path

import httpx
import yaml

from ._version import __version__
from .check import accept, check, write_baseline
from .client import Site
from .fetch import BlockedByRobots, BlockedBySite, Fetcher, RateLimited
from .generate import GenerationError, generate
from .heal import heal, save_healed
from .learn import learn
from .spec import Settings, SiteSpec

FRIENDLY = (GenerationError, BlockedBySite, BlockedByRobots, RateLimited)


def _generate_or_explain(url, make=generate, **kwargs):
    try:
        return make(url, **kwargs)
    except FRIENDLY as e:
        print(f"error: {e}", file=sys.stderr)
    except httpx.HTTPStatusError as e:
        print(f"error: {e.request.url} answered {e.response.status_code}", file=sys.stderr)
    except httpx.HTTPError as e:
        print(f"error: could not reach the site: {e}", file=sys.stderr)
    return None


def _wanted(items: list[str]) -> dict[str, str | None]:
    """--want price=51.77 --want title  ->  {"price": "51.77", "title": None}"""
    out: dict[str, str | None] = {}
    for item in items or []:
        name, _, example = item.partition("=")
        name = re.sub(r"\W+", "_", name.strip().lower()).strip("_")
        if not name:
            raise ValueError(f"--want needs a field name, got {item!r}")
        out[name] = example.strip() or None
    return out


def _cmd_generate(args) -> int:
    want = _wanted(args.want)
    settings = Settings(render_js=args.render_js, respect_robots=not args.ignore_robots, delay=args.delay)
    fetcher = Fetcher(settings)
    print(f"Analyzing {args.url} ...", file=sys.stderr)
    spec = _generate_or_explain(args.url, name=args.name, settings=settings, fetcher=fetcher,
                                html_only=args.html_only, browser=args.browser, want=want)
    if spec is None:
        return 1
    return _save_and_show(spec, args.output, fetcher)


def _cmd_learn(args) -> int:
    settings = Settings(render_js=args.render_js, delay=args.delay)
    fetcher = Fetcher(settings)
    print(f"Studying {args.url} (up to {args.max_pages} pages) ...", file=sys.stderr)
    report = _generate_or_explain(args.url, make=learn, name=args.name, settings=settings, fetcher=fetcher,
                                  browser=args.browser, max_pages=args.max_pages,
                                  say=lambda text: print(text, file=sys.stderr))
    if report is None:
        return 1
    print(f"\nRead {report.pages_read} page(s). What the site is made of:")
    for shape, seen, what in report.findings:
        print(f"  {shape}  ({seen} seen)\n      {what}")
    return _save_and_show(report.spec, args.output, fetcher)


def _save_and_show(spec: SiteSpec, output: str | None, fetcher: Fetcher) -> int:
    out = output or f"{spec.name}.yaml"
    try:
        spec.baseline = accept(spec, check(spec, fetcher=fetcher))  # lets 'scrapeapi check' notice changes later
    except ValueError as e:
        print(f"note: {e}", file=sys.stderr)
    spec.save(out)

    site = Site(spec, fetcher=fetcher)  # pages are cached, so this preview costs few extra requests
    print(f"\nGenerated API '{spec.name}' -> {out}\n")
    if "Not found:" in (spec.note or ""):
        print(f"  {spec.note[spec.note.index('Not found:'):]}\n")
    print("Formats found on the site:")
    for f in spec.formats:
        per = f" ({f.items_per_request} per request)" if f.items_per_request else ""
        print(f"  {'>' if f.used else ' '} {f.kind:<12}{per}  {f.note}")
    if spec.crawl:
        src = f"/{spec.crawl.list}" if spec.crawl.list else "the sitemap"
        print(f"\nCrawl: every item of {src}, with /{spec.crawl.detail} details  (scrapeapi crawl {out})")
    print()
    for name, ep in spec.endpoints.items():
        params = ", ".join(f"{k}{'' if p.required else '=' + str(p.default)}" for k, p in ep.params.items())
        for k, p in ep.params.items():
            if p.required and p.type != "url" and p.examples:
                params += f"   e.g. {k}={p.examples[0]}"
        print(f"  /{name}({params})  fields: {', '.join(ep.fields) or '(as the API sends them)'}")
        if ep.items and not any(p.required for p in ep.params.values()) and name == next(iter(spec.endpoints)):
            try:
                rows = site.call(name)
                print(f"    {len(rows)} items on page 1, first one:")
                print("    " + json.dumps(rows[0] if rows else None, ensure_ascii=False)[:600])
            except Exception as e:  # preview only
                print(f"    (preview failed: {e})")
    print(f"\nNext:\n  scrapeapi run {out} {next(iter(spec.endpoints))}\n  scrapeapi serve {out}")
    return 0


def _cmd_run(args) -> int:
    site = Site.load(args.spec)
    if args.endpoint not in site.endpoints:
        print(f"error: no endpoint {args.endpoint!r}; available: {', '.join(site.endpoints)}", file=sys.stderr)
        return 2
    params = {}
    for kv in args.params:
        if "=" not in kv:
            print(f"error: parameters are key=value, got {kv!r}", file=sys.stderr)
            return 2
        k, v = kv.split("=", 1)
        params[k] = v
    if args.all_pages:
        data = list(site.iterate(args.endpoint, max_pages=args.max_pages, **params))
    else:
        data = site.call(args.endpoint, **params)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def _spec_files(given: list[str]) -> list[str]:
    """Files, folders and patterns (Windows shells pass '*.yaml' on as it is)."""
    out: list[str] = []
    for g in given:
        if Path(g).is_dir():
            found = sorted(str(p) for p in Path(g).glob("*.yaml"))
        elif Path(g).exists():
            found = [g]
        else:
            found = sorted(glob.glob(g))
        if not found:
            raise FileNotFoundError(f"no spec file found at {g}")
        out += found
    return list(dict.fromkeys(out))


def _cmd_check(args) -> int:
    """Exit code: 0 = works (maybe with warnings), 1 = something is broken, 2 = could not check."""
    results, statuses = [], set()
    for path in _spec_files(args.specs):
        note = ""
        try:
            spec = SiteSpec.load(path)
            report = check(spec)
        except (ValueError, OSError, yaml.YAMLError) as e:
            statuses.add("unchecked")
            results.append({"file": path, "status": "unchecked", "error": str(e)})
            if not args.json:
                print(f"{path}: NOT A VALID SPEC\n  {e}\n")
            continue
        status = report.status
        if args.save_baseline:
            try:
                write_baseline(path, accept(spec, report))
                note, status = "baseline saved", "ok"
            except ValueError as e:
                note = str(e)
        elif not report.has_baseline:
            note = "no baseline to compare with yet. If this looks right, run it again with --save-baseline"
        if status == "broken" and not note:
            note = f"to look for a repair: scrapeapi heal {path}"
        statuses.add(status)
        results.append({"file": path, **report.to_dict(), "status": status, "message": note})
        if args.json:
            continue
        print(f"{path}: {status.upper()}")
        for e in report.endpoints:
            unit = "items" if spec.endpoints[e.name].items else "page(s) read"
            count = f"  {e.items} {unit}" if e.items is not None else ""
            print(f"  {e.status:<10}/{e.name}{count}")
            for line in [*e.problems, *e.warnings, *([e.note] if e.note else [])]:
                print(f"               {line}")
        print(f"  {note}\n" if note else "")
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    return 1 if "broken" in statuses else 2 if "unchecked" in statuses else 0


def _cmd_heal(args) -> int:
    """Exit code: 0 = works (now), 1 = still broken or the repair is not saved, 2 = could not check."""
    print(f"Checking {args.spec} ...", file=sys.stderr)
    report = heal(args.spec, browser=args.browser)
    print(f"{args.spec}: {'NOTHING TO REPAIR' if report.status == 'ok' else report.status.upper()}")
    if report.status in ("ok", "unchecked"):
        for e in report.before.endpoints:
            if e.note:
                print(f"  /{e.name}  {e.note}")
        return 0 if report.status == "ok" else 2
    for name in report.spec.endpoints:
        ends = [text for n, text in report.endpoint_changes if n == name]
        fields = [c for c in report.changes if c.endpoint == name]
        if ends or fields:
            print(f"\n  /{name}")
        for text in ends:
            print(f"    {text}")
        for c in fields:
            print(f"    {c.field}: {c.before}  ->  {c.after}")
            print(f"      {c.confidence}: {c.reason}" + (f", now e.g. {c.example[:60]!r}" if c.example else ""))
    if report.remaining:
        print("\n  Still broken, to fix by hand:")
        for name, problem in report.remaining:
            print(f"    /{name}  {problem}")
    if not report.changed:
        return 1
    if any(c.confidence == "likely" for c in report.changes):
        print("\n  Look at the 'likely' ones: check that the example is what the field should hold.")
    if not args.apply:
        print(f"\n  Nothing is saved yet. To save: scrapeapi heal {args.spec} --apply")
        return 1
    print(f"\n  Saved. The old file, with any comments you wrote in it, is {save_healed(args.spec, report)}")
    return 1 if report.remaining else 0


def _cmd_crawl(args) -> int:
    site = Site.load(args.spec)
    out = open(args.output, "w", encoding="utf-8") if args.output else sys.stdout
    t0, n = time.monotonic(), 0
    try:
        for record in site.crawl(max_items=args.max_items, max_pages=args.max_pages):
            out.write(json.dumps(record, ensure_ascii=False) + "\n")  # JSON Lines: one record per line
            n += 1
            if args.output and n % 50 == 0:
                print(f"  {n} records, {time.monotonic() - t0:.0f} s", file=sys.stderr)
    finally:
        if args.output:
            out.close()
    print(f"Crawled {n} records in {time.monotonic() - t0:.1f} s"
          + (f" -> {args.output}" if args.output else ""), file=sys.stderr)
    return 0


def _measure(spec: SiteSpec, endpoint: str, pages: int) -> dict:
    fetcher = Fetcher(spec.settings.model_copy(update={"cache_ttl": 0}))
    site = Site(spec, fetcher=fetcher)
    t0 = time.monotonic()
    items = sum(1 for _ in site.iterate(endpoint, max_pages=pages))
    secs = time.monotonic() - t0
    return {"items": items, "seconds": secs, "requests": fetcher.stats["requests"],
            "kb": fetcher.stats["bytes"] / 1024, "per_sec": items / secs if secs else 0}


def _cmd_bench(args) -> int:
    """Compare the fastest source found against plain HTML scraping, from a cold start."""
    settings = Settings(delay=args.delay, concurrency=args.concurrency)
    print(f"Analyzing {args.url} ...", file=sys.stderr)
    best = _generate_or_explain(args.url, settings=settings, follow_detail=False)
    if best is None:
        return 1
    html = None
    if best.kind != "html":
        html = _generate_or_explain(args.url, settings=settings, follow_detail=False, html_only=True)
    rows = []
    for label, spec in (("fastest source: " + best.kind, best), ("HTML scraping", html)):
        if spec is None:
            continue
        ep = next((n for n, e in spec.endpoints.items() if e.items and not any(
            p.required for p in e.params.values())), None)
        if ep is None:
            continue
        print(f"Fetching {args.pages} page(s) of /{ep} via {label} ...", file=sys.stderr)
        rows.append((label, _measure(spec, ep, args.pages)))
    print(f"\n{'':24} {'items':>7} {'requests':>9} {'KB':>9} {'seconds':>8} {'items/s':>8}")
    for label, m in rows:
        print(f"{label:24} {m['items']:>7} {m['requests']:>9} {m['kb']:>9.0f} {m['seconds']:>8.1f} {m['per_sec']:>8.1f}")
    if len(rows) == 2 and rows[1][1]["per_sec"]:
        print(f"\n{rows[0][0]} is {rows[0][1]['per_sec'] / rows[1][1]['per_sec']:.1f}x faster per item.")
    print(f"\nSettings: delay {settings.delay}s between requests, {settings.concurrency} in parallel.")
    return 0


def _cmd_serve(args) -> int:
    import uvicorn

    from .server import create_app

    app = create_app(SiteSpec.load(args.spec))
    print(f"Docs at http://{args.host}:{args.port}/docs", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def _cmd_demo(args) -> int:
    import uvicorn

    from .demo import create_demo

    print(f"scrapeapi demo running at http://{args.host}:{args.port}  (Ctrl+C to stop)", file=sys.stderr)
    # one worker: visitors and limits are kept in memory
    uvicorn.run(create_demo(), host=args.host, port=args.port, log_level="warning", proxy_headers=False,
                server_header=False)
    return 0


def _cmd_studio(args) -> int:
    import webbrowser

    import uvicorn

    from .studio import create_studio

    app = create_studio(args.dir, host=args.host)
    url = f"http://{args.host}:{args.port}"
    print(f"scrapeapi studio running at {url}  (APIs saved in ./{args.dir}, Ctrl+C to stop)", file=sys.stderr)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("warning: other computers can reach this studio. It has no login, and anyone who opens it can "
              "change your APIs and fetch addresses from your network.", file=sys.stderr)
    if not args.no_browser:
        import threading
        threading.Timer(1.2, webbrowser.open, [url]).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scrapeapi", description="Turn a website without an API into one.")
    p.add_argument("--version", action="version", version=f"scrapeapi {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="analyze a URL and write an API spec (YAML)")
    g.add_argument("url")
    g.add_argument("-o", "--output", help="spec file to write (default: <site>.yaml)")
    g.add_argument("--name", help="API name (default: from the domain)")
    g.add_argument("--want", action="append", metavar="FIELD[=EXAMPLE]",
                   help="the content you are after, with an example copied from the page, e.g. "
                        "--want price=51.77 (repeat for more fields). Without an example, a detected field is picked by name")
    g.add_argument("--render-js", action="store_true", help="render pages in a headless browser")
    g.add_argument("--ignore-robots", action="store_true", help="do not check robots.txt")
    g.add_argument("--delay", type=float, default=0.5, help="seconds between requests (default 0.5)")
    g.add_argument("--html-only", action="store_true", help="skip API detection and scrape the HTML")
    g.add_argument("--browser", choices=["auto", "always", "never"], default="auto",
                   help="look for the hidden API of JavaScript pages in a headless browser "
                        "(auto: only when the page itself has no data)")
    g.set_defaults(func=_cmd_generate)

    l = sub.add_parser("learn", help="study a whole site and design an API with an endpoint per kind of page",
                       description="Read a sample of the site's pages, work out which kinds of pages it has "
                                   "(lists, categories, item pages, articles) and write one API for them.")
    l.add_argument("url", help="the start page, or the part of the site you are interested in")
    l.add_argument("-o", "--output", help="spec file to write (default: <site>.yaml)")
    l.add_argument("--name", help="API name (default: from the domain)")
    l.add_argument("--max-pages", type=int, default=25, help="pages to read at most (default 25)")
    l.add_argument("--delay", type=float, default=0.5, help="seconds between requests (default 0.5)")
    l.add_argument("--render-js", action="store_true", help="render every page in a headless browser (slow)")
    l.add_argument("--browser", choices=["auto", "always", "never"], default="auto", help="as for generate")
    l.set_defaults(func=_cmd_learn)

    k = sub.add_parser("check", help="test whether saved APIs still work, and say what broke",
                       description="Call every endpoint once and compare with the baseline saved in the spec. "
                                   "Exit code: 0 works, 1 something is broken, 2 could not check.")
    k.add_argument("specs", nargs="+", metavar="spec", help="spec files, or folders of them")
    k.add_argument("--save-baseline", action="store_true",
                   help="accept what the site returns now as normal, and store it in the spec file")
    k.add_argument("--json", action="store_true", help="print the result as JSON")
    k.set_defaults(func=_cmd_check)

    h = sub.add_parser("heal", help="repair a saved API after the website changed",
                       description="Find where lost fields went and show the repair. Saves only with --apply. "
                                   "Exit code: 0 works, 1 still broken or not saved, 2 could not check.")
    h.add_argument("spec")
    h.add_argument("--apply", action="store_true", help="save the repair (the old file is kept as .bak)")
    h.add_argument("--browser", choices=["auto", "always", "never"], default="auto",
                   help="as for generate: look for the hidden API of JavaScript pages")
    h.set_defaults(func=_cmd_heal)

    c = sub.add_parser("crawl", help="fetch everything: every item with its details, as JSON Lines")
    c.add_argument("spec")
    c.add_argument("-o", "--output", help="file to write (default: print)")
    c.add_argument("--max-items", type=int, default=None)
    c.add_argument("--max-pages", type=int, default=None, help="list pages to walk")
    c.set_defaults(func=_cmd_crawl)

    b = sub.add_parser("bench", help="compare the fastest data source with HTML scraping")
    b.add_argument("url")
    b.add_argument("--pages", type=int, default=3, help="pages to fetch with each method (default 3)")
    b.add_argument("--delay", type=float, default=0.5)
    b.add_argument("--concurrency", type=int, default=4)
    b.set_defaults(func=_cmd_bench)

    r = sub.add_parser("run", help="call an endpoint and print JSON")
    r.add_argument("spec")
    r.add_argument("endpoint")
    r.add_argument("params", nargs="*", help="key=value parameters, e.g. page=2")
    r.add_argument("--all-pages", action="store_true", help="follow pagination")
    r.add_argument("--max-pages", type=int, default=None)
    r.set_defaults(func=_cmd_run)

    s = sub.add_parser("serve", help="serve the spec as a REST API")
    s.add_argument("spec")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.set_defaults(func=_cmd_serve)

    d = sub.add_parser("demo", help="run the studio as a public website, with limits for strangers")
    d.add_argument("--host", default="127.0.0.1")
    d.add_argument("--port", type=int, default=8000)
    d.set_defaults(func=_cmd_demo)

    st = sub.add_parser("studio", help="open the web page to generate and try APIs for any website")
    st.add_argument("--dir", default="apis", help="folder where generated APIs are saved (default: apis)")
    st.add_argument("--host", default="127.0.0.1")
    st.add_argument("--port", type=int, default=8000)
    st.add_argument("--no-browser", action="store_true", help="do not open the browser")
    st.set_defaults(func=_cmd_studio)

    args = p.parse_args(argv)
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # redirected output on Windows cannot hold every character otherwise
    try:
        return args.func(args)
    except FRIENDLY as e:
        print(f"error: {e}", file=sys.stderr)
    except httpx.HTTPStatusError as e:
        print(f"error: {e.request.url} answered {e.response.status_code}", file=sys.stderr)
    except httpx.HTTPError as e:
        print(f"error: could not reach the site: {e}", file=sys.stderr)
    except (ValueError, OSError, RuntimeError, yaml.YAMLError) as e:  # bad file, spec or parameter
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())

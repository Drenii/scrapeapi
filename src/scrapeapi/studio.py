"""scrapeapi studio: a local web app to generate, try and export APIs for any website.

    scrapeapi studio            # then open http://127.0.0.1:8000

Every generated API is saved as <dir>/<name>.yaml and served live at /sites/<name>/...
"""
from __future__ import annotations

import csv
import io
import json
import re
import sys
import threading
import time
from importlib.resources import files
from pathlib import Path
from typing import Callable, Optional

import httpx
import yaml
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ValidationError
from starlette.routing import Mount

from .client import Site
from .fetch import BlockedByRobots, BlockedBySite, Fetcher, RateLimited
from .generate import GenerationError, _site_name, generate
from .guard import LocalOnly
from .learn import learn
from .server import create_app
from .spec import Settings, SiteSpec

NAME_RE = re.compile(r"^[a-z0-9_]{1,64}$")


class GenerateRequest(BaseModel):
    url: str
    name: Optional[str] = None
    render_js: bool = False
    browser: str = "auto"
    whole_site: bool = False
    """Study a sample of the site's pages instead of only this one."""
    want: Optional[dict[str, Optional[str]]] = None
    """Field names, each with an example value from the page or null."""


def _clean_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:64] or "site"


def _flatten(row: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in row.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key + "."))
        elif isinstance(v, list):
            out[key] = " | ".join(json.dumps(x, ensure_ascii=False) if isinstance(x, (dict, list)) else str(x)
                                  for x in v)
        else:
            out[key] = v
    return out


def summary(spec: SiteSpec) -> dict:
    return {
        "name": spec.name,
        "source": spec.source,
        "base_url": spec.base_url,
        "kind": spec.kind,
        "note": spec.note,
        "formats": [f.model_dump() for f in spec.formats],
        "crawl": spec.crawl.model_dump() if spec.crawl else None,
        "endpoints": {
            n: {
                "description": ep.description,
                "returns": "list" if ep.items else "object",
                "params": {k: p.model_dump(exclude_none=True) for k, p in ep.params.items()},
                "fields": list(ep.fields),
                "paginated": "page" in ep.params,
                "source": ep.source,
            }
            for n, ep in spec.endpoints.items()
        },
    }


class Studio:
    site_class = Site

    def __init__(self, directory: str | Path | None = "apis",
                 fetcher_factory: Callable[[Settings], Fetcher] | None = None,
                 host: str | None = "127.0.0.1"):
        """`directory=None` keeps the APIs in memory only. `host=None` answers to any address."""
        self.dir = Path(directory) if directory is not None else None
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)
        self.fetcher_factory = fetcher_factory or Fetcher
        self.sites: dict[str, Site] = {}
        self.lock = threading.Lock()
        self.app = FastAPI(title="scrapeapi studio", docs_url="/api/docs", openapi_url="/api/openapi.json")
        if host is not None:
            self.app.add_middleware(LocalOnly, host=host)
        self._add_routes()
        for path in sorted(self.dir.glob("*.yaml")) if self.dir else ():
            try:
                self.install(SiteSpec.load(path), save=False)
            except (ValidationError, yaml.YAMLError, OSError) as e:
                print(f"warning: skipped {path}: {e}", file=sys.stderr)

    # -- registry -------------------------------------------------------------
    def install(self, spec: SiteSpec, save: bool = True, fetcher: Fetcher | None = None) -> Site:
        if not NAME_RE.match(spec.name):
            raise ValueError("name must be 1-64 characters: lowercase letters, digits, _")
        site = self.site_class(spec, fetcher=fetcher or self.fetcher_factory(spec.settings))
        with self.lock:
            if save and self.dir:
                spec.save(self.dir / f"{spec.name}.yaml")
            self._unmount(spec.name)
            self.app.mount(f"/sites/{spec.name}", create_app(spec, site=site), name=f"site-{spec.name}")
            self.sites[spec.name] = site
        return site

    def remove(self, name: str) -> None:
        with self.lock:
            self.sites.pop(name, None)
            self._unmount(name)
            if self.dir:
                (self.dir / f"{name}.yaml").unlink(missing_ok=True)

    def _unmount(self, name: str) -> None:
        path = f"/sites/{name}"
        self.app.router.routes[:] = [
            r for r in self.app.router.routes if not (isinstance(r, Mount) and r.path == path)
        ]

    def _site(self, name: str) -> Site:
        site = self.sites.get(name)
        if site is None:
            raise HTTPException(404, f"no API named {name!r}")
        return site

    def _free_name(self, wanted: str, source: str) -> str:
        name, k = wanted, 2
        while name in self.sites and self.sites[name].spec.source not in (None, source):
            name, k = f"{wanted}_{k}", k + 1
        return name

    def _build(self, req: GenerateRequest, url: str, name: str, settings: Settings, fetcher: Fetcher) -> SiteSpec:
        browser = req.browser if req.browser in ("auto", "always", "never") else "auto"
        if req.whole_site:
            return learn(url, name=name, settings=settings, fetcher=fetcher, browser=browser).spec
        return generate(url, name=name, settings=settings, fetcher=fetcher, browser=browser, want=req.want)

    # -- HTTP -------------------------------------------------------------------
    def _add_routes(self) -> None:
        app = self.app

        @app.get("/", response_class=HTMLResponse, include_in_schema=False)
        def page():
            return (files("scrapeapi") / "static" / "studio.html").read_text(encoding="utf-8")

        @app.get("/api/sites", summary="All generated APIs")
        def list_sites():
            return [summary(s.spec) for s in self.sites.values()]

        @app.post("/api/generate", summary="Generate an API from a URL")
        def generate_api(req: GenerateRequest):
            url = req.url.strip()
            if not re.match(r"^https?://", url, re.I):
                url = "https://" + url
            settings = Settings(render_js=req.render_js)
            fetcher = self.fetcher_factory(settings)
            wanted = _clean_name(req.name) if req.name else _site_name(url)
            try:
                spec = self._build(req, url, wanted, settings, fetcher)
            except GenerationError as e:
                raise HTTPException(422, str(e))
            except BlockedByRobots as e:
                raise HTTPException(403, f"The site's robots.txt does not allow this: {e}")
            except BlockedBySite as e:
                raise HTTPException(403, str(e))
            except RateLimited as e:
                raise HTTPException(429, str(e))
            except httpx.HTTPStatusError as e:
                raise HTTPException(502, f"The site answered {e.response.status_code} for {e.request.url}")
            except httpx.HTTPError as e:
                raise HTTPException(502, f"Could not reach the site: {e}")
            except Exception as e:  # keep the page usable whatever the site does
                raise HTTPException(500, f"Generation failed: {type(e).__name__}: {e}")
            spec.name = wanted if req.name else self._free_name(wanted, url)
            site = self.install(spec, fetcher=fetcher)
            preview = {}
            first = next(iter(spec.endpoints))
            ep = spec.endpoints[first]
            if ep.items and not any(p.required for p in ep.params.values()):
                try:
                    preview[first] = site.call(first)[:5]
                except Exception:
                    preview[first] = []
            return {**summary(spec), "preview": preview}

        @app.get("/api/sites/{name}", summary="One API, with its spec")
        def get_site(name: str):
            site = self._site(name)
            return {**summary(site.spec), "yaml": site.spec.to_yaml()}

        @app.put("/api/sites/{name}/spec", summary="Replace an API's spec (YAML)")
        def put_spec(name: str, text: str = Body(..., media_type="text/plain")):
            self._site(name)
            try:
                data = yaml.safe_load(text)
                spec = SiteSpec.model_validate(data)
            except yaml.YAMLError as e:
                raise HTTPException(400, f"Not valid YAML: {e}")
            except ValidationError as e:
                raise HTTPException(400, f"Not a valid spec: {e}")
            if spec.name != name:
                raise HTTPException(400, "The spec's name cannot be changed here")
            self.install(spec)  # new fetcher: settings (delay, render_js...) may have changed
            return summary(spec)

        @app.get("/api/sites/{name}/spec.yaml", summary="Download an API's spec")
        def download_spec(name: str):
            return Response(self._site(name).spec.to_yaml(), media_type="application/x-yaml",
                            headers={"Content-Disposition": f'attachment; filename="{name}.yaml"'})

        @app.delete("/api/sites/{name}", summary="Delete an API")
        def delete_site(name: str):
            self._site(name)
            self.remove(name)
            return {"deleted": name}

        @app.get("/api/sites/{name}/export", summary="Fetch every page of a list endpoint")
        def export(name: str, endpoint: str, max_pages: int = Query(10, ge=1, le=500),
                   format: str = Query("json", pattern="^(json|csv)$"),
                   details: bool = Query(False, description="Also fetch every item's detail page (crawl)"),
                   max_items: Optional[int] = Query(None, ge=1, le=100000)):
            site = self._site(name)
            ep = site.spec.endpoints.get(endpoint)
            if ep is None or not ep.items:
                raise HTTPException(400, f"{endpoint!r} is not a list endpoint of {name}")
            crawl = site.spec.crawl
            if details and not (crawl and crawl.list == endpoint):
                raise HTTPException(400, f"/{endpoint} has no detail endpoint to crawl")
            try:
                t0 = time.monotonic()
                if details:
                    rows = list(site.crawl(max_items=max_items, max_pages=max_pages))
                else:
                    rows = []
                    for row in site.iterate(endpoint, max_pages=max_pages):
                        rows.append(row)
                        if max_items and len(rows) >= max_items:
                            break
                seconds = time.monotonic() - t0
            except (BlockedByRobots, BlockedBySite) as e:
                raise HTTPException(403, str(e))
            except RateLimited as e:
                raise HTTPException(429, str(e))
            except httpx.HTTPError as e:
                raise HTTPException(502, f"Fetching stopped: {e}")
            filename = f"{name}-{endpoint}" + ("-full" if details else "")
            info = {"X-Item-Count": str(len(rows)), "X-Seconds": f"{seconds:.1f}",
                    "Access-Control-Expose-Headers": "X-Item-Count, X-Seconds"}
            if format == "json":
                body = json.dumps(rows, ensure_ascii=False, indent=2)
                return Response(body, media_type="application/json",
                                headers={"Content-Disposition": f'attachment; filename="{filename}.json"', **info})
            flat = [_flatten(r) if isinstance(r, dict) else {"value": r} for r in rows]
            columns = list(dict.fromkeys(k for r in flat for k in r))
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=columns)
            writer.writeheader()
            writer.writerows(flat)
            return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{filename}.csv"', **info})


def create_studio(directory: str | Path = "apis", **kwargs) -> FastAPI:
    return Studio(directory, **kwargs).app

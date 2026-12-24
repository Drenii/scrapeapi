"""`scrapeapi check` notices when a site changes, and does not cry wolf when it is only unreachable."""
from __future__ import annotations

import json

import httpx
import pytest

from scrapeapi import SiteSpec, check, cli, generate
from scrapeapi.check import accept, write_baseline
from test_scrapeapi import BASE, FakeFetcher


@pytest.fixture
def spec():
    s = generate(f"{BASE}/shop", fetcher=FakeFetcher())
    s.baseline = accept(s, check(s, fetcher=FakeFetcher()))
    return s


def changed(old: str, new: str, only: str = "") -> FakeFetcher:
    f = FakeFetcher()
    f.pages = {u: p.replace(old, new) if only in u else p for u, p in f.pages.items()}
    return f


def by_name(report):
    return {e.name: e for e in report.endpoints}


def test_unchanged_site_is_ok(spec):
    report = check(spec, fetcher=FakeFetcher())
    assert report.status == "ok" and report.has_baseline
    assert by_name(report)["products"].items == 3
    assert by_name(report)["product"].items == 3  # item pages, addresses taken from the list


def test_renamed_price_class_is_broken(spec):
    report = check(spec, fetcher=changed("price-box", "cost", only="/shop"))
    assert report.status == "broken" and not report.ok
    e = by_name(report)
    assert "price was filled on 100% of items, now 0%" in e["products"].problems
    assert e["product"].status == "ok"


def test_redesigned_list_is_broken_but_detail_is_still_checked(spec):
    e = by_name(check(spec, fetcher=changed("product-card", "tile", only="/shop")))
    assert e["products"].problems == ["no items found (was 3)"]
    assert e["product"].status == "ok"  # uses the item address saved in the baseline


def test_moved_page_is_broken(spec):
    f = FakeFetcher()
    f.pages = {}
    e = by_name(check(spec, fetcher=f))
    assert e["products"].status == "broken" and "404" in e["products"].problems[0]
    assert e["product"].status == "unchecked"  # the saved item may just be gone


def test_removed_item_does_not_break_the_detail_endpoint(spec):
    f = FakeFetcher()
    del f.pages[f"{BASE}/p/1"]
    assert check(spec, fetcher=f).status == "ok"


@pytest.mark.parametrize("code,status", [(503, "unchecked"), (403, "unchecked"), (404, "broken")])
def test_unreachable_is_not_broken(spec, code, status):
    class Down(FakeFetcher):
        def get(self, url, **kwargs):
            request = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("x", request=request, response=httpx.Response(code, request=request))
    assert check(spec, fetcher=Down()).status == status


def test_json_api_that_drops_a_key_or_stops_being_json():
    url = "https://api.example/things"
    f = FakeFetcher()
    f.pages = {url: [{"id": i, "name": f"Thing {i}", "price": i + 0.5} for i in range(1, 7)]}
    s = generate(url, fetcher=f)
    s.baseline = accept(s, check(s, fetcher=f))
    ep = next(iter(s.endpoints))
    called = {u for u in f.requests}
    g = FakeFetcher()
    g.pages = {u: [{"id": i, "name": f"Thing {i}"} for i in range(1, 7)] for u in called}
    assert any("price" in p for p in by_name(check(s, fetcher=g))[ep].problems)
    g.pages = {u: "<html>Welcome</html>" for u in called}
    assert by_name(check(s, fetcher=g))[ep].status == "broken"


def test_baseline_is_not_saved_from_a_broken_site(spec):
    with pytest.raises(ValueError, match="products"):
        accept(spec, check(spec, fetcher=changed("product-card", "tile")))


def test_write_baseline_keeps_comments_and_is_repeatable(spec, tmp_path):
    path = tmp_path / "shop.yaml"
    spec.save(path)
    path.write_text("# my notes\n" + path.read_text(encoding="utf-8") + "# the end\n", encoding="utf-8")
    write_baseline(path, spec.baseline)
    once = path.read_text(encoding="utf-8")
    write_baseline(path, spec.baseline)
    assert path.read_text(encoding="utf-8") == once
    assert once.startswith("# my notes\n") and "# the end\n" in once and once.count("baseline:") == 1
    assert SiteSpec.load(path) == spec


# -- command line --------------------------------------------------------------
@pytest.fixture
def run(monkeypatch, capsys):
    def _run(*argv, fetcher=None):
        monkeypatch.setattr("scrapeapi.client.Fetcher", lambda settings: fetcher or FakeFetcher())
        code = cli.main(list(argv))
        return code, capsys.readouterr()
    return _run


def test_cli_exit_codes_and_json(spec, tmp_path, run):
    path = tmp_path / "shop.yaml"
    spec.save(path)
    assert run("check", str(path))[0] == 0
    code, out = run("check", str(tmp_path), "--json", fetcher=changed("price-box", "cost"))
    assert code == 1 and json.loads(out.out)[0]["status"] == "broken"
    (tmp_path / "bad.yaml").write_text("name: x\n", encoding="utf-8")
    code, out = run("check", str(tmp_path / "*.yaml"))  # one bad file does not stop the others
    assert code == 2 and "NOT A VALID SPEC" in out.out and "shop.yaml: OK" in out.out


def test_cli_saves_a_missing_baseline(spec, tmp_path, run):
    path = tmp_path / "shop.yaml"
    spec.baseline = None
    spec.save(path)
    code, out = run("check", str(path))
    assert code == 0 and "--save-baseline" in out.out
    assert run("check", str(path), "--save-baseline")[0] == 0
    assert SiteSpec.load(path).baseline.endpoints["products"].items == 3


def test_cli_explains_mistakes_without_a_traceback(spec, tmp_path, run):
    path = tmp_path / "shop.yaml"
    spec.save(path)
    for argv, text in [(("run", "missing.yaml", "products"), "missing.yaml"),
                       (("check", "missing.yaml"), "missing.yaml"),
                       (("run", str(path), "nope"), "available: products"),
                       (("run", str(path), "products", "page=x"), "whole number")]:
        code, out = run(*argv)
        assert code == 2 and text in out.err

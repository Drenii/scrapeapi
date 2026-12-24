"""`scrapeapi heal` finds moved fields, keeps their names, and does not guess."""
from __future__ import annotations

import re
import sys

import httpx
import pytest

from scrapeapi import FieldSpec, SiteSpec, check, generate, heal, save_healed
from scrapeapi import cli
from scrapeapi.check import accept
from test_check import by_name, changed, run  # noqa: F401  (run is a fixture)
from test_scrapeapi import BASE, PRODUCTS, FakeFetcher, Site


def with_baseline(url, fetcher):
    s = generate(url, fetcher=fetcher, browser="never")
    s.baseline = accept(s, check(s, fetcher=fetcher))
    return s


@pytest.fixture
def spec():
    return with_baseline(f"{BASE}/shop", FakeFetcher())


def fix(spec, fetcher):
    return heal(spec, fetcher=fetcher, browser="never")


def redesign(*pairs, only="/shop"):
    f = FakeFetcher()
    for old, new in pairs:
        f.pages = {u: p.replace(old, new) if only in u else p for u, p in f.pages.items()}
    return f


def test_nothing_to_repair(spec):
    r = fix(spec, FakeFetcher())
    assert r.status == "ok" and not r.changed and r.spec == spec


def test_moved_price_is_found_by_its_values(spec):
    f = changed("price-box", "cost", only="/shop")
    before = spec.model_copy(deep=True)
    r = fix(spec, f)
    assert r.status == "repaired" and spec == before  # the original is not touched
    price = next(c for c in r.changes if c.field == "price")
    assert price.confidence == "confirmed" and "cost" in price.after
    assert {c.field for c in r.changes} <= {"price", "amount"}  # working fields are left alone
    assert Site(r.spec, fetcher=f).products()[0]["price"] == {"amount": 49.99, "currency": "€"}


def test_renamed_fields_keep_their_own_names(spec):
    fields = spec.endpoints["products"].fields
    spec.endpoints["products"].fields = {("cost" if n == "price" else "label" if n == "title" else n): f
                                         for n, f in fields.items()}
    spec.baseline = accept(spec, check(spec, fetcher=FakeFetcher()))
    f = redesign(("price-box", "money"), ("product-title", "heading"), ('<h2 class="heading">', '<h3 class="heading">'),
                 ("</h2>", "</h3>"))
    r = fix(spec, f)
    assert r.status == "repaired"
    row = Site(r.spec, fetcher=f).products()[0]
    assert row["cost"]["amount"] == 49.99 and row["label"] == "Red Running Shoes"


def test_full_redesign_of_the_list(spec):
    f = redesign(("product-card", "tile"), ("product-title", "name"), ("price-box", "cost"), ('class="grid"', 'class="wall"'))
    r = fix(spec, f)
    assert r.status == "repaired"
    assert any(n == "products" and t.startswith("items:") for n, t in r.endpoint_changes)
    site = Site(r.spec, fetcher=f)
    assert [x["title"] for x in site.products(page=2)] == [p[0] for p in PRODUCTS[3:]]
    assert set(site.products()[0]) == set(spec.endpoints["products"].fields)


def test_detail_page_redesign(spec):
    f = redesign(('<p class="price">', '<div class="amount-now">'), ("</p><p class=\"stock\">", "</div><p class=\"stock\">"),
                 only="/p/")
    assert by_name(check(spec, fetcher=f))["product"].status == "broken"
    r = fix(spec, f)
    assert r.status == "repaired"
    assert Site(r.spec, fetcher=f).product(url="/p/2")["price"]["amount"] == 89.0


def test_price_change_during_the_redesign_is_only_likely(spec):
    f = redesign(("price-box", "cost"), ("49,99", "44,99"), ("89,00", "80,00"), ("15,50", "14,50"))
    r = fix(spec, f)
    assert next(c for c in r.changes if c.field == "price").confidence == "likely"


def test_removed_data_is_reported_not_guessed(spec):
    f = FakeFetcher()
    f.pages = {u: re.sub(r'<div class="price-box">.*?</div>', "", p) if "/shop" in u else p
               for u, p in f.pages.items()}
    r = fix(spec, f)
    assert r.status == "not repaired" and not r.changes
    assert any("price" in p for _, p in r.remaining)


def test_other_text_is_not_taken_for_a_lost_field(spec):
    """The items are the known ones, but the text now called 'title' is a slogan."""
    f = FakeFetcher()
    for k, (name, *_) in enumerate(PRODUCTS):
        f.pages = {u: p.replace(f">{name}</a></h2>", f">Buy bargain number {k} today</a></h2>").replace(
            "product-title", "slogan").replace(f'alt="{name}"', "") if "/shop" in u else p for u, p in f.pages.items()}
    r = fix(spec, f)
    assert not any(c.field == "title" and c.endpoint == "products" for c in r.changes)
    assert any(p.startswith("title") for _, p in r.remaining)


def test_moved_address_is_found_from_the_source_page(spec):
    """/shop still works, but the paged address it was read through is gone."""
    f = FakeFetcher()
    f.pages = {u.replace("?page=", "?p="): p.replace("?page=", "?p=") for u, p in f.pages.items()}
    r = fix(spec, f)
    assert r.status == "repaired"
    assert Site(r.spec, fetcher=f).products(page=2)[0]["title"] == "Black Leather Belt"


def test_unreachable_site_changes_nothing(spec):
    class Down(FakeFetcher):
        def get(self, url, **kwargs):
            raise httpx.ConnectError("down")
    r = fix(spec, Down())
    assert r.status == "unchecked" and not r.changed


def things(key="price", wrap=None):
    rows = [{"id": i, "name": f"Thing {i}", key: i * 3 + 100.5, "stock": 200 + i} for i in range(1, 7)]
    return {"meta": {"v": 1}, wrap: rows} if wrap else rows


def json_site(fields):
    url = "https://api.example/things"
    f = FakeFetcher()
    f.pages = {url: things()}
    s = generate(url, fetcher=f, browser="never")
    ep = next(iter(s.endpoints))
    s.endpoints[ep].fields = fields
    s.baseline = accept(s, check(s, fetcher=f))
    return s, ep, set(f.requests)


@pytest.mark.parametrize("new", [things("kosto"), things("price", wrap="results"), things("kosto", wrap="results")])
def test_json_api_with_renamed_key_or_new_nesting(new):
    s, ep, urls = json_site({"title": FieldSpec(path="name"), "price": FieldSpec(path="price", type="price")})
    g = FakeFetcher()
    g.pages = {u: new for u in urls}
    r = fix(s, g)
    assert r.status == "repaired"
    row = Site(r.spec, fetcher=g).call(ep)[0]
    assert row["price"]["amount"] == 103.5 and row["title"] == "Thing 1"


def test_json_api_with_raw_records():
    s, ep, urls = json_site({})
    g = FakeFetcher()
    g.pages = {u: things(wrap="results") for u in urls}
    r = fix(s, g)
    assert r.status == "repaired" and Site(r.spec, fetcher=g).call(ep)[0]["price"] == 103.5
    g.pages = {u: things("kosto") for u in urls}  # raw records carry the site's own names: nothing to map
    r = fix(s, g)
    assert r.status == "not repaired" and any(p.startswith("price") for _, p in r.remaining)


def test_save_keeps_a_backup_and_refreshes_the_baseline(spec, tmp_path):
    path = tmp_path / "shop.yaml"
    spec.save(path)
    old = path.read_bytes()
    f = changed("price-box", "cost", only="/shop")
    r = fix(spec, f)
    backup = save_healed(path, r)
    assert backup.name == "shop.yaml.bak" and backup.read_bytes() == old
    assert check(path, fetcher=f).status == "ok"
    assert save_healed(path, r).name == "shop.yaml.bak2"  # never overwrites a backup


def test_partly_repaired_keeps_the_old_baseline(spec, tmp_path):
    path = tmp_path / "shop.yaml"
    spec.save(path)
    f = changed("price-box", "cost", only="/shop")
    f.pages = {u: p.replace("data-rating", "data-x").replace('class="stars"', "") if "/shop" in u else p
               for u, p in f.pages.items()}
    r = fix(spec, f)
    assert r.status == "partly repaired"
    save_healed(path, r)
    assert check(path, fetcher=f).status == "broken"  # the lost rating is not forgotten


def test_cli_saves_only_with_apply(spec, tmp_path, run):  # noqa: F811
    path = tmp_path / "shop.yaml"
    spec.save(path)
    old = path.read_bytes()
    f = changed("price-box", "cost", only="/shop")
    code, out = run("check", str(path), fetcher=f)
    assert code == 1 and "scrapeapi heal" in out.out
    heal_module = sys.modules["scrapeapi.heal"]
    real, heal_module.Fetcher = heal_module.Fetcher, lambda settings: f
    try:
        assert cli.main(["heal", str(path), "--browser", "never"]) == 1 and path.read_bytes() == old
        assert cli.main(["heal", str(path), "--browser", "never", "--apply"]) == 0
        assert cli.main(["heal", str(path), "--browser", "never"]) == 0
    finally:
        heal_module.Fetcher = real
    assert SiteSpec.load(path) != spec

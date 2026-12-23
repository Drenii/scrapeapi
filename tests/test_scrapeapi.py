"""Offline tests: a fake online store served from memory."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from scrapeapi import Fetcher, Settings, Site, SiteSpec, generate
from scrapeapi.extract import parse_price
from scrapeapi.fetch import Page
from scrapeapi.server import create_app

BASE = "https://shop.example"

PRODUCTS = [
    ("Red Running Shoes", "€49,99", 4, ["sport", "red"]),
    ("Blue Denim Jacket", "€89,00", 5, ["denim"]),
    ("Green Wool Hat", "€15,50", 3, ["winter", "wool", "green"]),
    ("Black Leather Belt", "€25,00", 4, ["leather"]),
    ("White Cotton T-Shirt", "€12,99", 2, ["cotton", "basic"]),
    ("Grey Hoodie", "€39,90", 5, ["cotton"]),
]


def card(i, name, price, stars, tags):
    tag_html = "".join(f'<span class="tag">{t}</span>' for t in tags)
    return f"""
    <div class="product-card">
      <a href="/p/{i}"><img src="/img/{i}.jpg" alt="{name}"></a>
      <h2 class="product-title"><a href="/p/{i}">{name}</a></h2>
      <div class="price-box"><span class="currency">€</span><span class="amount">{price[1:]}</span></div>
      <div class="stars" data-rating="{stars}"></div>
      <div class="tags">{tag_html}</div>
      <button>Add to cart</button>
    </div>"""


def listing(page: int) -> str:
    items = PRODUCTS[(page - 1) * 3: page * 3]
    cards = "".join(card((page - 1) * 3 + k + 1, *p) for k, p in enumerate(items))
    nxt = f'<a class="next" href="/shop?page={page + 1}">Next</a>' if page < 2 else ""
    return f"""<html><head><title>Shop</title></head><body>
    <nav><ul><li><a href="/">Home</a></li><li><a href="/shop">Shop</a></li>
      <li><a href="/about">About</a></li><li><a href="/contact">Contact</a></li></ul></nav>
    <main><div class="grid">{cards}</div><div class="pagination">{nxt}</div></main>
    <footer><ul><li><a href="/terms">Terms</a></li><li><a href="/privacy">Privacy</a></li>
      <li><a href="/jobs">Jobs</a></li></ul></footer></body></html>"""


def detail(i: int) -> str:
    name, price, _, _ = PRODUCTS[i - 1]
    return f"""<html><head><meta name="description" content="All about the {name}, a fine product.">
    <script type="application/ld+json">{{"@context":"https://schema.org","@type":"Product","name":"{name}","sku":"SKU-{i}"}}</script>
    </head><body><nav><a href="/">Home</a></nav>
    <div class="product"><div class="gallery"><img src="/img/{i}-large.jpg"></div>
      <div class="info"><h1>{name}</h1><p class="price">{price}</p><p class="stock">In stock</p>
      <table><tr><th>Material</th><td>Cotton</td></tr><tr><th>Color</th><td>Mixed</td></tr></table></div></div>
    </body></html>"""


class FakeFetcher(Fetcher):
    def __init__(self):
        super().__init__(Settings(delay=0))
        self.pages = {f"{BASE}/shop": listing(1), f"{BASE}/shop?page=1": listing(1),
                      f"{BASE}/shop?page=2": listing(2)}
        self.pages.update({f"{BASE}/p/{i}": detail(i) for i in range(1, 7)})
        self.requests: list[str] = []

    def allowed(self, url):  # no robots.txt on the fake site
        return True

    def robots_sitemaps(self, url):
        return []

    def get(self, url, **kwargs):
        self.requests.append(url)
        if url not in self.pages:  # like a real site: 404
            request = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))
        body = self.pages[url]
        is_json = isinstance(body, (dict, list))
        return Page(url=url, html=json.dumps(body) if is_json else body,
                    content_type="application/json" if is_json else "text/html")


@pytest.fixture(scope="module")
def spec():
    return generate(f"{BASE}/shop", fetcher=FakeFetcher())


def test_detects_product_list(spec):
    ep = spec.endpoints["products"]
    assert {"title", "price", "url", "image", "rating", "tags"} <= set(ep.fields)
    assert ep.url == f"{BASE}/shop?page={{page}}"
    assert ep.params["page"].default == 1


def test_list_endpoint_extracts_items(spec):
    site = Site(spec, fetcher=FakeFetcher())
    rows = site.products()
    assert [r["title"] for r in rows] == ["Red Running Shoes", "Blue Denim Jacket", "Green Wool Hat"]
    first = rows[0]
    assert first["price"] == {"amount": 49.99, "currency": "€"}
    assert first["url"] == f"{BASE}/p/1"
    assert first["image"] == f"{BASE}/img/1.jpg"
    assert first["rating"] == 4
    assert first["tags"] == ["sport", "red"]
    assert site.products(page=2)[0]["title"] == "Black Leather Belt"


def test_iterate_follows_pages(spec):
    site = Site(spec, fetcher=FakeFetcher())
    assert len(list(site.iterate("products"))) == 6  # pages 1-2, then 404 = the end
    site.fetcher.pages[f"{BASE}/shop?page=3"] = "<html><body><div class='grid'></div></body></html>"
    assert len(list(site.iterate("products"))) == 6  # or an empty page


def test_detail_endpoint(spec):
    site = Site(spec, fetcher=FakeFetcher())
    p = site.product(url="/p/2")
    assert p["title"] == "Blue Denim Jacket"
    assert p["price"]["amount"] == 89.0
    assert p["image"] == f"{BASE}/img/2-large.jpg"
    assert p["availability"] == "In stock"
    assert p["specs"] == {"Material": "Cotton", "Color": "Mixed"}
    assert p["description"].startswith("All about")
    assert p["structured"]["sku"] == "SKU-2"


def test_url_params_stay_on_the_site(spec):
    site = Site(spec, fetcher=FakeFetcher())
    with pytest.raises(ValueError):
        site.product(url="https://evil.example/steal")


def test_spec_roundtrip(spec, tmp_path):
    path = tmp_path / "shop.yaml"
    spec.save(path)
    assert SiteSpec.load(path) == spec


def test_rest_server(spec):
    client = TestClient(create_app(spec, site=Site(spec, fetcher=FakeFetcher())))
    index = client.get("/").json()
    assert "/products" in index["endpoints"]
    r = client.get("/products", params={"page": 2}).json()
    assert r["count"] == 3 and r["data"][0]["title"] == "Black Leather Belt"
    assert client.get("/product").status_code == 422  # url is required
    assert client.get("/product", params={"url": "https://evil.example/"}).status_code == 400
    assert client.get("/openapi.json").status_code == 200


@pytest.mark.parametrize("raw,amount", [
    ("£51.77", 51.77), ("$1,299.00", 1299.0), ("1.299,00 €", 1299.0), ("€ 15,50", 15.5), ("1 250 Lekë", 1250.0),
])
def test_parse_price(raw, amount):
    assert parse_price(raw)["amount"] == amount

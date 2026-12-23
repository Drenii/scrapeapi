"""The source finder picks the fastest source: site API > platform API > embedded JSON > HTML."""
from __future__ import annotations

import json

from scrapeapi import Site, generate
from scrapeapi.extract import get_path
from test_scrapeapi import FakeFetcher


def fake(pages: dict) -> FakeFetcher:
    f = FakeFetcher()
    f.pages = dict(pages)
    return f


# -- Shopify -------------------------------------------------------------------
def shopify_product(i):
    return {"id": i, "title": f"Tee {i}", "handle": f"tee-{i}", "vendor": "Acme", "product_type": "Shirt",
            "tags": ["cotton", "summer"], "body_html": "<p>Soft <b>cotton</b> tee</p>", "updated_at": "2026-01-01",
            "variants": [{"price": f"{10 + i}.00", "compare_at_price": f"{20 + i}.00", "available": True}],
            "images": [{"src": f"https://cdn.shopify.com/t{i}.jpg"}, {"src": f"https://cdn.shopify.com/t{i}b.jpg"}]}


def test_shopify_store_uses_products_json():
    shop = "https://tees.example"
    home = '<html><head><script>Shopify.shop = "tees.myshopify.com"; Shopify.currency = {"active":"EUR","rate":"1.0"};</script></head><body>shop</body></html>'
    f = fake({
        f"{shop}/": home,
        f"{shop}/products.json?limit=1": {"products": [shopify_product(1)]},
        f"{shop}/products.json?limit=250&page=1": {"products": [shopify_product(i) for i in range(1, 4)]},
        f"{shop}/products/tee-2.json": {"product": shopify_product(2)},
    })
    spec = generate(f"{shop}/", fetcher=f)
    assert spec.kind == "shopify"
    site = Site(spec, fetcher=f)
    rows = site.products()
    assert len(rows) == 3
    assert rows[0]["title"] == "Tee 1"
    assert rows[0]["price"] == {"amount": 11.0, "currency": "EUR"}
    assert rows[0]["old_price"]["amount"] == 21.0
    assert rows[0]["url"] == f"{shop}/products/tee-1"
    assert rows[0]["tags"] == ["cotton", "summer"]
    assert rows[0]["description"] == "Soft cotton tee"
    one = site.product(handle="tee-2")
    assert one["title"] == "Tee 2" and len(one["images"]) == 2
    assert list(site.iterate("products")) == rows  # 3 < 250: a short page is the last


# -- WooCommerce ---------------------------------------------------------------
def woo_product(i):
    return {"id": i, "name": f"Mug &amp; Cup {i}", "permalink": f"https://mugs.example/p/{i}", "sku": f"M{i}",
            "on_sale": False, "is_in_stock": True, "average_rating": "4.50", "review_count": 3,
            "prices": {"price": f"{1000 + i}", "regular_price": "1500", "currency_code": "GBP", "currency_minor_unit": 2},
            "images": [{"src": f"https://mugs.example/m{i}.jpg"}], "categories": [{"name": "Kitchen"}],
            "short_description": "<p>A mug</p>"}


def test_woocommerce_store_uses_store_api():
    site_url = "https://mugs.example"
    home = ('<html><head><link rel="https://api.w.org/" href="https://mugs.example/wp-json/"></head>'
            '<body class="woocommerce">shop</body></html>')
    f = fake({
        f"{site_url}/shop/": home,
        f"{site_url}/wp-json/wc/store/v1/products?per_page=1": [woo_product(1)],
        f"{site_url}/wp-json/wc/store/v1/products?per_page=100&page=1": [woo_product(i) for i in range(1, 3)],
        f"{site_url}/wp-json/wc/store/v1/products?search=red%20mug&per_page=100&page=1": [woo_product(7)],
    })
    spec = generate(f"{site_url}/shop/", fetcher=f)
    assert spec.kind == "woocommerce"
    site = Site(spec, fetcher=f)
    first = site.products()[0]
    assert first["title"] == "Mug & Cup 1"
    assert first["price"] == {"amount": 10.01, "currency": "GBP"}
    assert first["rating"] == 4.5 and first["categories"] == ["Kitchen"]
    assert site.search(q="red mug")[0]["id"] == 7  # text params are URL-encoded


# -- WordPress -----------------------------------------------------------------
def test_wordpress_blog_uses_rest_api():
    blog = "https://blog.example"
    home = '<html><head><link rel="https://api.w.org/" href="https://blog.example/wp-json/"></head><body>wp-content</body></html>'
    post = {"id": 5, "title": {"rendered": "Hello &#8211; world"}, "link": f"{blog}/hello", "date": "2026-02-02",
            "excerpt": {"rendered": "<p>First post</p>"}, "author": 1, "categories": [3]}
    only = "&_fields=id,title,link,date,excerpt,author,categories,yoast_head_json.og_image"
    f = fake({f"{blog}/": home, f"{blog}/wp-json/wp/v2/posts?per_page=1": [post],
              f"{blog}/wp-json/wp/v2/posts?per_page=100&page=1" + only: [post]})
    spec = generate(f"{blog}/", fetcher=f)
    assert spec.kind == "wordpress"
    row = Site(spec, fetcher=f).posts()[0]
    assert row["title"] == "Hello – world" and row["excerpt"] == "First post"
    # WordPress answers 400 past the last page: treated as the end, not an error
    assert Site(spec, fetcher=f).posts(page=9) == []


# -- A platform that is detected but has its API switched off -> HTML ------------
def test_platform_api_disabled_falls_back_to_html():
    from test_scrapeapi import listing
    html = listing(1).replace("<body>", '<body class="woocommerce"><!-- wp-content -->')
    f = fake({"https://shop.example/shop": html})
    spec = generate("https://shop.example/shop", fetcher=f, follow_detail=False)
    assert spec.kind == "html"
    assert "price" in spec.endpoints["products"].fields


# -- Next.js embedded data -----------------------------------------------------
def test_nextjs_page_data_beats_html():
    items = [{"id": i, "name": f"Lamp {i}", "slug": f"lamp-{i}", "price": {"value": 30 + i, "currency": "USD"},
              "url": f"/p/lamp-{i}", "imageUrl": f"https://img.example/l{i}.png", "brand": "Glow"} for i in range(1, 7)]
    data = {"props": {"pageProps": {"category": "lamps", "listing": {"total": 6, "products": items}}},
            "buildId": "abc"}
    cards = "".join(f'<div class="card"><a href="/p/lamp-{i}">Lamp {i}</a><span>${30 + i}</span></div>' for i in range(1, 7))
    html = (f'<html><body><div class="grid">{cards}</div>'
            f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></body></html>')
    f = fake({"https://lamps.example/c/lamps": html})
    spec = generate("https://lamps.example/c/lamps", fetcher=f)
    assert spec.kind == "nextjs"
    ep = spec.endpoints["products"]
    assert ep.source == "embedded" and ep.items == "props.pageProps.listing.products"
    rows = Site(spec, fetcher=f).products()
    assert len(rows) == 6
    assert rows[0]["title"] == "Lamp 1"
    assert rows[0]["price"] == {"amount": 31.0, "currency": "USD"}
    assert rows[0]["url"] == "https://lamps.example/p/lamp-1"
    assert rows[0]["image"] == "https://img.example/l1.png"
    assert rows[0]["brand"] == "Glow"


# -- The site's own JSON API ---------------------------------------------------
def test_json_api_url_is_wrapped_with_offset_pagination():
    api = "https://api.example/products"
    def page(skip):
        rows = [{"id": i, "title": f"P{i}", "price": i} for i in range(skip + 1, min(skip + 30, 45) + 1)]
        return {"products": rows, "total": 45, "skip": skip, "limit": 30}
    f = fake({api: page(0), f"{api}?skip=0&limit=30": page(0), f"{api}?skip=30&limit=30": page(30),
              f"{api}?skip=60&limit=30": {"products": [], "total": 45, "skip": 60, "limit": 30}})
    spec = generate(api, fetcher=f)
    assert spec.kind == "json"
    site = Site(spec, fetcher=f)
    ep_name = next(iter(spec.endpoints))
    assert site.call(ep_name, page=2)[0] == {"id": 31, "title": "P31", "price": 31}  # raw records
    assert len(list(site.iterate(ep_name))) == 45


def test_openapi_description_becomes_endpoints():
    doc = {"openapi": "3.0.0", "servers": [{"url": "https://api.pets.example/v1"}],
           "paths": {
               "/pets": {"get": {"operationId": "listPets",
                                 "parameters": [{"name": "limit", "in": "query", "schema": {"type": "integer"}}],
                                 "responses": {"200": {"content": {"application/json": {"schema": {"type": "array"}}}}}}},
               "/pets/{petId}": {"get": {"operationId": "showPetById",
                                         "parameters": [{"name": "petId", "in": "path", "required": True,
                                                         "schema": {"type": "string"}}]}},
               "/admin": {"get": {"operationId": "admin", "security": [{"apiKey": []}]}}}}
    f = fake({"https://api.pets.example/openapi.json": doc,
              "https://api.pets.example/v1/pets": [{"id": 1, "name": "Rex"}],
              "https://api.pets.example/v1/pets?limit=1": [{"id": 1, "name": "Rex"}],
              "https://api.pets.example/v1/pets/1": {"id": 1, "name": "Rex"}})
    spec = generate("https://api.pets.example/openapi.json", fetcher=f)
    assert spec.kind == "openapi"
    assert set(spec.endpoints) == {"list_pets", "show_pet_by_id"}  # the one needing a key is left out
    site = Site(spec, fetcher=f)
    assert site.list_pets() == [{"id": 1, "name": "Rex"}]  # unset optional params leave no trace
    assert site.list_pets(limit=1) == [{"id": 1, "name": "Rex"}]
    assert site.show_pet_by_id(pet_id="1")["name"] == "Rex"


def test_get_path():
    doc = {"a": [{"b": 1, "c": [{"d": "x"}, {"d": "y"}]}]}
    assert get_path(doc, "a.0.b") == 1
    assert get_path(doc, "a.0.c.*.d") == ["x", "y"]
    assert get_path(doc, "a.5.b") is None
    assert get_path(doc, "$") is doc

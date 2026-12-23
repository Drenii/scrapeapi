"""Feeds, sitemaps, crawl, page variables, and hidden APIs seen in a browser."""
from __future__ import annotations

import gzip
import json

from scrapeapi import Site, generate
from scrapeapi.discover import from_captured, url_pattern
from test_scrapeapi import BASE, FakeFetcher, listing
from test_sources import fake

RSS = """<?xml version="1.0"?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
<title>Shop news</title>
<item><title>Summer sale</title><link>https://shop.example/news/1</link><pubDate>Mon, 01 Jun 2026</pubDate>
<description>&lt;p&gt;Up to &lt;b&gt;50%&lt;/b&gt; off&lt;/p&gt;</description><dc:creator>Ana</dc:creator>
<category>sales</category><enclosure url="https://shop.example/s.jpg" type="image/jpeg"/></item>
<item><title>New hats</title><link>https://shop.example/news/2</link><description>Wool</description></item>
</channel></rss>"""

SITEMAP_INDEX = """<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>https://shop.example/sitemap-products.xml.gz</loc></sitemap>
<sitemap><loc>https://shop.example/sitemap-pages.xml</loc></sitemap></sitemapindex>"""
PRODUCT_URLS = "".join(f"<url><loc>https://shop.example/p/{i}</loc><lastmod>2026-01-0{i}</lastmod></url>" for i in range(1, 7))
SITEMAP_PRODUCTS = f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{PRODUCT_URLS}</urlset>'
SITEMAP_PAGES = ('<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                 "<url><loc>https://shop.example/about</loc></url></urlset>")


class BytesFetcher(FakeFetcher):
    """Serves bytes bodies too (for gzip sitemaps)."""

    def get(self, url, **kwargs):
        body = self.pages.get(url)
        if isinstance(body, bytes):
            from scrapeapi.fetch import Page
            return Page(url=url, html="", raw=body, content_type="application/xml")
        return super().get(url, **kwargs)


def shop_with_extras() -> BytesFetcher:
    f = BytesFetcher()
    html = listing(1).replace("<head>", '<head><link rel="alternate" type="application/rss+xml" href="/feed.xml">')
    f.pages[f"{BASE}/shop"] = html
    f.pages[f"{BASE}/feed.xml"] = RSS
    f.pages[f"{BASE}/sitemap.xml"] = SITEMAP_INDEX
    f.pages[f"{BASE}/sitemap-products.xml.gz"] = gzip.compress(SITEMAP_PRODUCTS.encode())
    f.pages[f"{BASE}/sitemap-pages.xml"] = SITEMAP_PAGES
    return f


def test_formats_report_and_extra_endpoints():
    f = shop_with_extras()
    spec = generate(f"{BASE}/shop", fetcher=f)
    kinds = [x.kind for x in spec.formats]
    assert kinds == ["html", "feed", "sitemap"]
    assert [x.kind for x in spec.formats if x.used] == ["html"]
    assert {"products", "product", "feed", "sitemap"} <= set(spec.endpoints)


def test_feed_endpoint():
    f = shop_with_extras()
    site = Site(generate(f"{BASE}/shop", fetcher=f), fetcher=f)
    news = site.feed()
    assert news[0]["title"] == "Summer sale"
    assert news[0]["summary"] == "Up to 50% off"
    assert news[0]["author"] == "Ana" and news[0]["categories"] == ["sales"]
    assert news[0]["image"] == "https://shop.example/s.jpg"
    assert news[1]["url"] == "https://shop.example/news/2"


def test_sitemap_follows_index_and_gzip():
    f = shop_with_extras()
    site = Site(generate(f"{BASE}/shop", fetcher=f), fetcher=f)
    urls = site.sitemap()
    assert len(urls) == 7
    only_products = site.sitemap(match="/p/")
    assert [u["url"] for u in only_products][:2] == ["https://shop.example/p/1", "https://shop.example/p/2"]
    assert only_products[0]["lastmod"] == "2026-01-01"


def test_crawl_fetches_every_item_with_details():
    f = shop_with_extras()
    spec = generate(f"{BASE}/shop", fetcher=f)
    assert spec.crawl.list == "products" and spec.crawl.detail == "product"
    everything = list(Site(spec, fetcher=f).crawl())
    assert len(everything) == 6
    first = everything[0]
    assert first["title"] == "Red Running Shoes"      # from the list
    assert first["specs"] == {"Material": "Cotton", "Color": "Mixed"}  # from the detail page
    assert first["tags"] == ["sport", "red"]
    assert len(list(Site(spec, fetcher=f).crawl(max_items=4))) == 4


def test_crawl_from_sitemap_when_there_is_no_list():
    spec = generate(f"{BASE}/shop", fetcher=shop_with_extras())
    spec.endpoints.pop("products")
    from scrapeapi.generate import _crawl_for
    spec.crawl = _crawl_for(spec.endpoints, "sitemap", [f"{BASE}/p/1", f"{BASE}/p/2"])
    assert spec.crawl.sitemap == "sitemap" and spec.crawl.url_pattern
    f = shop_with_extras()
    rows = list(Site(spec, fetcher=f).crawl())
    assert [r["title"] for r in rows][:2] == ["Red Running Shoes", "Blue Denim Jacket"]
    assert len(rows) == 6  # /about is not an item page


def test_url_pattern():
    assert url_pattern(["https://a.example/catalogue/x_1/index.html", "https://a.example/catalogue/y_2/index.html"]) \
        == r"^https?://[^/]+/catalogue/[^/]+/index\.html/?$"
    assert url_pattern(["https://a.example/x", "https://a.example/y"]) is None


def test_page_variable_is_read_like_embedded_json():
    data = [{"text": f"Quote {i}", "author": {"name": f"Author {i}"}, "tags": ["life"]} for i in range(5)]
    html = f"<html><body><div id=app></div><script>var data = {json.dumps(data)};\nrender(data);</script></body></html>"
    f = fake({"https://quotes.example/js/": html})
    spec = generate("https://quotes.example/js/", fetcher=f, browser="never")
    assert spec.kind == "embedded"
    rows = Site(spec, fetcher=f).call(next(iter(spec.endpoints)))
    assert len(rows) == 5 and rows[0]["text"] == "Quote 0"


# -- hidden APIs seen in the browser ---------------------------------------------
def quotes_page(n, per=10):
    return {"page": n, "has_next": n < 3,
            "quotes": [{"text": f"Q{n}-{i}", "author": {"name": "A"}, "tags": ["x"]} for i in range(per)]}


def test_captured_get_api_gets_page_template_from_scrolling():
    captured = [
        {"method": "GET", "url": "https://q.example/api/quotes?page=1", "body": None,
         "headers": {"accept": "application/json", "cookie": "secret=1", "x-requested-with": "XMLHttpRequest"},
         "json": quotes_page(1)},
        {"method": "GET", "url": "https://q.example/api/quotes?page=2", "body": None, "headers": {},
         "json": quotes_page(2)},
        {"method": "GET", "url": "https://q.example/api/config", "body": None, "headers": {}, "json": {"theme": "dark"}},
    ]
    f = fake({"https://q.example/api/quotes?page=1": quotes_page(1), "https://q.example/api/quotes?page=2": quotes_page(2),
              "https://q.example/api/quotes?page=3": quotes_page(3)})
    found = from_captured(captured, "https://q.example/scroll", f)
    assert found.kind == "xhr"
    ep = found.endpoints["items"]
    assert ep.url == "https://q.example/api/quotes?page={page}" and ep.items == "quotes"
    assert "cookie" not in ep.headers and ep.headers["x-requested-with"] == "XMLHttpRequest"
    from scrapeapi.spec import SiteSpec
    spec = SiteSpec(name="q", base_url="https://q.example", endpoints=found.endpoints)
    site = Site(spec, fetcher=f)
    assert site.items(page=2)[0]["text"] == "Q2-0"
    assert len(list(site.iterate("items"))) == 30


def test_captured_post_api_pages_through_the_body():
    def body(offset):
        return json.dumps({"query": "lamp", "paging": {"from": offset, "size": 4}})

    def answer(offset):
        return {"hits": [{"name": f"Lamp {offset + i}", "price": 10 + i, "url": f"/l/{offset + i}"}
                         for i in range(4 if offset < 8 else 1)]}
    captured = [{"method": "POST", "url": "https://search.example/q", "body": body(0), "headers": {}, "json": answer(0)},
                {"method": "POST", "url": "https://search.example/q", "body": body(4), "headers": {}, "json": answer(4)}]

    class PostFetcher(FakeFetcher):
        def get(self, url, method="GET", body=None, headers=None, **kw):
            offset = json.loads(body)["paging"]["from"]
            self.requests.append(offset)
            return super().get(f"{url}#{offset}")

    f = PostFetcher()
    f.pages = {f"https://search.example/q#{o}": answer(o) for o in (0, 4, 8)}
    found = from_captured(captured, "https://search.example/", f)
    ep = found.endpoints["products"]
    assert ep.method == "POST" and ep.body_page_path == "paging.from" and ep.body_page_kind == "offset"
    from scrapeapi.spec import SiteSpec
    site = Site(SiteSpec(name="s", base_url="https://search.example", endpoints=found.endpoints), fetcher=f)
    rows = list(site.iterate("products"))
    assert len(rows) == 9 and rows[-1]["title"] == "Lamp 8"

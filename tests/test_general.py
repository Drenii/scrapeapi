"""Any kind of page: tables, articles, data files, content picked by example, and whole sites."""
from __future__ import annotations

import pytest

from scrapeapi import GenerationError, Site, check, cli, generate, heal, learn
from scrapeapi.check import accept
from scrapeapi.extract import csv_to_json, xml_to_json
from scrapeapi.fetch import Page
from scrapeapi.learn import shapes_of
from test_scrapeapi import BASE, PRODUCTS, FakeFetcher, card, detail

MENU = '<nav><ul><li><a href="/">Home</a></li><li><a href="/about">About</a></li><li><a href="/logout">Log out</a></li></ul></nav>'


class Files(FakeFetcher):
    """FakeFetcher that can also serve other content types: {url: (type, body)}."""

    def __init__(self, pages):
        super().__init__()
        self.pages = pages

    def get(self, url, **kwargs):
        body = self.pages.get(url)
        if isinstance(body, tuple):
            self.requests.append(url)
            return Page(url=url, html=body[1], content_type=body[0], raw=body[1].encode())
        return super().get(url, **kwargs)


def one(url, body, **kwargs):
    f = Files({url: body})
    spec = generate(url, fetcher=f, browser="never", **kwargs)
    return spec, Site(spec, fetcher=f)


# -- tables --------------------------------------------------------------------
def table(rows, head="<tr><th rowspan=2>Country</th><th colspan=2>Population</th><th>Price</th></tr>"
                     "<tr><th>2022</th><th>2023[1]</th><th></th></tr>"):
    return f'<table class="data">{head}{rows}</table>'


ROWS = "".join(f'<tr><th scope="row"><a href="/c/{n}">{n}</a></th><td>{1000 + i}</td><td>{2000 + i}</td><td>€{i},50</td></tr>'
               for i, n in enumerate(["Albania", "Belgium", "Chile", "Denmark"], 1))
REFS = "<ol>" + "".join(f'<li id="r{i}"><a href="/ref/{i}">Note {i}</a></li>' for i in range(9)) + "</ol>"


def test_table_columns_are_named_after_their_headers():
    spec, site = one("https://t.example/pop", f"<html><body>{MENU}<main>{table(ROWS)}{REFS}</main></body></html>")
    name = next(iter(spec.endpoints))
    rows = site.call(name)
    assert len(rows) == 4
    assert rows[0] == {"country": "Albania", "url": "https://t.example/c/Albania", "population_2022": "1001",
                       "population_2023": "2001", "price": {"amount": 1.5, "currency": "€"}}


def test_table_with_a_header_of_plain_cells():
    body = table("".join(f"<tr><td>n{i}</td><td>{i}</td></tr>" for i in range(5)), "<tr><td>Name</td><td>Size</td></tr>")
    spec, site = one("https://t.example/x", f"<html><body>{body}</body></html>")
    rows = site.call(next(iter(spec.endpoints)))
    assert rows[0] == {"name": "n0", "size": "0"} and len(rows) == 5


# -- articles --------------------------------------------------------------------
def test_an_article_is_read_as_text_not_as_its_reference_list():
    text = "".join(f"<p>{'Paragraph number %d has quite a lot to say. ' % i * 8}</p>" for i in range(8))
    spec, site = one("https://a.example/story", f"""<html><head><meta name="author" content="Ann Lee"></head>
        <body class="has-sticky-header">{MENU}<article><h1>The story</h1><time datetime="2026-01-02">Jan 2</time>{text}</article>
        {REFS}</body></html>""")
    a = site.article()
    assert a["title"] == "The story" and a["author"] == "Ann Lee" and a["date"] == "2026-01-02"
    assert len(a["content"]) == 8


# -- data files --------------------------------------------------------------------
@pytest.mark.parametrize("url,ctype,body,kind", [
    ("https://f.example/a.csv", "text/plain", "name;size\nA;1\nB;\n", "csv"),
    ("https://f.example/a", "text/csv", "\ufeffname,size\n\"A\",1\nB,\n", "csv"),
    ("https://f.example/a.jsonl", "text/plain", '{"name": "A", "size": "1"}\n{"name": "B", "size": null}\n', "jsonl"),
])
def test_data_files(url, ctype, body, kind):
    spec, site = one(url, (ctype, body))
    assert spec.kind == kind
    assert site.rows() == [{"name": "A", "size": "1"}, {"name": "B", "size": None}]


def test_xml_file_and_feed_opened_directly():
    cds = "".join(f"<cd id='{i}'><title>T{i}</title><price>{i}.5</price></cd>" for i in range(3))
    spec, site = one("https://f.example/cds.xml", ("text/xml", f"<?xml version='1.0'?><catalog>{cds}</catalog>"))
    assert spec.kind == "xml" and site.cd()[1] == {"id": "1", "title": "T1", "price": "1.5"}
    feed = "<rss><channel><title>N</title><item><title>One</title><link>https://f.example/1</link></item></channel></rss>"
    spec, site = one("https://f.example/feed.xml", ("application/rss+xml", feed))
    assert site.feed()[0]["title"] == "One"


def test_file_parsers_on_odd_input():
    assert csv_to_json("") == [] and csv_to_json("a,a,\n1,2,3") == [{"a": "1", "a_2": "2", "column_3": "3"}]
    bomb = '<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]><x><y>&a;</y></x>'
    assert "root" not in str(xml_to_json(bomb))


# -- content by example ----------------------------------------------------------
def test_want_uses_the_given_names_and_only_those():
    spec = generate(f"{BASE}/shop", fetcher=FakeFetcher(), browser="never",
                    want={"product": "Blue Denim Jacket", "cost": "89.00", "stars": None})
    row = Site(spec, fetcher=FakeFetcher()).products(page=2)[0]
    assert set(row) == {"product", "cost", "stars", "url"}  # url leads to the item's own page
    assert row["product"] == "Black Leather Belt" and row["cost"]["amount"] == 25.0 and row["stars"] == 4
    assert spec.crawl  # the item pages still work


def test_want_finds_the_list_the_example_is_in():
    side = "".join(f'<li class="tip"><a href="/t/{i}">Tip {i}</a> <i class="by">Writer {i}</i></li>' for i in range(4))
    f = FakeFetcher()
    f.pages = {u: p.replace("</main>", f"<ul>{side}</ul></main>") for u, p in f.pages.items()}
    spec = generate(f"{BASE}/shop", fetcher=f, browser="never", want={"tip": "Tip 2", "writer": "Writer 2"})
    row = Site(spec, fetcher=f).call(next(iter(spec.endpoints)))[0]
    assert row["tip"] == "Tip 0" and row["writer"] == "Writer 0"


def test_want_in_json_and_on_a_single_page():
    url = "https://api.example/things"
    f = Files({url: [{"id": i, "meta": {"label": f"Thing {i}"}, "v": i} for i in range(5)]})
    spec = generate(url, fetcher=f, browser="never", want={"thing": "Thing 3"})
    assert Site(spec, fetcher=f).call(next(iter(spec.endpoints)))[0] == {"thing": "Thing 0"}
    spec = generate(f"{BASE}/p/2", fetcher=FakeFetcher(), browser="never", want={"what": "Blue Denim Jacket", "cost": "89,00"})
    got = Site(spec, fetcher=FakeFetcher()).page()
    assert got["what"] == "Blue Denim Jacket" and "89,00" in str(got["cost"]) or got["cost"]["amount"] == 89.0


def test_want_says_what_it_could_not_find():
    spec = generate(f"{BASE}/shop", fetcher=FakeFetcher(), browser="never",
                    want={"title": "Grey Hoodie Nope", "price": "49,99", "colour": None})
    assert "Not found: title, colour" in spec.note
    with pytest.raises(GenerationError, match="None of the examples"):
        generate(f"{BASE}/shop", fetcher=FakeFetcher(), browser="never", want={"title": "Something else"})


# -- pages built by JavaScript ------------------------------------------------------
SHELL = "<html><body><main><p>Loading...</p></main><script src='/app.js'></script></body></html>"


@pytest.mark.parametrize("make", [generate, learn])
@pytest.mark.parametrize("installed,browser,text", [(False, "auto", "Install the browser support"),
                                                    (True, "never", "switched off"), (True, "auto", "was tried")])
def test_empty_javascript_page_says_what_to_do(monkeypatch, make, installed, browser, text):
    from scrapeapi import discover
    monkeypatch.setattr(discover, "browser_available", lambda: installed)
    monkeypatch.setattr(discover, "capture_requests", lambda *a, **k: [])
    with pytest.raises(GenerationError, match=text):
        make("https://js.example/", fetcher=Files({"https://js.example/": SHELL}), browser=browser)


def test_browser_that_does_not_start_is_reported(monkeypatch):
    from scrapeapi import discover

    def broken(*a, **k):
        raise RuntimeError("Executable doesn't exist, run: playwright install")
    monkeypatch.setattr(discover, "browser_available", lambda: True)
    monkeypatch.setattr(discover, "capture_requests", broken)
    for make in (generate, learn):
        with pytest.raises(GenerationError, match="playwright install"):
            make("https://js.example/", fetcher=Files({"https://js.example/": SHELL}))


def test_plain_page_without_data_is_not_blamed_on_javascript():
    with pytest.raises(GenerationError) as e:
        generate("https://t.example/", fetcher=Files({"https://t.example/": "<html><body><p>Hi</p></body></html>"}))
    assert "JavaScript" not in str(e.value)


def test_browser_work_leaves_a_running_event_loop():
    """Notebooks run an event loop, in which Playwright's simple interface refuses to start."""
    import asyncio

    from scrapeapi.fetch import outside_event_loop

    def work():
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return "done"

    async def notebook():
        return outside_event_loop(work)
    assert outside_event_loop(work) == asyncio.run(notebook()) == "done"


# -- a whole site ----------------------------------------------------------------
def shop_site():
    """A shop with categories, product pages, brand pages, a menu with an action link and a sidebar on every page."""
    side = '<aside><ul>' + "".join(f'<li class="s"><a href="/help/h{i}">Help topic {i}</a></li>' for i in range(5)) + "</ul></aside>"
    cats = ["shoes", "jackets", "hats", "belts", "shirts"]
    links = "<ul class='cats'>" + "".join(f'<li><a href="/category/{c}/">{c}</a></li>' for c in cats) + "</ul>"
    pages = {}

    def page(body):
        return f"<html><body>{MENU}{links}{side}<main>{body}</main></body></html>"

    def grid(ids):
        return '<div class="grid">' + "".join(card(i, *PRODUCTS[i - 1]) for i in ids) + "</div>"

    pages[f"{BASE}/"] = page(grid([1, 2, 3, 4, 5, 6]))
    for k, c in enumerate(cats):
        nxt = f'<a class="next" href="/category/{c}/page/2">Next</a>'
        pages[f"{BASE}/category/{c}/"] = page(f"<h1>{c}</h1>" + grid([k % 6 + 1, (k + 1) % 6 + 1, (k + 2) % 6 + 1]) + nxt)
        pages[f"{BASE}/category/{c}/page/2"] = page(f"<h1>{c}</h1>" + grid([(k + 3) % 6 + 1, (k + 4) % 6 + 1, (k + 5) % 6 + 1]))
    for i in range(1, 7):
        pages[f"{BASE}/p/{i}"] = detail(i).replace(
            "</table>", f"</table><span class='maker'>Maker {i}</span><span class='slogan'>Best shop in town</span>"
                        f"<a href='/brand/b{i}'>brand</a>")
        pages[f"{BASE}/brand/b{i}"] = page(f"<h1>Brand {i}</h1><div class='founded'>Founded in 19{i}0</div>")
    return Files(pages)


@pytest.fixture(scope="module")
def learned():
    f = shop_site()
    return learn(f"{BASE}/", fetcher=f, browser="never", max_pages=30), f


def test_learn_designs_an_endpoint_per_kind_of_page(learned):
    report, f = learned
    eps = report.spec.endpoints
    assert {"products", "product", "products_by_category", "brand"} <= set(eps)
    assert eps["products_by_category"].params["category"].examples
    site = Site(report.spec, fetcher=f)
    assert len(site.products_by_category(category="hats")) == 3
    assert len(list(site.iterate("products_by_category", category="hats"))) == 6  # follows its next links
    brand = site.brand(url="/brand/b2")
    assert "Brand 2" in brand.values() and "Founded in 1920" in brand.values()


def test_learn_keeps_what_differs_and_drops_the_template(learned):
    report, f = learned
    p = Site(report.spec, fetcher=f).product(url="/p/3")
    assert p["title"] == "Green Wool Hat" and p["price"]["amount"] == 15.5 and p["maker"] == "Maker 3"
    assert "Best shop in town" not in p.values()


def test_learn_only_reads(learned):
    _, f = learned
    assert not any("logout" in u for u in f.requests)
    assert len(set(f.requests)) < 40


def test_learned_api_can_be_checked_and_healed(learned):
    report, f = learned
    spec = report.spec.model_copy(deep=True)
    first = check(spec, fetcher=f)
    assert first.ok, first.to_dict()
    spec.baseline = accept(spec, first)
    g = Files({u: p.replace("product-card", "tile").replace("price-box", "cost") for u, p in f.pages.items()})
    r = heal(spec, fetcher=g, browser="never")
    assert r.status == "repaired", r.remaining
    assert Site(r.spec, fetcher=g).products_by_category(category="hats")[0]["price"]


def test_learn_respects_the_page_limit():
    f = shop_site()
    assert learn(f"{BASE}/", fetcher=f, browser="never", max_pages=4).pages_read <= 4


def test_shapes():
    urls = [f"https://x.example/{p}" for p in ["about", "jobs", "blog/a-b-c", "blog/d-e-f", "blog/g-h-i",
                                               "tag/red", "tag/blue", "tag/green", "tag/pink"]]
    assert {s.label for s in shapes_of(urls)} == {"/about", "/jobs", "/blog/*", "/tag/*"}


def test_cli_learn_and_want(tmp_path, monkeypatch, capsys):
    f = shop_site()
    monkeypatch.setattr(cli, "Fetcher", lambda settings: f)
    out = tmp_path / "s.yaml"
    assert cli.main(["learn", f"{BASE}/", "-o", str(out), "--browser", "never"]) == 0
    assert "/products_by_category" in capsys.readouterr().out and out.exists()
    assert cli.main(["generate", f"{BASE}/", "-o", str(out), "--want", "name=Grey Hoodie", "--want", "price"]) == 0
    assert "Grey Hoodie" not in out.read_text(encoding="utf-8").split("baseline:")[0]
    assert cli.main(["generate", f"{BASE}/", "--want", "=x"]) == 2


def test_studio_options(tmp_path):
    from fastapi.testclient import TestClient

    from scrapeapi.studio import Studio
    c = TestClient(Studio(tmp_path, fetcher_factory=lambda s: shop_site()).app, base_url="http://localhost")
    r = c.post("/api/generate", json={"url": f"{BASE}/", "whole_site": True, "browser": "never"}).json()
    assert "products_by_category" in r["endpoints"]
    r = c.post("/api/generate", json={"url": f"{BASE}/", "want": {"thing": "Grey Hoodie"}, "browser": "never"}).json()
    assert set(next(iter(r["endpoints"].values()))["fields"]) == {"thing", "url"}

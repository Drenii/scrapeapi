"""The public demo: visitors are strangers, and so are the websites they enter."""
import gzip
import http.server
import socket
import threading
import time

import httpcore
import pytest
from fastapi.testclient import TestClient

from scrapeapi import demo
from scrapeapi.fetch import Fetcher
from scrapeapi.spec import Settings
from test_scrapeapi import BASE, FakeFetcher


# -- which addresses it connects to -------------------------------------------------
def resolves_to(monkeypatch, *ips):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", (ip, 0)) for ip in ips])


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "172.16.3.1", "192.168.1.1", "169.254.169.254",
                                "100.64.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1", "255.255.255.255"])
def test_private_addresses_are_refused(monkeypatch, ip):
    resolves_to(monkeypatch, ip)
    with pytest.raises(demo.NotPublic):
        demo.public_ip("innocent.example")
    resolves_to(monkeypatch, "93.184.215.14", ip)  # one good address does not excuse a bad one
    with pytest.raises(demo.NotPublic):
        demo.public_ip("innocent.example")


def test_public_addresses_are_accepted(monkeypatch):
    resolves_to(monkeypatch, "93.184.215.14")
    assert demo.public_ip("example.com") == "93.184.215.14"


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "http://2130706433/", "http://0x7f.1/",
                                 "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::7f00:1]/",
                                 "http://169.254.169.254/latest/meta-data/", "http://93.184.215.14:22/",
                                 "http://93.184.215.14:8000/"])
def test_the_fetcher_refuses_them_in_every_notation(url):
    f = demo.DemoFetcher(demo.Shared(), demo.Budget())
    with pytest.raises((demo.NotPublic, demo.httpx.HTTPError)):
        f.get(url)


class Web:
    """A real web server on this computer that stands in for the public site 'site.example'."""

    def __init__(self, monkeypatch, answer):
        web = self
        self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                web.seen.append((self.headers["Host"], self.path))
                if self.path == "/robots.txt":
                    self.send_error(404)
                    return
                answer(self)

            def log_message(self, *args):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        lookup, connect = socket.getaddrinfo, httpcore.SyncBackend.connect_tcp

        def fake_lookup(host, *a, **k):
            return [(2, 1, 6, "", ("93.184.215.14", 0))] if host == "site.example" else lookup(host, *a, **k)

        def fake_connect(backend, host, port, *a, **k):
            assert host == "93.184.215.14", f"connected to {host}"
            return connect(backend, "127.0.0.1", self.server.server_port, *a, **k)
        monkeypatch.setattr(socket, "getaddrinfo", fake_lookup)
        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect)
        self.fetcher = demo.DemoFetcher(demo.Shared(), demo.Budget())


def reply(handler, body=b"hello", status=200, **headers):
    handler.send_response(status)
    for k, v in {"Content-Length": str(len(body)), **headers}.items():
        handler.send_header(k.replace("_", "-"), v)
    handler.end_headers()
    handler.wfile.write(body)


def test_a_public_site_is_read(monkeypatch):
    web = Web(monkeypatch, lambda h: reply(h, gzip.compress(b"hello"), Content_Encoding="gzip"))
    assert web.fetcher.get("http://site.example/").html == "hello"
    assert web.seen[-1] == ("site.example", "/")


@pytest.mark.parametrize("target", ["http://127.0.0.1/admin", "http://localhost/admin", "http://169.254.169.254/",
                                    "http://site.example:8000/"])
def test_redirects_to_private_addresses_are_refused(monkeypatch, target):
    web = Web(monkeypatch, lambda h: reply(h, status=302, Location=target))
    with pytest.raises(demo.NotPublic):
        web.fetcher.get("http://site.example/")


def test_large_and_packed_answers_are_refused(monkeypatch):
    monkeypatch.setattr(demo, "MAX_BODY", 50_000)
    bodies = {
        "/big": (b"x" * demo.MAX_BODY * 5, {}),
        "/bomb": (gzip.compress(b"x" * 50_000_000), {"Content_Encoding": "gzip"}),
        "/twice": (b"x", {"Content_Encoding": "gzip, gzip"}),
        "/sitemap.xml.gz": (gzip.compress(b"<urlset/>"), {}),
    }
    web = Web(monkeypatch, lambda h: reply(h, bodies[h.path][0], **bodies[h.path][1]))
    for path in bodies:
        with pytest.raises(demo.LimitReached):
            web.fetcher.get("http://site.example" + path)


def test_a_slow_site_cannot_hold_a_job(monkeypatch):
    def drip(h):
        h.send_response(200)
        h.end_headers()
        try:
            for _ in range(100):
                h.wfile.write(b"x")
                h.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass
    web = Web(monkeypatch, drip)
    web.fetcher.budget.deadline = time.monotonic() + 1
    t0 = time.monotonic()
    with pytest.raises(demo.LimitReached):
        web.fetcher.get("http://site.example/")
    assert time.monotonic() - t0 < 4


def test_requests_are_counted(monkeypatch):
    web = Web(monkeypatch, reply)
    web.fetcher.settings.delay = 0
    web.fetcher.budget.requests = 2
    web.fetcher.get("http://site.example/1")
    web.fetcher.get("http://site.example/1")  # from the cache: free
    web.fetcher.get("http://site.example/2")
    with pytest.raises(demo.LimitReached):
        web.fetcher.get("http://site.example/3")


def test_a_small_sitemap_that_unpacks_to_gigabytes():
    from scrapeapi.extract import _xml_root
    packed = gzip.compress(b"<urlset>" + b" " * 60_000_000 + b"</urlset>")
    assert _xml_root(packed) is not None


# -- visitors ----------------------------------------------------------------------------
class OfflineFetcher(FakeFetcher):
    def __init__(self, shared, budget):
        super().__init__()


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(demo, "DemoFetcher", OfflineFetcher)
    return demo.Demo()


def visitor(app):
    return TestClient(app, base_url="http://demo.example")


def make(c, **more):
    return c.post("/api/generate", json={"url": f"{BASE}/shop", **more})


def test_generate_call_export_and_delete(app):
    c = visitor(app)
    assert c.get("/api/sites").json() == [] and not app.visitors  # looking around costs nothing
    r = make(c)
    assert r.status_code == 200, r.text
    base, name = r.headers["x-demo-base"], r.json()["name"]
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert [s["name"] for s in c.get("/api/sites").json()] == [name]
    assert c.get(f"/api/sites/{name}/spec.yaml").status_code == 200
    exp = c.get(f"/api/sites/{name}/export", params={"endpoint": "products", "max_pages": 500, "details": "true"})
    assert exp.headers["x-item-count"] == "6"

    # the API itself works from anywhere, without the cookie
    other = visitor(app)
    assert other.get(f"{base}/sites/{name}/products").json()["count"] > 0
    assert f'{base}/sites/{name}/openapi.json' in other.get(f"{base}/sites/{name}/docs").text
    assert other.get(f"{base}/sites/{name}/openapi.json").status_code == 200
    # but opens nothing else
    assert other.get(f"{base}/api/sites").status_code == 404
    assert other.delete(f"{base}/sites/{name}/products").status_code == 404

    assert c.delete(f"/api/sites/{name}").status_code == 200
    assert c.get("/api/sites").json() == []


def test_visitors_do_not_see_each_other(app):
    a, b = visitor(app), visitor(app)
    name = make(a).json()["name"]
    assert b.get("/api/sites").json() == []
    assert b.get(f"/api/sites/{name}").status_code == 404
    assert b.delete(f"/api/sites/{name}").status_code == 404
    make(b)
    assert b.delete(f"/api/sites/{name}").status_code == 200
    assert len(a.get("/api/sites").json()) == 1
    b.cookies.set("visitor", "made-up")
    assert b.get("/api/sites").json() == []


def test_what_the_demo_does_not_offer(app):
    c = visitor(app)
    name = make(c).json()["name"]
    assert c.put(f"/api/sites/{name}/spec", content="name: x").status_code == 404
    for path in ("/api/docs", "/api/openapi.json", "/docs", f"/sites/{name}/products", "/t/x/../api/sites",
                 "/api/sites/../../etc/passwd", "//api/sites"):
        assert c.get(path).status_code == 404, path
    assert make(c, url="x" * 2000).status_code == 400
    assert c.post("/api/generate", content=b"x" * 10000).status_code == 400
    assert c.post("/api/generate", json={"url": BASE}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.delete(f"/api/sites/{name}", headers={"Origin": "null"}).status_code == 403


def test_the_browser_stays_off(app, monkeypatch):
    seen = []
    real = demo.Studio._build
    monkeypatch.setattr(demo.Studio, "_build", lambda self, req, *a: seen.append(req) or real(self, req, *a))
    make(visitor(app), browser="always", render_js=True)
    assert seen[0].browser == "never" and seen[0].render_js is False


def test_rate_limits(app, monkeypatch):
    monkeypatch.setattr(demo, "JOBS_PER_VISITOR", 2)
    c = visitor(app)
    base = make(c).headers["x-demo-base"]
    name = c.get("/api/sites").json()[0]["name"]
    assert c.get(f"{base}/sites/{name}/products").status_code == 200
    assert make(c).status_code == 429
    assert make(visitor(app)).status_code == 429  # new cookie, same address
    assert c.get(f"{base}/sites/{name}/docs").status_code == 200  # reading costs nothing
    now = time.monotonic()
    monkeypatch.setattr(demo.time, "monotonic", lambda: now + demo.KEEP_SECONDS + 1)
    assert make(c).status_code == 200


def test_busy(app):
    c = visitor(app)
    make(c)
    v = next(iter(app.visitors.values()))
    v.busy = True
    assert make(c).status_code == 429
    v.busy = False
    app.jobs = demo.MAX_JOBS
    assert make(c).status_code == 503


def test_apis_are_forgotten(app, monkeypatch):
    c = visitor(app)
    for i in range(demo.MAX_APIS + 2):
        make(c, name=f"shop{i}")
    assert [s["name"] for s in c.get("/api/sites").json()] == [f"shop{i}" for i in range(2, demo.MAX_APIS + 2)]
    now = time.monotonic()
    monkeypatch.setattr(demo.time, "monotonic", lambda: now + demo.KEEP_SECONDS + 1)
    assert c.get("/api/sites").json() == [] and not app.visitors


def test_the_number_of_visitors_is_limited(app, monkeypatch):
    monkeypatch.setattr(demo, "MAX_VISITORS", 3)
    for _ in range(6):
        make(visitor(app))
    app._forget_old()
    assert len(app.visitors) == 3


def test_sitemap_pattern_is_plain_text():
    seen = {}
    site = demo.DemoSite.__new__(demo.DemoSite)
    demo.Site._sitemap, real = (lambda self, ep, values: seen.update(values)), demo.Site._sitemap
    try:
        site._sitemap(None, {"match": "(a+)+$"})
    finally:
        demo.Site._sitemap = real
    assert seen["match"] == r"\(a\+\)\+\$"


def test_page(app):
    r = visitor(app).get("/")
    assert '<body class="demo">' in r.text and "const DEMO = {" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert visitor(app).get("/healthz").text == "ok"


def test_the_normal_fetcher_is_unchanged():
    f = Fetcher(Settings())
    assert f._client.max_redirects == 20

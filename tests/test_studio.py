"""The studio web app, against the fake store from test_scrapeapi."""
from fastapi.testclient import TestClient

from scrapeapi.studio import Studio
from test_scrapeapi import BASE, FakeFetcher


def make_client(tmp_path):
    studio = Studio(tmp_path, fetcher_factory=lambda settings: FakeFetcher())
    return studio, TestClient(studio.app, base_url="http://localhost")


def test_page_is_served(tmp_path):
    _, c = make_client(tmp_path)
    r = c.get("/")
    assert r.status_code == 200 and "Turn any website into an API" in r.text


def test_generate_try_export_edit_delete(tmp_path):
    studio, c = make_client(tmp_path)
    r = c.post("/api/generate", json={"url": f"{BASE}/shop"})
    assert r.status_code == 200, r.text
    body = r.json()
    name = body["name"]
    assert set(body["endpoints"]) == {"products", "product"}
    assert body["preview"]["products"][0]["title"] == "Red Running Shoes"
    assert (tmp_path / f"{name}.yaml").exists()

    # the generated API is live under /sites/<name>/
    live = c.get(f"/sites/{name}/products", params={"page": 2}).json()
    assert live["data"][0]["title"] == "Black Leather Belt"
    assert c.get(f"/sites/{name}/docs").status_code == 200

    # fetch all pages
    exp = c.get(f"/api/sites/{name}/export", params={"endpoint": "products", "format": "csv"})
    assert exp.status_code == 200 and exp.headers["x-item-count"] == "6"
    assert "price.amount" in exp.text.splitlines()[0]

    # edit the spec: rename a field
    yaml_text = c.get(f"/api/sites/{name}").json()["yaml"].replace("      title:", "      name:", 1)
    assert c.put(f"/api/sites/{name}/spec", content=yaml_text,
                 headers={"Content-Type": "text/plain"}).status_code == 200
    assert "name" in c.get(f"/sites/{name}/products").json()["data"][0]
    assert c.put(f"/api/sites/{name}/spec", content="not: [valid",
                 headers={"Content-Type": "text/plain"}).status_code == 400

    # specs survive a restart
    again = TestClient(Studio(tmp_path, fetcher_factory=lambda s: FakeFetcher()).app, base_url="http://localhost")
    assert [s["name"] for s in again.get("/api/sites").json()] == [name]

    assert c.delete(f"/api/sites/{name}").status_code == 200
    assert c.get(f"/sites/{name}/products").status_code == 404
    assert not (tmp_path / f"{name}.yaml").exists()


def test_generate_error_is_readable(tmp_path):
    _, c = make_client(tmp_path)
    r = c.post("/api/generate", json={"url": f"{BASE}/missing"})
    assert r.status_code >= 400

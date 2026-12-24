"""Other websites must not be able to use a studio that runs on someone's computer."""
import pytest
from fastapi.testclient import TestClient

from scrapeapi.studio import Studio
from test_scrapeapi import BASE, FakeFetcher


def client(tmp_path, **kwargs):
    return TestClient(Studio(tmp_path, fetcher_factory=lambda s: FakeFetcher(), **kwargs).app,
                      base_url="http://localhost:8000")


@pytest.mark.parametrize("host, status", [
    ("127.0.0.1:8000", 200), ("localhost:8000", 200), ("[::1]:8000", 200), ("192.168.1.5:8000", 200),
    ("evil.example", 403), ("evil.example:8000", 403), ("127.0.0.1.evil.example", 403),
    ("localhost.evil.example", 403), ("x-8000.app.github.dev", 403), ("", 403), ("[bad", 403),
])
def test_only_known_addresses_are_answered(tmp_path, monkeypatch, host, status):
    monkeypatch.delenv("CODESPACE_NAME", raising=False)
    c = client(tmp_path)
    assert c.get("/api/sites", headers={"Host": host}).status_code == status


def test_the_address_it_was_started_on_is_known(tmp_path):
    c = client(tmp_path, host="My-PC")
    assert c.get("/api/sites", headers={"Host": "my-pc:8000"}).status_code == 200


def test_only_this_codespace_is_known(tmp_path, monkeypatch):
    monkeypatch.setenv("CODESPACE_NAME", "blue-owl-123")
    monkeypatch.setenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
    c = client(tmp_path)

    def status(host):
        return c.get("/api/sites", headers={"Host": host}).status_code
    assert status("blue-owl-123-8000.app.github.dev") == 200
    assert status("red-fox-456-8000.app.github.dev") == 403
    assert status("blue-owl-123-8000.app.github.dev.evil.example") == 403
    # GitHub may pass the request on as localhost, with the public address as the origin
    r = c.post("/api/generate", json={"url": f"{BASE}/shop"},
               headers={"Origin": "https://blue-owl-123-8000.app.github.dev"})
    assert r.status_code == 200


@pytest.mark.parametrize("origin, status", [
    ("http://localhost:8000", 200), (None, 200), ("https://evil.example", 403), ("null", 403),
    ("http://localhost.evil.example", 403),
])
def test_other_websites_cannot_change_anything(tmp_path, origin, status):
    c = client(tmp_path)
    headers = {"Origin": origin} if origin else {}
    name = c.post("/api/generate", json={"url": f"{BASE}/shop"}).json()["name"]
    assert c.delete(f"/api/sites/{name}", headers=headers).status_code == status
    assert (tmp_path / f"{name}.yaml").exists() == (status == 403)

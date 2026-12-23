"""The fetcher slows down when a site asks it to, and explains when it gives up."""
import httpx
import pytest

from scrapeapi import BlockedBySite, Fetcher, RateLimited, Settings


def fetcher_with(handler, **settings) -> Fetcher:
    f = Fetcher(Settings(delay=0, respect_robots=False, cache_ttl=0, **settings))
    f._client = httpx.Client(transport=httpx.MockTransport(handler))
    return f


def test_backs_off_on_429_then_succeeds():
    calls = []

    def handler(request):
        calls.append(request.url)
        if len(calls) <= 2:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, text="<html>ok</html>", headers={"content-type": "text/html"})

    f = fetcher_with(handler, retries=3)
    assert f.get("https://shop.example/a").html == "<html>ok</html>"
    assert len(calls) == 3
    assert f._gates["shop.example"].min_gap >= 1.0  # later requests to this site stay slower


def test_gives_a_clear_error_when_the_site_keeps_refusing():
    f = fetcher_with(lambda r: httpx.Response(429, headers={"Retry-After": "0"}), retries=1)
    with pytest.raises(RateLimited, match="Too Many Requests"):
        f.get("https://shop.example/a")


def test_recognises_cloudflare():
    f = fetcher_with(lambda r: httpx.Response(403, headers={"cf-mitigated": "challenge", "server": "cloudflare"}))
    with pytest.raises(BlockedBySite, match="Cloudflare"):
        f.get("https://shop.example/a")

"""Keeps other websites from using a studio that runs on someone's own computer.

A page on the internet can point its own domain at 127.0.0.1 and then talk to the studio as if it
were part of it. So the studio only answers to addresses it knows, and only takes changes from its
own page.
"""
from __future__ import annotations

import ipaddress
import os
import re
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

READ_ONLY = {"GET", "HEAD", "OPTIONS"}


def _hostname(netloc: str) -> str:
    try:
        return (urlsplit("//" + netloc).hostname or "").rstrip(".")
    except ValueError:
        return ""


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _is_own_codespace(host: str) -> bool:
    """The address GitHub Codespaces gives to a port of this codespace, and of no other."""
    name = os.environ.get("CODESPACE_NAME")
    domain = os.environ.get("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN")
    if not name or not domain:
        return False
    return re.fullmatch(rf"{re.escape(name)}-\d+\.{re.escape(domain)}", host, re.I) is not None


class LocalOnly:
    """ASGI middleware. `host` is the address the studio was started on."""

    def __init__(self, app, host: str = "127.0.0.1"):
        self.app = app
        self.known = {"localhost", "127.0.0.1", "::1", host.lower()}

    def _knows(self, host: str) -> bool:
        return host in self.known or _is_own_codespace(host)

    def _problem(self, method: str, headers: Headers) -> str | None:
        host = _hostname(headers.get("host", ""))
        # The trick needs a domain name, so a plain IP address is always safe here.
        if not (self._knows(host) or _is_ip(host)):
            return "The studio does not answer to this address. Open it at http://127.0.0.1 with its port."
        origin = headers.get("origin")
        if method not in READ_ONLY and origin is not None:
            sender = _hostname(origin.partition("://")[2])
            if not sender or not (self._knows(sender) or sender == host):
                return "Another website may not change anything in the studio."
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            problem = self._problem(scope["method"], Headers(scope=scope))
            if problem:
                await JSONResponse({"detail": problem}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)

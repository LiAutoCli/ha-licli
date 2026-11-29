"""Loopback CAPTCHA proxy for the local SMS login flow.

The CLI serves the CAPTCHA page on a loopback-only listener, which a phone or
laptop on the LAN cannot reach. Instead of exposing that listener, the page is
proxied through Home Assistant's own HTTP server under an unguessable,
short-lived path that pins the loopback port registered by the login flow.
"""

from __future__ import annotations

import logging
import secrets
import time
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CAPTCHA_TTL = 600  # seconds
_CAPTCHA_PATH = "/login/captcha/"
_PROXY_PATH = "/api/licli/captcha/"

# proxy_id -> (cli token, loopback port, expiry)
_sessions: dict[str, tuple[str, int, float]] = {}


def async_ensure_view(hass: HomeAssistant) -> None:
    """Register the proxy view once, including before the first entry exists."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("_captcha_view"):
        return
    hass.http.register_view(LicliCaptchaView())
    domain_data["_captcha_view"] = True


def register_captcha(local_url: str) -> str | None:
    """Register a loopback CAPTCHA URL and return its proxy id."""
    parsed = urlparse(local_url)
    token = parsed.path.rstrip("/").rsplit("/", 1)[-1]
    port = parsed.port
    if (
        parsed.hostname not in ("127.0.0.1", "localhost", "::1")
        or not port
        or not token
    ):
        return None
    proxy_id = secrets.token_urlsafe(24)
    _sessions[proxy_id] = (token, port, time.monotonic() + CAPTCHA_TTL)
    return proxy_id


def _resolve(proxy_id: str) -> tuple[str, int] | None:
    """Return the loopback target for a live proxy id, pruning expired ones."""
    now = time.monotonic()
    for key, (_, _, expires) in list(_sessions.items()):
        if expires <= now:
            _sessions.pop(key, None)
    entry = _sessions.get(proxy_id)
    if entry is None:
        return None
    token, port, _ = entry
    return token, port


class LicliCaptchaView(HomeAssistantView):
    """Proxy the CLI CAPTCHA page and its proof submission."""

    url = _PROXY_PATH + "{proxy_id}"
    name = "api:licli:captcha"
    requires_auth = False

    async def get(self, request: web.Request, proxy_id: str) -> web.StreamResponse:
        """Serve the CAPTCHA page with its submit URL rewritten."""
        target = _resolve(proxy_id)
        if target is None:
            return web.Response(status=404, text="captcha session expired")
        token, port = target
        url = f"http://127.0.0.1:{port}{_CAPTCHA_PATH}{token}"
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            ) as session:
                async with session.get(url) as resp:
                    body = await resp.text()
                    headers = {}
                    if csp := resp.headers.get("Content-Security-Policy"):
                        headers["Content-Security-Policy"] = csp
                    body = body.replace(
                        f"{_CAPTCHA_PATH}{token}", f"{_PROXY_PATH}{proxy_id}"
                    )
                    return web.Response(
                        text=body, content_type="text/html", headers=headers
                    )
        except aiohttp.ClientError as err:
            _LOGGER.warning("CAPTCHA listener unavailable: %s", err)
            return web.Response(status=502, text="captcha listener unavailable")

    async def post(self, request: web.Request, proxy_id: str) -> web.StreamResponse:
        """Forward the CAPTCHA proof to the loopback listener."""
        target = _resolve(proxy_id)
        if target is None:
            return web.Response(status=404, text="captcha session expired")
        token, port = target
        url = f"http://127.0.0.1:{port}{_CAPTCHA_PATH}{token}"
        body = await request.read()
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            ) as session:
                async with session.post(
                    url,
                    data=body,
                    headers={"Content-Type": "application/json"},
                ) as resp:
                    data = await resp.read()
                    return web.Response(
                        body=data,
                        status=resp.status,
                        content_type=resp.content_type or "application/json",
                    )
        except aiohttp.ClientError as err:
            _LOGGER.warning("CAPTCHA listener unavailable: %s", err)
            return web.Response(status=502, text="captcha listener unavailable")

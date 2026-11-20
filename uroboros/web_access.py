"""Single-use entry links and short-lived browser sessions for local panels."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import secrets
import time
from base64 import b64encode
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from . import service_state

LINK_LIFETIME = 600
ENTRY_SCRIPT = (
    "const key = location.hash.slice(1);"
    "if (key) { history.replaceState(null, '', '/');"
    "const form = document.querySelector('form');"
    "form.elements.key.value = key; form.submit(); }"
)
_SCRIPT_HASH = b64encode(hashlib.sha256(ENTRY_SCRIPT.encode()).digest()).decode("ascii")
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
}
ENTRY_HEADERS = {
    **HEADERS,
    "Content-Security-Policy": f"default-src 'none'; script-src 'sha256-{_SCRIPT_HASH}'; form-action 'self'",
}


def present(given: object, expected: str | None) -> bool:
    return bool(expected and isinstance(given, str) and given.isascii() and hmac.compare_digest(given, expected))


def panel_url(host: str, port: int, proxy_var: str, *, docker: bool = False) -> tuple[str, str | None]:
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host.lower() == "localhost"
    if not local and not (docker and os.environ.get("UROBOROS_DOCKER") and host in ("0.0.0.0", "::")):
        raise ValueError("Веб-панель привязывается к loopback. Для доступа используйте SSH-туннель или TLS-прокси.")
    configured = os.environ.get(proxy_var)
    if configured:
        origin = urlsplit(configured)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
        ):
            raise ValueError(f"{proxy_var}: укажите HTTPS origin целиком, без пути")
        url = f"https://{origin.netloc}"
        return url, url
    address = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    host_text = f"[{address}]" if ":" in address else address
    return f"http://{host_text}:{port}", None


class PanelAccess:
    def __init__(self, key: str, *, name: str, session_age: int, origin: str | None):
        self._key: str | None = key
        self._issued = time.monotonic()
        self._session: str | None = None
        self._expires = 0.0
        self._cookie = f"uroboros_{name}"
        self._name = name
        self._origin = origin
        self._session_age = session_age
        self._link: Path | None = None
        self._url: str | None = None
        self.csrf = secrets.token_urlsafe(24)

    def origin_ok(self, request: web.Request) -> bool:
        expected = self._origin or f"{request.scheme}://{request.host}"
        return request.headers.get("Origin") == expected

    def authenticated(self, request: web.Request) -> bool:
        return time.monotonic() < self._expires and present(request.cookies.get(self._cookie), self._session)

    def publish(self, data_dir: Path, url: str) -> Path:
        path = service_state.directory(data_dir) / f"{self._name}-url.txt"
        service_state.atomic_write(path, f"{url}/#{self._key}\n".encode("ascii"))
        self._link = path
        self._url = url
        return path

    def _remove_link(self) -> None:
        if self._link is not None:
            self._link.unlink(missing_ok=True)

    def renew_link(self) -> None:
        now = time.monotonic()
        if self._link is None or self._url is None or now < self._expires:
            return
        if self._key is not None and now - self._issued < LINK_LIFETIME:
            return
        key = secrets.token_urlsafe(24)
        service_state.atomic_write(self._link, f"{self._url}/#{key}\n".encode("ascii"))
        self._key, self._issued = key, now

    def end(self, response: web.Response | None = None) -> None:
        self._key = self._session = None
        self._remove_link()
        self._link = self._url = None
        if response is not None:
            response.del_cookie(self._cookie, path="/")

    @staticmethod
    def denied() -> web.Response:
        return web.Response(
            status=403,
            headers=ENTRY_HEADERS,
            content_type="text/html",
            text=(
                '<!doctype html><html lang="ru"><meta charset="utf-8"><title>Uroboros</title>'
                '<h1>Нет доступа</h1><form method="post" action="/session">'
                '<label>Одноразовый ключ <input name="key" type="password" autocomplete="off" required></label>'
                f"<button>Войти</button></form><script>{ENTRY_SCRIPT}</script></html>"
            ),
        )

    async def exchange(self, request: web.Request) -> web.Response:
        if not self.origin_ok(request) or time.monotonic() - self._issued >= LINK_LIFETIME:
            return self.denied()
        form = await request.post()
        if not present(form.get("key"), self._key):
            return self.denied()
        self._key = None
        self._remove_link()
        self._session = secrets.token_urlsafe(32)
        self._expires = time.monotonic() + self._session_age
        response = web.Response(status=303, headers={**HEADERS, "Location": "/"})
        response.set_cookie(
            self._cookie,
            self._session,
            path="/",
            max_age=self._session_age,
            httponly=True,
            samesite="Strict",
            secure=request.secure or self._origin is not None,
        )
        return response

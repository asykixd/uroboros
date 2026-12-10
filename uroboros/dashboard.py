"""Read-only web dashboard after login: modules, inline bot state, recent logs.

Off by default (``--dashboard`` or ``UROBOROS_DASHBOARD=1``), listens on ``127.0.0.1`` unless told otherwise, and
the private entry link opens a browser session. It only reads loader state and the
log file: nothing here touches the session, ``config.json`` or the database, and every value is HTML-escaped.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import secrets
import time
from typing import TYPE_CHECKING

from aiohttp import web as aioweb

from . import __version__, logs, utils, web_access
from .web import LOGO, STYLE

if TYPE_CHECKING:
    from .loader import Loader

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8081
LOG_LINES = 200
LOG_REFRESH = 2
SESSION_LIFETIME = 3600
HEADERS = {
    **web_access.HEADERS,
    # No scripts at all; the page is static HTML with inline styles.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'",
}
EXTRA_STYLE = """
main { max-width: 900px; }
body { align-items: flex-start; }
h2 { font-size: 16px; margin: 22px 0 8px; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
td.wrap { word-break: break-all; }
pre { background: var(--field); border: 1px solid var(--border); border-radius: 12px; padding: 12px; font-size: 12px;
      overflow-x: auto; max-height: 480px; white-space: pre-wrap; word-break: break-word; }
.bad { color: var(--error); }
.tag { font-size: 12px; color: var(--muted); }
"""


def _e(value: object) -> str:
    return html.escape(logs.redact(str(value)), quote=True)


def _modules(loader: Loader) -> str:
    trusted = loader.guard.trusted()
    limiter = loader.ratelimit
    rows = []
    modules = sorted(loader.modules.values(), key=lambda m: (not m.is_builtin, m.name.lower()))
    for module in modules:
        commands = ", ".join(cmd.name for cmd in loader.module_commands(module)) or "—"
        notes = []
        if module.is_builtin:
            notes.append("встроенный")
        elif module._stem in trusted:
            notes.append('<span class="bad">без защиты</span>')
        if limiter.frozen_for(module.name):
            notes.append('<span class="bad">заморожен</span>')
        origin = "" if module.is_builtin else _e(module._origin)
        rows.append(
            f"<tr><td><b>{_e(module.name)}</b><br><span class='tag'>{', '.join(notes)}</span></td>"
            f"<td>{_e(commands)}</td><td class='wrap'>{origin}</td></tr>"
        )
    table = (
        "<table><tr><th>Модуль</th><th>Команды</th><th>Источник</th></tr>" + "".join(rows) + "</table>"
        if rows
        else "<p>Модули не загружены.</p>"
    )
    problems = [
        f"<tr><td><b>{_e(stem)}</b></td><td class='bad'>{_e(reason)}</td></tr>"
        for stem, reason in sorted(loader.failures.items())
    ]
    problems += [
        f"<tr><td><b>{_e(stem)}</b></td><td>файл изменён не через Uroboros</td></tr>"
        for stem in sorted(loader.tampered)
        if stem not in loader.failures
    ]
    if problems:
        table += "<h2>⚠️ Проблемы</h2><table>" + "".join(problems) + "</table>"
    return table


def _inline(loader: Loader) -> str:
    manager = loader.inline
    if manager is None:
        return "<p>Inline-бот не подключён.</p>"
    if manager.ready:
        return f"<p>✅ Работает: @{_e(manager.bot_username)}</p>"
    return f"<p class='bad'>❌ Не запущен: {_e(manager.error or 'причина в логах')}</p>"


async def _logs() -> str:
    lines = await asyncio.to_thread(logs.tail, LOG_LINES)
    if lines is None:
        return "<p>Логи в файл не пишутся.</p>"
    return f"<pre>{_e(chr(10).join(lines))}</pre>"


async def render(loader: Loader, *, log_html: str | None = None) -> str:
    if log_html is None:
        log_html = await _logs()
    uptime = utils.format_duration(time.time() - utils.START_TIME)
    content = (
        f"<h1>Состояние</h1><p>Uroboros {_e(__version__)} · аптайм {_e(uptime)} · модулей {len(loader.modules)}, "
        f"команд {len(loader.commands)}</p>"
        f"<h2>🤖 Inline-бот</h2>{_inline(loader)}"
        f"<h2>📦 Модули</h2>{_modules(loader)}"
        f"<h2>📝 Последние записи лога</h2>{log_html}"
    )
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Uroboros — состояние</title>"
        f"<style>{STYLE}{EXTRA_STYLE}</style></head><body><main>"
        f'<header class="brand">{LOGO}<div><b>Uroboros</b><span>панель состояния, только чтение</span></div></header>'
        f"{content}<footer>🔒 Только чтение · обновите страницу, чтобы увидеть новые данные</footer>"
        "</main></body></html>"
    )


def make_app(loader: Loader, token: str, *, access: web_access.PanelAccess | None = None) -> aioweb.Application:
    session = access or web_access.PanelAccess(token, name="dashboard", session_age=SESSION_LIFETIME, origin=None)
    log_read: asyncio.Task[str] | None = None
    log_refresh_at = 0.0

    async def show(request: aioweb.Request) -> aioweb.Response:
        nonlocal log_read, log_refresh_at
        if not session.authenticated(request):
            return session.denied()
        now = time.monotonic()
        if log_read is None or (log_read.done() and now >= log_refresh_at):
            log_read = asyncio.create_task(_logs())
            log_refresh_at = now + LOG_REFRESH
        log_html = await asyncio.shield(log_read)
        if not session.authenticated(request):
            return session.denied()
        return aioweb.Response(text=await render(loader, log_html=log_html), content_type="text/html", headers=HEADERS)

    async def renew() -> None:
        while True:
            await asyncio.sleep(60)
            try:
                session.renew_link()
            except OSError as error:
                log.warning("Не удалось обновить файл ссылки на панель: %s", error)

    async def lifecycle(_app: aioweb.Application):
        task = asyncio.create_task(renew())
        try:
            yield
        finally:
            session.end()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if log_read is not None:
                await asyncio.gather(log_read, return_exceptions=True)

    app = aioweb.Application(client_max_size=16 * 1024)
    app.router.add_get("/", show)
    app.router.add_post("/session", session.exchange)
    app.cleanup_ctx.append(lifecycle)
    return app


async def start(loader: Loader, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> aioweb.AppRunner | None:
    """Starts the dashboard and publishes its entry link in the service directory."""
    token = secrets.token_urlsafe(24)
    try:
        url, origin = web_access.panel_url(host, port, "UROBOROS_DASHBOARD_ORIGIN")
    except ValueError as error:
        log.warning("Панель состояния не запущена: %s", error)
        return None
    access = web_access.PanelAccess(token, name="dashboard", session_age=SESSION_LIFETIME, origin=origin)
    runner = aioweb.AppRunner(make_app(loader, token, access=access), access_log=None, shutdown_timeout=2)
    try:
        await runner.setup()
        await aioweb.TCPSite(runner, host, port).start()
        if port == 0 and origin is None:
            url, _ = web_access.panel_url(host, runner.addresses[0][1], "UROBOROS_DASHBOARD_ORIGIN")
        path = access.publish(loader.modules_dir.parent, url)
    except OSError as e:
        await runner.cleanup()
        log.warning("Панель состояния не запущена на %s:%d: %s", host, port, e)
        return None
    except BaseException:
        await runner.cleanup()
        raise
    print(f"Одноразовая ссылка на панель состояния находится в {path}", flush=True)
    log.info("Панель состояния: %s", url)
    return runner

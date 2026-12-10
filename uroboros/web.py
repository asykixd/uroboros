"""Веб-панель первого входа: api_id/api_hash → номер → код → пароль 2FA, или вход по QR-коду.

Поднимается, только если нет сессии, и выключается сразу после входа. По умолчанию слушает
``127.0.0.1``. Одноразовая ссылка из приватного файла открывает короткую сессию браузера.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from aiohttp import web

from . import logs, web_access
from .config import Config, save_credentials, valid_credentials

if TYPE_CHECKING:
    from telethon import TelegramClient

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
QR_REFRESH = 3  # как часто страница с QR-кодом проверяет, отсканирован ли он
QR_RETRY = 5  # пауза перед новой попыткой, если новый QR-код получить не удалось
FINISH_DELAY = QR_REFRESH + 1  # allow the QR page to poll once after login
LOGIN_LIFETIME = 900
LOGIN_ATTEMPTS = 30
ACTION_INTERVAL = 1.0


def _error_text(error: Exception) -> str:
    from telethon import errors

    known = {
        errors.ApiIdInvalidError: "Неверные api_id и api_hash: проверьте их на my.telegram.org",
        errors.PhoneNumberInvalidError: "Неверный номер телефона",
        errors.PhoneNumberBannedError: "Этот номер заблокирован в Telegram",
        errors.PhoneNumberUnoccupiedError: "На этот номер нет аккаунта Telegram",
        errors.PhoneCodeInvalidError: "Неверный код",
        errors.PhoneCodeExpiredError: "Код устарел, запросите новый",
        errors.PasswordHashInvalidError: "Неверный пароль",
    }
    for cls, text in known.items():
        if isinstance(error, cls):
            return text
    if isinstance(error, errors.FloodWaitError):
        return f"Telegram просит подождать {error.seconds} с перед следующей попыткой"
    return f"Ошибка Telegram: {logs.redact(str(error))}"


class LoginFlow:
    """Шаги входа. Состояние: ``api``, ``phone``, ``code``, ``password``, ``qr``, ``done``."""

    def __init__(
        self,
        data_dir: Path,
        config: Config | None,
        client: TelegramClient | None = None,
        client_factory: Callable[[Config], Any] | None = None,
    ):
        self.data_dir = data_dir
        self.config = config
        self.client = client
        self.client_factory = client_factory
        self.state = "api" if config is None else "phone"
        self.error: str | None = None
        self.phone: str | None = None
        self.phone_code_hash: str | None = None
        self.qr: Any = None
        self.qr_task: asyncio.Task | None = None
        self.done = asyncio.Event()

    async def _get_client(self) -> TelegramClient:
        if self.client is None:
            if self.client_factory is None:
                from .client import make_client

                self.client_factory = make_client
            assert self.config is not None  # the api step comes first
            candidate = self.client_factory(self.config)
            try:
                await candidate.connect()
            except BaseException:
                with contextlib.suppress(Exception):
                    await candidate.disconnect()
                raise
            self.client = candidate
        return self.client

    async def _step(self, coro_func: Callable[[], Any]) -> None:
        self.error = None
        try:
            await coro_func()
        except Exception as e:
            from telethon.errors import ApiIdInvalidError, RPCError

            if not isinstance(e, RPCError):
                log.exception("Ошибка входа")
            self.error = _error_text(e)
            if isinstance(e, ApiIdInvalidError):
                await self._reset_client()
                self.config = None
                self.state = "api"

    async def _reset_client(self) -> None:
        if self.client is not None:
            with contextlib.suppress(Exception):
                await self.client.disconnect()
        self.client = None

    # --- шаги ---

    async def set_api(self, api_id: str, api_hash: str) -> None:
        api_id, api_hash = api_id.strip(), api_hash.strip().lower()
        if not valid_credentials(api_id, api_hash):
            self.error = "api_id — число, api_hash — 32 символа из 0-9 и a-f"
            return
        try:
            save_credentials(self.data_dir, int(api_id), api_hash)
        except OSError:
            log.exception("Не удалось сохранить ключи Telegram")
            self.error = "Не удалось сохранить ключи Telegram. Проверьте каталог данных."
            return
        self.error = None
        await self._reset_client()
        self.config = Config(api_id=int(api_id), api_hash=api_hash, data_dir=self.data_dir)
        self.state = "phone"

    async def send_code(self, phone: str) -> None:
        phone = "".join(ch for ch in phone if ch.isdigit() or ch == "+")

        async def step() -> None:
            client = await self._get_client()
            sent = await client.send_code_request(phone)
            self.phone, self.phone_code_hash = phone, sent.phone_code_hash
            self.state = "code"

        await self._step(step)

    async def sign_in_code(self, code: str) -> None:
        from telethon.errors import SessionPasswordNeededError

        async def step() -> None:
            client = await self._get_client()
            try:
                await client.sign_in(phone=self.phone, code=code.strip(), phone_code_hash=self.phone_code_hash)
            except SessionPasswordNeededError:
                self.state = "password"
                return
            self._finish()

        await self._step(step)

    async def sign_in_password(self, password: str) -> None:
        logs.protect(password)

        async def step() -> None:
            client = await self._get_client()
            await client.sign_in(password=password)
            self._finish()

        await self._step(step)

    async def start_qr(self) -> None:
        async def step() -> None:
            client = await self._get_client()
            self.qr = await client.qr_login()
            self.state = "qr"
            if self.qr_task is None or self.qr_task.done():
                self.qr_task = asyncio.get_running_loop().create_task(self._wait_qr())

        await self._step(step)

    async def _wait_qr(self) -> None:
        from telethon.errors import SessionPasswordNeededError

        while self.state == "qr":
            try:
                await self.qr.wait()
            except asyncio.TimeoutError:
                await self._step(self.qr.recreate)  # код живёт ~30 с — показываем новый
                if self.error is not None:
                    await asyncio.sleep(QR_RETRY)  # без паузы — цикл запросов и трейсбеков в логе
                continue
            except SessionPasswordNeededError:
                self.state = "password"
                return
            except Exception as e:
                self.error = _error_text(e)
                self.state = "phone"
                return
            self._finish()
            return

    async def back(self) -> None:
        was_qr = self.state == "qr"
        await self.stop_qr()
        if self.done.is_set() or (was_qr and self.state == "password"):
            return
        self.error = None
        self.state = "api" if self.config is None else "phone"

    async def stop_qr(self) -> None:
        task = self.qr_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.qr_task = None
            self.qr = None

    def _finish(self) -> None:
        self.state = "done"
        self.error = None
        self.done.set()


# --- страницы ---

# Логотип: змей, кусающий свой хвост. Тот же рисунок — в документации (docs/assets/logo.svg).
LOGO = (
    '<svg class="logo" viewBox="0 0 64 64" aria-hidden="true">'
    '<defs><linearGradient id="ug" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#5eead4"/><st'
    'op offset="1" stop-color="#0f766e"/></linearGradient></defs><path d="M49.0 19.7A21 21 0 1 1 12.3 24.'
    '8" fill="none" stroke="url(#ug)" stroke-width="8" stroke-linecap="round"/><path d="M12.3 24.8A21 21 '
    '0 0 1 24.8 12.3" fill="none" stroke="url(#ug)" stroke-width="6" stroke-linecap="round"/><path d="M24'
    '.8 12.3A21 21 0 0 1 32.7 11.0" fill="none" stroke="url(#ug)" stroke-width="4" stroke-linecap="round"'
    '/><path d="M32.7 11.0A21 21 0 0 1 37.1 11.6" fill="none" stroke="url(#ug)" stroke-width="2.4" stroke'
    '-linecap="round"/><g transform="translate(42.5 13.8) rotate(-150)"><path d="M-8 -5 Q2 -7.6 9 -1.2 L9'
    ' 1.2 Q2 7.6 -8 5 Q-10 0 -8 -5Z" fill="url(#ug)"/><circle cx="2" cy="-2.4" r="1.6" fill="#fff"/><circ'
    'le cx="2.4" cy="-2.4" r="0.8" fill="#0b1211"/></g>'
    "</svg>"
)

STYLE = """
:root { --bg: #eef3f2; --bg2: #e2ecea; --card: #ffffff; --text: #12201e; --muted: #5d6b69; --accent: #0f9488;
        --accent2: #14b8a6; --error: #c2410c; --error-bg: #fff1e8; --border: #d7e2e0; --field: #f6f9f8;
        --shadow: 0 20px 50px -20px rgba(15, 118, 110, .35); }
@media (prefers-color-scheme: dark) {
  :root { --bg: #0b1211; --bg2: #0f1d1b; --card: #131c1b; --text: #e6f0ee; --muted: #93a6a3; --accent: #2dd4bf;
          --accent2: #5eead4; --error: #fb923c; --error-bg: #2a1a10; --border: #24312f; --field: #0e1716;
          --shadow: 0 20px 60px -20px rgba(45, 212, 191, .18); }
}
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 16px;
       background: radial-gradient(1200px 600px at 10% -10%, var(--bg2), transparent), var(--bg);
       color: var(--text); font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
main { width: 100%; max-width: 420px; background: var(--card); border: 1px solid var(--border); border-radius: 20px;
       padding: 28px 26px 20px; box-shadow: var(--shadow); animation: rise .35s ease-out; }
@keyframes rise { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }
.brand { display: flex; align-items: center; gap: 12px; margin-bottom: 22px; }
.logo { width: 44px; height: 44px; flex: none; }
.brand b { display: block; font-size: 19px; letter-spacing: .2px; }
.brand span { display: block; font-size: 13px; color: var(--muted); }
.steps { display: flex; gap: 6px; list-style: none; padding: 0; margin: 0 0 22px; }
.steps li { flex: 1; font-size: 12px; color: var(--muted); text-align: center; }
.steps li::before { content: ""; display: block; height: 4px; border-radius: 4px; background: var(--border);
                    margin-bottom: 6px; }
.steps li.done::before, .steps li.active::before { background: linear-gradient(90deg, var(--accent), var(--accent2)); }
.steps li.active { color: var(--text); font-weight: 600; }
h1 { font-size: 21px; margin: 0 0 6px; line-height: 1.3; }
p { margin: 0 0 16px; color: var(--muted); font-size: 14px; }
label { display: block; font-size: 13px; font-weight: 600; margin: 14px 0 6px; }
input { width: 100%; padding: 12px 14px; border: 1px solid var(--border); border-radius: 12px; font: inherit;
        background: var(--field); color: var(--text); transition: border-color .15s, box-shadow .15s; }
input:focus { outline: none; border-color: var(--accent);
              box-shadow: 0 0 0 4px color-mix(in srgb, var(--accent) 18%, transparent); }
button { width: 100%; margin-top: 18px; padding: 13px; border: 0; border-radius: 12px; font: inherit; font-weight: 650;
         background: linear-gradient(135deg, var(--accent), var(--accent2)); color: #fff; cursor: pointer;
         transition: transform .1s, filter .15s; }
@media (prefers-color-scheme: dark) { button { color: #04201d; } }
button:hover { filter: brightness(1.05); }
button:active { transform: scale(.99); }
button.link { background: none; color: var(--accent); font-weight: 500; margin-top: 6px; padding: 8px; }
.alert { display: flex; gap: 8px; color: var(--error); background: var(--error-bg); border-radius: 12px;
         padding: 10px 12px; font-size: 14px; margin: 0 0 14px; }
.qr { background: #fff; padding: 14px; border-radius: 16px; margin: 4px auto 14px; width: 236px;
      border: 1px solid var(--border); }
.qr svg { display: block; width: 208px; height: 208px; }
.hint { font-size: 13px; color: var(--muted); }
.success { text-align: center; padding: 8px 0 4px; }
.success .mark { font-size: 54px; line-height: 1; display: inline-block; animation: pop .4s ease-out; }
@keyframes pop { 0% { transform: scale(.4); opacity: 0; } 70% { transform: scale(1.12); } 100% { transform: none; } }
footer { margin-top: 20px; padding-top: 14px; border-top: 1px solid var(--border); font-size: 12px; color: var(--muted);
         text-align: center; }
a { color: var(--accent); }
"""

STEPS = (("api", "🔑 Ключи"), ("phone", "📱 Номер"), ("code", "💬 Вход"))
STEP_OF = {"api": 0, "phone": 1, "code": 2, "password": 2, "qr": 2, "done": 3}


def _steps(state: str) -> str:
    current = STEP_OF.get(state, 0)
    items = []
    for index, (_, title) in enumerate(STEPS):
        cls = "done" if index < current else "active" if index == current else ""
        items.append(f'<li class="{cls}">{title}</li>')
    return f'<ol class="steps">{"".join(items)}</ol>'


def _form(token: str, action: str, body: str, submit: str) -> str:
    return (
        f'<form method="post" action="/"><input type="hidden" name="csrf" value="{token}">'
        f'<input type="hidden" name="action" value="{action}">{body}<button type="submit">{submit}</button></form>'
    )


def _link_button(token: str, action: str, text: str) -> str:
    return (
        f'<form method="post" action="/"><input type="hidden" name="csrf" value="{token}">'
        f'<input type="hidden" name="action" value="{action}"><button class="link" type="submit">{text}</button></form>'
    )


def _qr_svg(url: str) -> str:
    import qrcode
    import qrcode.image.svg

    image = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, border=1)
    return image.to_string(encoding="unicode")


def _page(content: str, *, head: str = "", title: str = "Uroboros — вход") -> str:
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"{head}<title>{title}</title>"
        f"<style>{STYLE}</style></head><body><main>"
        f'<header class="brand">{LOGO}<div><b>Uroboros</b><span>модульный юзербот для Telegram</span></div></header>'
        f"{content}"
        "<footer>🔒 Всё остаётся на этом компьютере · панель выключится сразу после входа</footer>"
        "</main></body></html>"
    )


def render(flow: LoginFlow, token: str) -> str:
    error = f'<div class="alert"><span>⚠️</span><span>{html.escape(flow.error)}</span></div>' if flow.error else ""
    head = ""
    if flow.state == "api":
        body = (
            "<h1>🔑 Ключи приложения</h1><p>Telegram выдаёт их бесплатно: войдите на "
            '<a href="https://my.telegram.org/apps" target="_blank" rel="noreferrer">my.telegram.org/apps</a> '
            "и создайте приложение — подойдут любые название и описание.</p>"
            + error
            + _form(
                token,
                "api",
                '<label for="api_id">api_id</label>'
                '<input id="api_id" name="api_id" inputmode="numeric" placeholder="1234567" required>'
                '<label for="api_hash">api_hash</label>'
                '<input id="api_hash" name="api_hash" placeholder="0123456789abcdef…" autocomplete="off" required>',
                "Дальше →",
            )
        )
    elif flow.state == "phone":
        body = (
            "<h1>📱 Номер телефона</h1><p>Аккаунт, на котором будет работать юзербот. Telegram пришлёт код.</p>"
            + error
            + _form(
                token,
                "phone",
                '<label for="phone">Номер</label>'
                '<input id="phone" name="phone" type="tel" placeholder="+7 900 000-00-00" autocomplete="tel" required>',
                "Получить код",
            )
            + _link_button(token, "qr", "📷 Войти по QR-коду")
        )
    elif flow.state == "code":
        body = (
            f"<h1>💬 Код из Telegram</h1><p>Отправили на <b>{html.escape(flow.phone or '')}</b> — в приложение "
            "Telegram на другом устройстве или по SMS.</p>"
            + error
            + _form(
                token,
                "code",
                '<label for="code">Код</label>'
                '<input id="code" name="code" inputmode="numeric" autocomplete="one-time-code" placeholder="12345" '
                "required autofocus>",
                "Войти",
            )
            + _link_button(token, "back", "← Другой номер")
        )
    elif flow.state == "password":
        body = (
            "<h1>🔒 Облачный пароль</h1><p>На аккаунте включена двухэтапная проверка.</p>"
            + error
            + _form(
                token,
                "password",
                '<label for="password">Пароль</label>'
                '<input id="password" name="password" type="password" autocomplete="current-password" '
                "required autofocus>",
                "Войти",
            )
        )
    elif flow.state == "qr":
        head = f'<meta http-equiv="refresh" content="{QR_REFRESH}; url=/">'
        body = (
            "<h1>📷 Вход по QR-коду</h1><p>Telegram на телефоне → Настройки → Устройства → Подключить устройство.</p>"
            + error
            + f'<div class="qr">{_qr_svg(flow.qr.url)}</div>'
            + '<p class="hint">Код обновляется сам. После сканирования страница перейдёт дальше.</p>'
            + _link_button(token, "back", "← Войти по номеру")
        )
    else:
        body = (
            '<div class="success"><span class="mark">✅</span><h1>Готово</h1>'
            "<p>Вход выполнен, юзербот запускается. Это окно можно закрыть, а в Telegram написать "
            "<b>.help</b>.</p></div>"
        )
    return _page(_steps(flow.state) + body, head=head)


def make_app(flow: LoginFlow, token: str, *, access: web_access.PanelAccess | None = None) -> web.Application:
    session = access or web_access.PanelAccess(token, name="login", session_age=LOGIN_LIFETIME, origin=None)
    transitions = asyncio.Lock()
    attempts = 0
    last_attempt: dict[str, float] = {}
    active: asyncio.Task | None = None
    actions: dict[str, tuple[tuple[str, ...], Callable[..., Awaitable[None]], tuple[str, ...]]] = {
        "api": (("api",), flow.set_api, ("api_id", "api_hash")),
        "phone": (("phone", "code"), flow.send_code, ("phone",)),
        "code": (("code",), flow.sign_in_code, ("code",)),
        "password": (("password",), flow.sign_in_password, ("password",)),
        "qr": (("phone",), flow.start_qr, ()),
        "back": (("qr", "code"), flow.back, ()),
    }

    def page(text: str, status: int = 200) -> web.Response:
        return web.Response(
            text=text,
            status=status,
            content_type="text/html",
            headers={
                **web_access.HEADERS,
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
            },
        )

    async def show(request: web.Request) -> web.Response:
        csrf = session.csrf
        if csrf is None or not session.authenticated(request):
            return session.denied()
        response = page(render(flow, csrf))
        if flow.done.is_set():
            session.end(response)
        return response

    async def act(request: web.Request) -> web.Response:
        nonlocal active, attempts
        if not session.authenticated(request) or not session.origin_ok(request):
            return session.denied()
        form = await web_access.read_form(request)
        if form is None:
            return page("Некорректные данные формы", 400)
        action = form.get("action", "")
        if action not in actions:
            return page("Неизвестное действие", 400)
        states, transition, fields = actions[action]
        if form.keys() != {"action", "csrf", *fields} or any(not form[field] for field in fields):
            return page("Некорректные данные формы", 400)
        async with transitions:
            if not session.authenticated(request) or not web_access.present(form["csrf"], session.csrf):
                return session.denied()
            if flow.state not in states:
                return page("Шаг входа уже изменился. Обновите страницу.", 409)
            if attempts >= LOGIN_ATTEMPTS:
                return page("Слишком много попыток. Запустите Uroboros снова.", 429)
            now = time.monotonic()
            if now - last_attempt.get(action, -ACTION_INTERVAL) < ACTION_INTERVAL:
                return page("Повторите попытку через секунду", 429)
            last_attempt[action] = now
            attempts += 1
            active = asyncio.current_task()
            try:
                await transition(*(form[field] for field in fields))
            finally:
                active = None
        return web.Response(status=303, headers={**web_access.HEADERS, "Location": "/"})

    async def close(_app: web.Application) -> None:
        session.end()
        if active is not None:
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)
        await flow.stop_qr()

    app = web.Application(client_max_size=16 * 1024)
    app.router.add_get("/", show)
    app.router.add_post("/", act)
    app.router.add_post("/session", session.exchange)
    app.on_shutdown.append(close)
    return app


async def first_login(
    config: Config | None,
    data_dir: Path,
    client: TelegramClient | None = None,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> tuple[Config, TelegramClient]:
    """Поднимает панель, ждёт входа и выключает её. Возвращает конфиг и подключённый клиент."""
    flow = LoginFlow(data_dir, config, client)
    token = secrets.token_urlsafe(24)
    try:
        try:
            url, origin = web_access.panel_url(host, port, "UROBOROS_WEB_ORIGIN", docker=True)
        except ValueError as error:
            raise SystemExit(str(error)) from error
        access = web_access.PanelAccess(token, name="login", session_age=LOGIN_LIFETIME, origin=origin)
        runner = web.AppRunner(make_app(flow, token, access=access), access_log=None, shutdown_timeout=2)
        try:
            await runner.setup()
            try:
                await web.TCPSite(runner, host, port).start()
            except OSError as error:
                raise SystemExit(
                    f"Не удалось открыть веб-панель на {host}:{port}: {error}. Другой порт: --port 8081"
                ) from error

            if port == 0 and origin is None:
                port = runner.addresses[0][1]
                url, _ = web_access.panel_url(host, port, "UROBOROS_WEB_ORIGIN", docker=True)
            path = access.publish(data_dir, url)
            print(f"Одноразовая ссылка для входа в Telegram находится в {path}", flush=True)
            if origin is None:
                authority = urlsplit(url).netloc
                tunnel_host = authority.rsplit(":", 1)[0] if port != 80 else authority
                forward = f"{tunnel_host}:{port}:{tunnel_host}:{port}"
                print(f"Вход с другого компьютера: ssh -L {forward} -N пользователь@сервер", flush=True)
            log.info("Веб-панель входа: %s", url)
            try:
                await asyncio.wait_for(flow.done.wait(), timeout=LOGIN_LIFETIME)
            except asyncio.TimeoutError:
                raise SystemExit("Истекло время входа в Telegram. Запустите Uroboros снова.") from None
            await asyncio.sleep(FINISH_DELAY)
        finally:
            await runner.cleanup()
    except BaseException:
        await flow._reset_client()
        raise
    log.info("Вход выполнен, веб-панель выключена")
    assert flow.config is not None and flow.client is not None  # done is set only after login
    return flow.config, flow.client

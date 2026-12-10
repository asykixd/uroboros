import asyncio
import json
import re
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon import errors

from uroboros import web, web_access
from uroboros.config import Config

API_HASH = "0123456789abcdef0123456789abcdef"


class FakeQR:
    url = "tg://login?token=abc"

    def __init__(self):
        self.result = asyncio.get_running_loop().create_future()

    async def wait(self, timeout=None):
        return await self.result

    async def recreate(self):
        pass


class FakeTelegram:
    """Клиент Telethon для входа: код 12345, пароль secret у номера с 2FA."""

    def __init__(self, two_factor=False):
        self.two_factor = two_factor
        self.connected = False
        self.signed_in = False
        self.qr = None

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def send_code_request(self, phone):
        if phone != "+79000000000":
            raise errors.PhoneNumberInvalidError(request=None)
        return SimpleNamespace(phone_code_hash="hash")

    async def sign_in(self, phone=None, code=None, *, password=None, phone_code_hash=None):
        if password is not None:
            if password != "secret":
                raise errors.PasswordHashInvalidError(request=None)
        else:
            assert phone_code_hash == "hash"
            if code != "12345":
                raise errors.PhoneCodeInvalidError(request=None)
            if self.two_factor:
                raise errors.SessionPasswordNeededError(request=None)
        self.signed_in = True

    async def qr_login(self):
        self.qr = FakeQR()
        return self.qr


def make_flow(tmp_path, config=None, telegram=None):
    telegram = telegram or FakeTelegram()
    flow = web.LoginFlow(tmp_path, config, client_factory=lambda cfg: telegram)
    return flow, telegram


def config(tmp_path):
    return Config(api_id=1, api_hash=API_HASH, data_dir=tmp_path)


def test_api_step_saves_credentials(tmp_path):
    async def scenario():
        flow, _ = make_flow(tmp_path)
        assert flow.state == "api"
        await flow.set_api("abc", "nothex")
        assert flow.state == "api" and "api_id" in flow.error
        await flow.set_api(" 123 ", API_HASH.upper())
        assert flow.state == "phone" and flow.config.api_id == 123

    asyncio.run(scenario())
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8")) == {"api_id": 123, "api_hash": API_HASH}


def test_phone_code_password(tmp_path):
    async def scenario():
        flow, telegram = make_flow(tmp_path, config(tmp_path), FakeTelegram(two_factor=True))
        await flow.send_code("+7 900 000-00-01")
        assert flow.state == "phone" and flow.error == "Неверный номер телефона"
        await flow.send_code("+7 (900) 000-00-00")
        assert flow.state == "code" and telegram.connected
        await flow.sign_in_code("11111")
        assert flow.state == "code" and flow.error == "Неверный код"
        await flow.sign_in_code("12345")
        assert flow.state == "password"
        await flow.sign_in_password("wrong")
        assert flow.error == "Неверный пароль" and not flow.done.is_set()
        await flow.sign_in_password("secret")
        assert flow.state == "done" and flow.done.is_set() and telegram.signed_in

    asyncio.run(scenario())


def test_qr_login(tmp_path):
    async def scenario():
        flow, telegram = make_flow(tmp_path, config(tmp_path))
        await flow.start_qr()
        assert flow.state == "qr" and "<svg" in web.render(flow, "t")
        telegram.qr.result.set_exception(errors.SessionPasswordNeededError(request=None))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert flow.state == "password"

        await flow.back()
        await flow.start_qr()
        telegram.qr.result.set_result(True)
        await asyncio.wait_for(flow.done.wait(), 1)

    asyncio.run(scenario())


def test_failed_qr_refresh_backs_off(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "QR_RETRY", 0.05, raising=False)
    attempts = []

    class OfflineQR(FakeQR):
        async def wait(self, timeout=None):
            raise asyncio.TimeoutError

        async def recreate(self):
            attempts.append(1)
            raise ConnectionError("нет сети")

    async def scenario():
        flow, telegram = make_flow(tmp_path, config(tmp_path))

        async def qr_login():
            return OfflineQR()

        telegram.qr_login = qr_login
        await flow.start_qr()
        await asyncio.sleep(0.12)
        assert flow.state == "qr" and "нет сети" in flow.error
        await flow.back()

    asyncio.run(scenario())
    assert 1 <= len(attempts) <= 4


def test_http_requires_token(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "ACTION_INTERVAL", 60)

    async def scenario():
        flow, _ = make_flow(tmp_path, config(tmp_path))
        token = "tok"
        async with TestClient(TestServer(web.make_app(flow, token))) as http:
            headers = {"Origin": str(http.make_url("/")).rstrip("/")}
            entry = await http.get("/")
            assert entry.status == 403 and entry.headers["Referrer-Policy"] == "same-origin"
            assert (await http.get("/?token=bad")).status == 403
            assert (await http.get(f"/?token={token}")).status == 403
            denied = await http.post("/", data={"csrf": "bad", "action": "phone", "phone": "+79000000000"})
            assert denied.status == 403 and flow.state == "phone"
            assert (await http.post("/session", data={"key": token})).status == 403
            exchange = await http.post("/session", headers=headers, data={"key": token}, allow_redirects=False)
            assert exchange.status == 303 and exchange.headers["Location"] == "/"
            assert "HttpOnly" in exchange.headers["Set-Cookie"] and "SameSite=Strict" in exchange.headers["Set-Cookie"]
            assert (await http.post("/session", headers=headers, data={"key": token})).status == 403
            page_response = await http.get("/")
            assert page_response.headers["Referrer-Policy"] == "same-origin"
            page = await page_response.text()
            assert 'name="referrer"' not in page
            assert 'name="phone"' in page and f'value="{token}"' not in page
            csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
            form = aiohttp.FormData({"csrf": csrf, "action": "phone"})
            form.add_field("phone", b"+79000000000", filename="phone.txt")
            assert (await http.post("/", headers=headers, data=form)).status == 400 and flow.state == "phone"
            incomplete = {"csrf": csrf, "action": "phone"}
            assert (await http.post("/", headers=headers, data=incomplete)).status == 400
            assert flow.state == "phone"

            send_code = {"csrf": csrf, "action": "phone", "phone": "+79000000000"}
            responses = await asyncio.gather(
                http.post("/", headers=headers, data=send_code), http.post("/", headers=headers, data=send_code)
            )
            assert sorted(response.status for response in responses) == [200, 429]
            response = next(response for response in responses if response.status == 200)
            assert response.status == 200 and response.url.query_string == ""
            assert 'name="code"' in await response.text()

            response = await http.post("/", headers=headers, data={"csrf": csrf, "action": "code", "code": "12345"})
            assert "Готово" in await response.text() and flow.done.is_set()
            assert (await http.get("/")).status == 403

    asyncio.run(scenario())


def test_render_escapes_errors(tmp_path):
    flow, _ = make_flow(tmp_path, config(tmp_path))
    flow.error = "<script>"
    page = web.render(flow, "t")
    assert "<script>" not in page and "&lt;script&gt;" in page


def test_https_panel_cookie_expires(tmp_path, monkeypatch):
    monkeypatch.setenv("PANEL_ORIGIN", "https://Panel.Example.org:443/")
    _, origin = web_access.panel_url("127.0.0.1", 8080, "PANEL_ORIGIN")
    assert origin == "https://panel.example.org"
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(web_access, "time", SimpleNamespace(monotonic=lambda: clock.now))

    async def scenario():
        flow, _ = make_flow(tmp_path, config(tmp_path))
        access = web_access.PanelAccess("initial", name="login", session_age=1, origin=origin)
        async with TestClient(TestServer(web.make_app(flow, "initial", access=access))) as http:
            response = await http.post(
                "/session", data={"key": "initial"}, headers={"Origin": origin}, allow_redirects=False
            )
            cookie = response.cookies["uroboros_login"]
            assert response.status == 303 and cookie["secure"] and cookie["httponly"] and cookie["samesite"] == "Strict"
            headers = {"Cookie": f"uroboros_login={cookie.value}"}
            assert (await http.get("/", headers=headers)).status == 200
            clock.now += 1
            assert (await http.get("/", headers=headers)).status == 403

    asyncio.run(scenario())


def test_invalid_bind_disconnects_supplied_client(tmp_path):
    async def scenario():
        telegram = FakeTelegram()
        await telegram.connect()
        with pytest.raises(SystemExit, match="loopback"):
            await web.first_login(config(tmp_path), tmp_path, telegram, host="192.0.2.1")
        assert not telegram.connected

    asyncio.run(scenario())


def test_shutdown_waits_for_active_login_step(tmp_path):
    async def scenario():
        started = asyncio.Event()
        stopped = asyncio.Event()
        flow, telegram = make_flow(tmp_path, config(tmp_path))

        async def send_code(_phone):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        telegram.send_code_request = send_code
        access = web_access.PanelAccess("initial", name="login", session_age=300, origin=None)
        app = web.make_app(flow, "initial", access=access)
        async with TestClient(TestServer(app)) as http:
            origin = str(http.make_url("/")).rstrip("/")
            headers = {"Origin": origin}
            response = await http.post("/session", data={"key": "initial"}, headers=headers, allow_redirects=False)
            assert response.status == 303
            form = {"action": "phone", "phone": "+79000000000", "csrf": access.csrf}
            request = asyncio.create_task(http.post("/", data=form, headers=headers))
            try:
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(app.shutdown(), 2)
                assert stopped.is_set() and flow.state == "phone"
            finally:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)

    asyncio.run(scenario())


def test_first_login_returns_after_sign_in(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "FINISH_DELAY", 0)
    monkeypatch.setattr("builtins.print", lambda *a, **k: None)
    flows = []

    class Flow(web.LoginFlow):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            flows.append(self)

    monkeypatch.setattr(web, "LoginFlow", Flow)
    telegram = FakeTelegram()

    async def scenario():
        task = asyncio.create_task(web.first_login(config(tmp_path), tmp_path, telegram, port=0))
        while not flows:
            await asyncio.sleep(0.01)
        await flows[0].send_code("+79000000000")
        await flows[0].sign_in_code("12345")
        return await asyncio.wait_for(task, 2)

    cfg, client = asyncio.run(scenario())
    assert cfg.api_id == 1 and client is telegram and telegram.signed_in


def test_link_format(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "FINISH_DELAY", 0)
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a))))

    async def scenario():
        telegram = FakeTelegram()
        task = asyncio.create_task(web.first_login(config(tmp_path), tmp_path, telegram, port=0))
        while not printed:
            await asyncio.sleep(0.01)
        path = tmp_path / ".service" / "login-url.txt"
        assert re.fullmatch(r"http://127\.0\.0\.1:\d+/#[\w-]{20,}\s+", path.read_text("ascii"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not path.exists()

    asyncio.run(scenario())
    assert "login-url.txt" in printed[0] and "ssh -L" in printed[1]
    assert all("/#" not in line for line in printed)

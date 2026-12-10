import asyncio
import socket
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from uroboros import dashboard

TOKEN = "t0ken"
EVIL = "<script>alert(1)</script>"


def fetch(loader, path, *, authenticated=False):
    async def scenario():
        async with TestClient(TestServer(dashboard.make_app(loader, TOKEN))) as http:
            if authenticated:
                origin = str(http.make_url("/")).rstrip("/")
                auth = await http.post(
                    "/session", data={"key": TOKEN}, headers={"Origin": origin}, allow_redirects=False
                )
                assert auth.status == 303 and auth.headers["Location"] == "/"
            response = await http.get(path)
            return response.status, response.headers, await response.text()

    return asyncio.run(scenario())


def test_requires_token(builtin_loader):
    for path in ("/", "/?token=wrong", f"/?token={TOKEN}"):
        status, _, body = fetch(builtin_loader, path)
        assert status == 403 and "Нет доступа" in body and "Модули" not in body
    status, headers, body = fetch(builtin_loader, "/", authenticated=True)
    assert status == 200 and "📦 Модули" in body and "<b>Help</b>" in body
    assert (
        "script-src" not in headers["Content-Security-Policy"]
        and "default-src 'none'" in headers["Content-Security-Policy"]
    )
    assert headers["X-Frame-Options"] == "DENY" and headers["Cache-Control"] == "no-store"
    assert fetch(builtin_loader, f"/config.json?token={TOKEN}")[0] == 404  # nothing but the page itself


def test_everything_is_escaped(builtin_loader, monkeypatch):
    loader = builtin_loader
    asyncio.run(loader.install("from uroboros import Module\nclass Plain(Module):\n    pass\n", f"file:{EVIL}.py"))
    loader.failures["broken"] = EVIL
    loader.tampered.add(EVIL)
    loader.inline = SimpleNamespace(ready=False, error=EVIL, release=lambda stem: None)
    monkeypatch.setattr(dashboard.logs, "tail", lambda limit: ["first", f"2026-01-01 [ERROR] x: {EVIL}"])

    _, _, body = fetch(loader, "/", authenticated=True)
    assert "<script>" not in body and body.count("&lt;script&gt;") == 5
    assert "<b>Plain</b>" in body and "⚠️ Проблемы" in body and "first" in body


def test_inline_states(builtin_loader):
    assert "Inline-бот не подключён" in fetch(builtin_loader, "/", authenticated=True)[2]
    builtin_loader.inline = SimpleNamespace(ready=True, bot_username="my_bot", release=lambda stem: None)
    assert "Работает: @my_bot" in fetch(builtin_loader, "/", authenticated=True)[2]


def test_dashboard_reuses_log_tail(builtin_loader, monkeypatch):
    reads = []

    def tail(limit):
        reads.append(limit)
        return None

    monkeypatch.setattr(dashboard.logs, "tail", tail)

    async def scenario():
        async with TestClient(TestServer(dashboard.make_app(builtin_loader, TOKEN))) as http:
            origin = str(http.make_url("/")).rstrip("/")
            auth = await http.post("/session", data={"key": TOKEN}, headers={"Origin": origin}, allow_redirects=False)
            assert auth.status == 303
            responses = await asyncio.gather(*(http.get("/") for _ in range(5)))
            for response in responses:
                assert response.status == 200 and "Логи в файл не пишутся" in await response.text()

    asyncio.run(scenario())
    assert reads == [dashboard.LOG_LINES]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_start_prints_link_and_survives_busy_port(builtin_loader, capsys, caplog):
    async def scenario():
        port = free_port()
        runner = await dashboard.start(builtin_loader, "127.0.0.1", port)
        try:
            assert runner is not None
            assert await dashboard.start(builtin_loader, "127.0.0.1", port) is None  # busy: bot keeps running
            path = builtin_loader.modules_dir.parent / ".service" / "dashboard-url.txt"
            assert path.read_text("ascii").startswith(f"http://127.0.0.1:{port}/#")
        finally:
            await runner.cleanup()
        assert not path.exists()

    asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "dashboard-url.txt" in out and "/#" not in out
    assert "/#" not in caplog.text and "не запущена" in caplog.text

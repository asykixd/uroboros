import asyncio
import sys
from types import SimpleNamespace

import pytest
from conftest import FakeMessage

from uroboros.database import MAIN_OWNER
from uroboros.dispatcher import Dispatcher


class Message(FakeMessage):
    chat_id = 42

    async def get_reply_message(self):
        return None


def run(loader, text):
    message = Message(text)
    asyncio.run(loader.get_command(text.split()[0][1:]).func(message))
    return message.edits[-1]


@pytest.fixture
def enabled_eval(builtin_loader, monkeypatch):
    monkeypatch.setenv("UROBOROS_ENABLE_EVAL", "1")
    builtin_loader.security.me_id = Message.chat_id
    return builtin_loader


def test_prefix_and_aliases(builtin_loader):
    loader = builtin_loader
    assert "❌" in run(loader, ".setprefix toolong")
    assert run(loader, ".setprefix !").startswith("⌨️ <b>Префикс</b> <code>!</code>")
    assert loader.db.get(MAIN_OWNER, "prefix") == "!"

    assert "→ <code>help</code>" in run(loader, ".alias h help")
    assert "❌" in run(loader, ".alias x nope")
    assert "уже команда" in run(loader, ".alias ping help")
    assert "<code>h</code> → <code>help</code>" in run(loader, ".aliases")
    assert "удалён" in run(loader, ".unalias h")
    assert run(loader, ".aliases").startswith("🏷 <b>Алиасов нет</b>")


def test_dispatcher_resolves_user_alias_and_reports_errors(enabled_eval):
    loader = enabled_eval
    loader.db.set(MAIN_OWNER, "aliases", {"h": "help"})
    dispatcher = Dispatcher(None, loader.db, loader)
    message = Message(".h")
    asyncio.run(dispatcher._on_message(SimpleNamespace(message=message)))
    assert message.edits[-1].startswith("📦 <b>Модули</b>")

    message = Message(".e 1/0")
    asyncio.run(dispatcher._on_message(SimpleNamespace(message=message)))
    assert "ZeroDivisionError" in message.edits[-1]

    message = Message(".help")
    message.out = False
    message.sender_id = 999
    asyncio.run(dispatcher._on_message(SimpleNamespace(message=message)))
    assert message.edits == []  # чужая команда без прав — молча игнорируется


def test_eval(enabled_eval):
    text = run(enabled_eval, ".e print('hi'); 40 + 2")
    assert "hi" in text
    assert "<pre>42</pre>" in run(enabled_eval, ".e 40 + 2")
    assert "await работает" in run(enabled_eval, ".e await asyncio.sleep(0, 'await работает')")
    assert "Ошибка" in run(enabled_eval, ".e undefined_name")


def test_terminal(enabled_eval):
    text = run(enabled_eval, f'.t "{sys.executable}" -c "print(123)"')
    assert "123" in text and "<code>0</code>" in text


def test_eval_and_terminal_share_a_concurrency_limit(enabled_eval, monkeypatch):
    monkeypatch.setenv("UROBOROS_ENABLE_EVAL", "live")

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        class Pending(Message):
            async def get_reply_message(self):
                entered.set()
                await release.wait()

        pending = Pending(".e 42")
        task = asyncio.create_task(enabled_eval.get_command("e").func(pending))
        await entered.wait()
        try:
            message = Message(".t ignored")
            await enabled_eval.get_command("t").func(message)
            assert "Уже выполняется" in message.edits[-1]
        finally:
            release.set()
            await task
        assert "<pre>42</pre>" in pending.edits[-1]

    asyncio.run(scenario())


def test_eval_stops_noncooperative_python(enabled_eval, monkeypatch):
    from conftest import builtin_globals

    monkeypatch.setitem(builtin_globals("eval"), "EXECUTION_TIMEOUT", 1)
    assert "Истёк срок выполнения" in run(enabled_eval, ".e while True: pass")
    assert "<pre>42</pre>" in run(enabled_eval, ".e 42")


class FakeManager:
    def __init__(self):
        self.ready = False
        self.error = "нет токена"
        self.bot_username = None
        self.token_from_env = False
        self.calls = []

    async def disable(self):
        self.calls.append("off")

    async def enable(self):
        self.calls.append("on")
        self.ready, self.bot_username = True, "my_bot"

    async def create_bot(self):
        self.calls.append("new")

    async def set_token(self, token):
        self.calls.append(token)


def test_inlinebot_command(builtin_loader):
    loader = builtin_loader
    assert run(loader, ".inlinebot") == "❌ <b>Inline-бот недоступен</b>"
    loader.inline = FakeManager()
    assert "нет токена" in run(loader, ".inlinebot")
    assert "выключен" in run(loader, ".inlinebot off")
    assert "@my_bot" in run(loader, ".inlinebot on")
    assert "UROBOROS_BOT_TOKEN" in run(loader, ".inlinebot 123:abc")
    run(loader, ".inlinebot new")
    assert "❌" in run(loader, ".inlinebot something")
    assert loader.inline.calls == ["off", "on", "new"]

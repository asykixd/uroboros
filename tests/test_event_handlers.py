import asyncio

from telethon import TelegramClient, events
from telethon.sessions import StringSession

from uroboros.client import UroborosClient
from uroboros.database import Database
from uroboros.loader import Loader
from uroboros.ratelimit import current_module, module_context

SRC = """
from telethon import events
from uroboros import Module

class Hooks(Module):
    async def on_load(self):
        self.client.add_event_handler(self.method, events.NewMessage())
        self.client.add_event_handler(lambda e: None, events.MessageEdited())

        @self.client.on(events.MessageDeleted())
        async def closure(event):
            pass

    async def method(self, event):
        pass
"""


async def foreign(event):
    pass


def test_module_event_handlers_are_removed_on_unload(tmp_path):
    async def scenario():
        client = TelegramClient(StringSession(), 1, "0" * 32)
        client.add_event_handler(foreign, events.NewMessage())
        loader = Loader(client, Database(":memory:"), tmp_path)
        await loader.install(SRC, "x")
        assert len(client.list_event_handlers()) == 4
        await loader.uninstall("hooks")
        assert [cb for cb, _ in client.list_event_handlers()] == [foreign]

    asyncio.run(scenario())


def test_direct_handler_runs_in_its_registration_and_stops_on_unload(tmp_path):
    async def scenario():
        observed = []
        client = UroborosClient(StringSession(), 1, "0" * 32)
        with_db = Database(":memory:")
        loader = Loader(client, with_db, tmp_path)
        client.guard = loader.guard

        (module,) = await loader.install(SRC, "file:hooks.py")

        def check(event):
            observed.append(("filter", current_module.get()))
            return True

        async def callback(event):
            observed.append(("callback", current_module.get()))
            await asyncio.Future()

        event = events.Raw(func=check)
        with loader.handler_context(module):
            client.add_event_handler(callback, event)
        builder, wrapped = client._event_builders[-1]
        assert await builder.filter(object())
        running = asyncio.create_task(wrapped(object()))
        await asyncio.sleep(0)
        await loader.uninstall("hooks")
        assert running.cancelled()
        assert not await builder.filter(object())
        await wrapped(object())
        assert observed == [("filter", module), ("callback", module)]
        with module_context(module):
            client.add_event_handler(callback, event)
        assert client.list_event_handlers() == []
        with_db.close()

    asyncio.run(scenario())

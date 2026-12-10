import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, errors, events
from telethon.tl import functions, types

from uroboros_v2.models import Forward, MessageEvent, Reply, Send
from uroboros_v2.telegram import TelethonAdapter
from uroboros_v2.transport import ActionRejected, RetryAfter

SOURCE_ID = -1000000000030
EVENT = MessageEvent(account_id=5, chat_id=SOURCE_ID, message_id=7)
NOW = datetime(2026, 1, 1, tzinfo=UTC)
type MessageRequest = functions.messages.SendMessageRequest | functions.messages.ForwardMessagesRequest


class Client:
    def __init__(self) -> None:
        self.handler: Callable[[events.NewMessage.Event], Awaitable[None]] | None = None
        self.incoming: events.NewMessage | None = None
        self.updates: list[events.NewMessage.Event] = []
        self.requests: list[MessageRequest] = []
        self.peers = {5: types.InputPeerUser(5, 400), SOURCE_ID: types.InputPeerChannel(30, 500)}
        self.error: Exception | None = None
        self.acknowledge = True
        self.disconnected = False

    def add_event_handler(
        self, handler: Callable[[events.NewMessage.Event], Awaitable[None]], event: events.NewMessage
    ) -> None:
        self.handler = handler
        self.incoming = event

    def remove_event_handler(
        self, handler: Callable[[events.NewMessage.Event], Awaitable[None]], event: events.NewMessage
    ) -> None:
        assert self.handler is handler and self.incoming is event
        self.handler = None

    async def connect(self) -> None:
        assert self.handler is not None

    async def get_me(self) -> SimpleNamespace:
        return SimpleNamespace(id=5, bot=False)

    async def catch_up(self) -> None:
        assert self.handler is not None
        assert self.incoming is not None and self.incoming.incoming
        for update in self.updates:
            await self.handler(update)

    async def disconnect(self) -> None:
        self.disconnected = True

    async def run_until_disconnected(self) -> None:
        assert self.handler is not None

    async def get_input_entity(self, chat_id: int) -> types.TypeInputPeer:
        return self.peers[chat_id]

    async def __call__(self, request: MessageRequest) -> types.TypeUpdates:
        assert bytes(request)
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if not self.acknowledge:
            return types.UpdatesTooLong()
        random_id = request.random_id[0] if isinstance(request.random_id, list) else request.random_id
        return types.Updates(
            updates=[types.UpdateMessageID(id=27, random_id=random_id)], users=[], chats=[], date=NOW, seq=0
        )


@pytest.fixture
def client_and_adapter() -> tuple[Client, TelethonAdapter]:
    client = Client()
    return client, TelethonAdapter(cast(TelegramClient, client))


def new_message(*, sender_id: int, out: bool = False) -> events.NewMessage.Event:
    document = types.Document(
        id=1,
        access_hash=1,
        file_reference=b"",
        date=NOW,
        mime_type="application/octet-stream",
        size=1,
        dc_id=1,
        attributes=[types.DocumentAttributeFilename("Invoice.PDF")],
    )
    message = types.Message(
        id=7,
        peer_id=types.PeerChannel(30),
        from_id=types.PeerUser(sender_id),
        date=NOW,
        message="**original caption**",
        media=types.MessageMediaDocument(document=document),
        out=out,
    )
    return events.NewMessage.build(types.UpdateNewChannelMessage(message, pts=1, pts_count=1), self_id=5)


def test_run_normalizes_document_and_removes_handler(client_and_adapter: tuple[Client, TelethonAdapter]) -> None:
    client, adapter = client_and_adapter
    client.updates = [new_message(sender_id=10), new_message(sender_id=10, out=True), new_message(sender_id=5)]
    receive = AsyncMock()

    bind_account = AsyncMock()
    asyncio.run(adapter.run(receive, bind_account))

    bind_account.assert_awaited_once_with(5)
    receive.assert_awaited_once_with(
        MessageEvent(
            account_id=5,
            chat_id=SOURCE_ID,
            message_id=7,
            sender_id=10,
            text="**original caption**",
            attachment_extension="pdf",
        )
    )
    assert client.handler is None


def test_run_stops_if_receiver_fails(client_and_adapter: tuple[Client, TelethonAdapter]) -> None:
    client, adapter = client_and_adapter
    client.updates = [new_message(sender_id=10)]

    with pytest.raises(RuntimeError, match=r"receiver failed \(OSError\)"):
        asyncio.run(adapter.run(AsyncMock(side_effect=OSError("private details")), AsyncMock()))

    assert client.disconnected
    assert client.handler is None


def test_send_reply_and_forward_use_distinct_requests(client_and_adapter: tuple[Client, TelethonAdapter]) -> None:
    client, adapter = client_and_adapter
    asyncio.run(adapter.execute(EVENT, Send(type="telegram.send", chat_id=5, text="**literal**")))
    asyncio.run(adapter.execute(EVENT, Reply(type="telegram.reply", text="reply")))
    asyncio.run(adapter.execute(EVENT, Forward(type="telegram.forward", chat_id=5)))

    send, reply, forward = client.requests
    assert isinstance(send, functions.messages.SendMessageRequest)
    assert send.peer == client.peers[5]
    assert send.message == "**literal**"
    assert send.reply_to is None
    assert isinstance(reply, functions.messages.SendMessageRequest)
    assert reply.peer == client.peers[SOURCE_ID]
    assert isinstance(reply.reply_to, types.InputReplyToMessage)
    assert reply.reply_to.reply_to_msg_id == EVENT.message_id
    assert isinstance(forward, functions.messages.ForwardMessagesRequest)
    assert forward.from_peer == client.peers[SOURCE_ID]
    assert forward.to_peer == client.peers[5]
    assert forward.id == [EVENT.message_id]
    assert not forward.drop_author


def test_execute_classifies_only_known_failures(client_and_adapter: tuple[Client, TelethonAdapter]) -> None:
    client, adapter = client_and_adapter
    action = Forward(type="telegram.forward", chat_id=5)
    client.error = errors.ChatForwardsRestrictedError(request=None)
    with pytest.raises(ActionRejected, match="ChatForwardsRestrictedError"):
        asyncio.run(adapter.execute(EVENT, action))
    assert len(client.requests) == 1

    client.error = errors.FloodWaitError(request=None, capture=29)
    with pytest.raises(RetryAfter) as exc_info:
        asyncio.run(adapter.execute(EVENT, action))
    assert exc_info.value.seconds == 29

    client.error = TimeoutError()
    with pytest.raises(TimeoutError):
        asyncio.run(adapter.execute(EVENT, action))

    client.error = None
    client.acknowledge = False
    with pytest.raises(RuntimeError, match="did not confirm"):
        asyncio.run(adapter.execute(EVENT, action))


def test_execute_rejects_mismatched_destination(client_and_adapter: tuple[Client, TelethonAdapter]) -> None:
    client, adapter = client_and_adapter
    client.peers[5] = types.InputPeerChannel(5, 500)

    with pytest.raises(ActionRejected, match="telegram_chat_unresolved"):
        asyncio.run(adapter.execute(EVENT, Send(type="telegram.send", chat_id=5, text="hello")))

    assert client.requests == []

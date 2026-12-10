import asyncio
from collections.abc import Awaitable, Callable
from pathlib import PureWindowsPath

from telethon import TelegramClient, errors, events, utils
from telethon.tl import functions, types

from .models import Action, Chat, MessageEvent
from .transport import ActionRejected, RetryAfter

_REJECTIONS: tuple[type[errors.RPCError], ...] = (
    errors.ChannelInvalidError,
    errors.ChannelPrivateError,
    errors.ChatAdminRequiredError,
    errors.ChatForbiddenError,
    errors.ChatForwardsRestrictedError,
    errors.ChatIdInvalidError,
    errors.ChatSendMediaForbiddenError,
    errors.ChatWriteForbiddenError,
    errors.InputUserDeactivatedError,
    errors.MessageEmptyError,
    errors.MessageIdInvalidError,
    errors.MessageTooLongError,
    errors.PeerIdInvalidError,
    errors.TopicDeletedError,
    errors.UserBannedInChannelError,
    errors.UserIsBlockedError,
    errors.UserPrivacyRestrictedError,
    errors.YouBlockedUserError,
)

if plain_text_forbidden := getattr(errors, "ChatSendPlainForbiddenError", None):
    _REJECTIONS += (plain_text_forbidden,)


def _attachment_extension(media: types.TypeMessageMedia | None) -> str | None:
    if not isinstance(media, types.MessageMediaDocument) or not isinstance(media.document, types.Document):
        return None
    for attribute in media.document.attributes:
        if isinstance(attribute, types.DocumentAttributeFilename):
            extension = PureWindowsPath(attribute.file_name).suffix[1:].casefold()
            return extension if 0 < len(extension) <= 255 else None
    return None


def _message_event(account_id: int, chat_id: int, message: types.Message) -> MessageEvent:
    return MessageEvent(
        account_id=account_id,
        chat_id=chat_id,
        message_id=message.id,
        sender_id=message.sender_id,
        text=message.message or "",
        attachment_extension=_attachment_extension(message.media),
    )


class TelethonAdapter:
    def __init__(self, client: TelegramClient) -> None:
        self._client = client
        self._authorized = False

    def is_online(self) -> bool:
        return self._authorized and self._client.is_connected()

    async def list_chats(self) -> list[Chat]:
        return [
            Chat(id=dialog.id, title=dialog.name or str(dialog.id))
            async for dialog in self._client.iter_dialogs(limit=200, ignore_migrated=True)
        ]

    async def read_message(self, chat_id: int, message_id: int) -> MessageEvent | None:
        me = await self._client.get_me()
        if me is None:
            raise RuntimeError("The Telegram session is not authorized")
        try:
            message = await self._client.get_messages(await self._peer(chat_id), ids=message_id)
        except (ActionRejected, *_REJECTIONS):
            return None
        if not isinstance(message, types.Message):
            return None
        if message.out or message.sender_id == me.id or chat_id == me.id:
            return None
        return _message_event(me.id, chat_id, message)

    async def run(
        self,
        receive: Callable[[MessageEvent], Awaitable[None]],
        on_account: Callable[[int], Awaitable[None]],
    ) -> None:
        ready = asyncio.Event()
        account_id = 0
        receive_failure: str | None = None

        async def handler(update: events.NewMessage.Event) -> None:
            nonlocal receive_failure
            await ready.wait()
            chat_id = update.chat_id
            if chat_id is None or chat_id == account_id or update.sender_id == account_id or update.out:
                return
            try:
                await receive(_message_event(account_id, chat_id, update.message))
            except Exception as exc:
                # Telethon otherwise logs handler exceptions and keeps consuming updates.
                receive_failure = type(exc).__name__
                await self._client.disconnect()

        incoming = events.NewMessage(incoming=True)
        self._client.add_event_handler(handler, incoming)
        try:
            await self._client.connect()
            me = await self._client.get_me()
            if me is None or me.bot:
                raise ActionRejected("telegram_session_unauthorized")
            account_id = me.id
            await on_account(account_id)
            self._authorized = True
            ready.set()
            await self._client.catch_up()
            await self._client.run_until_disconnected()
        finally:
            self._authorized = False
            self._client.remove_event_handler(handler, incoming)
        if receive_failure is not None:
            raise RuntimeError(f"Telegram message receiver failed ({receive_failure})")

    async def execute(self, event: MessageEvent | None, action: Action) -> None:
        request: functions.messages.SendMessageRequest | functions.messages.ForwardMessagesRequest
        try:
            match action.type:
                case "telegram.send":
                    request = functions.messages.SendMessageRequest(
                        peer=await self._peer(action.chat_id), message=action.text
                    )
                    random_id = request.random_id
                case "telegram.reply":
                    if event is None:
                        raise ActionRejected("message_required")
                    request = functions.messages.SendMessageRequest(
                        peer=await self._peer(event.chat_id),
                        message=action.text,
                        reply_to=types.InputReplyToMessage(reply_to_msg_id=event.message_id),
                    )
                    random_id = request.random_id
                case "telegram.forward":
                    if event is None:
                        raise ActionRejected("message_required")
                    request = functions.messages.ForwardMessagesRequest(
                        from_peer=await self._peer(event.chat_id),
                        id=[event.message_id],
                        to_peer=await self._peer(action.chat_id),
                    )
                    (random_id,) = request.random_id
                case _:
                    raise ActionRejected("unsupported_telegram_action")
            result = await self._client(request)
        except (errors.FloodWaitError, errors.FloodPremiumWaitError, errors.SlowModeWaitError) as exc:
            raise RetryAfter(max(1, exc.seconds)) from None
        except _REJECTIONS as exc:
            raise ActionRejected(type(exc).__name__) from None

        # A forward may return updates without acknowledging the requested message.
        # Match the generated ID before marking it delivered.
        if isinstance(request, functions.messages.SendMessageRequest) and isinstance(
            result, types.UpdateShortSentMessage
        ):
            return
        if isinstance(result, (types.Updates, types.UpdatesCombined)):
            updates = result.updates
        elif isinstance(result, types.UpdateShort):
            updates = [result.update]
        else:
            updates = []
        if not any(isinstance(update, types.UpdateMessageID) and update.random_id == random_id for update in updates):
            raise RuntimeError("Telegram did not confirm the requested message")

    async def _peer(self, chat_id: int) -> types.TypeInputPeer:
        # Telegram IDs are marked; user and channel peers also need account-specific access hashes.
        try:
            peer = await self._client.get_input_entity(chat_id)
        except ValueError:
            raise ActionRejected("telegram_chat_unresolved") from None
        # Telethon's memory cache can match on the unmarked ID across peer types.
        if utils.get_peer_id(peer) != chat_id:
            raise ActionRejected("telegram_chat_unresolved")
        return peer

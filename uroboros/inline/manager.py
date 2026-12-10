"""Inline-бот на aiogram 3 в том же процессе, что и юзербот.

Как показывается форма: юзербот делает inline-запрос к своему боту с id формы,
бот отвечает результатом с текстом и кнопками, юзербот отправляет этот результат
в чат. Нажатия приходят боту как ``callback_query``. Чтобы менять форму без нажатия,
нужен ``inline_message_id`` — его бот получает из ``chosen_inline_result``
(inline feedback, включается через @BotFather).

Ввод текста: кнопка подставляет в поле ввода ``@бот <id> ``, пользователь дописывает
значение и выбирает результат. Бот получает текст из ``chosen_inline_result``, а
служебное сообщение, которое при этом ушло в чат, юзербот сразу удаляет.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest, TelegramUnauthorizedError
from aiogram.types import (
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultPhoto,
    InputTextMessageContent,
)
from telethon import events
from telethon.errors import MessageIdInvalidError

from ..database import Database
from ..errors import InlineError, LoadError
from ..logs import protect
from ..ratelimit import current_module, module_context
from . import botfather, transport
from .events import BUTTON_PREFIX, InlineEvents
from .events import CONFIRM_TTL as CONFIRM_TTL
from .events import FOREIGN as FOREIGN
from .events import INPUT_MARKER as INPUT_MARKER
from .events import STALE as STALE
from .forms import FormRegistry, new_id
from .types import KEEP, InlineCall, InlineMessage, Unit, normalize_buttons

if TYPE_CHECKING:
    from telethon import TelegramClient

    from ..loader import Loader
    from ..types import Module

log = logging.getLogger(__name__)

OWNER = "uroboros.inline"
TOKEN_ENV = "UROBOROS_BOT_TOKEN"
UPDATES = ["inline_query", "chosen_inline_result", "callback_query"]

UNIT_TTL = 24 * 3600
MAX_UNITS = 1000
EDIT_WAIT = 5  # сколько ждать inline_message_id после отправки формы
STOP_TIMEOUT = 10
MAX_TEXT = 4096
MAX_CAPTION = 1024


class TokenRejected(InlineError):
    """Telegram не принял токен бота."""


def _title(text: str) -> str:
    plain = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
    return (plain.splitlines() or ["Uroboros"])[0][:64] or "Uroboros"


class InlineManager:
    def __init__(self, client: TelegramClient | None, db: Database):
        self.client = client
        self.db = db
        self.loader: Loader | None = None

        self.bot: Any = None  # aiogram.Bot, когда бот запущен
        self.bot_username: str | None = None
        self.bot_id: int | None = None
        self.owner_id: int | None = None
        self.error: str | None = None  # почему бот не запущен — для .inlinebot

        self._dp: Any = None
        self._task: asyncio.Task | None = None
        self._forms = FormRegistry()
        self._events = InlineEvents(self, self._forms)
        self._units = self._forms.units
        self._buttons = self._forms.buttons
        self._inputs = self._forms.inputs

    @property
    def ready(self) -> bool:
        return self.bot is not None

    @property
    def token_from_env(self) -> bool:
        return bool(os.environ.get(TOKEN_ENV))

    # --- запуск и остановка ---

    async def start(self) -> None:
        """Запускает бота. Ошибка не роняет юзербот: причина пишется в лог и в ``error``."""
        try:
            await self._start()
        except Exception as e:
            self.error = str(e) if isinstance(e, LoadError) else repr(e)
            log.warning("Inline-бот не запущен: %s", self.error)

    async def _start(self) -> None:
        if self.db.get(OWNER, "disabled"):
            self.error = "выключен командой inlinebot off"
            return
        if self.owner_id is None:
            self.owner_id = (await self.client.get_me()).id

        token = os.environ.get(TOKEN_ENV) or self.db.get(OWNER, "token")
        if token:
            try:
                await self._run(token)
                return
            except InlineError as e:
                # Сохранённый бот удалён или токен отозван — создаём новый. Токен из окружения не трогаем.
                if self.token_from_env or not isinstance(e, TokenRejected):
                    raise
                log.warning("Токен inline-бота недействителен, создаю нового бота")
        failed = self.db.get(OWNER, "create_failed")
        if failed:
            raise InlineError(f"{failed}. Новый бот: .inlinebot new, свой: .inlinebot <токен>")
        try:
            await self.create_bot()
        except InlineError as e:
            # @BotFather отказал (например, у аккаунта уже 20 ботов) — не повторяем при каждом запуске.
            self.db.set(OWNER, "create_failed", str(e))
            raise

    async def create_bot(self) -> None:
        """Создаёт нового бота через @BotFather и запускает его. Старый работает, пока новый не готов."""
        token = await botfather.create_bot(self.client)
        self.db.set(OWNER, "token", token)
        self.db.delete(OWNER, "create_failed")
        with contextlib.suppress(Exception):
            # Чтобы бот мог писать владельцу в личку.
            username = (await self._check_token(token)).username
            await self.client.send_message(username, "/start")
        await self._run(token)

    async def set_token(self, token: str) -> None:
        """Заменяет бота на бота с этим токеном. Неверный токен — InlineError, старый бот продолжает работать."""
        if self.token_from_env:
            raise InlineError(f"Токен задан переменной окружения {TOKEN_ENV}, сначала уберите её")
        bot, me = await self._prepare(token)
        self.db.set(OWNER, "token", token)
        self.db.delete(OWNER, "disabled")
        self.db.delete(OWNER, "create_failed")
        await self._launch(bot, me)

    async def disable(self) -> None:
        await self.stop()
        self.db.set(OWNER, "disabled", True)
        self.error = "выключен командой inlinebot off"

    async def enable(self) -> None:
        self.db.delete(OWNER, "disabled")
        self.error = None
        await self._start()

    @staticmethod
    def _make_bot(token: str) -> Any:
        try:
            return Bot(token, default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True))
        except Exception as e:  # aiogram проверяет формат токена при создании
            raise InlineError("Неверный формат токена бота") from e

    async def _check_token(self, token: str) -> Any:
        protect(token)
        bot = self._make_bot(token)
        try:
            return await self._get_me(bot)
        finally:
            await bot.session.close()

    @staticmethod
    async def _get_me(bot: Any) -> Any:
        try:
            return await bot.get_me()
        except TelegramUnauthorizedError:
            raise TokenRejected("Токен бота недействителен: бот удалён или токен отозван") from None

    async def _run(self, token: str) -> None:
        bot, me = await self._prepare(token)
        await self._launch(bot, me)

    async def _prepare(self, token: str) -> tuple[Any, Any]:
        """Проверяет бота и включает ему inline-режим. Ничего не меняет, если бот не годится."""
        bot = self._make_bot(token)
        try:
            me = await self._get_me(bot)
            if self.db.get(OWNER, "configured") != me.id:
                try:
                    await botfather.setup_inline(self.client, me.username)
                    self.db.set(OWNER, "configured", me.id)
                except InlineError as e:
                    # BotFather отказал (например, бот чужой) — не повторяем при каждом запуске.
                    self.db.set(OWNER, "configured", me.id)
                    log.warning("Не удалось настроить @%s через @BotFather: %s", me.username, e)
                except Exception as e:
                    log.warning("Не удалось настроить @%s через @BotFather: %r", me.username, e)
                me = await bot.get_me()
            if not me.supports_inline_queries:
                raise InlineError(f"У @{me.username} выключен inline-режим: включите его в @BotFather (/setinline)")
        except BaseException:
            await bot.session.close()
            raise
        return bot, me

    async def _launch(self, bot: Any, me: Any) -> None:
        await self.stop()  # иначе два опроса getUpdates одного бота мешают друг другу
        dp = Dispatcher()
        dp.inline_query.register(self._on_inline_query)
        dp.chosen_inline_result.register(self._on_chosen)
        dp.callback_query.register(self._on_callback)

        self.bot, self.bot_username, self.bot_id, self._dp = bot, me.username, me.id, dp
        self.error = None
        with module_context(None):
            self._task = asyncio.get_running_loop().create_task(
                dp.start_polling(bot, handle_signals=False, allowed_updates=UPDATES)
            )
            if self.client is not None:
                self.client.add_event_handler(self._on_userbot_message, events.NewMessage(outgoing=True))
        log.info("Inline-бот @%s запущен", me.username)

    async def stop(self) -> None:
        if self.client is not None:
            self.client.remove_event_handler(self._on_userbot_message)
        if self._task is not None:
            try:
                await self._dp.stop_polling()
            except RuntimeError:  # опрос ещё не начался или уже закончился
                self._task.cancel()
            await asyncio.wait({self._task}, timeout=STOP_TIMEOUT)
            if not self._task.done():
                self._task.cancel()
            elif not self._task.cancelled() and self._task.exception() is not None:
                log.error("Inline-бот завершился с ошибкой", exc_info=self._task.exception())
        if self.bot is not None:
            with contextlib.suppress(Exception):
                await self.bot.session.close()
        self.bot = self.bot_username = self.bot_id = self._dp = self._task = None
        for unit in list(self._units.values()):
            self.drop(unit)

    # --- формы ---

    def _require(self) -> None:
        if not self.ready:
            reason = f": {self.error}" if self.error else ""
            raise InlineError(f"Inline-бот не запущен{reason}")

    def new_unit(
        self,
        text: str,
        buttons: Any = None,
        *,
        stem: str | None = None,
        photo: str | None = None,
        always_allow: Any = (),
        title: str | None = None,
        description: str | None = None,
        public: bool = False,
        owner: Module | None = None,
    ) -> Unit:
        limit = MAX_CAPTION if photo else MAX_TEXT
        if len(text) > limit:
            raise InlineError(f"Текст формы длиннее {limit} символов")
        if not photo and not text.strip():
            raise InlineError("Пустой текст формы")
        self._prune()
        unit = Unit(
            id=new_id(),
            stem=stem,
            text=text,
            buttons=normalize_buttons(buttons),
            photo=photo,
            title=title,
            description=description,
            allowed=frozenset(always_allow or ()),
            public=public,
            owner=owner,
        )
        self._units[unit.id] = unit
        return unit

    def markup(
        self,
        buttons: Any,
        *,
        stem: str | None = None,
        always_allow: Any = (),
        public: bool = False,
        owner: Module | None = None,
    ) -> Any:
        """Клавиатура для сообщений, которые бот отправляет сам (``bot.send_message(..., reply_markup=...)``)."""
        self._require()
        self._prune()
        unit = Unit(
            id=new_id(),
            stem=stem,
            text="",
            buttons=normalize_buttons(buttons),
            allowed=frozenset(always_allow or ()),
            public=public,
            owner=owner,
        )
        self._units[unit.id] = unit
        return self._markup(unit)

    async def form(
        self,
        message: Any,
        text: str,
        buttons: Any = None,
        *,
        stem: str | None = None,
        photo: str | None = None,
        always_allow: Any = (),
        public: bool = False,
        owner: Module | None = None,
    ) -> InlineMessage:
        """Отправляет форму вместо своего сообщения ``message`` (или ответом на чужое)."""
        self._require()
        allowed = list(always_allow or ())
        sender = getattr(message, "sender_id", None)
        if not message.out and sender is not None:
            allowed.append(sender)  # команду вызвал другой пользователь — кнопки и ему
        unit = self.new_unit(text, buttons, stem=stem, photo=photo, always_allow=allowed, public=public, owner=owner)
        try:
            await self._send(unit, message)
        except BaseException:
            self.drop(unit)
            raise
        return InlineMessage(self, unit)

    async def _send(self, unit: Unit, message: Any) -> None:
        await transport.send(self.client, self.bot_username, unit, message)

    async def list(
        self,
        message: Any,
        pages: list[str],
        *,
        buttons: Any = None,
        stem: str | None = None,
        always_allow: Any = (),
        owner: Module | None = None,
    ) -> InlineMessage:
        """Форма со страницами: ◀ и ▶ листают ``pages`` по кругу, ``buttons`` — под навигацией."""
        if not pages:
            raise InlineError("Пустой список страниц")
        extra = normalize_buttons(buttons)
        page = 0

        def view() -> tuple[str, list]:
            return pages[page], [*self._nav(page, len(pages), turn), *extra]

        async def turn(call: InlineCall, delta: int) -> None:
            nonlocal page
            page = (page + delta) % len(pages)
            await call.edit(*view())

        return await self.form(message, *view(), stem=stem, always_allow=always_allow, owner=owner)

    async def gallery(
        self,
        message: Any,
        photos: list[str] | Callable[[], Awaitable[str]],
        caption: str | list[str] = "",
        *,
        buttons: Any = None,
        stem: str | None = None,
        always_allow: Any = (),
        owner: Module | None = None,
    ) -> InlineMessage:
        """Галерея картинок по ссылкам: список листается ◀ ▶, функция даёт новую картинку по «Ещё».

        ``caption`` — общая подпись или список подписей к картинкам списка.
        """
        extra = normalize_buttons(buttons)

        def text_for(index: int) -> str:
            return caption[index % len(caption)] if isinstance(caption, list) and caption else str(caption or "")

        if callable(photos):
            fetch = photos

            async def more(call: InlineCall) -> None:
                await call.edit(text_for(0), [[{"text": "Ещё ▶", "callback": more}], *extra], photo=await fetch())

            first = await fetch()
            return await self.form(
                message,
                text_for(0),
                [[{"text": "Ещё ▶", "callback": more}], *extra],
                photo=first,
                stem=stem,
                always_allow=always_allow,
                owner=owner,
            )

        if not photos:
            raise InlineError("Пустой список картинок")
        index = 0

        def view() -> tuple[str, list]:
            return text_for(index), [*self._nav(index, len(photos), turn), *extra]

        async def turn(call: InlineCall, delta: int) -> None:
            nonlocal index
            index = (index + delta) % len(photos)
            await call.edit(*view(), photo=photos[index])

        return await self.form(message, *view(), photo=photos[0], stem=stem, always_allow=always_allow, owner=owner)

    @staticmethod
    def _nav(current: int, total: int, turn: Callable) -> list[list[dict]]:
        if total < 2:
            return []

        async def noop(call: InlineCall) -> None:
            await call.answer()

        return [
            [
                {"text": "◀", "callback": turn, "args": (-1,)},
                {"text": f"{current + 1}/{total}", "callback": noop},
                {"text": "▶", "callback": turn, "args": (1,)},
            ]
        ]

    async def edit(self, unit: Unit, text: str | None, buttons: Any = KEEP, *, photo: str | None = None) -> None:
        self._require()
        context = current_module.get()
        new_text = unit.text if text is None else text
        if len(new_text) > (MAX_CAPTION if photo or unit.photo else MAX_TEXT):
            raise InlineError("Текст формы слишком длинный")
        target = await self._target(unit)
        if not self._available(unit):
            return
        if buttons is not KEEP and self.loader is not None and self.loader.registration(context) is not None:
            unit.owner = context
            unit.stem = context._stem
        new_buttons = unit.buttons if buttons is KEEP else normalize_buttons(buttons)
        unit.text, unit.buttons = new_text, new_buttons
        markup = self._markup(unit)

        try:
            await transport.edit(self.bot, unit, markup, target, photo)
        except TelegramBadRequest as e:
            if transport.message_missing(e):
                self.drop(unit)
            elif "not modified" not in str(e):
                raise InlineError(f"Не удалось изменить форму: {e.message}") from e

    async def _target(self, unit: Unit) -> dict[str, Any]:
        return await transport.target(unit, EDIT_WAIT)

    async def delete(self, unit: Unit) -> None:
        self.drop(unit)
        try:
            if unit.user_message is not None and self.client is not None:
                await self.client.delete_messages(unit.user_message[0], [unit.user_message[1]])
            elif unit.bot_message is not None and self.bot is not None:
                await self.bot.delete_message(*unit.bot_message)
        except MessageIdInvalidError:
            pass
        except TelegramBadRequest as error:
            if not transport.message_missing(error):
                raise

    def drop(self, unit: Unit) -> None:
        """Снимает кнопки формы и забывает её."""
        self._forms.drop(unit)

    def release(self, stem: str) -> None:
        """Модуль выгружен: его формы больше не отвечают на нажатия."""
        self._forms.release(stem)

    def _forget_keys(self, unit: Unit) -> None:
        self._forms.forget_keys(unit)

    def _prune(self) -> None:
        self._forms.prune(UNIT_TTL, MAX_UNITS)

    def _available(self, unit: Unit) -> bool:
        owner = unit.owner
        registration = self.loader.registration(owner) if self.loader is not None and owner is not None else None
        if not self._forms.active(unit, UNIT_TTL) or (owner and (registration is None or not registration.active)):
            self.drop(unit)
            return False
        return True

    # --- разметка ---

    def _markup(self, unit: Unit) -> Any:
        self._forget_keys(unit)
        rows = []
        for row in unit.buttons:
            line = []
            for button in row:
                text = button["text"]
                if "url" in button:
                    line.append(InlineKeyboardButton(text=text, url=button["url"]))
                elif "copy" in button:
                    line.append(InlineKeyboardButton(text=text, copy_text=CopyTextButton(text=str(button["copy"]))))
                elif "switch_inline_query" in button:
                    line.append(InlineKeyboardButton(text=text, switch_inline_query=str(button["switch_inline_query"])))
                elif "switch_inline_query_current_chat" in button:
                    query = str(button["switch_inline_query_current_chat"])
                    line.append(InlineKeyboardButton(text=text, switch_inline_query_current_chat=query))
                elif "input" in button:
                    key = new_id()
                    self._inputs[key] = (unit, button)
                    unit.keys.append(key)
                    line.append(InlineKeyboardButton(text=text, switch_inline_query_current_chat=f"{key} "))
                else:
                    key = BUTTON_PREFIX + new_id()
                    self._buttons[key] = (unit, button)
                    unit.keys.append(key)
                    line.append(InlineKeyboardButton(text=text, callback_data=key))
            rows.append(line)
        return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

    def _result(self, unit: Unit) -> Any:
        markup = self._markup(unit)
        if unit.photo:
            return InlineQueryResultPhoto(
                id=unit.id,
                photo_url=unit.photo,
                thumbnail_url=unit.photo,
                title=unit.title,
                description=unit.description,
                caption=unit.text or None,
                parse_mode="HTML",
                reply_markup=markup,
            )
        return InlineQueryResultArticle(
            id=unit.id,
            title=unit.title or _title(unit.text),
            description=unit.description,
            input_message_content=InputTextMessageContent(message_text=unit.text, parse_mode="HTML"),
            reply_markup=markup,
        )

    # --- обновления от бота ---

    async def _on_inline_query(self, query: Any) -> None:
        await self._events.inline_query(query)

    async def _on_chosen(self, chosen: Any) -> None:
        await self._events.chosen(chosen)

    async def _on_callback(self, query: Any) -> None:
        await self._events.callback(query)

    async def _on_userbot_message(self, event: Any) -> None:
        await self._events.userbot_message(event)

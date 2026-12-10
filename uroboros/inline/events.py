"""Route Telegram updates to inline forms and registered module handlers."""

from __future__ import annotations

import contextlib
import html
import logging
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from aiogram.types import InlineQueryResultArticle, InputTextMessageContent

from ..errors import LoadError
from .forms import FormRegistry, new_id
from .types import InlineCall, InlineQuery, Unit

if TYPE_CHECKING:
    from ..types import Module
    from .manager import InlineManager

log = logging.getLogger(__name__)

INPUT_MARKER = "✍️ Значение отправлено"
CONFIRM_TTL = 300
BUTTON_PREFIX = "u$"
STALE = "Кнопка устарела"
FOREIGN = "🔒 Эта кнопка не для вас"


class InlineEvents:
    def __init__(self, manager: InlineManager, forms: FormRegistry):
        self.manager = manager
        self.forms = forms

    def _allowed(self, unit: Unit | None, user_id: int) -> bool:
        if user_id == self.manager.owner_id or (unit is not None and (unit.public or user_id in unit.allowed)):
            return True
        loader = self.manager.loader
        return loader is not None and loader.security.is_owner(user_id)

    async def inline_query(self, query: Any) -> None:
        results: list[Any] | None = []
        if self._allowed(None, query.from_user.id):
            try:
                results = await self._inline_results(query)
            except (Exception, SystemExit):
                log.exception("Ошибка при ответе на inline-запрос %r", query.query)
        if results is not None:
            await self.manager.bot.answer_inline_query(query.id, results, cache_time=0, is_personal=True)

    async def _inline_results(self, query: Any) -> list[Any] | None:
        unit = self.forms.units.get(query.query.strip())
        if unit is not None and self.manager._available(unit):
            return [self.manager._result(unit)]

        key, _, rest = query.query.partition(" ")
        entry = self.forms.inputs.get(key)
        if entry is not None and self.manager._available(entry[0]):
            button = entry[1]
            value = rest.strip()
            return [
                InlineQueryResultArticle(
                    id=key,
                    title=str(button["input"]),
                    description=value or "Введите значение и выберите этот вариант",
                    input_message_content=InputTextMessageContent(message_text=INPUT_MARKER),
                )
            ]

        loader = self.manager.loader
        handlers = loader.inline_handlers if loader is not None else {}
        handler = handlers.get(key.lower())
        if handler is None:
            prefix = f"@{self.manager.bot_username} "
            return [
                InlineQueryResultArticle(
                    id=new_id(),
                    title=name,
                    description=h.info.doc or None,
                    input_message_content=InputTextMessageContent(
                        message_text=f"<code>{html.escape(prefix + name)}</code> {html.escape(h.info.doc)}".strip()
                    ),
                )
                for name, h in sorted(handlers.items())
                if name.startswith(key.lower())
            ][:50]

        inline_query = InlineQuery(query, rest.strip())
        assert loader is not None
        with loader.handler_context(handler.module) as active:
            if not active:
                return []
            raw = await handler.func(inline_query)
        if inline_query.answered:
            return None  # The handler answered the query itself.
        if raw is None:
            return []
        items = [raw] if isinstance(raw, dict) else list(raw)
        results = []
        for item in items[:50]:
            unit = self.manager.new_unit(
                str(item.get("message", "")),
                item.get("buttons"),
                stem=handler.module._stem,
                photo=item.get("photo"),
                public=bool(item.get("public")),
                title=item.get("title"),
                description=item.get("description"),
                owner=handler.module,
            )
            results.append(self.manager._result(unit))
        return results

    async def chosen(self, chosen: Any) -> None:
        if not self._allowed(None, chosen.from_user.id):
            return
        unit = self.forms.units.get(chosen.result_id)
        if unit is not None and self.manager._available(unit):
            unit.inline_message_id = chosen.inline_message_id or unit.inline_message_id
            unit.ready.set()
            return

        entry = self.forms.inputs.get(chosen.result_id)
        if entry is None:
            return
        unit, button = entry
        key, _, value = chosen.query.partition(" ")
        value = value.strip()
        if key != chosen.result_id or not value:
            return
        if not self.manager._available(unit) or not self._allowed(unit, chosen.from_user.id):
            return
        call = InlineCall(self.manager, unit)
        invoke = partial(button["handler"], call, value, *button.get("args", ()), **button.get("kwargs", {}))
        await self._guard(call, invoke, f"обработчике ввода «{button['text']}»", unit.owner)

    async def callback(self, query: Any) -> None:
        data = query.data or ""
        entry = self.forms.buttons.get(data)
        if entry is not None:
            unit, button = entry
            call = InlineCall(self.manager, unit, query)
            if not self.manager._available(unit):
                await call.answer(STALE)
                return
            if not self._allowed(unit, query.from_user.id):
                await call.answer(FOREIGN, show_alert=True)
                return
            message = getattr(query, "message", None)
            bot_message = (message.chat.id, message.message_id) if message is not None else None
            deadline = button.get("_deadline")
            if deadline is not None:
                if (unit.inline_message_id is not None and unit.inline_message_id != query.inline_message_id) or (
                    unit.bot_message is not None and unit.bot_message != bot_message
                ):
                    await call.answer(STALE)
                    return
                if deadline <= time.monotonic():
                    self.forms.consume(unit, button)
                    await call.answer(STALE)
                    return
                if button.get("_initiator") != query.from_user.id:
                    await call.answer(FOREIGN, show_alert=True)
                    return
                self.forms.consume(unit, button)
            if query.inline_message_id:
                unit.inline_message_id = query.inline_message_id
                unit.ready.set()
            elif unit.bot_message is None:
                unit.bot_message = bot_message
            if "data" in button:
                await self._dispatch_data(query, str(button["data"]), unit)
            else:
                await self._press(call, button)
            return

        if data.startswith(BUTTON_PREFIX):
            await self._reply(query, STALE)
            return
        await self._dispatch_data(query, data)

    async def _dispatch_data(self, query: Any, data: str, unit: Unit | None = None) -> None:
        loader = self.manager.loader
        handlers = [h for h in loader.callback_handlers if h.matches(data)] if loader is not None else []
        if not handlers:
            await self._reply(query, STALE)
            return
        if not self._allowed(unit, query.from_user.id):
            await self._reply(query, FOREIGN, show_alert=True)
            return
        call = InlineCall(self.manager, unit or self._unit_for_query(query, handlers[0].module), query, data=data)
        for handler in handlers:
            await self._guard(
                call, partial(handler.func, call), f"@callback_handler модуля {handler.module.name}", handler.module
            )
        await call.answer()

    async def _reply(self, query: Any, text: str, *, show_alert: bool = False) -> None:
        call = InlineCall(self.manager, Unit(id="", stem=None, text="", buttons=[]), query)
        await call.answer(text, show_alert=show_alert)

    def _unit_for_query(self, query: Any, owner: Module) -> Unit:
        """Associate raw callback data with a message so the handler can edit it."""
        message = getattr(query, "message", None)
        bot_message = (message.chat.id, message.message_id) if message is not None else None
        for unit in tuple(self.forms.units.values()):
            if not self.manager._available(unit):
                continue
            if query.inline_message_id and unit.inline_message_id == query.inline_message_id:
                return unit
            if bot_message is not None and unit.bot_message == bot_message:
                return unit
        self.manager._prune()
        unit = Unit(
            id=new_id(),
            stem=owner._stem,
            text=getattr(message, "html_text", None) or "",
            buttons=[],
            inline_message_id=query.inline_message_id,
            bot_message=bot_message,
            owner=owner,
        )
        self.forms.units[unit.id] = unit
        return unit

    async def _press(self, call: InlineCall, button: dict) -> None:
        if button.get("action") == "close":
            await self._guard(call, call.delete, "закрытии формы", call.unit.owner)
        elif button.get("confirm"):
            await self._guard(call, partial(self._ask_confirm, call, button), "подтверждении", call.unit.owner)
        else:
            callback = button["callback"]
            invoke = partial(callback, call, *button.get("args", ()), **button.get("kwargs", {}))
            await self._guard(call, invoke, f"кнопке «{button['text']}»", call.unit.owner)
        await call.answer()

    async def _ask_confirm(self, call: InlineCall, button: dict) -> None:
        unit = call.unit
        saved_text, saved_buttons = unit.text, unit.buttons
        question = button["confirm"] if isinstance(button["confirm"], str) else "Вы уверены?"
        original = {k: v for k, v in button.items() if k != "confirm"}

        async def yes(call: InlineCall) -> None:
            unit.text, unit.buttons = saved_text, saved_buttons
            callback = original["callback"]
            await callback(call, *original.get("args", ()), **original.get("kwargs", {}))
            if not call.edited and call.unit.id in self.forms.units:
                await call.edit(saved_text, saved_buttons)

        async def no(call: InlineCall) -> None:
            await call.edit(saved_text, saved_buttons)

        assert call.from_user is not None
        confirm = {
            "text": "✅ Да",
            "callback": yes,
            "_initiator": call.from_user.id,
            "_deadline": time.monotonic() + CONFIRM_TTL,
            "_confirm_group": object(),
        }
        cancel = {**confirm, "text": "✖️ Отмена", "callback": no}
        await call.edit(question, [[confirm, cancel]])

    async def _guard(
        self, call: InlineCall, invoke: Callable[[], Awaitable[Any]], where: str, owner: Module | None
    ) -> None:
        try:
            loader = self.manager.loader
            scope = (
                loader.handler_context(owner)
                if loader is not None and owner is not None
                else contextlib.nullcontext(owner is None)
            )
            with scope as active:
                if active:
                    await invoke()
        except LoadError as e:
            await call.answer(str(e)[:200], show_alert=True)
        except (Exception, SystemExit):
            log.exception("Ошибка в %s", where)
            await call.answer("❌ Ошибка, подробности в логах (.logs)", show_alert=True)

    async def userbot_message(self, event: Any) -> None:
        """Remove the service message Telegram sends when it accepts form input."""
        message = event.message
        bot_id = self.manager.bot_id
        if bot_id is not None and message.via_bot_id == bot_id and message.raw_text == INPUT_MARKER:
            with contextlib.suppress(Exception):
                await message.delete()

"""Создание клиента Telethon."""

from __future__ import annotations

import inspect
import logging
import sys
from copy import copy

from telethon import TelegramClient

from . import __version__
from .config import Config
from .guard import Guard
from .ratelimit import RateLimiter, current_module

log = logging.getLogger(__name__)


class UroborosClient(TelegramClient):
    """TelegramClient, который защищает аккаунт от сторонних модулей: флуд запросами, опасные запросы, сессия."""

    limiter: RateLimiter | None = None
    guard: Guard | None = None

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        if self.guard is not None:
            self.guard.check_request(request)
        module = current_module.get()
        if module is not None and self.limiter is not None:
            self.limiter.check(module, len(request) if isinstance(request, list) else 1)
        return await super().__call__(request, ordered, flood_sleep_threshold)

    def add_event_handler(self, callback, event=None):
        module = current_module.get()
        loader = self.guard.loader if self.guard is not None else None
        if loader is None or module is None:
            return super().add_event_handler(callback, event)
        registration = loader.registration(module)
        if registration is None or not registration.active:
            return None

        def scope_filter(original):
            async def checked(event):
                try:
                    with loader.handler_context(module) as active:
                        if active:
                            result = original(event)
                            return await result if inspect.isawaitable(result) else result
                except (Exception, SystemExit):
                    log.exception("Ошибка в фильтре Telethon модуля %s", module.name)
                return False

            return checked

        async def wrapped(event):
            try:
                with loader.handler_context(module) as active:
                    if active:
                        result = callback(event)
                        if inspect.isawaitable(result):
                            await result
            except SystemExit:
                log.exception("Ошибка в обработчике Telethon модуля %s", module.name)

        wrapped._uroboros_callback = callback
        wrapped._uroboros_module = module
        start = len(self._event_builders)
        super().add_event_handler(callback, event)
        for index in range(start, len(self._event_builders)):
            builder, _ = self._event_builders[index]
            isolated = copy(builder)
            isolated.filter = scope_filter(isolated.filter)
            self._event_builders[index] = (isolated, wrapped)

    def remove_event_handler(self, callback, event=None):
        removed = super().remove_event_handler(callback, event)
        for _, wrapped in self._event_builders[:]:
            if getattr(wrapped, "_uroboros_callback", None) == callback:
                removed += super().remove_event_handler(wrapped, event)
        return removed

    def list_event_handlers(self):
        return [(getattr(cb, "_uroboros_callback", cb), event) for cb, event in super().list_event_handlers()]

    def _remove_module_handlers(self, module):
        for _, handler in self._event_builders[:]:
            if getattr(handler, "_uroboros_module", None) is module:
                super().remove_event_handler(handler)

    @property
    def session(self):
        # Telethon обращается к сессии постоянно, поэтому проверка дешёвая: только имя модуля вызывающего кода.
        if self.guard is not None:
            self.guard.check_session_access(sys._getframe(1).f_globals.get("__name__", ""))
        return self._uroboros_session

    @session.setter
    def session(self, value):
        self._uroboros_session = value

    # --- совместимость с Hikka-TL: модули Hikka передают параметры кеша (exp, force) ---

    async def get_entity(self, entity, exp=None, force=False):
        return await super().get_entity(entity)

    async def force_get_entity(self, entity):
        return await super().get_entity(entity)

    async def get_perms_cached(self, entity, user=None, exp=None, force=False):
        return await self.get_permissions(entity, user)

    async def get_fullchannel(self, entity, exp=None, force=False):
        from telethon.tl.functions.channels import GetFullChannelRequest

        return await self(GetFullChannelRequest(entity))

    async def get_fulluser(self, entity, exp=None, force=False):
        from telethon.tl.functions.users import GetFullUserRequest

        return await self(GetFullUserRequest(entity))


def make_client(config: Config) -> UroborosClient:
    return UroborosClient(
        str(config.session_path),
        config.api_id,
        config.api_hash,
        device_model="Uroboros",
        app_version=__version__,
    )


async def login(client: TelegramClient) -> None:
    """Интерактивный логин в консоли: номер, код, пароль 2FA."""
    await client.start(
        phone=lambda: input("Номер телефона (+7...): ").strip(),
        code_callback=lambda: input("Код из Telegram: ").strip(),
    )

"""Short-lived, single-use text confirmations for the built-in commands."""

import secrets
import time
from typing import Any


class Confirmations:
    def __init__(self) -> None:
        self._pending: dict[str, tuple[tuple, str, float, Any]] = {}

    @staticmethod
    def requester(message, account: int | None) -> tuple:
        return message.chat_id, account if message.out else message.sender_id

    def issue(self, action: str, requester: tuple, payload: Any) -> str:
        token = secrets.token_hex(8)
        self._pending[action] = (requester, token, time.monotonic() + 300, payload)
        return token

    def consume(self, action: str, requester: tuple, token: str) -> Any:
        pending = self._pending.get(action)
        if pending is None:
            return None
        owner, expected, deadline, payload = pending
        if time.monotonic() >= deadline:
            del self._pending[action]
            return None
        if owner != requester or expected != token:
            return None
        del self._pending[action]
        return payload

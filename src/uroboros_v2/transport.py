from typing import Protocol

from .models import Action, MessageEvent


class ActionRejected(Exception):
    """The transport established that the action made no change."""


class RetryAfter(Exception):
    """The transport rejected the action and has requested a delay."""

    def __init__(self, seconds: int):
        super().__init__(seconds)
        self.seconds = seconds


class Transport(Protocol):
    async def execute(self, event: MessageEvent | None, action: Action) -> None: ...

"""Registry for inline forms and their expiring action keys."""

from __future__ import annotations

import secrets
import time
from typing import Any

from .types import Unit


def new_id() -> str:
    return secrets.token_urlsafe(8)


class FormRegistry:
    def __init__(self) -> None:
        self.units: dict[str, Unit] = {}
        self.buttons: dict[str, tuple[Unit, dict[str, Any]]] = {}
        self.inputs: dict[str, tuple[Unit, dict[str, Any]]] = {}

    def forget_keys(self, unit: Unit) -> None:
        for key in unit.keys:
            self.buttons.pop(key, None)
            self.inputs.pop(key, None)
        unit.keys.clear()

    def drop(self, unit: Unit) -> None:
        if self.units.get(unit.id) is unit:
            del self.units[unit.id]
        self.forget_keys(unit)

    def consume(self, unit: Unit, action: dict[str, Any]) -> None:
        """Retire an action and its alternatives, including on the next render."""
        group = action.get("_confirm_group")
        retired = {id(action)}
        for row in unit.buttons:
            if group is not None:
                retired.update(id(button) for button in row if button.get("_confirm_group") is group)
        remaining = [[button for button in row if id(button) not in retired] for row in unit.buttons]
        unit.buttons = [row for row in remaining if row]
        for key in unit.keys[:]:
            entry = self.buttons.get(key)
            if entry is not None and id(entry[1]) in retired:
                del self.buttons[key]
                unit.keys.remove(key)

    def release(self, stem: str) -> None:
        for unit in tuple(self.units.values()):
            if unit.stem == stem:
                self.drop(unit)

    def prune(self, ttl: int, limit: int) -> None:
        deadline = time.monotonic() - ttl
        for unit in tuple(self.units.values()):
            if unit.created <= deadline:
                self.drop(unit)
        while len(self.units) >= limit:
            self.drop(next(iter(self.units.values())))

    def active(self, unit: Unit, ttl: int) -> bool:
        return self.units.get(unit.id) is unit and time.monotonic() - unit.created < ttl

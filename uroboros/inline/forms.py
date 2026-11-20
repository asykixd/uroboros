"""Registry for inline forms and their expiring action keys."""

from __future__ import annotations

import time
from typing import Any

from .types import Unit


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

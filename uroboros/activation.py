"""Plan local extension activation before changing the live registry."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .decorators import COMMAND_ATTR, INLINE_ATTR
from .errors import LoadError
from .extension_source import make_stem, same_module_url

if TYPE_CHECKING:
    from .loader import Loader
    from .types import Module


def collect_handlers(inst: Module, attr: str) -> list[tuple[Any, Callable[..., Awaitable[Any]]]]:
    found = []
    for name in dir(type(inst)):
        func = getattr(type(inst), name, None)
        info = getattr(func, attr, None)
        if info is not None:
            found.append((info, getattr(inst, name)))
    return found


def replacement_stem(origin: str, installed: Mapping[str, str]) -> str | None:
    """Find the existing file for a remote update even when its classes were renamed."""
    if not origin.startswith("https://"):
        return None
    matches = [stem for stem, old_origin in installed.items() if same_module_url(origin, old_origin)]
    return matches[0] if len(matches) == 1 else None


def _free_stem(name: str, candidate_names: set[str], loader: Loader, builtin_dir: Path) -> str:
    base = make_stem(name)
    if not base.strip("_"):
        base = "module"
    taken = {mod._stem for mod in loader.modules.values() if mod.name.lower() not in candidate_names}
    taken.update(path.stem for path in builtin_dir.glob("*.py"))
    stem, number = base, 2
    while stem in taken:
        stem, number = f"{base}_{number}", number + 1
    return stem


def plan_activation(
    loader: Loader, instances: list[Module], stem: str | None, *, builtin: bool, builtin_dir: Path
) -> tuple[str, set[str]]:
    """Choose the source name and validate replacements and handler conflicts."""
    names: set[str] = set()
    for inst in instances:
        name = inst.name.lower()
        if name in names:
            raise LoadError(f"Имя модуля {inst.name} повторяется в одном файле")
        names.add(name)
    stem = stem or _free_stem(instances[0].name, names, loader, builtin_dir)

    replaced = {stem} if stem in loader._sources else set()
    for inst in instances:
        old = loader.get_module(inst.name)
        if old is None:
            continue
        if old.is_builtin and not builtin:
            raise LoadError(f"Нельзя заменить встроенный модуль {old.name}")
        replaced.add(old._stem)
    if not builtin and any(mod.is_builtin and mod._stem in replaced for mod in loader.modules.values()):
        raise LoadError("Нельзя заменить встроенный файл модуля")

    taken = {
        name: cmd.module.name
        for cmd in loader.commands.values()
        if cmd.module._stem not in replaced
        for name in (cmd.name, *cmd.info.aliases)
    }
    taken_inline = {
        name: handler.module.name
        for name, handler in loader.inline_handlers.items()
        if handler.module._stem not in replaced
    }
    for inst in instances:
        for info, _ in collect_handlers(inst, COMMAND_ATTR):
            for name in (info.name, *info.aliases):
                if name in taken:
                    raise LoadError(f"Команда {name} уже занята модулем {taken[name]}")
                taken[name] = inst.name
    for inst in instances:
        for info, _ in collect_handlers(inst, INLINE_ATTR):
            if info.name in taken_inline:
                raise LoadError(f"Inline-команда {info.name} уже занята модулем {taken_inline[info.name]}")
            taken_inline[info.name] = inst.name
    return stem, replaced

"""Загрузка, выгрузка и реестр модулей."""

from __future__ import annotations

import asyncio
import itertools
import logging
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from . import artifacts, download, github, hikka, scan, utils, worker_runtime
from .activation import collect_handlers, plan_activation, replacement_stem
from .client import UroborosClient
from .database import LOADER_OWNER, Database, ModuleDB
from .decorators import (
    CALLBACK_ATTR,
    COMMAND_ATTR,
    INLINE_ATTR,
    WATCHER_ATTR,
    CallbackHandlerInfo,
    CommandInfo,
    InlineHandlerInfo,
    WatcherInfo,
)
from .errors import LoadError
from .extension_source import (
    check_core_version,
    check_packages,
    check_requires,
    lib_file_name,
    parse_meta,
    parse_permissions,
    parse_requires_modules,
    same_module_url,
    source_hash,
)
from .extension_source import (
    missing_packages as missing_packages,
)
from .extension_source import (
    parse_requires as parse_requires,
)
from .extension_source import (
    version_tuple as version_tuple,
)
from .guard import Guard
from .hikka import aliases as hikka_aliases
from .inline import Inline
from .loops import LOOP_ATTR, STOP_TIMEOUT, Loop
from .ratelimit import RateLimiter, current_module, module_context
from .security import Security
from .stats import Stats
from .types import Library, Module, ModuleConfig, Strings

if TYPE_CHECKING:
    from telethon import TelegramClient

    from .dispatcher import Dispatcher
    from .inline import InlineManager

log = logging.getLogger(__name__)

BUILTIN_DIR = Path(__file__).parent / "modules"

Handler = Callable[[Any], Awaitable[Any]]


@dataclass
class Command:
    info: CommandInfo
    func: Handler
    module: Module

    @property
    def name(self) -> str:
        return self.info.name


@dataclass
class Watcher:
    info: WatcherInfo
    func: Handler
    module: Module

    def matches(self, message: Any) -> bool:
        if self.info.only_outgoing and not message.out:
            return False
        if self.info.only_incoming and message.out:
            return False
        return self.info.filter is None or bool(self.info.filter(message))


@dataclass
class InlineHandler:
    info: InlineHandlerInfo
    func: Handler
    module: Module


@dataclass
class CallbackHandler:
    info: CallbackHandlerInfo
    func: Handler
    module: Module

    def matches(self, data: str) -> bool:
        return self.info.prefix is None or data.startswith(self.info.prefix)


class MissingModulesError(LoadError):
    """The module needs other modules that aren't installed: install them first (``.dlm`` does it itself)."""

    def __init__(self, urls: list[str]):
        self.urls = urls
        super().__init__(f"Модулю нужны другие модули, сначала установите их: {', '.join(urls)}")


@dataclass
class PendingModule:
    """Модуль, код которого ещё исполняется при загрузке: для защиты и лимитов это сторонний модуль."""

    name: str
    _stem: str | None
    is_builtin: bool = False
    _permissions: set[str] | None = None  # declared with # meta permissions; None: no header


@dataclass
class LoadedLib:
    obj: Any  # экземпляр Library или Python-модуль
    modname: str
    users: dict[int, Module]
    digest: str
    pin: str | None
    owner: Module
    pending_db: ModuleDB | None


@dataclass
class Registration:
    stem: str
    digest: str
    builtin: bool
    active: bool = True
    staged: bool = False


def _reason(error: BaseException) -> str:
    return str(error) if isinstance(error, LoadError) else repr(error)


class Loader:
    def __init__(self, client: TelegramClient | None, db: Database, modules_dir: Path):
        self.client = client
        self.db = db
        self.modules_dir = modules_dir
        self.extension_mode = "compatibility"
        self.worker_image = worker_runtime.BASE_IMAGE
        self._mutation = asyncio.Lock()
        self.dispatcher: Dispatcher | None = None
        self.inline: InlineManager | None = None
        self.security = Security(db)
        self.ratelimit = RateLimiter(db)
        self.stats = Stats()
        self.guard = Guard(self, modules_dir.parent)

        self.modules: dict[str, Module] = {}  # имя в нижнем регистре → модуль
        self.commands: dict[str, Command] = {}  # основное имя → команда
        self.command_aliases: dict[str, str] = {}  # алиас из @command → основное имя
        self.watchers: list[Watcher] = []
        self.inline_handlers: dict[str, InlineHandler] = {}  # имя → обработчик @бот <имя>
        self.callback_handlers: list[CallbackHandler] = []
        self.libs: dict[str, dict[tuple[bool, frozenset[str] | None], LoadedLib]] = {}
        self._staged_libs: dict[str, tuple[str, str | None]] = {}
        self._lib_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._sources: dict[str, tuple[str, str, str | None]] = {}  # stem → (исходник, origin, filename)
        self._registrations: dict[int, Registration] = {}
        self._handler_tasks: dict[int, dict[asyncio.Task, int]] = {}
        # For .doctor: why load_all skipped a file, and files edited outside Uroboros since install.
        self.failures: dict[str, str] = {}
        self.tampered: set[str] = set()
        self._counter = itertools.count()

    # --- поиск ---

    def get_module(self, name: str) -> Module | None:
        return self.modules.get(name.lower())

    def get_command(self, name: str) -> Command | None:
        name = name.lower()
        return self.commands.get(name) or self.commands.get(self.command_aliases.get(name, ""))

    def module_commands(self, module: Module) -> list[Command]:
        return [cmd for cmd in self.commands.values() if cmd.module is module]

    def registration(self, module: Any) -> Registration | None:
        return self._registrations.get(id(module))

    @contextmanager
    def handler_context(self, module: Module | None) -> Iterator[bool]:
        if module is None:
            with module_context(None):
                yield True
            return
        registration = self.registration(module)
        if registration is None or not registration.active or registration.staged:
            yield False
            return
        task = asyncio.current_task()
        tasks = self._handler_tasks.setdefault(id(module), {})
        if task is not None:
            tasks[task] = tasks.get(task, 0) + 1
        try:
            with module_context(module):
                yield True
        finally:
            if task is not None:
                tasks[task] -= 1
                if not tasks[task]:
                    del tasks[task]

    # --- язык интерфейса ---

    @property
    def language(self) -> str:
        return utils.get_language(self.db)

    def _localized(self, inst: Module) -> dict[str, str]:
        """``strings`` with ``strings_<lang>`` on top, as in Hikka: missing keys fall back to ``strings``."""
        return {**inst._strings_base, **(getattr(inst, f"strings_{self.language}", None) or {})}

    def apply_language(self) -> None:
        """Re-resolves ``self.strings`` of loaded modules after ``.lang`` changed the language."""
        for inst in self.modules.values():
            inst.strings = type(inst.strings)(self._localized(inst))  # type: ignore[misc]  # per-instance wrapper

    def command_doc(self, command: Command) -> str:
        """Command description in the current language: ``_cmd_doc_<name>`` from strings, else the docstring."""
        return command.module.strings.get(f"_cmd_doc_{command.name}") or command.info.doc

    def module_doc(self, module: Module) -> str:
        """Module description in the current language: ``_cls_doc`` from strings, else the class docstring."""
        return module.strings.get("_cls_doc") or (type(module).__doc__ or "").strip()

    def installed(self) -> dict[str, str]:
        """Сторонние модули: имя файла (stem) → источник (URL или file:...)."""
        return self.db.get(LOADER_OWNER, "installed", {})

    # --- загрузка ---

    async def load_all(self) -> None:
        artifacts.recover(self.modules_dir, self.db)
        for path in sorted(BUILTIN_DIR.glob("*.py")):
            if path.name.startswith("_"):
                continue
            try:
                await self.load_source(path.read_text("utf-8"), origin="builtin", stem=path.stem, filename=str(path))
            except Exception as e:
                log.exception("Не удалось загрузить встроенный модуль %s", path.stem)
                self.failures[path.stem] = _reason(e)

        self.db.set(LOADER_OWNER, "trusted", self.guard.trust_hashes())
        hashes = self.db.get(LOADER_OWNER, "hashes", {})
        for stem, origin in self.installed().items():
            try:
                path = artifacts.source_path(self.modules_dir, stem)
                if not path.exists():
                    log.warning("Файл модуля %s пропал, пропускаю", path)
                    self.failures[stem] = "файл модуля пропал"
                    continue
                if not isinstance(origin, str) or origin == "builtin" or (BUILTIN_DIR / path.name).exists():
                    raise LoadError("Недопустимая запись о стороннем модуле")
                source = path.read_bytes().decode("utf-8")
                if not self._check_hash(stem, source, hashes):
                    continue
                await self.load_source(source, origin=origin, stem=stem, filename=str(path))
            except Exception as e:
                log.exception("Не удалось загрузить модуль %s", stem)
                self.failures[stem] = _reason(e)
        log.info("Загружено модулей: %d, команд: %d", len(self.modules), len(self.commands))

    def _check_hash(self, stem: str, source: str, hashes: dict[str, str]) -> bool:
        """Every loaded file must match the hash written by an approved install."""
        digest = source_hash(source)
        if hashes.get(stem) == digest:
            return True
        self.tampered.add(stem)
        reason = "нет одобренного SHA-256" if stem not in hashes else "файл изменён не через Uroboros"
        self.failures[stem] = f"{reason}. Переустановите модуль"
        log.warning("Модуль %s: %s. Переустановите модуль", stem, reason)
        return False

    async def load_source(
        self,
        source: str,
        *,
        origin: str,
        stem: str | None = None,
        filename: str | None = None,
    ) -> list[Module]:
        if self.guard.restricted(current_module.get()):
            raise LoadError("Загружать модули может только ядро или доверенный модуль")
        instances, _ = await self._load(source, origin=origin, stem=stem, filename=filename)
        return instances

    async def install(self, source: str, origin: str, *, force: bool = False, pin: str | None = None) -> list[Module]:
        """Загружает сторонний модуль и сохраняет его, чтобы он грузился после рестарта.

        Модуль с опасным кодом (``scan``) ставится только с ``force=True`` — после явного подтверждения.
        ``origin`` — откуда брать обновления, ``pin`` — ссылка на ту же версию в конкретном коммите (GitHub).
        Модули из ``# requires_module:`` должны быть уже установлены, иначе ``MissingModulesError``.
        """
        return await self.install_many([(source, origin, pin)], force=force)

    async def install_many(self, candidates: list[tuple[str, str, str | None]], *, force: bool = False) -> list[Module]:
        """Activate dependency-ordered sources and publish the batch as one change."""
        if self.guard.restricted(current_module.get()):
            raise LoadError("Для установки модуля требуется разрешение владельца")
        for source, origin, _ in candidates:
            if origin == "builtin":
                raise LoadError("Установка расширения с системным источником запрещена")
            report = scan.scan(source)
            if report.dangerous and not force:
                raise scan.UnsafeModuleError(report)
        if not candidates:
            return []
        async with self._mutation:
            return await self._install_many(candidates)

    async def _install_many(self, candidates: list[tuple[str, str, str | None]]) -> list[Module]:
        previous = self._sources.copy()
        failures = self.failures.copy()
        installed = self.installed()
        pending: list[tuple[str, str, str, str | None, set[str]]] = []
        changes: dict[tuple[str, str], bytes | None] = {}
        active: dict[str, list[Module]] = {}

        def record() -> None:
            for entry in pending:
                self._record_install(*entry)
            for group in active.values():
                for inst in group:
                    inst.db.persist()
                    if isinstance(inst, worker_runtime.WorkerModule):
                        inst.persist()

        try:
            current_origins = installed.copy()
            current_pins = self.pins()
            for source, origin, pin in candidates:
                available = [*current_origins.values(), *current_pins.values()]
                missing = [
                    url
                    for url in parse_requires_modules(source)
                    if not any(same_module_url(url, other) for other in available)
                ]
                if missing:
                    raise MissingModulesError(missing)
                stem = replacement_stem(origin, current_origins)
                instances, replaced = await self._load(source, origin=origin, stem=stem, stage=True)
                stem = instances[0]._stem
                pending.append((stem, source, origin, pin, replaced))
                for old in replaced - {stem}:
                    changes["module", old] = None
                    active.pop(old, None)
                    current_origins.pop(old, None)
                    current_pins.pop(old, None)
                current_origins[stem] = origin
                current_pins.pop(stem, None)
                if pin:
                    current_pins[stem] = pin
                changes["module", stem] = source.encode("utf-8")
                first = stem not in installed and stem not in active
                active[stem] = instances
                if first:
                    await self._first_install(instances)
            self._publish_artifacts(changes, record, self._staged_libs)
        except BaseException:
            for stem in reversed(active):
                await self.unload_stem(stem)
            self._staged_libs.clear()
            await self._reload_previous(
                {stem: entry for stem, entry in previous.items() if self._sources.get(stem) is not entry}
            )
            for _, stem in changes:
                if stem in failures:
                    self.failures[stem] = failures[stem]
            raise
        finally:
            self._staged_libs.clear()
        self.tampered.difference_update(stem for _, stem in changes)
        instances = [inst for group in active.values() for inst in group]
        for inst in instances:
            inst.db.publish()
            if isinstance(inst, worker_runtime.WorkerModule):
                inst.publish()
            self._start_handlers(inst)
        return instances

    async def _first_install(self, instances: list[Module]) -> None:
        for inst in instances:
            try:
                with module_context(inst):
                    await inst.on_dlmod()
            except (Exception, SystemExit) as error:
                log.exception("Ошибка в on_dlmod модуля %s", inst.name)
                detail = str(error) if isinstance(error, LoadError) else repr(error)
                raise LoadError(f"Ошибка при первой настройке модуля {inst.name}: {detail}") from error

    def _record_install(self, stem: str, source: str, origin: str, pin: str | None, replaced: set[str]) -> None:
        installed = self.installed()
        for old_stem in replaced - {stem}:
            installed.pop(old_stem, None)
        installed[stem] = origin
        self.db.set(LOADER_OWNER, "installed", installed)
        hashes = self.db.get(LOADER_OWNER, "hashes", {})
        for old_stem in replaced - {stem}:
            hashes.pop(old_stem, None)
        hashes[stem] = source_hash(source)
        self.db.set(LOADER_OWNER, "hashes", hashes)
        pins = self.db.get(LOADER_OWNER, "pins", {})
        for old_stem in replaced | {stem}:
            pins.pop(old_stem, None)
        if pin:
            pins[stem] = pin
        self.db.set(LOADER_OWNER, "pins", pins)
        for old_stem in replaced - {stem}:
            self.guard.set_trusted(old_stem, False)
        if self.guard.trust_hashes().get(stem) != hashes[stem]:
            self.guard.set_trusted(stem, False)

    def missing_modules(self, source: str) -> list[str]:
        """URLs from ``# requires_module:`` that no installed module was downloaded from."""
        origins = [*self.installed().values(), *self.pins().values()]
        return [url for url in parse_requires_modules(source) if not any(same_module_url(url, o) for o in origins)]

    def pins(self) -> dict[str, str]:
        """Сторонние модули с GitHub: stem → ссылка на установленную версию в конкретном коммите."""
        return self.db.get(LOADER_OWNER, "pins", {})

    def isolated(self, source: str) -> bool:
        return self.extension_mode == "isolated" or parse_meta(source).get("runtime") == "isolated"

    async def _load(
        self,
        source: str,
        *,
        origin: str,
        stem: str | None = None,
        filename: str | None = None,
        stage: bool = False,
    ) -> tuple[list[Module], set[str]]:
        builtin = origin == "builtin"
        check_core_version(source)
        meta = parse_meta(source)
        permissions = parse_permissions(source)
        if not builtin and self.isolated(source):
            check_requires(source)
            if hikka.is_hikka(source) or parse_requires_modules(source):
                raise LoadError("Для Hikka и зависимостей requires_module нужен режим --extensions compatibility")
            capability = meta.get("broker", "")
            if capability not in ("", "reply"):
                raise LoadError("Допустимая возможность изолированного модуля: # meta broker: reply")
            worker = await worker_runtime.load(source, self.worker_image, can_reply=capability == "reply")
            try:
                result = await self._activate([worker], source, origin, stem, filename, meta, permissions, stage=stage)
                if not stage:
                    worker.persist()
                    worker.publish()
                return result
            except BaseException:
                if self.registration(worker) is not None:
                    await self.unload_stem(worker._stem)
                await worker.worker.close()
                raise

        package = None
        if builtin:
            modname = f"uroboros.modules.{stem}"
        elif hikka.is_hikka(source):
            hikka.check_supported(source)
            package = hikka.PACKAGE
            modname = f"{package}.{stem or 'module'}_{next(self._counter)}"
        else:
            modname = f"uroboros.ext.{stem or 'module'}_{next(self._counter)}"

        if not builtin:
            check_packages(source)
        try:
            code = compile(source, filename or f"<{origin}>", "exec")
        except SyntaxError as e:
            raise LoadError(f"Синтаксическая ошибка: {e}") from e

        digest = source_hash(source)
        trusted = builtin or (stem is not None and self.guard.trust_hashes().get(stem) == digest)
        # Код модуля на верхнем уровне и в __init__ ограничен так же, как его команды.
        with module_context(
            None if trusted else PendingModule(stem or modname.rsplit(".", 1)[-1], stem, _permissions=permissions)
        ):
            pymod = self._exec(code, modname, package)
            if package is not None:
                meta = {**hikka.module_meta(pymod), **meta}
            classes = [
                obj
                for obj in vars(pymod).values()
                if isinstance(obj, type) and issubclass(obj, Module) and obj is not Module and obj.__module__ == modname
            ]
            if not classes:
                sys.modules.pop(modname, None)
                raise LoadError("В файле нет ни одного класса-наследника Module")
            try:
                instances = [cls() for cls in classes]
            except (Exception, SystemExit) as e:
                sys.modules.pop(modname, None)
                if isinstance(e, LoadError):
                    raise
                raise LoadError(f"Ошибка при создании модуля: {e!r}") from e
        try:
            return await self._activate(instances, source, origin, stem, filename, meta, permissions, stage=stage)
        except BaseException:
            sys.modules.pop(modname, None)
            raise

    async def _activate(
        self,
        instances: list[Module],
        source: str,
        origin: str,
        stem: str | None,
        filename: str | None,
        meta: dict[str, str],
        permissions: set[str] | None,
        *,
        stage: bool,
    ) -> tuple[list[Module], set[str]]:
        builtin = origin == "builtin"
        digest = source_hash(source)
        stem, replaced = plan_activation(self, instances, stem, builtin=builtin, builtin_dir=BUILTIN_DIR)

        previous = {old: self._sources[old] for old in replaced if old in self._sources} if not stage else {}
        for old_stem in replaced:
            await self.unload_stem(old_stem)

        try:
            for inst in instances:
                inst._stem = stem
                inst._origin = origin
                inst._meta = meta
                inst._permissions = permissions
                inst._strings_base = dict(inst.strings)
                inst.strings = Strings(self._localized(inst))  # type: ignore[misc]  # per-instance wrapper
                inst.client = self.client
                inst.loader = self
                inst.db = ModuleDB(self.db, inst.name, staged=stage)
                inst.inline = Inline(self, inst)
                inst._loops = []
                self._registrations[id(inst)] = Registration(stem, digest, builtin, staged=stage)
                try:
                    with module_context(inst):
                        if isinstance(inst.config, ModuleConfig):
                            inst.config._bind(inst.db)
                        inst._bind(self)
                        self._register(inst)
                except BaseException:
                    if self.get_module(inst.name) is not inst:
                        self._remove_event_handlers(inst)
                        self._registrations.pop(id(inst), None)
                    raise

            for inst in instances:
                try:
                    with module_context(inst):
                        await inst.on_load()
                except (Exception, SystemExit) as e:
                    log.exception("Ошибка в on_load модуля %s", inst.name)
                    detail = str(e) if isinstance(e, LoadError) else repr(e)
                    raise LoadError(f"Ошибка при запуске модуля {inst.name}: {detail}") from e
        except BaseException as e:
            await self.unload_stem(stem)
            await self._reload_previous(previous)
            if isinstance(e, LoadError) or not isinstance(e, (Exception, SystemExit)):
                raise
            raise LoadError(f"Не удалось подключить модуль: {e!r}") from e
        self._sources[stem] = (source, origin, filename)
        self.failures.pop(stem, None)

        for inst in instances:
            if not stage:
                self._start_handlers(inst)
            log.info("Загружен модуль %s (%s)", inst.name, origin)
        return instances, replaced

    def _start_handlers(self, inst: Module) -> None:
        self._registrations[id(inst)].staged = False
        for task in inst._loops:
            if task.info.autostart:
                task.start()

    async def _reload_previous(self, previous: dict[str, tuple[str, str, str | None]]) -> None:
        """Новая версия не запустилась: возвращаем то, что она заменила."""
        for old_stem, (source, origin, filename) in previous.items():
            try:
                await self._load(source, origin=origin, stem=old_stem, filename=filename)
            except Exception:
                log.exception("Не удалось вернуть прежнюю версию модуля %s", old_stem)

    def _exec(self, code, modname: str, package: str | None = None) -> ModuleType:
        if package is not None:
            hikka_aliases.install()
        pymod = ModuleType(modname)
        pymod.__file__ = code.co_filename
        if package is not None:
            pymod.__package__ = package  # чтобы работал from .. import loader
        sys.modules[modname] = pymod
        try:
            exec(code, pymod.__dict__)
        except BaseException as error:
            sys.modules.pop(modname, None)
            if isinstance(error, ImportError):
                raise LoadError(f"Не хватает зависимости: {error}") from error
            if isinstance(error, SystemExit):
                raise LoadError(f"Модуль завершил программу при загрузке (SystemExit: {error})") from error
            if isinstance(error, LoadError) or not isinstance(error, Exception):
                raise
            raise LoadError(f"Ошибка в коде модуля: {error!r}") from error
        return pymod

    _collect = staticmethod(collect_handlers)

    def _register(self, inst: Module) -> None:
        self.modules[inst.name.lower()] = inst
        for info, func in self._collect(inst, COMMAND_ATTR):
            self.commands[info.name] = Command(info, func, inst)
            for alias in info.aliases:
                self.command_aliases[alias] = info.name
        for info, func in self._collect(inst, WATCHER_ATTR):
            self.watchers.append(Watcher(info, func, inst))
        for info, func in self._collect(inst, INLINE_ATTR):
            self.inline_handlers[info.name] = InlineHandler(info, func, inst)
        for info, func in self._collect(inst, CALLBACK_ATTR):
            self.callback_handlers.append(CallbackHandler(info, func, inst))
        for info, func in self._collect(inst, LOOP_ATTR):
            task = Loop(func, info, inst)
            setattr(inst, func.__name__, task)  # self.<метод> — управление задачей
            inst._loops.append(task)

    # --- библиотеки ---

    @property
    def libs_dir(self) -> Path:
        return self.modules_dir / "libs"

    async def import_lib(self, url: str, user: Module, *, reload: bool = False) -> Any:
        url = github.to_raw_url(url) or url
        caller = current_module.get()
        if caller is not None and caller is not user and self.guard.restricted(caller):
            raise LoadError("Библиотеку можно подключить только от имени вызывающего модуля")
        lock = self._lib_locks.setdefault(url, asyncio.Lock())
        async with lock:
            return await self._import_lib(url, user, reload=reload)

    async def _import_lib(self, url: str, user: Module, *, reload: bool) -> Any:
        registration = self.registration(user)
        if registration is None or not registration.active:
            raise LoadError("Модуль больше не загружен")
        restricted = self.guard.restricted(user)
        permissions = user._permissions
        policy = restricted, frozenset(permissions) if restricted and permissions is not None else None
        staged = self._staged_libs.get(url)
        if staged is not None and not registration.staged:
            raise LoadError("Библиотека обновляется, повторите запрос после установки")
        source, pin = staged or await self._lib_source(url, refresh=reload)
        if staged is not self._staged_libs.get(url) and not registration.staged:
            raise LoadError("Библиотека обновляется, повторите запрос после установки")
        if not registration.active or self.guard.restricted(user) != restricted:
            raise LoadError("Модуль или его права изменились во время загрузки библиотеки")
        digest = source_hash(source)

        report = scan.scan(source)
        if report.dangerous and restricted:
            raise LoadError(
                f"В библиотеке {url} опасный код: {scan.summary(report.dangerous)}. "
                f"Если доверяете модулю {user.name}: .security trust {user.name}"
            )
        entry = self.libs.get(url, {}).get(policy)
        if entry is not None and entry.digest == digest and entry.pin == pin:
            owner = self.registration(entry.owner)
            if owner is not None and owner.staged and not registration.staged:
                raise LoadError("Библиотека обновляется, повторите запрос после установки")
            entry.users[id(user)] = user
            return entry.obj

        with module_context(user):
            obj, modname, pending_db = await self._load_lib(source, url, stage=registration.staged)
        loaded = LoadedLib(obj, modname, {id(user): user}, digest, pin, user, pending_db)
        try:
            if not registration.active or self.guard.restricted(user) != restricted:
                raise LoadError("Модуль или его права изменились во время загрузки библиотеки")
            if staged is not self._staged_libs.get(url) and not registration.staged:
                raise LoadError("Библиотека обновляется, повторите запрос после установки")
            if staged is None and (
                self.db.get(LOADER_OWNER, "lib_hashes", {}).get(url) != digest or not self.lib_path(url).is_file()
            ):
                if registration.staged:
                    self._staged_libs[url] = (source, pin)
                else:
                    self._publish_artifacts({}, lambda: None, {url: (source, pin)}, include_staged=False)
        except BaseException:
            await self._dispose_lib(loaded)
            raise
        if entry is not None:
            loaded.users.update(entry.users)
            await self._unload_lib(url, policy)
        self.libs.setdefault(url, {})[policy] = loaded
        return obj

    def lib_cache(self) -> dict[str, str]:
        """Downloaded libraries: url → cache file name in ``libs_dir``."""
        return self.db.get(LOADER_OWNER, "libs", {})

    def lib_pins(self) -> dict[str, str]:
        """Libraries from GitHub: url → link to the cached version in a specific commit."""
        return self.db.get(LOADER_OWNER, "lib_pins", {})

    def lib_path(self, url: str) -> Path:
        name = self.lib_cache().get(url, lib_file_name(url))
        if name != lib_file_name(url):
            raise LoadError(f"Недопустимое имя кеша библиотеки {url}")
        artifacts.source_directory(self.modules_dir)
        return artifacts.source_path(self.libs_dir, name.removesuffix(".py"))

    async def _lib_source(self, url: str, *, refresh: bool) -> tuple[str, str | None]:
        path = self.lib_path(url)
        expected = self.db.get(LOADER_OWNER, "lib_hashes", {}).get(url)
        pin = self.lib_pins().get(url)
        if expected is not None and path.is_file() and not refresh:
            source = download.decode(path.read_bytes())
            if source_hash(source) != expected:
                raise LoadError(f"Хеш кеша библиотеки {url} изменился. Проверьте её через .uplm")
            return source, pin
        if pin is not None and not refresh:
            source = await download.download_source(pin)
            if expected is not None and source_hash(source) != expected:
                raise LoadError(f"Контрольная сумма библиотеки {url} изменилась")
            return source, pin
        if expected is None and url in self.lib_cache():
            raise LoadError(f"Нет одобренного SHA-256 библиотеки {url}. Подтвердите обновление через .uplm")
        # Downloaded by commit, like modules: the cached file then matches a known version.
        pinned = await github.pin(url)
        resolved = pinned[0] if pinned else None
        source = await download.download_source(resolved or url)
        if expected is not None and (source_hash(source) != expected or resolved != pin):
            raise LoadError(f"Версия библиотеки {url} изменилась. Подтвердите обновление через .uplm")
        return source, resolved

    def _publish_artifacts(
        self,
        changes: dict[tuple[str, str], bytes | None],
        record_modules: Callable[[], None],
        libraries: dict[str, tuple[str, str | None]],
        *,
        include_staged: bool = True,
    ) -> None:
        cache, pins = self.lib_cache(), self.lib_pins()
        hashes = self.db.get(LOADER_OWNER, "lib_hashes", {})
        for url, (source, pin) in libraries.items():
            path = self.lib_path(url)
            changes["library", path.stem] = source.encode("utf-8")
            cache[url] = path.name
            hashes[url] = source_hash(source)
            pins.pop(url, None)
            if pin:
                pins[url] = pin
        entries = [
            entry for group in self.libs.values() for entry in group.values() if include_staged and entry.pending_db
        ]

        def record() -> None:
            record_modules()
            if libraries:
                self.db.set(LOADER_OWNER, "libs", cache)
                self.db.set(LOADER_OWNER, "lib_pins", pins)
                self.db.set(LOADER_OWNER, "lib_hashes", hashes)
            for entry in entries:
                assert entry.pending_db is not None
                entry.pending_db.persist()

        with module_context(None):  # служебная запись ядра, хотя библиотеку подключает модуль
            artifacts.publish(self.modules_dir, self.db, changes, record)
        for entry in entries:
            assert entry.pending_db is not None
            entry.pending_db.publish()
            entry.pending_db = None

    def lib_users(self, url: str) -> set[str]:
        """Stems of loaded modules that use the library."""
        return {user._stem for entry in self.libs.get(url, {}).values() for user in entry.users.values()}

    async def update_lib(self, url: str, source: str, pin: str | None = None) -> dict[str, str]:
        """Replaces the cached library and reloads the modules that use it.

        Returns the modules that failed to load with the new version: stem → error.
        """
        if self.guard.restricted(current_module.get()):
            raise LoadError("Обновление библиотек требует разрешения владельца")
        check_packages(source)
        async with self._mutation:
            return await self._update_lib(url, source, pin)

    async def _update_lib(self, url: str, source: str, pin: str | None) -> dict[str, str]:
        stems = sorted(self.lib_users(url))
        previous = {stem: self._sources[stem] for stem in stems if stem in self._sources}
        committed = False
        staged: list[Module] = []
        self._staged_libs[url] = (source, pin)

        def record() -> None:
            for inst in staged:
                inst.db.persist()

        try:
            for stem in stems:
                await self.unload_stem(stem)
            for stem, (old_source, origin, filename) in previous.items():
                try:
                    instances, _ = await self._load(old_source, origin=origin, stem=stem, filename=filename, stage=True)
                    staged.extend(instances)
                except Exception as e:
                    log.exception("Не удалось перезагрузить модуль %s с новой версией библиотеки", stem)
                    return {stem: str(e) if isinstance(e, LoadError) else repr(e)}
            self._publish_artifacts({}, record, self._staged_libs)
            committed = True
            for inst in staged:
                inst.db.publish()
                self._start_handlers(inst)
            return {}
        finally:
            self._staged_libs.clear()
            if not committed:
                for stem in stems:
                    await self.unload_stem(stem)
                await self._reload_previous(previous)

    async def _load_lib(self, source: str, url: str, *, stage: bool) -> tuple[Any, str, ModuleDB | None]:
        package = None
        base = lib_file_name(url).removesuffix(".py")
        if hikka.is_hikka(source):
            hikka.check_supported(source)
            package = hikka.PACKAGE
            modname = f"{package}.lib_{base}_{next(self._counter)}"
        else:
            modname = f"uroboros.lib.{base}_{next(self._counter)}"
        check_core_version(source)
        check_packages(source)
        try:
            code = compile(source, f"<{url}>", "exec")
        except SyntaxError as e:
            raise LoadError(f"Синтаксическая ошибка в библиотеке {url}: {e}") from e
        pymod = self._exec(code, modname, package)

        classes = [
            obj
            for obj in vars(pymod).values()
            if isinstance(obj, type) and issubclass(obj, Library) and obj is not Library and obj.__module__ == modname
        ]
        if not classes:
            return pymod, modname, None
        if len(classes) > 1:
            sys.modules.pop(modname, None)
            raise LoadError(f"В библиотеке {url} больше одного класса Library")

        try:
            lib = classes[0]()
            db = ModuleDB(self.db, f"lib.{lib.name}", staged=stage)
            lib.client = self.client
            lib.loader = self
            lib.db = db
            lib.inline = Inline(self, None)
            lib._bind(self)
            await lib.on_load()
        except BaseException as e:
            sys.modules.pop(modname, None)
            if isinstance(e, (Exception, SystemExit)):
                raise LoadError(f"Ошибка при запуске библиотеки {url}: {e!r}") from e
            raise
        log.info("Загружена библиотека %s (%s)", lib.name, url)
        return lib, modname, db if stage else None

    async def _unload_lib(self, url: str, policy: tuple[bool, frozenset[str] | None]) -> None:
        entries = self.libs[url]
        entry = entries.pop(policy)
        if not entries:
            del self.libs[url]
        await self._dispose_lib(entry)

    async def _dispose_lib(self, entry: LoadedLib) -> None:
        try:
            if isinstance(entry.obj, Library):
                with module_context(entry.owner):
                    await entry.obj.on_unload()
        except (Exception, SystemExit):
            log.exception("Ошибка в on_unload библиотеки %s", entry.modname)
        finally:
            sys.modules.pop(entry.modname, None)

    async def _release_libs(self, stem: str) -> None:
        """Модуль выгружен: библиотеки, которые больше никому не нужны, выгружаются тоже."""
        for url, entries in list(self.libs.items()):
            for policy, entry in list(entries.items()):
                removed = [user for user in entry.users.values() if user._stem == stem]
                for user in removed:
                    del entry.users[id(user)]
                if removed and not entry.users:
                    entry.owner = removed[-1]
                    await self._unload_lib(url, policy)
                elif removed and entry.owner in removed:
                    entry.owner = next(iter(entry.users.values()))

    # --- выгрузка ---

    async def unload_stem(self, stem: str) -> list[Module]:
        """Выгружает все модули, загруженные из одного файла."""
        removed = [m for m in self.modules.values() if m._stem == stem]
        self._sources.pop(stem, None)
        tasks: set[asyncio.Task] = set()
        for inst in removed:
            self._registrations[id(inst)].active = False
            self._remove_event_handlers(inst)
            tasks.update(self._handler_tasks.get(id(inst), ()))
        if self.inline is not None:
            self.inline.release(stem)
        current = asyncio.current_task()
        if current is not None:
            tasks.discard(current)
        tasks = {task for task in tasks if not task.done() and task.get_loop() is asyncio.get_running_loop()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=STOP_TIMEOUT)
        for inst in removed:
            for job in inst._loops:
                await job.wait_stopped()
            try:
                with module_context(inst):
                    await inst.on_unload()
            except (Exception, SystemExit):
                log.exception("Ошибка в on_unload модуля %s", inst.name)
            for name, cmd in list(self.commands.items()):
                if cmd.module is inst:
                    del self.commands[name]
                    for alias in cmd.info.aliases:
                        self.command_aliases.pop(alias, None)
            self.watchers = [w for w in self.watchers if w.module is not inst]
            self.inline_handlers = {n: h for n, h in self.inline_handlers.items() if h.module is not inst}
            self.callback_handlers = [h for h in self.callback_handlers if h.module is not inst]
            self.modules.pop(inst.name.lower(), None)
            if not isinstance(inst, worker_runtime.WorkerModule):
                sys.modules.pop(type(inst).__module__, None)
        await self._release_libs(stem)
        for inst in removed:
            self._registrations.pop(id(inst), None)
            self._handler_tasks.pop(id(inst), None)
        return removed

    def _remove_event_handlers(self, inst: Module) -> None:
        """Снимает обработчики, которые модуль повесил через ``client.add_event_handler``.

        Обработчик считается принадлежащим модулю, если это его метод или функция
        (в том числе замыкание или lambda), объявленная в файле модуля.
        """
        if self.client is None:
            return
        if isinstance(self.client, UroborosClient):
            self.client._remove_module_handlers(inst)
        modname = type(inst).__module__
        for callback, _ in self.client.list_event_handlers():
            func = getattr(callback, "__func__", callback)
            if getattr(callback, "__self__", None) is inst or getattr(func, "__module__", None) == modname:
                self.client.remove_event_handler(callback)

    async def uninstall(self, name: str) -> list[Module]:
        """Удаляет сторонний модуль (и всё, что лежит в том же файле)."""
        if self.guard.restricted(current_module.get()):
            raise LoadError("Удаление модулей требует разрешения владельца")
        async with self._mutation:
            return await self._uninstall(name)

    async def _uninstall(self, name: str) -> list[Module]:
        inst = self.get_module(name)
        if inst is None:
            raise LoadError(f"Модуль {name} не найден")
        if inst.is_builtin:
            raise LoadError(f"{inst.name} — встроенный модуль, его нельзя удалить")

        stem = inst._stem
        previous = {stem: self._sources[stem]} if stem in self._sources else {}
        removed = await self.unload_stem(stem)
        try:
            artifacts.publish(self.modules_dir, self.db, {("module", stem): None}, lambda: self._record_uninstall(stem))
        except BaseException:
            await self._reload_previous(previous)
            raise
        self.failures.pop(stem, None)
        self.tampered.discard(stem)
        return removed

    def _record_uninstall(self, stem: str) -> None:
        installed = self.installed()
        installed.pop(stem, None)
        self.db.set(LOADER_OWNER, "installed", installed)
        hashes = self.db.get(LOADER_OWNER, "hashes", {})
        hashes.pop(stem, None)
        self.db.set(LOADER_OWNER, "hashes", hashes)
        pins = self.pins()
        pins.pop(stem, None)
        self.db.set(LOADER_OWNER, "pins", pins)
        self.guard.set_trusted(stem, False)

    async def unload_all(self) -> None:
        """Выгружает всё в порядке, обратном загрузке: сначала сторонние, потом встроенные."""
        stems = list(dict.fromkeys(m._stem for m in self.modules.values()))
        for stem in reversed(stems):
            await self.unload_stem(stem)

    async def reload_all(self) -> None:
        async with self._mutation:
            await self.unload_all()
            await self.load_all()

"""Точка входа: конфиг → логин → загрузка модулей → работа до отключения."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import subprocess
import sys
from pathlib import Path

from . import (
    __version__,
    artifacts,
    backup,
    dashboard,
    guard,
    healthcheck,
    logs,
    maintenance,
    migrations,
    utils,
    web,
    worker_deps,
    worker_runtime,
)
from .client import UroborosClient, login, make_client
from .config import Config, get_data_dir, load_config
from .database import Database
from .dispatcher import Dispatcher, parse_command
from .errors import LoadError
from .inline import InlineManager
from .loader import Loader
from .lock import InstanceLock
from .ratelimit import current_module

log = logging.getLogger("uroboros")


UNLOAD_TIMEOUT = 15
_background: set[asyncio.Task] = set()  # strong refs: the loop keeps only weak ones to tasks
NO_SESSION = (
    "Нет сессии Telegram, а вход в консоли без терминала невозможен (служба, Termux:Boot). "
    "Войдите один раз вручную: python -m uroboros"
)


def handle_sigterm(client) -> None:
    """SIGTERM (systemd, docker stop) завершает работу так же аккуратно, как Ctrl+C."""
    if not hasattr(signal, "SIGTERM"):
        return
    loop = asyncio.get_running_loop()
    # Windows: обработчики сигналов в цикле asyncio не поддерживаются.
    with contextlib.suppress(NotImplementedError, RuntimeError):
        loop.add_signal_handler(signal.SIGTERM, lambda: _spawn(client.disconnect()))


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def notify_frozen(client, name: str, settings: dict) -> None:
    async def send() -> None:
        current_module.set(None)  # уведомление — запрос ядра, а не замороженного модуля
        text = (
            f"🧊 <b>Модуль {utils.escape_html(name)} заморожен</b>\n"
            + utils.quote(
                f"📨 Больше {settings['limit']} запросов к Telegram за {settings['window']} с\n"
                f"⏱ Его запросы блокируются {settings['freeze']} с, чтобы аккаунт не получил ограничений"
            )
            + f"\n💡 <i>Разморозить: .security unfreeze {utils.escape_html(name)} · настройка: .security flood</i>"
        )
        try:
            await client.send_message("me", text, parse_mode="html")
        except Exception:
            log.exception("Не удалось сообщить о заморозке модуля %s", name)

    _spawn(send())


def notify_blocked(client, name: str, action: str) -> None:
    async def send() -> None:
        current_module.set(None)  # уведомление — запрос ядра, а не модуля
        text = (
            f"🛡 <b>Модуль {utils.escape_html(name)} остановлен</b>\n"
            + utils.quote(f"🚨 Он пытался {utils.escape_html(action)}\n✋ Это угрожает аккаунту, действие не выполнено")
            + f"\n💡 <i>Если модулю это действительно нужно: .security trust {utils.escape_html(name)}</i>"
        )
        try:
            await client.send_message("me", text, parse_mode="html")
        except Exception:
            log.exception("Не удалось сообщить о блокировке модуля %s", name)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return  # блокировка вне цикла событий (например, в потоке) — хватит записи в логе
    _spawn(send())


async def shutdown(loader: Loader) -> None:
    """Выгружает модули, чтобы отработали их on_unload. Зависший модуль не держит выход."""
    try:
        await asyncio.wait_for(loader.unload_all(), UNLOAD_TIMEOUT)
    except asyncio.TimeoutError:
        log.warning("Модули не выгрузились за %d с, завершаю без них", UNLOAD_TIMEOUT)
    except Exception:
        log.exception("Ошибка при выгрузке модулей")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="uroboros", description="Модульный юзербот для Telegram")
    parser.add_argument("--cli", action="store_true", help="входить через консоль, а не через веб-панель")
    parser.add_argument(
        "--extensions",
        choices=("isolated", "compatibility"),
        default=os.environ.get("UROBOROS_EXTENSIONS", "isolated"),
        help="режим сторонних расширений",
    )
    parser.add_argument(
        "--worker-image",
        default=os.environ.get("UROBOROS_WORKER_IMAGE", worker_runtime.BASE_IMAGE),
        help="локальный Docker-образ процесса расширений",
    )
    local = parser.add_mutually_exclusive_group()
    local.add_argument("--plan-worker-deps", type=Path, metavar="LOCK", help="показать план зависимостей worker")
    local.add_argument("--prepare-worker-deps", type=Path, metavar="LOCK", help="собрать образ по утверждённому lock")
    local.add_argument("--export-full-backup", type=Path, metavar="ARCHIVE", help="создать полный локальный бэкап")
    local.add_argument(
        "--restore-full-backup", type=Path, metavar="ARCHIVE", help="восстановить полный локальный бэкап"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("UROBOROS_WEB_HOST", web.DEFAULT_HOST),
        help="адрес веб-панели первого входа (по умолчанию 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("UROBOROS_WEB_PORT", web.DEFAULT_PORT)),
        help="порт веб-панели (по умолчанию 8080)",
    )
    parser.add_argument(
        "--dashboard",
        action="store_true",
        default=os.environ.get("UROBOROS_DASHBOARD", "").lower() in ("1", "true", "yes", "on"),
        help="панель состояния после входа, одноразовая ссылка в приватном файле",
    )
    parser.add_argument(
        "--dashboard-host",
        default=os.environ.get("UROBOROS_DASHBOARD_HOST", dashboard.DEFAULT_HOST),
        help="адрес панели состояния (по умолчанию 127.0.0.1)",
    )
    parser.add_argument(
        "--dashboard-port",
        type=int,
        default=int(os.environ.get("UROBOROS_DASHBOARD_PORT", dashboard.DEFAULT_PORT)),
        help="порт панели состояния (по умолчанию 8081)",
    )
    args = parser.parse_args(argv)
    if args.extensions not in ("isolated", "compatibility"):
        parser.error("UROBOROS_EXTENSIONS must be isolated or compatibility")
    return args


def _full_backup(args: argparse.Namespace, data_dir: Path) -> None:
    db_path = data_dir / "uroboros.db"
    if args.export_full_backup is not None and not db_path.is_file():
        raise backup.BackupError("Нет базы данных для бэкапа")
    modules_dir = data_dir / "modules"
    db = Database(db_path)
    try:
        artifacts.recover(modules_dir, db)
        backup.recover(db, modules_dir)
        if args.export_full_backup is not None:
            data = backup.create(db, modules_dir, full=True)
            fd = os.open(args.export_full_backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as file:
                file.write(data)
            print("Полный бэкап создан")
        else:
            with args.restore_full_backup.open("rb") as file:
                data = file.read(backup.MAX_FULL_ARCHIVE + 1)
            archive = backup.parse(data, authenticate_at=data_dir)
            if not archive.authenticated:
                raise backup.BackupError("Полный бэкап не подтверждён ключом этой установки")
            backup.save_previous(db, modules_dir)
            backup.apply(archive.dump, archive.modules, db, modules_dir)
            print("Полный бэкап восстановлен")
    finally:
        db.close()


async def connect(args: argparse.Namespace) -> tuple[Config, UroborosClient]:
    """Клиент с готовой сессией. Нет сессии — вход через веб-панель или, с ``--cli``, в консоли."""
    interactive = sys.stdin is not None and sys.stdin.isatty()
    if args.cli and not interactive and load_config(prompt=False) is None:
        raise SystemExit(NO_SESSION)
    config = load_config(prompt=args.cli)
    client = None
    if config is not None:
        client = make_client(config)
        try:
            await client.connect()
            authorized = await client.is_user_authorized()
        except BaseException:
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise
        if authorized or args.cli:
            if not authorized and not interactive:
                await client.disconnect()
                raise SystemExit(NO_SESSION)
            return config, client
    return await web.first_login(config, get_data_dir(), client, host=args.host, port=args.port)


async def run(args: argparse.Namespace) -> None:
    try:
        config, client = await connect(args)
    except (ConnectionError, asyncio.TimeoutError) as error:
        raise healthcheck.TelegramUnavailable("Telegram временно недоступен") from error
    try:
        async with contextlib.AsyncExitStack() as cleanup:
            try:
                db = Database(config.db_path)
            except BaseException:
                with contextlib.suppress(Exception):
                    await client.disconnect()
                raise
            cleanup.callback(db.close)
            cleanup.callback(guard.activate, None)
            cleanup.push_async_callback(client.disconnect)
            artifacts.recover(config.modules_dir, db)
            backup.recover(db, config.modules_dir)
            healthcheck.snapshot_database(config.data_dir, db)
            migrations.migrate(db)
            loader = Loader(client, db, config.modules_dir)
            loader.extension_mode = args.extensions
            loader.worker_image = args.worker_image
            client.limiter = loader.ratelimit
            loader.ratelimit.on_freeze = lambda name, settings: notify_frozen(client, name, settings)
            client.guard = loader.guard
            loader.guard.on_block = lambda name, action: notify_blocked(client, name, action)
            guard.activate(loader.guard)
            inline = InlineManager(client, db)
            inline.loader = loader
            loader.inline = inline
            cleanup.push_async_callback(inline.stop)
            cleanup.push_async_callback(shutdown, loader)

            try:
                await login(client)
                me = await client.get_me()
            except (ConnectionError, asyncio.TimeoutError) as error:
                raise healthcheck.TelegramUnavailable("Telegram временно недоступен") from error
            loader.security.me_id = me.id
            log.info("Uroboros %s, аккаунт: %s (id %s)", __version__, me.first_name, me.id)

            await inline.start()
            dispatcher = Dispatcher(client, db, loader)
            await loader.load_all()
            dispatcher.install()
            handle_sigterm(client)
            if args.dashboard:
                panel = await dashboard.start(loader, args.dashboard_host, args.dashboard_port)
                if panel is not None:
                    cleanup.push_async_callback(panel.cleanup)
            if healthcheck.is_pending(config.data_dir):
                command = dispatcher.resolve("update")
                healthy = (
                    migrations.version(db) == migrations.LATEST
                    and command is not None
                    and command.module is loader.get_module("System")
                    and parse_command(f"{dispatcher.prefix}update", dispatcher.prefix) == ("update", "")
                )
                healthcheck.confirm(config.data_dir, healthy=healthy)

            log.info("Готов. Префикс команд: %s", dispatcher.prefix)
            await client.run_until_disconnected()
    finally:
        log.info("Остановлен")


def supervise() -> None:
    """Windows: держит бота дочерним процессом и перезапускает его по ``RESTART_EXIT_CODE``.

    Новый процесс сидит в той же консоли, что и раньше, а не отрывается от неё.
    """
    env = {**os.environ, utils.SUPERVISED_ENV: "1"}
    while True:
        proc = subprocess.Popen(utils.restart_args(), env=env)
        while True:
            try:
                code = proc.wait()
                break
            except KeyboardInterrupt:
                continue  # Ctrl+C получает и дочерний процесс — ждём, пока он завершится сам
        if code != utils.RESTART_EXIT_CODE:
            sys.exit(code)


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in maintenance.COMMANDS:
        raise SystemExit(maintenance.run(sys.argv[1:], get_data_dir()))
    args = parse_args(sys.argv[1:])
    worker_lock = args.plan_worker_deps or args.prepare_worker_deps
    if worker_lock is not None:
        try:
            approved = worker_deps.plan(worker_lock)
            print(approved.describe(), flush=True)
            if args.prepare_worker_deps is not None:
                worker_deps.prepare(approved)
        except LoadError as error:
            raise SystemExit(str(error)) from error
        return
    full_backup = args.export_full_backup is not None or args.restore_full_backup is not None
    if utils.IS_WINDOWS and not full_backup and not os.environ.get(utils.SUPERVISED_ENV):
        supervise()
        return

    data_dir = get_data_dir()
    lock = InstanceLock(data_dir / "uroboros.lock")
    if not lock.acquire():
        pid = lock.owner_pid()
        sys.exit(
            f"Uroboros уже запущен с данными {data_dir}"
            + (f" (PID {pid})" if pid else "")
            + ". Два экземпляра с одной сессией мешают друг другу."
        )

    pending = None
    reason = None
    rolled_back = False
    try:
        if full_backup:
            try:
                _full_backup(args, data_dir)
            except (LoadError, OSError) as error:
                raise SystemExit(str(error)) from error
            return
        logs.setup(data_dir / "uroboros.log")
        pending = healthcheck.begin(data_dir)
        if pending is not None and pending.attempts > healthcheck.MAX_ATTEMPTS:
            reason = f"не дошла до готовности за {healthcheck.MAX_ATTEMPTS} запуска"
        else:
            asyncio.run(run(args))
    except KeyboardInterrupt:
        return
    except healthcheck.TelegramUnavailable:
        if pending is not None:
            healthcheck.defer(data_dir, pending)
        raise
    except Exception as e:
        if pending is None or not healthcheck.is_pending(data_dir):
            raise
        log.exception("Новая версия не запустилась")
        reason = f"{type(e).__name__}: {e}"
    finally:
        if reason is not None and pending is not None:
            rolled_back = healthcheck.rollback(data_dir, pending, reason)
        # Release before restarting: on Windows the new process starts while the old one is alive.
        lock.release()
    if reason is not None and not rolled_back:
        sys.exit(f"Новая версия не запустилась, а откатить её не удалось: {reason}. Подробности в uroboros.log")
    if reason is not None or utils.restart_requested():
        log.info("Перезапуск...")
        utils.exec_restart()


if __name__ == "__main__":
    main()

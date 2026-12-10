import argparse
import asyncio
import getpass
import logging
import os
import secrets
import sys
import tempfile
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import qrcode
import uvicorn
from filelock import FileLock, Timeout
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

from .api import create_app
from .runner import Runner
from .store import Conflict, Store
from .telegram import TelethonAdapter
from .transport import ActionRejected


class StartupError(RuntimeError):
    pass


def _default_data_dir() -> Path:
    home = Path.home()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "Uroboros2"
    return Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share")) / "uroboros2"


def _client(data_dir: Path, *, catch_up: bool, receive_updates: bool = True) -> TelegramClient:
    try:
        api_id = int(os.environ.get("UROBOROS_API_ID", ""))
        api_hash = os.environ["UROBOROS_API_HASH"].strip()
        if api_id <= 0 or not api_hash:
            raise ValueError
    except (KeyError, ValueError):
        raise StartupError("Set UROBOROS_API_ID and UROBOROS_API_HASH for Telegram access.") from None
    return TelegramClient(
        str(data_dir / "telegram.session"),
        api_id,
        api_hash,
        sequential_updates=True,
        flood_sleep_threshold=0,
        request_retries=0,
        raise_last_call_error=True,
        catch_up=catch_up,
        receive_updates=receive_updates,
    )


async def _qr_login(client: TelegramClient) -> None:
    challenge = await client.qr_login()
    for attempt in range(3):
        if attempt:
            await challenge.recreate()
        qr = qrcode.QRCode()
        qr.add_data(challenge.url)
        print("Scan in Telegram → Settings → Devices → Link Desktop Device.")
        qr.print_ascii(tty=False)
        try:
            await challenge.wait()
        except SessionPasswordNeededError:
            await client.sign_in(password=getpass.getpass("Telegram 2FA password: "))
            return
        except TimeoutError:
            continue
        else:
            return
    raise StartupError("Telegram QR login expired.")


async def _login(data_dir: Path, store: Store, *, qr: bool) -> None:
    client = _client(data_dir, catch_up=False, receive_updates=qr)
    try:
        if not sys.stdin.isatty():
            raise StartupError("Run login from an interactive terminal.")
        await client.connect()
        if not await client.is_user_authorized():
            if qr:
                await _qr_login(client)
            else:
                phone = input("Telegram phone (international format): ").strip()
                if not phone.startswith("+") or not phone[1:].isascii() or not phone[1:].isdigit():
                    raise StartupError("Enter a phone number beginning with + and the country code.")
                await client.start(
                    phone=phone,
                    code_callback=lambda: getpass.getpass("Telegram login code: "),
                    password=lambda: getpass.getpass("Telegram 2FA password: "),
                )
        me = await client.get_me()
        if me is None or me.bot:
            raise StartupError("A Telegram user account is required.")
        store.bind_account(me.id)
        print("Telegram account connected.")
    finally:
        await client.disconnect()


async def _run_until_exit(*coroutines: Coroutine[Any, Any, None]) -> None:
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _serve(data_dir: Path, store: Store, port: int, *, telegram: bool, api_only: bool) -> None:
    static_dir = None if api_only else Path(__file__).with_name("static")
    if static_dir is not None and not (static_dir / "index.html").is_file():
        raise StartupError("Panel files are missing. Run npm --prefix web run build, or start with --api-only.")

    if telegram and not (data_dir / "telegram.session").is_file():
        raise StartupError("Run uroboros-v2 login before starting Telegram automation.")
    client = _client(data_dir, catch_up=True) if telegram else None
    token_file = data_dir / "panel-token.txt"
    try:
        app_token = secrets.token_urlsafe(32)
        transport = TelethonAdapter(client) if client is not None else None
        app = create_app(
            store,
            app_token,
            static_dir,
            chats=transport.list_chats if transport else None,
            read_message=transport.read_message if transport else None,
            telegram_online=transport.is_online if transport else None,
        )
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False, proxy_headers=False))
        store.recover()

        _write_token_file(token_file, app_token)
        print(f"Panel: http://127.0.0.1:{port}/ (token file: {token_file})", flush=True)
        if transport is None:
            print("Panel-only mode. Restart with serve --telegram to process incoming events.", flush=True)
            await server.serve()
        else:
            runner = Runner(store, transport)
            ready = asyncio.Event()

            async def bind_account(account_id: int) -> None:
                await asyncio.to_thread(store.bind_account, account_id)
                ready.set()

            async def process_queue() -> None:
                await ready.wait()
                await runner.run()

            try:
                await _run_until_exit(server.serve(), transport.run(runner.receive, bind_account), process_queue())
            except ActionRejected as exc:
                raise StartupError("The Telegram session is unauthorized. Run uroboros-v2 login.") from exc
            if not server.should_exit:
                raise StartupError("Telegram disconnected. Restart with --telegram to resume, or use panel-only mode.")
    finally:
        token_file.unlink(missing_ok=True)
        if client is not None:
            await client.disconnect()


def _write_token_file(path: Path, token: str) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".panel-token-", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as file:
            file.write(token + "\n")
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="uroboros-v2")
    parser.add_argument("--data-dir", type=Path, default=_default_data_dir())
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login", help="Connect a Telegram user account")
    login.add_argument("--qr", action="store_true", help="Use a QR code instead of a login code")
    serve = commands.add_parser("serve", help="Run the local panel")
    serve.add_argument("--port", type=_port, default=8765)
    serve.add_argument("--telegram", action="store_true", help="Process incoming events using the local session")
    serve.add_argument("--api-only", action="store_true", help="Run the API without the browser panel")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    os.umask(0o077)
    data_dir = args.data_dir.expanduser().resolve()
    try:
        data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        with FileLock(data_dir / "uroboros.lock", timeout=0):
            store = Store(data_dir / "uroboros.sqlite3")
            if args.command == "login":
                asyncio.run(_login(data_dir, store, qr=args.qr))
            else:
                asyncio.run(_serve(data_dir, store, args.port, telegram=args.telegram, api_only=args.api_only))
    except Timeout:
        print("Another Uroboros v2 process is using this data directory.", file=sys.stderr)
        return 1
    except (StartupError, Conflict) as exc:
        print(f"Uroboros v2: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"Uroboros v2 stopped ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0

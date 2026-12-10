"""Host side of the isolated native extension protocol."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from . import logs, processes, utils
from .decorators import COMMAND_ATTR, CommandInfo
from .errors import LoadError
from .ratelimit import module_context
from .security import LEVELS
from .types import Module

BASE_IMAGE = "uroboros-worker:local"
WORKER_OWNER = "uroboros.worker"
REQUEST_LIMIT = 8 * 1024 * 1024
RESPONSE_LIMIT = 128 * 1024
STATE_LIMIT = 64 * 1024
COMMAND_LIMIT = 15
START_LIMIT = 25
TEXT_LIMIT = 2000
COMMAND_NAME = re.compile(r"[a-z0-9_]{1,32}")
IMAGE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]{0,220}")
FLAGS = ("only_pm", "only_groups", "only_channels", "only_reply", "no_reply")
MESSAGE_FLAGS = ("out", "is_private", "is_group", "is_channel", "is_reply")


def frame(payload: object, limit: int) -> bytes:
    data = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii") + b"\n"
    if len(data) > limit:
        raise ValueError("Worker message exceeds its size limit")
    return data


def docker_client(config_dir: str) -> list[str]:
    socket = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    return ["docker", "--config", config_dir, "--host", socket]


def docker_env() -> dict[str, str]:
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "TMPDIR"}
    return {name: value for name, value in os.environ.items() if name.upper() in keep}


class Worker:
    def __init__(
        self,
        process: asyncio.subprocess.Process,
        docker: list[str],
        name: str,
        config: tempfile.TemporaryDirectory | None = None,
    ):
        self.process = process
        self._docker = docker
        self._name = name
        self._config = config
        self._lock = asyncio.Lock()
        self._sequence = 0
        self._close_task: asyncio.Task | None = None

    @classmethod
    async def launch(cls, image: str) -> Worker:
        if IMAGE_NAME.fullmatch(image) is None:
            raise LoadError("Некорректное имя образа расширений")
        name = f"uroboros-extension-{uuid.uuid4().hex}"
        config = tempfile.TemporaryDirectory(prefix="uroboros-docker-")
        docker = docker_client(config.name)
        try:
            process = await asyncio.create_subprocess_exec(
                *docker,
                "run",
                "--rm",
                "--name",
                name,
                "--pull",
                "never",
                "--init",
                "--interactive",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                "65534:65534",
                "--pids-limit",
                "32",
                "--memory",
                "256m",
                "--memory-swap",
                "256m",
                "--cpus",
                "0.5",
                "--log-driver",
                "none",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,noexec,size=16m,mode=1777",
                image,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=RESPONSE_LIMIT,
                env=docker_env(),
            )
        except OSError as error:
            config.cleanup()
            raise LoadError("Для изолированного расширения нужен локальный Docker Engine") from error
        except BaseException:
            try:
                await cls._remove(docker, name)
            finally:
                config.cleanup()
            raise
        return cls(process, docker, name, config)

    async def request(self, op: str, timeout: int = COMMAND_LIMIT, **payload: Any) -> Any:
        async def exchange() -> Any:
            async with self._lock:
                proc = self.process
                if self._close_task is not None or proc.returncode is not None:
                    raise LoadError("Процесс расширения остановлен. Используйте .reload")
                assert proc.stdin is not None and proc.stdout is not None
                self._sequence += 1
                expected = self._sequence
                proc.stdin.write(frame({"id": expected, "op": op, **payload}, REQUEST_LIMIT))
                await proc.stdin.drain()
                raw = await proc.stdout.readline()
                if not raw.endswith(b"\n") or len(raw) > RESPONSE_LIMIT:
                    raise ValueError("Invalid worker frame size")
                data = json.loads(raw)
                if not isinstance(data, dict) or type(data.get("id")) is not int or data["id"] != expected:
                    raise ValueError("Invalid worker response ID")
                if set(data) == {"id", "value"}:
                    return data["value"]
                if set(data) == {"id", "error"} and isinstance(data["error"], str) and len(data["error"]) <= 300:
                    raise LoadError(logs.redact(data["error"]))
                raise ValueError("Invalid worker response")

        try:
            return await asyncio.wait_for(exchange(), timeout)
        except (asyncio.TimeoutError, OSError, ValueError, RecursionError) as error:
            await self.close()
            raise LoadError("Процесс расширения остановлен после таймаута или ошибки протокола") from error
        except asyncio.CancelledError:
            await self.close()
            raise

    async def close(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._stop())
        await asyncio.shield(self._close_task)

    async def _stop(self) -> None:
        try:
            if self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self.process.kill()
            if self._docker:
                await self._remove(self._docker, self._name)

            async def reap() -> None:
                # An in-flight exchange owns the reader until the closed pipe wakes it.
                async with self._lock:
                    await processes.drain(self.process)

            with contextlib.suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(reap(), 5)
        finally:
            if self._config is not None:
                self._config.cleanup()

    @staticmethod
    async def _remove(docker: list[str], name: str) -> None:
        with contextlib.suppress(OSError, asyncio.TimeoutError):
            cleanup = await asyncio.create_subprocess_exec(
                *docker,
                "rm",
                "-fv",
                name,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=docker_env(),
            )
            try:
                await asyncio.wait_for(cleanup.wait(), 5)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    cleanup.kill()
                await cleanup.wait()


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and all(char.isprintable() or char == "\n" for char in value)


def validate_result(response: Any, can_reply: bool) -> None:
    if not isinstance(response, dict) or set(response) != {"state", "reply"}:
        raise ValueError("Invalid worker result")
    state, reply = response["state"], response["reply"]
    if not isinstance(state, dict) or len(state) > 256:
        raise ValueError("Invalid worker state")
    frame(state, STATE_LIMIT)
    # SQLite stores JSON as UTF-8 text and cannot accept lone surrogates.
    json.dumps(state, ensure_ascii=False).encode("utf-8")
    if reply is not None and (not can_reply or not _text(reply, TEXT_LIMIT)):
        raise ValueError("Reply does not match the declared capability")


def _command(row: Any) -> CommandInfo:
    fields = {"name", "aliases", "doc", "access", "emoji", "chats", *FLAGS}
    if not isinstance(row, dict) or set(row) != fields:
        raise ValueError("Invalid command descriptor")
    name, aliases, chats = row["name"], row["aliases"], row["chats"]
    if (
        not isinstance(name, str)
        or not COMMAND_NAME.fullmatch(name)
        or not isinstance(aliases, list)
        or len(aliases) > 10
        or not all(isinstance(a, str) and COMMAND_NAME.fullmatch(a) for a in aliases)
        or not isinstance(row["access"], str)
        or row["access"] not in LEVELS
        or not _text(row["doc"], 400)
        or not _text(row["emoji"], 12)
        or not all(type(row[key]) is bool for key in FLAGS)
        or (
            chats is not None
            and (not isinstance(chats, list) or len(chats) > 200 or not all(type(c) is int for c in chats))
        )
    ):
        raise ValueError("Invalid command fields")
    return CommandInfo(**{**row, "aliases": tuple(aliases), "chats": None if chats is None else frozenset(chats)})


class WorkerModule(Module):
    def __init__(self, worker: Worker, can_reply: bool):
        self.worker = worker
        self.can_reply = can_reply
        self._command_lock = asyncio.Lock()
        self._published = False
        self._state: dict[str, Any] = {}

    async def _apply(self, op: str, timeout: int = COMMAND_LIMIT, **payload: Any) -> str | None:
        response = await self.worker.request(op, timeout, **payload)
        try:
            validate_result(response, self.can_reply)
        except (ValueError, RecursionError) as error:
            await self.worker.close()
            raise LoadError("Расширение вернуло недопустимое состояние или ответ") from error
        if self._published:
            try:
                with module_context(None):
                    self.loader.db.set(WORKER_OWNER, self._stem, response["state"])
            except Exception:
                await self.worker.close()
                raise
        self._state = response["state"]
        return response["reply"]

    def persist(self) -> None:
        with module_context(None):
            self.loader.db.set(WORKER_OWNER, self._stem, self._state)

    def publish(self) -> None:
        self._published = True

    async def on_load(self) -> None:
        state = self.loader.db.get(WORKER_OWNER, self._stem, {})
        await self._apply("start", state=state)

    async def on_dlmod(self) -> None:
        await self._apply("installed")

    async def on_unload(self) -> None:
        try:
            with contextlib.suppress(LoadError):
                await self._apply("stop", 2)
        finally:
            await self.worker.close()

    async def invoke(self, command: str, message: Any) -> None:
        # Keep storage updates and replies ordered even when Telegram dispatches commands concurrently.
        if not self._published:
            raise LoadError("Расширение ещё не завершило запуск")
        if self._command_lock.locked():
            raise LoadError("Расширение занято другой командой")
        async with self._command_lock:
            reply = await self._apply(
                "command",
                command=command,
                text=(message.raw_text or "")[:4096],
                flags={key: bool(getattr(message, key, False)) for key in MESSAGE_FLAGS},
            )
            if reply is not None:
                await utils.answer(message, utils.escape_html(reply))


def _proxy(info: CommandInfo) -> Callable[..., Awaitable[None]]:
    async def invoke(self: WorkerModule, message: Any) -> None:
        await self.invoke(info.name, message)

    setattr(invoke, COMMAND_ATTR, info)
    return invoke


async def load(source: str, image: str, *, can_reply: bool) -> WorkerModule:
    worker = await Worker.launch(image)
    try:
        response = await worker.request("describe", START_LIMIT, source=source, can_reply=can_reply)
        if not isinstance(response, dict) or set(response) != {"name", "doc", "commands"}:
            raise ValueError("Invalid extension descriptor")
        name, doc, commands = response["name"], response["doc"], response["commands"]
        if not _text(name, 64) or not name.strip() or "\n" in name or not _text(doc, 400):
            raise ValueError("Invalid extension name or description")
        if not isinstance(commands, list) or not 1 <= len(commands) <= 32:
            raise ValueError("Invalid command count")
        handlers = {f"worker_command_{i}": _proxy(_command(row)) for i, row in enumerate(commands)}
        proxy = type("IsolatedExtension", (WorkerModule,), {"name": name, "__doc__": doc, **handlers})
        return proxy(worker, can_reply)
    except BaseException as error:
        await worker.close()
        if isinstance(error, (ValueError, RecursionError)):
            raise LoadError("Изолированное расширение вернуло неверное описание команд") from error
        raise

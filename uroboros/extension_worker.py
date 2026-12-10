"""Container entry point for isolated native modules."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from typing import Any

from .database import Database, ModuleDB
from .decorators import CALLBACK_ATTR, COMMAND_ATTR, INLINE_ATTR, WATCHER_ATTR, CommandInfo
from .errors import LoadError
from .extension_source import check_packages
from .loader import Loader
from .loops import LOOP_ATTR
from .types import Module, ModuleConfig
from .worker_runtime import FLAGS, MESSAGE_FLAGS, REQUEST_LIMIT, RESPONSE_LIMIT, TEXT_LIMIT, frame, validate_result


class Message:
    def __init__(self, text: str, flags: dict[str, bool], can_reply: bool):
        self.raw_text = text
        self.can_reply = can_reply
        self.answer: str | None = None
        for key in MESSAGE_FLAGS:
            setattr(self, key, flags[key])

    async def reply(self, text: str, **kwargs: Any) -> Message:
        if not self.can_reply:
            raise LoadError("Для ответа требуется # meta broker: reply")
        if (
            not isinstance(text, str)
            or len(text) > TEXT_LIMIT
            or self.answer is not None
            or kwargs.get("file") is not None
        ):
            raise LoadError("Расширение может отправить один короткий текстовый ответ")
        self.answer = text
        return self

    edit = respond = reply


def describe_command(info: CommandInfo) -> dict:
    return {
        "name": info.name,
        "aliases": info.aliases,
        "doc": info.doc,
        "access": info.access,
        "emoji": info.emoji,
        "chats": sorted(info.chats) if info.chats is not None else None,
        **{key: getattr(info, key) for key in FLAGS},
    }


class Extension:
    def __init__(self, db: Database):
        self.db = db
        self.module: Module | None = None
        self.commands: dict = {}
        self.can_reply = False
        self.started = False

    def describe(self, request: dict) -> dict:
        source = request["source"]
        check_packages(source)
        namespace: dict[str, Any] = {"__name__": "isolated_extension"}
        exec(compile(source, "<extension>", "exec"), namespace)
        classes = [
            value
            for value in namespace.values()
            if isinstance(value, type) and issubclass(value, Module) and value.__module__ == namespace["__name__"]
        ]
        if len(classes) != 1:
            raise LoadError("Изолированный модуль должен объявлять ровно один класс Module")
        inst = classes[0]()
        if any(Loader._collect(inst, attribute) for attribute in (WATCHER_ATTR, INLINE_ATTR, CALLBACK_ATTR, LOOP_ATTR)):
            raise LoadError("Для watchers, inline, callbacks и фоновых циклов нужен режим совместимости")
        commands = Loader._collect(inst, COMMAND_ATTR)
        self.commands = {info.name: (info, operation) for info, operation in commands}
        if len(commands) != len(self.commands):
            raise LoadError("Обнаружены повторяющиеся команды")
        self.module = inst
        self.can_reply = request["can_reply"] is True
        doc = inst.strings.get("_cls_doc") or (type(inst).__doc__ or "").strip()
        return {"name": inst.name, "doc": doc, "commands": [describe_command(info) for info, _ in commands]}

    async def run(self, request: dict) -> dict:
        op = request["op"]
        if op == "describe" and self.module is None:
            return self.describe(request)
        inst = self.module
        if inst is None:
            raise LoadError("Расширение ещё не подготовлено")
        reply = None
        if op == "start" and not self.started:
            self.db.replace_all({inst.name: request["state"]})
            inst.db = ModuleDB(self.db, inst.name)
            if isinstance(inst.config, ModuleConfig):
                inst.config._bind(inst.db)
            await inst.on_load()
            self.started = True
        elif self.started and op == "installed":
            await inst.on_dlmod()
        elif self.started and op == "command":
            info, operation = self.commands[request["command"]]
            message = Message(request["text"], request["flags"], self.can_reply)
            if info.filter is None or info.filter(message):
                await operation(message)
            reply = message.answer
        elif self.started and op == "stop":
            await inst.on_unload()
            self.started = False
        else:
            raise LoadError("Недопустимое состояние изолированного расширения")
        return {"state": self.db.dump().get(inst.name, {}), "reply": reply}


async def serve() -> None:
    sys.path.append("/worker-packages")
    output = sys.stdout.buffer
    db = Database(":memory:")
    extension = Extension(db)
    try:
        with open(os.devnull, "w", encoding="utf-8") as discard:
            while raw := sys.stdin.buffer.readline(REQUEST_LIMIT + 1):
                if len(raw) > REQUEST_LIMIT:
                    return
                request = json.loads(raw)
                response: dict[str, Any] = {"id": request["id"]}
                try:
                    with contextlib.redirect_stdout(discard), contextlib.redirect_stderr(discard):
                        # Start loads the initial snapshot before running the lifecycle hook.
                        op = request["op"]
                        transaction = (
                            db.transaction() if op in ("installed", "command", "stop") else contextlib.nullcontext()
                        )
                        with transaction:
                            result = await extension.run(request)
                            if op != "describe":
                                validate_result(result, extension.can_reply)
                            data = frame({**response, "value": result}, RESPONSE_LIMIT)
                except (Exception, SystemExit) as error:
                    detail = str(error) if isinstance(error, LoadError) else type(error).__name__
                    data = frame({"id": request["id"], "error": detail[:300]}, RESPONSE_LIMIT)
                output.write(data)
                output.flush()
    finally:
        db.close()


if __name__ == "__main__":
    asyncio.run(serve())

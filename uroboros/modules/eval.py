import asyncio
import io
import os
import sys
import traceback
from pathlib import Path

import telethon

from uroboros import Module, command, logs, processes, utils
from uroboros.eval_worker import aeval

ENABLE_ENV = "UROBOROS_ENABLE_EVAL"
WORKER = Path(__file__).resolve().parents[1] / "eval_worker.py"
EXECUTION_TIMEOUT = 30


class Eval(Module):
    """Run Python code and shell commands"""

    strings = {
        "no_code": "❌ <b>Which code to run?</b>",
        "code": "🐍 <b>Code</b>",
        "output": "📤 <b>Output</b>",
        "error": "❌ <b>Error</b>",
        "result": "✅ <b>Result</b>",
        "no_cmd": "❌ <b>Which command to run?</b>",
        "running": "⏳ <b>Running</b> <code>{cmd}</code>",
        "empty": "(empty)",
        "exit_code": "Exit code",
        "disabled": "Execution is disabled. Set <code>UROBOROS_ENABLE_EVAL=1</code> on the host to enable it.",
        "saved_messages_only": "Run this command from the account's Saved Messages.",
        "busy": "Another Python or shell command is running.",
    }
    strings_ru = {
        "_cls_doc": "Выполнение Python-кода и shell-команд",
        "_cmd_doc_e": "<код> — выполнить Python-код в «Избранном» при UROBOROS_ENABLE_EVAL=1",
        "_cmd_doc_t": "<команда> — выполнить shell-команду в «Избранном» при UROBOROS_ENABLE_EVAL=1",
        "no_code": "❌ <b>Какой код выполнить?</b>",
        "code": "🐍 <b>Код</b>",
        "output": "📤 <b>Вывод</b>",
        "error": "❌ <b>Ошибка</b>",
        "result": "✅ <b>Результат</b>",
        "no_cmd": "❌ <b>Какую команду выполнить?</b>",
        "running": "⏳ <b>Выполняю</b> <code>{cmd}</code>",
        "empty": "(пусто)",
        "exit_code": "Код выхода",
        "disabled": "Выполнение отключено. Для включения задайте <code>UROBOROS_ENABLE_EVAL=1</code> на хосте.",
        "saved_messages_only": "Выполните команду в «Избранном» этого аккаунта.",
        "busy": "Уже выполняется другая команда Python или shell.",
    }

    def __init__(self):
        self._execution = asyncio.Lock()

    async def _allowed(self, message):
        if os.environ.get(ENABLE_ENV) not in {"1", "live"}:
            await utils.answer(message, self.strings("disabled"))
            return False
        me = self.loader.security.me_id
        if me is None or not message.out or getattr(message, "chat_id", None) != me:
            await utils.answer(message, self.strings("saved_messages_only"))
            return False
        if self._execution.locked():
            await utils.answer(message, self.strings("busy"))
            return False
        return True

    @command("e", aliases=["eval"], access="owner", emoji="🐍")
    async def e(self, message):
        """<code> — run Python in Saved Messages with UROBOROS_ENABLE_EVAL=1"""
        if not await self._allowed(message):
            return
        code = utils.get_args_raw(message)
        if not code:
            await utils.answer(message, utils.card(self.strings("no_code"), hint="<code>e 2 + 2</code>"))
            return

        async with self._execution:
            if os.environ.get(ENABLE_ENV) == "live":
                await self._evaluate_live(message, code)
            else:
                status, output = await processes.run(
                    (sys.executable, "-I", "-X", "utf8", "-u", str(WORKER)),
                    timeout=EXECUTION_TIMEOUT,
                    limit=3000,
                    input_data=code.encode(),
                )
                title = self.strings("result" if status == 0 else "error")
                body = utils.escape_html(logs.redact(output) or "None")
                await utils.answer(message, f"{title}\n<pre>{body}</pre>")

    async def _evaluate_live(self, message, code):
        stdout = io.StringIO()

        def write(*objects, sep=" ", end="\n", file=None, flush=False):
            if file is not None and file is not sys.stdout and file is not sys.stderr:
                print(*objects, sep=sep, end=end, file=file, flush=flush)
                return
            sep = " " if sep is None else sep
            end = "\n" if end is None else end
            if not isinstance(sep, str) or not isinstance(end, str):
                raise TypeError("sep and end must be strings or None")
            for index, obj in enumerate(objects):
                if stdout.tell() >= 2000:
                    return
                if index:
                    stdout.write(sep[: 2000 - stdout.tell()])
                stdout.write(str(obj)[: 2000 - stdout.tell()])
            stdout.write(end[: 2000 - stdout.tell()])

        try:
            reply = await asyncio.wait_for(message.get_reply_message(), 10)
            env = {
                "client": self.client,
                "message": message,
                "m": message,
                "reply": reply,
                "r": reply,
                "db": self.db.raw,
                "loader": self.loader,
                "utils": utils,
                "telethon": telethon,
                "asyncio": asyncio,
                "print": write,
            }
            result = await asyncio.wait_for(aeval(code, env), EXECUTION_TIMEOUT)
            failed, output = False, "" if result is None else repr(result)[:2000]
        except Exception:
            failed, output = True, traceback.format_exc(limit=-3)[-2000:]

        shown_code = utils.escape_html(logs.redact(code))
        text = self.strings("code") + f'\n<pre><code class="language-python">{shown_code}</code></pre>'
        if stdout.getvalue():
            text += "\n" + self.strings("output") + f"\n<pre>{utils.escape_html(logs.redact(stdout.getvalue()))}</pre>"
        output = logs.redact(output)
        if failed:
            text += "\n" + self.strings("error") + "\n"
            text += utils.quote(f"<code>{utils.escape_html(output)}</code>", expandable=True)
        elif output or not stdout.getvalue():
            text += "\n" + self.strings("result") + f"\n<pre>{utils.escape_html(output or 'None')}</pre>"
        await utils.answer(message, text)

    @command("t", aliases=["terminal"], access="owner", emoji="💻")
    async def t(self, message):
        """<command> — run a shell command in Saved Messages with UROBOROS_ENABLE_EVAL=1"""
        if not await self._allowed(message):
            return
        cmd = utils.get_args_raw(message)
        if not cmd:
            await utils.answer(message, utils.card(self.strings("no_cmd"), hint="<code>t uptime</code>"))
            return
        async with self._execution:
            await utils.answer(message, self.strings("running", cmd=logs.redact(cmd)))
            code, output = await processes.run(cmd, timeout=EXECUTION_TIMEOUT, limit=3000)
        text = logs.redact(output) or self.strings("empty")
        status = "✅" if code == 0 else "❌"
        await utils.answer(
            message,
            f"💻 <code>{utils.escape_html(logs.redact(cmd))}</code>\n<pre>{utils.escape_html(text)}</pre>\n"
            f"{status} {self.strings('exit_code')}: <code>{code}</code>",
        )

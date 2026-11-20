import ast
import asyncio
import inspect
import io
import os
import traceback

import telethon

from uroboros import Module, command, processes, utils

ENABLE_ENV = "UROBOROS_ENABLE_EVAL"


async def aeval(code, env):
    """Runs code with top-level await support. Returns the expression value or None."""
    flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    try:
        compiled = compile(code, "<eval>", "eval", flags=flags)
    except SyntaxError:
        compiled = compile(code, "<eval>", "exec", flags=flags)
    result = eval(compiled, env)
    if inspect.isawaitable(result):
        result = await result
    return result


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
    }

    async def _allowed(self, message):
        if os.environ.get(ENABLE_ENV) != "1":
            await utils.answer(message, self.strings("disabled"))
            return False
        me = self.loader.security.me_id
        if me is None or not message.out or getattr(message, "chat_id", None) != me:
            await utils.answer(message, self.strings("saved_messages_only"))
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

        reply = await message.get_reply_message()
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
        }
        stdout = io.StringIO()

        def write(*objects, sep=" ", end="\n", file=None, flush=False):
            if file is not None:
                print(*objects, sep=sep, end=end, file=file, flush=flush)
                return
            remaining = 2000 - stdout.tell()
            if remaining > 0:
                stdout.write((sep.join(map(str, objects)) + end)[:remaining])

        env["print"] = write
        try:
            result = await asyncio.wait_for(aeval(code, env), 30)
            failed, output = False, "" if result is None else repr(result)[:2000]
        except Exception:
            failed, output = True, traceback.format_exc(limit=-3)

        text = self.strings("code") + f'\n<pre><code class="language-python">{utils.escape_html(code)}</code></pre>'
        if stdout.getvalue():
            text += "\n" + self.strings("output") + f"\n<pre>{utils.escape_html(stdout.getvalue())}</pre>"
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
        await utils.answer(message, self.strings("running", cmd=cmd))
        code, output = await processes.run(cmd, timeout=30, limit=3000)
        text = output or self.strings("empty")
        status = "✅" if code == 0 else "❌"
        await utils.answer(
            message,
            f"💻 <code>{utils.escape_html(cmd)}</code>\n<pre>{utils.escape_html(text)}</pre>\n"
            f"{status} {self.strings('exit_code')}: <code>{code}</code>",
        )

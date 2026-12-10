"""Execute a trusted operator's Python in a process with no live bot objects."""

import ast
import asyncio
import inspect
import sys


async def aeval(code, env):
    flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    try:
        compiled = compile(code, "<eval>", "eval", flags=flags)
    except SyntaxError:
        compiled = compile(code, "<eval>", "exec", flags=flags)
    try:
        result = eval(compiled, env)
        if inspect.isawaitable(result):
            result = await result
    except (SystemExit, KeyboardInterrupt) as error:
        raise RuntimeError(type(error).__name__) from error
    return result


if __name__ == "__main__":
    source = sys.stdin.buffer.read().decode("utf-8")
    result = asyncio.run(aeval(source, {"asyncio": asyncio}))
    if result is not None:
        print(repr(result))

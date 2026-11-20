"""Bounded output and shutdown for local subprocesses started by the core."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any


async def _terminate(process: asyncio.subprocess.Process) -> None:
    if sys.platform != "win32":
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.returncode is None:
        system = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
        with suppress(OSError, asyncio.TimeoutError):
            cleanup = await asyncio.create_subprocess_exec(
                str(system),
                "/pid",
                str(process.pid),
                "/t",
                "/f",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(cleanup.wait(), 3)
            except asyncio.TimeoutError:
                cleanup.kill()
                await cleanup.wait()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()

    async def finish() -> None:
        if process.stdout is not None:
            while await process.stdout.read(8192):
                pass
        await process.wait()

    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(finish(), 5)


async def run(
    command: tuple[str, ...] | str,
    *,
    timeout: float,
    limit: int,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Return the exit code and bounded output. A string is a command for the local shell."""
    options: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT,
        "start_new_session": os.name == "posix",
        "env": env,
    }
    if isinstance(command, str):
        process = await asyncio.create_subprocess_shell(command, **options)
    else:
        process = await asyncio.create_subprocess_exec(*command, **options)
    output = bytearray()

    async def read() -> int:
        assert process.stdout is not None
        while chunk := await process.stdout.read(8192):
            remaining = limit - len(output)
            output.extend(chunk[:remaining])
            if len(chunk) > remaining:
                raise OverflowError
        return await process.wait()

    try:
        code = await asyncio.wait_for(read(), timeout)
        note = ""
    except (asyncio.TimeoutError, OverflowError) as error:
        await _terminate(process)
        code = 1
        note = "Превышен лимит вывода" if isinstance(error, OverflowError) else "Истёк срок выполнения"
    except BaseException:
        await _terminate(process)
        raise
    return code, (output.decode(errors="replace").strip() + ("\n" + note if note else "")).strip()

"""Bounded output and shutdown for local subprocesses started by the core."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
_WINDOWS_LAUNCHER = Path(__file__).with_name("_windows_job.py").resolve()


async def drain(process: asyncio.subprocess.Process) -> None:
    """Reap a subprocess with combined or discarded stderr without retaining its output."""
    if process.stdin is not None:
        process.stdin.close()
    if process.stdout is not None:
        while await process.stdout.read(8192):
            pass
    await process.wait()


class _Output(asyncio.SubprocessProtocol):
    """Keep collecting bounded output until both the process and its output pipe finish."""

    def __init__(self, limit: int):
        loop = asyncio.get_running_loop()
        self.result: asyncio.Future[int] = loop.create_future()
        self.closed: asyncio.Future[None] = loop.create_future()
        self.data = bytearray()
        self.limit = limit
        self.stdout_closed = False
        self.windows_job = False
        self.launcher_status = bytearray()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.SubprocessTransport)
        self.transport = transport
        self.launcher_status_closed = transport.get_pipe_transport(2) is None

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if fd == 2:
            self.launcher_status.extend(data[: 256 - len(self.launcher_status)])
            self.windows_job = self.launcher_status.startswith(b"job\n") or self.launcher_status.startswith(b"job\r\n")
            return
        if fd != 1 or self.result.done():
            return
        remaining = self.limit - len(self.data)
        self.data.extend(data[:remaining])
        if len(data) > remaining:
            self.result.set_exception(OverflowError())

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        if fd == 2:
            self.launcher_status_closed = True
            if not self.windows_job:
                status = self.launcher_status.decode("ascii", errors="replace").strip()
                if status.startswith("fallback:"):
                    log.warning(
                        "Windows Job Object unavailable (%s); subprocess tree cleanup uses taskkill", status[9:]
                    )
                elif status:
                    log.warning("Windows Job Object launcher did not report setup status")
            self._finish()
        elif fd == 1:
            self.stdout_closed = True
            if exc is not None and not self.result.done():
                self.result.set_exception(exc)
            self._finish()

    def process_exited(self) -> None:
        self._finish()

    def _finish(self) -> None:
        code = self.transport.get_returncode()
        if code is not None and self.stdout_closed and self.launcher_status_closed and not self.result.done():
            self.result.set_result(code)

    def connection_lost(self, exc: Exception | None) -> None:
        if not self.closed.done():
            self.closed.set_result(None)


async def _terminate(process: asyncio.SubprocessTransport, windows_job: bool) -> None:
    if sys.platform != "win32":
        with suppress(ProcessLookupError):
            os.killpg(process.get_pid(), signal.SIGKILL)
    elif not windows_job and process.get_returncode() is None:
        system = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
        with suppress(OSError, asyncio.TimeoutError):
            cleanup = await asyncio.create_subprocess_exec(
                str(system),
                "/pid",
                str(process.get_pid()),
                "/t",
                "/f",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(cleanup.wait(), 3)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    cleanup.kill()
                await cleanup.wait()


async def run(
    command: tuple[str, ...] | str,
    *,
    timeout: float,
    limit: int,
    env: dict[str, str] | None = None,
    input_data: bytes | None = None,
) -> tuple[int, str]:
    """Return the exit code and bounded output. A string is a command for the local shell."""
    if limit < 0 or timeout <= 0:
        raise ValueError("Invalid subprocess output or time budget")
    loop = asyncio.get_running_loop()
    options: dict[str, Any] = {
        "stdin": asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT,
        "start_new_session": os.name == "posix",
        "env": env,
    }
    if sys.platform == "win32":
        args = ("shell", command) if isinstance(command, str) else ("exec", *command)
        options["stderr"] = asyncio.subprocess.PIPE
        process, protocol = await loop.subprocess_exec(
            lambda: _Output(limit), sys.executable, "-I", "-S", str(_WINDOWS_LAUNCHER), *args, **options
        )
    elif isinstance(command, str):
        process, protocol = await loop.subprocess_shell(lambda: _Output(limit), command, **options)
    else:
        process, protocol = await loop.subprocess_exec(lambda: _Output(limit), *command, **options)

    try:
        if input_data is not None:
            stdin = process.get_pipe_transport(0)
            assert isinstance(stdin, asyncio.WriteTransport)
            with suppress(BrokenPipeError, ConnectionResetError):
                stdin.write(input_data)
            stdin.close()
        code = await asyncio.wait_for(protocol.result, timeout)
        note = ""
    except (asyncio.TimeoutError, OverflowError) as error:
        await _terminate(process, protocol.windows_job)
        code = 1
        note = "Превышен лимит вывода" if isinstance(error, OverflowError) else "Истёк срок выполнения"
    except BaseException:
        await _terminate(process, protocol.windows_job)
        raise
    finally:
        # A Windows descendant can keep stdout open after its parent exits.
        # Closing our pipes releases the transport even when taskkill has no live root.
        stdin = process.get_pipe_transport(0)
        if isinstance(stdin, asyncio.WriteTransport):
            stdin.abort()
        process.close()
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(protocol.closed, 1)
    return code, (protocol.data.decode(errors="replace").strip() + ("\n" + note if note else "")).strip()

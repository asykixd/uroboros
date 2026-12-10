"""Health check after ``.update`` / ``.dev``: a version that doesn't come up is rolled back.

Before restarting into a new version the old one writes ``update-pending.json`` with how to return
(``arm``). Each start counts an attempt (``begin``); reaching "ready" clears the marker (``confirm``).
``main`` rolls back when startup raises during that trial, or when the marker shows the trial already
failed ``MAX_ATTEMPTS`` times without raising (a hard crash under systemd, a killed process). The rollback runs
in the new process: its import was checked before the restart, so only later failures are left for here.

The marker holds structured data, never commands: a module able to write files must not get a way to run
arbitrary programs at the next start.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from importlib.metadata import PackageNotFoundError
from pathlib import Path

from cryptography.exceptions import InvalidTag

from . import processes, service_state, update_dependencies, updater
from .database import Database

log = logging.getLogger(__name__)

MARKER = "update-pending.json"
NOTICE = "update-rolled-back.json"
MAX_ATTEMPTS = 2
STEP_TIMEOUT = 900
_PURPOSE = b"update-pending-v1"
_STATE_LIMIT = 16 * 1024
_DB_SNAPSHOT = "update-database.urb"
_DB_LIMIT = 50 * 1024 * 1024


class UnhealthyError(RuntimeError):
    """The new version started, but without what it needs to work (and to update again)."""


class TelegramUnavailable(ConnectionError):
    """Startup has not reached a point where a release can be assessed."""


@dataclass
class Pending:
    rollback: updater.Rollback
    previous: str  # version to return to
    target: str  # what was installed, as shown to the user
    attempts: int = 0
    installation: str = ""


def _valid(rollback: updater.Rollback) -> bool:
    if not all(isinstance(value, str) for value in asdict(rollback).values()):
        return False
    if rollback.dependencies and not update_dependencies.DIGEST.fullmatch(rollback.dependencies):
        return False
    if rollback.kind == "git":
        return bool(updater.SHA_RE.fullmatch(rollback.ref)) and rollback.branch in (*updater.BRANCHES, "")
    if rollback.kind == "pip":
        return updater.official_spec(rollback.ref) and bool(rollback.wheel and rollback.digest)
    return False


def _write(path: Path, data: dict) -> None:
    service_state.atomic_write(path, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def _marker(data_dir: Path) -> Path:
    return service_state.directory(data_dir) / MARKER


def _git_output(*args: str) -> str:
    try:
        result = subprocess.run(
            ("git", "-C", str(updater.REPO_DIR), *args),
            capture_output=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.decode(errors="replace").strip()


def _git_identity(branch: str, head: str) -> str | None:
    if branch and branch != "HEAD" and updater.SHA_RE.fullmatch(head):
        return f"{updater.REPO_DIR.resolve()}:{branch}:{head}"
    return None


def _identity(kind: str) -> str | None:
    if kind == "git" and updater.is_git_checkout():
        remote = _git_output("remote", "get-url", "origin")
        if updater.official_git_remote(remote):
            head = _git_output("rev-parse", "--verify", "HEAD")
            branch = _git_output("rev-parse", "--abbrev-ref", "HEAD")
            return _git_identity(branch, head)
    if kind == "pip" and not updater.is_git_checkout():
        spec = updater.official_installation()
        if spec:
            return f"{Path(sys.prefix).resolve()}:{spec}"
    return None


def _payload(record: dict) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii")


def _save(data_dir: Path, pending: Pending) -> None:
    record = asdict(pending)
    signature = service_state.sign(data_dir, _PURPOSE, _payload(record))
    _write(_marker(data_dir), {"record": record, "signature": signature})


def arm(data_dir: Path, rollback: updater.Rollback, previous: str, target: str) -> None:
    """Called right before restarting into a freshly installed version."""
    if not _valid(rollback):
        raise ValueError("Invalid rollback target")
    installation = _identity(rollback.kind)
    if installation is None:
        raise ValueError("Current installation has no official source")
    _arm(data_dir, Pending(rollback, previous, target, installation=installation))


def prepare_git_install(
    data_dir: Path, rollback: updater.Rollback, previous: str, target: str, *, branch: str, commit: str
) -> None:
    """Arrange immediate rollback if the destination checkout starts before arm()."""
    source = _git_identity(rollback.branch or branch, rollback.ref)
    destination = _git_identity(branch, commit)
    if (
        rollback.kind != "git"
        or source is None
        or destination is None
        or source == destination
        or _identity("git") != source
    ):
        raise ValueError("Git checkout no longer matches the planned installation")
    if _read(data_dir) is not None:
        raise ValueError("A previous update is still being checked")
    # Existing startup logic rolls back without loading modules once the trial budget is exhausted.
    _arm(data_dir, Pending(rollback, previous, target, attempts=MAX_ATTEMPTS, installation=destination))


def _arm(data_dir: Path, pending: Pending) -> None:
    rollback_steps(data_dir, pending.rollback)
    _snapshot_path(data_dir).unlink(missing_ok=True)
    _save(data_dir, pending)


def _read(data_dir: Path) -> Pending | None:
    legacy = data_dir / MARKER
    if legacy.is_file() or legacy.is_symlink():
        log.warning("Устаревший маркер отката %s пропущен", legacy)
        with suppress(OSError):
            legacy.unlink()
    try:
        path = _marker(data_dir)
        if path.is_symlink() or path.resolve() != path:
            raise ValueError("Redirected marker")
        with path.open("rb") as file:
            payload = file.read(_STATE_LIMIT + 1)
        if len(payload) > _STATE_LIMIT:
            raise ValueError("Oversized marker")
        data = json.loads(payload)
        record = data["record"]
        if not service_state.verify(data_dir, _PURPOSE, _payload(record), data["signature"]):
            raise ValueError("Invalid marker signature")
        pending = Pending(**{**record, "rollback": updater.Rollback(**record["rollback"])})
        if (
            not _valid(pending.rollback)
            or not all(isinstance(value, str) for value in (pending.previous, pending.target, pending.installation))
            or type(pending.attempts) is not int
            or not 0 <= pending.attempts <= MAX_ATTEMPTS + 1
            or pending.installation != _identity(pending.rollback.kind)
        ):
            raise ValueError("Invalid rollback state")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        log.warning("Маркер отката пропущен: %s", error)
        with suppress(OSError):
            _marker(data_dir).unlink(missing_ok=True)
        return None
    return pending


def begin(data_dir: Path) -> Pending | None:
    """At startup: the pending update, with this start counted, or None if nothing is being checked."""
    pending = _read(data_dir)
    if pending is None:
        return None
    pending.attempts = min(pending.attempts + 1, MAX_ATTEMPTS + 1)
    try:
        _save(data_dir, pending)
    except OSError as error:
        log.warning("Не удалось обновить маркер отката: %s", error)
        return None
    return pending


def is_pending(data_dir: Path) -> bool:
    with suppress(OSError):
        return _marker(data_dir).is_file()
    return False


def _snapshot_path(data_dir: Path) -> Path:
    path = service_state.directory(data_dir) / _DB_SNAPSHOT
    if path.is_symlink() or path.resolve() != path:
        raise OSError("Redirected update database snapshot")
    return path


def _snapshot_purpose(pending: Pending) -> bytes:
    return b"update-database-v1\0" + _payload({**asdict(pending), "attempts": 0})


def snapshot_database(data_dir: Path, db: Database) -> None:
    """Capture the pre-trial state once, before the first migration."""
    if not is_pending(data_dir):
        return
    pending = _read(data_dir)
    if pending is None:
        return
    path = _snapshot_path(data_dir)
    if path.exists():
        _read_snapshot(data_dir, pending)
        return
    data = json.dumps(db.dump(), ensure_ascii=True).encode("ascii")
    if len(data) > _DB_LIMIT:
        raise UnhealthyError("База данных превысила размер снимка перед обновлением")
    service_state.atomic_write(path, service_state.seal(data_dir, _snapshot_purpose(pending), data))


def _read_snapshot(data_dir: Path, pending: Pending) -> bytes:
    with _snapshot_path(data_dir).open("rb") as file:
        limit = _DB_LIMIT + service_state.SEALED_OVERHEAD
        payload = file.read(limit + 1)
    if len(payload) > limit:
        raise UnhealthyError("Снимок базы данных превышает допустимый размер")
    return service_state.unseal(data_dir, _snapshot_purpose(pending), payload)


def defer(data_dir: Path, pending: Pending) -> None:
    """A transient Telegram outage does not consume a release trial."""
    if _read(data_dir) == pending and pending.attempts:
        pending.attempts -= 1
        _save(data_dir, pending)


def confirm(data_dir: Path, *, healthy: bool) -> None:
    """The bot is ready: the new version is kept. ``healthy=False`` during a trial raises ``UnhealthyError``."""
    pending = _read(data_dir)
    if pending is None:
        return
    if not healthy:
        raise UnhealthyError("Ядро не прошло проверку готовности команд")
    _marker(data_dir).unlink(missing_ok=True)
    _snapshot_path(data_dir).unlink(missing_ok=True)
    _discard_wheel(data_dir, pending.rollback)
    log.info("Новая версия запустилась, обновление сохранено")


def rollback_steps(data_dir: Path, rollback: updater.Rollback) -> list[tuple[str, ...]]:
    if not _valid(rollback):
        raise ValueError("Invalid rollback target")
    dependencies = [update_dependencies.step(data_dir, rollback.dependencies)] if rollback.dependencies else []
    if rollback.kind == "git":
        repo = str(updater.REPO_DIR)
        if _git_output("rev-parse", "--verify", f"{rollback.ref}^{{commit}}") != rollback.ref:
            raise ValueError("The previous commit is absent from the local repository")
        if rollback.branch:
            if _git_output("rev-parse", "--verify", f"refs/heads/{rollback.branch}") != rollback.ref:
                raise ValueError("The previous branch no longer points to the recorded commit")
            return [*dependencies, ("git", "-C", repo, "switch", "--no-guess", rollback.branch)]
        return [*dependencies, ("git", "-C", repo, "reset", "--keep", rollback.ref)]
    return [*dependencies, updater.wheel_install_step(updater.rollback_wheel(data_dir, rollback))]


def _discard_wheel(data_dir: Path, target: updater.Rollback) -> None:
    if target.dependencies:
        with suppress(OSError, ValueError):
            update_dependencies.discard(data_dir, target.dependencies)
    if target.kind == "pip":
        with suppress(OSError, ValueError):
            path = updater.rollback_wheel(data_dir, target)
            path.unlink()
            path.parent.rmdir()


async def _run_step(step: tuple[str, ...]) -> tuple[int, str]:
    try:
        return await processes.run(
            step,
            timeout=STEP_TIMEOUT,
            limit=1024 * 1024,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except OSError as e:
        return 1, str(e)


def _run(step: tuple[str, ...]) -> tuple[int, str]:
    return asyncio.run(_run_step(step))


async def undo_install(data_dir: Path, target: updater.Rollback) -> tuple[bool, str]:
    """Undo an installation in the running process when arming its trial failed."""
    try:
        if _identity(target.kind) is None:
            raise ValueError("Current installation has no official source")
        for step in rollback_steps(data_dir, target):
            code, output = await _run_step(step)
            if code != 0:
                return False, output
        if target.kind == "pip":
            updater.restore_pip_origin(target.ref)
        with suppress(OSError):
            _marker(data_dir).unlink(missing_ok=True)
        _discard_wheel(data_dir, target)
    except (OSError, ValueError, PackageNotFoundError) as error:
        return False, str(error)
    return True, ""


def rollback(data_dir: Path, pending: Pending, reason: str) -> bool:
    """Returns the previous version and leaves a notice for the next start. True if it went back."""
    if _read(data_dir) != pending:
        log.error("Откат пропущен: маркер отсутствует или больше не действителен")
        return False
    log.error("Новая версия (%s) не запустилась: %s. Откатываю на %s", pending.target, reason, pending.previous)
    code, output = 0, ""
    try:
        steps = rollback_steps(data_dir, pending.rollback)
        # Restore the previous release's prerequisites before putting its code back.
        if _snapshot_path(data_dir).exists():
            snapshot = json.loads(_read_snapshot(data_dir, pending))
            db = Database(data_dir / "uroboros.db")
            try:
                db.replace_all(snapshot)
            finally:
                db.close()
        for step in steps:
            code, output = _run(step)
            if code != 0:
                break
        if code == 0 and pending.rollback.kind == "pip":
            updater.restore_pip_origin(pending.rollback.ref)
    except (OSError, ValueError, sqlite3.Error, InvalidTag, UnhealthyError, PackageNotFoundError) as error:
        code, output = 1, str(error)
    ok = code == 0
    if ok:
        log.info("Откат на %s выполнен", pending.previous)
        _discard_wheel(data_dir, pending.rollback)
        _snapshot_path(data_dir).unlink(missing_ok=True)
    else:
        log.critical("Откат не удался, верните версию вручную:\n%s", output[-2000:])
    _marker(data_dir).unlink(missing_ok=True)
    notice = {
        "previous": pending.previous,
        "target": pending.target,
        "reason": reason[-2000:],
        "ok": ok,
        "output": "" if ok else output[-2000:],
        "time": int(time.time()),
    }
    _write(service_state.directory(data_dir) / NOTICE, notice)
    return ok


def take_notice(data_dir: Path) -> dict | None:
    """The last rollback report, once: the file is removed after reading."""
    try:
        path = service_state.directory(data_dir) / NOTICE
        if path.is_symlink():
            return None
        with path.open("rb") as file:
            data = json.loads(file.read(_STATE_LIMIT))
        path.unlink(missing_ok=True)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None

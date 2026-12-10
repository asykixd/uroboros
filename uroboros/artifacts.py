"""File names for persisted extension sources."""

from __future__ import annotations

import json
import logging
import re
import secrets
import shutil
from collections.abc import Callable
from pathlib import Path

from . import service_state
from .database import LOADER_OWNER, Database
from .errors import LoadError

log = logging.getLogger(__name__)
_STEM = re.compile(r"[a-z0-9_]{1,230}")
_DEVICES = {"con", "prn", "aux", "nul", *(f"{kind}{i}" for kind in ("com", "lpt") for i in range(10))}
_CHANGE_KEY = "artifact_change"
_PURPOSE = b"extension-change-v1"


def valid_stem(stem: object) -> bool:
    return isinstance(stem, str) and _STEM.fullmatch(stem) is not None and stem not in _DEVICES


def source_directory(directory: Path) -> Path:
    root = directory.parent.resolve() / directory.name
    if directory.is_symlink() or root.resolve() != root:
        raise LoadError(f"Каталог расширений перенаправлен: {directory}")
    return root


def source_path(directory: Path, stem: str) -> Path:
    if not valid_stem(stem):
        raise LoadError(f"Недопустимое имя файла расширения: {stem!r}")
    root = source_directory(directory)
    path = root / f"{stem}.py"
    if path.is_symlink() or path.resolve() != path:
        raise LoadError(f"Путь файла расширения перенаправлен: {path}")
    return path


def _journal(directory: Path) -> Path:
    path = service_state.directory(directory.parent) / "extension-change"
    if path.resolve() != path:
        raise LoadError("Каталог журнала расширений перенаправлен")
    return path


def _target(directory: Path, address: tuple[str, str]) -> Path:
    kind, stem = address
    if kind == "module":
        return source_path(directory, stem)
    if kind == "library":
        return source_path(directory / "libs", stem)
    raise LoadError("Недопустимый адрес расширения")


def recover(directory: Path, db: Database) -> None:
    directory = source_directory(directory)
    root = _journal(directory)
    if not root.exists():
        return
    record_path = root / "journal.json"
    if record_path.exists():
        try:
            payload, signature = json.loads(record_path.read_bytes())
            encoded = payload.encode("ascii")
            token, name, entries = json.loads(payload)
            if name != directory.name or not service_state.verify(directory.parent, _PURPOSE, encoded, signature):
                raise ValueError("Invalid artifact journal")
        except (OSError, ValueError, TypeError, AttributeError) as error:
            raise LoadError("Не удалось проверить журнал расширений") from error
        if db.get(LOADER_OWNER, _CHANGE_KEY) != token:
            for index, (kind, stem, existed) in enumerate(entries):
                target = _target(directory, (kind, stem))
                if existed:
                    service_state.atomic_write(target, (root / f"old-{index}").read_bytes())
                elif target.parent.exists():
                    target.unlink(missing_ok=True)
                    service_state.sync_directory(target.parent)
    # Remove the journal first so a partial cleanup can never be mistaken for a rollback.
    record_path.unlink(missing_ok=True)
    service_state.sync_directory(root)
    shutil.rmtree(root)


def publish(
    directory: Path,
    db: Database,
    changes: dict[tuple[str, str], bytes | None],
    metadata: Callable[[], None],
) -> None:
    """Publish file edits and their database metadata using a recoverable journal."""
    directory = source_directory(directory)
    recover(directory, db)
    root = _journal(directory)
    root.parent.mkdir(mode=0o700, exist_ok=True)
    service_state.sync_directory(root.parent.parent)
    root.mkdir(mode=0o700)
    service_state.sync_directory(root.parent)
    token = secrets.token_hex(16)
    entries = []
    try:
        for index, (address, contents) in enumerate(changes.items()):
            target = _target(directory, address)
            existed = target.is_file()
            if existed:
                service_state.atomic_write(root / f"old-{index}", target.read_bytes())
            if contents is not None:
                service_state.atomic_write(root / f"new-{index}", contents)
            entries.append((*address, existed))
        payload = json.dumps([token, directory.name, entries], ensure_ascii=True)
        signature = service_state.sign(directory.parent, _PURPOSE, payload.encode("ascii"))
        service_state.atomic_write(root / "journal.json", json.dumps([payload, signature]).encode("ascii"))
        for index, (address, contents) in enumerate(changes.items()):
            target = _target(directory, address)
            if contents is not None:
                # The directory entries also have to survive a crash after the metadata commit.
                target.parent.mkdir(parents=True, exist_ok=True)
                service_state.sync_directory(directory.parent)
                if target.parent != directory:
                    service_state.sync_directory(directory)
                (root / f"new-{index}").replace(target)
                service_state.sync_directory(target.parent)
            elif target.parent.exists():
                target.unlink(missing_ok=True)
                service_state.sync_directory(target.parent)
        with db.transaction():
            metadata()
            db.set(LOADER_OWNER, _CHANGE_KEY, token)
    except BaseException:
        recover(directory, db)
        raise
    try:
        recover(directory, db)
    except OSError:
        log.exception("Не удалось очистить журнал завершённой установки")

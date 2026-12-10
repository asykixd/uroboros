"""Логирование в файл с ротацией и чтение логов для команды .logs."""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 2
TAIL_BYTES = 256 * 1024

_RECORD_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ \[([A-Z]+)\]")
_BOT_TOKEN_RE = re.compile(r"(?<!\w)\d{5,}:[A-Za-z0-9_-]{16,}")
_URL_SECRET_RE = re.compile(r"([?&](?:token|access_token|api_hash|key|password)=)[^&#\s\"'<>]+", re.IGNORECASE)
_PROTECTED: tuple[str, ...] = ()


def protect(secret: str) -> None:
    global _PROTECTED
    if len(secret) >= 4 and secret not in _PROTECTED:
        _PROTECTED = (*_PROTECTED[-63:], secret)


def redact(text: str) -> str:
    for secret in (*_PROTECTED, os.environ.get("UROBOROS_BOT_TOKEN"), os.environ.get("UROBOROS_API_HASH")):
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[redacted]")
    return _URL_SECRET_RE.sub(r"\1[redacted]", _BOT_TOKEN_RE.sub("[redacted]", text))


class _Formatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class _LogHandler(RotatingFileHandler):
    pass


def setup(log_path: Path) -> None:
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if isinstance(handler, _LogHandler):
            root.removeHandler(handler)
            handler.close()
    if not root.handlers:
        console = logging.StreamHandler()
        console.setFormatter(_Formatter(FORMAT))
        logging.basicConfig(level=logging.INFO, handlers=[console])
    handler = _LogHandler(log_path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8")
    handler.setFormatter(_Formatter(FORMAT))
    root.addHandler(handler)
    logging.getLogger("telethon").setLevel(logging.WARNING)


def parse_level(name: str) -> int | None:
    """``"warning"``, ``"WARN"``, ``"30"`` → 30; неизвестный уровень → None."""
    name = name.strip().upper()
    if name.isdigit():
        return int(name)
    level = logging.getLevelName("WARNING" if name == "WARN" else name)
    return level if isinstance(level, int) else None


def _log_handler() -> _LogHandler | None:
    for handler in logging.getLogger().handlers:
        if isinstance(handler, _LogHandler):
            return handler
    return None


def _log_files(handler: _LogHandler) -> list[Path]:
    path = Path(handler.baseFilename)
    backups = [path.with_name(f"{path.name}.{i}") for i in range(handler.backupCount, 0, -1)]
    return [p for p in (*backups, path) if p.is_file()]


def log_files() -> list[Path]:
    """Файлы логов от старых к новым (с учётом ротации)."""
    handler = _log_handler()
    return _log_files(handler) if handler is not None else []


def filter_records(text: str, min_level: int) -> list[str]:
    """Записи уровня не ниже ``min_level``. Строки traceback относятся к предыдущей записи."""
    kept: list[str] = []
    keep = False
    for line in text.splitlines():
        match = _RECORD_RE.match(line)
        if match:
            level = logging.getLevelName(match[1])
            keep = isinstance(level, int) and level >= min_level
        if keep:
            kept.append(line)
    return kept


def read(min_level: int = logging.NOTSET) -> list[str]:
    lines: list[str] = []
    for path in log_files():
        try:
            lines += filter_records(redact(path.read_text("utf-8", errors="replace")), min_level)
        except FileNotFoundError:  # rotation between listing and opening
            continue
    return lines


def tail(limit: int) -> list[str] | None:
    """Read the dashboard's latest lines within a shared byte budget across rotations."""
    handler = _log_handler()
    if handler is None:
        return None
    # Keep filenames stable and close read handles before a rollover renames them on Windows.
    handler.acquire()
    try:
        return _tail(_log_files(handler), limit)
    finally:
        handler.release()


def _tail(paths: list[Path], limit: int) -> list[str]:
    remaining = TAIL_BYTES
    lines: list[str] = []
    if limit <= 0:
        return lines
    for path in reversed(paths):
        try:
            with path.open("rb") as file:
                start = max(0, file.seek(0, 2) - remaining)
                file.seek(start)
                raw = file.read(remaining)
        except OSError:
            continue
        remaining -= len(raw)
        if start:
            _, _, raw = raw.partition(b"\n")
        lines = (filter_records(redact(raw.decode("utf-8", errors="replace")), logging.NOTSET) + lines)[-limit:]
        if not remaining or len(lines) >= limit:
            break
    return lines

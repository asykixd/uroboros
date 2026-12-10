"""Key-value хранилище на SQLite с кешем в памяти.

API синхронный (как ``db.get`` / ``db.set`` в Hikka): чтения идут из кеша,
запись — сразу в SQLite. Значения должны сериализоваться в JSON.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MAIN_OWNER = "uroboros.main"
LOADER_OWNER = "uroboros.loader"
SYSTEM_PREFIX = "uroboros."


class Database:
    def __init__(self, path: str | Path, *, readonly: bool = False):
        self._conn = (
            sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=2)
            if readonly
            else sqlite3.connect(str(path))
        )
        try:
            if not readonly:
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS kv ("
                    " owner TEXT NOT NULL,"
                    " key TEXT NOT NULL,"
                    " value TEXT NOT NULL,"
                    " PRIMARY KEY (owner, key))"
                )
                self._conn.commit()
            self._cache: dict[tuple[str, str], Any] = {
                (owner, key): json.loads(value)
                for owner, key, value in self._conn.execute("SELECT owner, key, value FROM kv")
            }
        except BaseException:
            self._conn.close()
            raise
        # Guard: функция(действие, владелец, ключ), которая не даёт сторонним модулям трогать системные настройки.
        self._check: Callable[[str, str, str | None], None] | None = None
        self._frozen = False
        self._transaction = False

    def get(self, owner: str, key: str, default: Any = None) -> Any:
        if self._check is not None and owner.startswith(SYSTEM_PREFIX):
            self._check("get", owner, key)
        try:
            return copy.deepcopy(self._cache[(owner, key)])
        except KeyError:
            return default

    def set(self, owner: str, key: str, value: Any) -> None:
        if self._check is not None and owner.startswith(SYSTEM_PREFIX):
            self._check("set", owner, key)
        if self._frozen:
            return
        data = json.dumps(value, ensure_ascii=False)
        self._conn.execute(
            "INSERT OR REPLACE INTO kv (owner, key, value) VALUES (?, ?, ?)",
            (owner, key, data),
        )
        if not self._transaction:
            self._conn.commit()
        # Через JSON, чтобы кеш совпадал с тем, что вернётся после рестарта (tuple → list и т.п.).
        self._cache[(owner, key)] = json.loads(data)

    def delete(self, owner: str, key: str) -> None:
        if self._check is not None and owner.startswith(SYSTEM_PREFIX):
            self._check("set", owner, key)
        if self._frozen:
            return
        self._conn.execute("DELETE FROM kv WHERE owner = ? AND key = ?", (owner, key))
        if not self._transaction:
            self._conn.commit()
        self._cache.pop((owner, key), None)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Commit synchronous changes and their cached values together."""
        if self._check is not None:
            self._check("set", SYSTEM_PREFIX, None)
        if self._frozen or self._transaction:
            raise RuntimeError("Database transaction is unavailable")
        previous = self._cache.copy()
        self._transaction = True
        try:
            with self._conn:
                yield
        except BaseException:
            self._cache = previous
            raise
        finally:
            self._transaction = False

    def dump(self) -> dict[str, dict[str, Any]]:
        """Всё содержимое: владелец → ключ → значение."""
        if self._check is not None:
            self._check("get", SYSTEM_PREFIX, None)
        result: dict[str, dict[str, Any]] = {}
        for (owner, key), value in self._cache.items():
            result.setdefault(owner, {})[key] = copy.deepcopy(value)
        return result

    def replace_all(self, data: dict[str, dict[str, Any]], *, restore_id: str | None = None) -> None:
        """Заменяет всё содержимое одной транзакцией."""
        if self._check is not None:
            self._check("set", SYSTEM_PREFIX, None)
        rows = [
            (owner, key, json.dumps(value, ensure_ascii=False))
            for owner, keys in data.items()
            for key, value in keys.items()
        ]
        with self._conn:
            self._conn.execute("DELETE FROM kv")
            self._conn.executemany("INSERT INTO kv (owner, key, value) VALUES (?, ?, ?)", rows)
            if restore_id is not None:
                self._conn.execute("CREATE TABLE IF NOT EXISTS restore_state (id INTEGER PRIMARY KEY, token TEXT)")
                self._conn.execute("INSERT OR REPLACE INTO restore_state (id, token) VALUES (1, ?)", (restore_id,))
        self._cache = {(owner, key): json.loads(value) for owner, key, value in rows}

    def restored(self, restore_id: str) -> bool:
        table = self._conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'restore_state'").fetchone()
        if table is None:
            return False
        return self._conn.execute("SELECT token FROM restore_state WHERE id = 1").fetchone() == (restore_id,)

    @property
    def frozen(self) -> bool:
        return self._frozen

    def freeze(self) -> None:
        """Дальше запись молча игнорируется: БД восстановлена из бэкапа и ждёт перезапуска."""
        self._frozen = True

    def keys(self, owner: str) -> list[str]:
        return [key for o, key in self._cache if o == owner]

    def close(self) -> None:
        self._conn.close()


class ModuleDB:
    """Обёртка над Database, привязанная к одному владельцу (модулю)."""

    def __init__(self, db: Database, owner: str, *, staged: bool = False):
        self.raw = db
        self.owner = owner
        self._pending: dict[tuple[str, str], str | None] | None = {} if staged else None

    def get(self, key: str, default: Any = None) -> Any:
        return self._get(self.owner, key, default)

    def _get(self, owner: str, key: str, default: Any) -> Any:
        if self._pending is not None and (owner, key) in self._pending:
            data = self._pending[owner, key]
            return default if data is None else json.loads(data)
        return self.raw.get(owner, key, default)

    def set(self, key: str, value: Any) -> None:
        self._set(self.owner, key, value)

    def _set(self, owner: str, key: str, value: Any) -> None:
        if self._pending is None or owner.startswith(SYSTEM_PREFIX):
            self.raw.set(owner, key, value)
        else:
            self._pending[owner, key] = json.dumps(value, ensure_ascii=False)

    def delete(self, key: str) -> None:
        if self._pending is None or self.owner.startswith(SYSTEM_PREFIX):
            self.raw.delete(self.owner, key)
        else:
            self._pending[self.owner, key] = None

    def persist(self) -> None:
        for (owner, key), data in (self._pending or {}).items():
            if data is None:
                self.raw.delete(owner, key)
            else:
                self.raw.set(owner, key, json.loads(data))

    def publish(self) -> None:
        self._pending = None

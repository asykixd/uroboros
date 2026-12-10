"""Бэкап и восстановление: БД (в JSON) и исходники установленных модулей одним zip-архивом.

Сессия и ``config.json`` в архив не попадают. Манифест показывает заявленный аккаунт, а полный локальный
архив подтверждается ключом этой установки.
"""

from __future__ import annotations

import io
import json
import re
import secrets
import shutil
import stat
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag

from . import __version__, artifacts, download, logs, migrations, service_state
from .database import LOADER_OWNER, MAIN_OWNER, SYSTEM_PREFIX, Database
from .errors import LoadError
from .loader import BUILTIN_DIR, lib_file_name, source_hash
from .worker_runtime import WORKER_OWNER

MANIFEST = "manifest.json"
DB_FILE = "db.json"
MAX_ARCHIVE = 50 * 1024 * 1024
MAX_MODULE = 2 * 1024 * 1024
MAX_ENTRIES = 2048
FULL_HEADER = b"uroboros-full-backup-v1\0"
MAX_FULL_ARCHIVE = MAX_ARCHIVE + len(FULL_HEADER) + service_state.SEALED_OVERHEAD
_MODULE_RE = re.compile(r"modules/([a-z0-9_]+)\.py")
_RESTORE_PURPOSE = b"restore-journal-v1"
_LOCAL_MODULES = {"Loader", "System", "Backup"}
PREVIOUS_ARCHIVE = "restore-previous.urb"


class BackupError(LoadError):
    """Архив повреждён или не похож на бэкап Uroboros."""


class IncomingArchive(download.BoundedFile):
    """Reject oversized Telegram downloads as soon as their actual size reaches the limit."""

    def __init__(self):
        super().__init__(MAX_ARCHIVE, BackupError("Архив больше 50 МБ"))


@dataclass
class Archive:
    dump: dict[str, dict[str, Any]]
    modules: dict[str, str]  # stem → исходник
    owner: int | None  # id аккаунта, с которого сделан бэкап; None — бэкап старой версии
    authenticated: bool = False

    def is_foreign(self, me_id: int | None) -> bool:
        return self.owner is None or self.owner != me_id


@dataclass
class Restored:
    keys: int
    modules: list[str]


def _saved_sources(modules_dir: Path) -> dict[str, Path]:
    paths = {}
    for path in modules_dir.glob("*.py"):
        if not artifacts.valid_stem(path.stem):
            continue
        target = artifacts.source_path(modules_dir, path.stem)
        if target.is_file():
            paths[path.stem] = target
    return paths


def preview(db: Database, modules_dir: Path, archive: Archive, dump: dict[str, dict[str, Any]]) -> dict[str, Any]:
    current = db.dump()
    before = {
        (owner, key): value for owner, keys in current.items() if owner != LOADER_OWNER for key, value in keys.items()
    }
    after = {
        (owner, key): value for owner, keys in dump.items() if owner != LOADER_OWNER for key, value in keys.items()
    }
    installed = current.get(LOADER_OWNER, {}).get("installed", {})
    sources = _saved_sources(artifacts.source_directory(modules_dir))
    files = 0
    for stem in sources.keys() | archive.modules.keys():
        target = sources.get(stem)
        new = archive.modules[stem].encode("utf-8") if stem in archive.modules else None
        if target is None or new is None or target.stat().st_size != len(new):
            files += 1
        else:
            files += target.read_bytes() != new
    return {
        "files_changed": files,
        "settings_added": len(after.keys() - before.keys()),
        "settings_removed": len(before.keys() - after.keys()),
        "settings_changed": sum(before[key] != after[key] for key in before.keys() & after.keys()),
        "extensions_removed": sorted(set(installed) - set(archive.modules)),
    }


def capture(
    db: Database, modules_dir: Path, owner: int | None = None, *, full: bool = False
) -> tuple[dict, dict, dict[str, str]]:
    dump = db.dump()
    installed = dump.get(LOADER_OWNER, {}).get("installed", {})
    paths = _saved_sources(artifacts.source_directory(modules_dir))
    if not full:
        token = dump.get("uroboros.inline", {}).get("token")
        if isinstance(token, str):
            logs.protect(token)
        portable_main = {
            key: value
            for key, value in dump.get(MAIN_OWNER, {}).items()
            if key in {"lang", "prefix", migrations.SCHEMA_KEY}
        }
        dump = {
            namespace: _redact_values(values)
            for namespace, values in dump.items()
            if not namespace.startswith(SYSTEM_PREFIX) and namespace not in _LOCAL_MODULES
        }
        if portable_main:
            dump[MAIN_OWNER] = portable_main
        if installed:
            dump[LOADER_OWNER] = {"installed": {stem: f"file:backup/{stem}.py" for stem in installed}}
    missing = sorted(installed.keys() - paths.keys())
    if missing and not full:
        raise BackupError(f"В каталоге модулей нет файлов: {', '.join(missing)}")
    modules = {}
    for stem in sorted(paths if full else installed):
        path = paths[stem]
        with path.open("rb") as file:
            source = file.read(MAX_MODULE + 1)
        if len(source) > MAX_MODULE:
            raise BackupError(f"Файл {stem}.py больше 2 МБ")
        try:
            text = source.decode("utf-8")
        except UnicodeDecodeError:
            raise BackupError(f"{stem}.py не в UTF-8") from None
        if not full and logs.redact(text) != text:
            raise BackupError(f"В {stem}.py обнаружен секрет. Создайте зашифрованный локальный бэкап.")
        modules[stem] = text
    manifest = {"uroboros": __version__, "created": int(time.time()), "owner": owner}
    if missing:
        manifest["missing_modules"] = missing
    return manifest, dump, modules


def _redact_values(value: Any) -> Any:
    if isinstance(value, str):
        return logs.redact(value)
    if isinstance(value, list):
        return [_redact_values(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_values(item) for key, item in value.items() if logs.redact(key) == key}
    return value


def pack(snapshot: tuple[dict, dict, dict[str, str]]) -> bytes:
    manifest, dump, modules = snapshot
    buffer = io.BytesIO()
    if len(modules) + 2 > MAX_ENTRIES:
        raise BackupError("Слишком много файлов в архиве")
    manifest_data = json.dumps(manifest).encode()
    db_data = json.dumps(dump, ensure_ascii=False, indent=1).encode()
    remaining = MAX_ARCHIVE - len(manifest_data) - len(db_data)
    if remaining < 0:
        raise BackupError("Архив больше 50 МБ")
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MANIFEST, manifest_data)
        archive.writestr(DB_FILE, db_data)
        for stem, source in modules.items():
            raw = source.encode()
            remaining -= len(raw)
            if remaining < 0:
                raise BackupError("Архив больше 50 МБ")
            archive.writestr(f"modules/{stem}.py", raw)
    if buffer.tell() > MAX_ARCHIVE:
        raise BackupError("Архив больше 50 МБ")
    return buffer.getvalue()


def create(db: Database, modules_dir: Path, owner: int | None = None, *, full: bool = False) -> bytes:
    archive = pack(capture(db, modules_dir, owner, full=full))
    if full:
        return FULL_HEADER + service_state.seal(modules_dir.parent, FULL_HEADER, archive)
    return archive


def file_name() -> str:
    return time.strftime("uroboros-backup-%Y%m%d-%H%M%S.zip")


def _read(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    # file_size из заголовка можно подделать, поэтому читаем с ограничением.
    if info.file_size > limit:
        raise BackupError(f"Файл {info.filename} в архиве слишком большой")
    with archive.open(info) as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise BackupError(f"Файл {info.filename} в архиве слишком большой")
    return data


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def parse(data: bytes, *, authenticate_at: Path | None = None) -> Archive:
    authenticated = data.startswith(FULL_HEADER)
    if authenticated:
        if authenticate_at is None or len(data) > MAX_FULL_ARCHIVE:
            raise BackupError("Для зашифрованного архива требуется полное локальное восстановление")
        try:
            data = service_state.unseal(authenticate_at, FULL_HEADER, data[len(FULL_HEADER) :])
        except (InvalidTag, OSError, ValueError) as error:
            raise BackupError("Полный бэкап не подтверждён ключом этой установки") from error
    try:
        return _parse(data, authenticated)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, zlib.error) as error:
        raise BackupError("Повреждён zip-архив") from error


def _parse(data: bytes, authenticated: bool) -> Archive:
    """Проверяет архив целиком, ничего не записывая."""
    if len(data) > MAX_ARCHIVE:
        raise BackupError("Архив больше 50 МБ")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise BackupError("Это не zip-архив") from None

    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES:
            raise BackupError("Слишком много файлов в архиве")
        names = {info.filename: info for info in entries}
        if len(names) != len(entries):
            raise BackupError("В архиве повторяются имена файлов")
        if MANIFEST not in names or DB_FILE not in names:
            raise BackupError("Это не бэкап Uroboros: нет manifest.json или db.json")

        try:
            manifest_raw = _read(archive, names[MANIFEST], 4096)
            db_raw = _read(archive, names[DB_FILE], MAX_ARCHIVE - len(manifest_raw))
            manifest = json.loads(manifest_raw, object_pairs_hook=_unique_keys)
            dump = json.loads(db_raw, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            raise BackupError("Повреждён manifest.json или db.json") from None
        if not isinstance(manifest, dict):
            raise BackupError("manifest.json: неверная структура")

        modules: dict[str, str] = {}
        remaining = MAX_ARCHIVE - len(manifest_raw) - len(db_raw)
        for name, info in names.items():
            if name in (MANIFEST, DB_FILE) or (name == "modules/" and info.is_dir()):
                continue
            match = _MODULE_RE.fullmatch(name)
            if (
                not match
                or not artifacts.valid_stem(match[1])
                or stat.S_ISLNK(info.external_attr >> 16)
                or (not authenticated and (BUILTIN_DIR / f"{match[1]}.py").exists())
            ):
                raise BackupError(f"Лишний файл в архиве: {name}")
            raw = _read(archive, info, min(remaining, MAX_MODULE))
            remaining -= len(raw)
            try:
                modules[match[1]] = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise BackupError(f"{name} не в UTF-8") from None
    if not isinstance(dump, dict) or not all(
        isinstance(owner, str) and isinstance(keys, dict) for owner, keys in dump.items()
    ):
        raise BackupError("db.json: неверная структура")

    installed = dump.get(LOADER_OWNER, {}).get("installed", {})
    if not isinstance(installed, dict) or any(
        not artifacts.valid_stem(stem)
        or (BUILTIN_DIR / f"{stem}.py").exists()
        or not isinstance(origin, str)
        or origin == "builtin"
        for stem, origin in installed.items()
    ):
        raise BackupError("db.json: неверный список модулей")
    caches = dump.get(LOADER_OWNER, {}).get("libs", {})
    if not isinstance(caches, dict) or any(name != lib_file_name(url) for url, name in caches.items()):
        raise BackupError("db.json: недопустимое имя кеша библиотеки")
    missing = set(installed) - set(modules)
    if missing and (not authenticated or manifest.get("missing_modules") != sorted(missing)):
        raise BackupError(f"В архиве нет файлов модулей: {', '.join(sorted(missing))}")
    if not authenticated and set(modules) - set(installed):
        raise BackupError("Архив содержит незарегистрированные файлы модулей")
    # An older schema is migrated on the restart after restoring; a newer one this version can't read.
    if migrations.dump_version(dump) > migrations.LATEST:
        raise BackupError("Бэкап сделан более новой версией Uroboros: сначала обновитесь (.update)")
    owner = manifest.get("owner")
    return Archive(dump, modules, owner if type(owner) is int else None, authenticated)


def import_settings(archive: Archive, db: Database) -> dict[str, dict[str, Any]]:
    """Preserve service settings and carry loader metadata only for locally known content."""
    current = db.dump()
    result = {
        owner: keys
        for owner, keys in archive.dump.items()
        if not owner.startswith(SYSTEM_PREFIX) and owner not in _LOCAL_MODULES
    }
    result.update(
        {owner: keys for owner, keys in current.items() if owner.startswith(SYSTEM_PREFIX) or owner in _LOCAL_MODULES}
    )
    preferences = result.setdefault(MAIN_OWNER, {})
    incoming = archive.dump.get(MAIN_OWNER, {})
    for key in ("prefix", "lang"):
        if isinstance(incoming.get(key), str) and 0 < len(incoming[key]) <= 16:
            preferences[key] = incoming[key]

    loader = result.setdefault(LOADER_OWNER, {})
    hashes = loader.get("hashes", {})
    installed = loader.get("installed", {})
    pins = loader.get("pins", {})
    trusted = loader.get("trusted", {})
    if isinstance(trusted, list):
        trusted = {stem: hashes.get(stem) for stem in trusted}
    new_hashes = {stem: source_hash(source) for stem, source in archive.modules.items()}
    same = {stem for stem, digest in new_hashes.items() if hashes.get(stem) == digest}
    if WORKER_OWNER in result:
        result[WORKER_OWNER] = {stem: state for stem, state in result[WORKER_OWNER].items() if stem in same}
    loader.update(
        installed={
            stem: installed[stem] if stem in same and stem in installed else f"file:backup/{stem}.py"
            for stem in new_hashes
        },
        hashes=new_hashes,
        pins={stem: pin for stem, pin in pins.items() if stem in same},
        trusted={stem: digest for stem, digest in trusted.items() if new_hashes.get(stem) == digest and digest},
    )
    return result


def restore(data: bytes, db: Database, modules_dir: Path, *, full: bool = False) -> Restored:
    """Import an archive, or explicitly restore a full archive authenticated by this installation."""
    archive = parse(data, authenticate_at=modules_dir.parent if full else None)
    if full and not archive.authenticated:
        raise BackupError("Полный бэкап не подтверждён ключом этой установки")
    dump = archive.dump if full else import_settings(archive, db)
    return apply(dump, archive.modules, db, modules_dir)


def save_previous(db: Database, modules_dir: Path) -> None:
    path = service_state.directory(modules_dir.parent) / PREVIOUS_ARCHIVE
    data = create(db, modules_dir, full=True)
    parse(data, authenticate_at=modules_dir.parent)
    service_state.atomic_write(path, data)


def _journal_path(modules_dir: Path) -> Path:
    root = service_state.directory(modules_dir.parent) / "restore"
    if root.resolve() != root:
        raise BackupError("Каталог журнала восстановления перенаправлен")
    return root


def recover(db: Database, modules_dir: Path) -> None:
    """Complete recovery before loading modules or starting a new restore."""
    modules_dir = artifacts.source_directory(modules_dir)
    root = _journal_path(modules_dir)
    if not root.exists():
        return
    journal = root / "journal.json"
    if journal.is_file():
        try:
            record, signature = json.loads(journal.read_bytes())
            payload = json.dumps(record, sort_keys=True).encode("ascii")
            token, name, old, new = record
            if name != modules_dir.name or not service_state.verify(
                modules_dir.parent, _RESTORE_PURPOSE, payload, signature
            ):
                raise ValueError("Invalid restore journal")
        except (OSError, ValueError, TypeError, RecursionError) as error:
            raise BackupError("Не удалось проверить журнал восстановления") from error
        if not db.restored(token):
            for stem in new:
                if stem not in old:
                    artifacts.source_path(modules_dir, stem).unlink(missing_ok=True)
            for stem in old:
                previous = artifacts.source_path(root / "previous", stem)
                if previous.exists():
                    service_state.atomic_write(artifacts.source_path(modules_dir, stem), previous.read_bytes())
            service_state.sync_directory(modules_dir)
        journal.unlink()
        service_state.sync_directory(root)
    shutil.rmtree(root)


def apply(dump: dict[str, dict[str, Any]], modules: dict[str, str], db: Database, modules_dir: Path) -> Restored:
    """Publish prepared sources and commit the database from its owning thread."""
    if db.frozen:
        raise BackupError("Восстановление уже выполнено. Дождитесь перезапуска.")
    caches = dump.get(LOADER_OWNER, {}).get("libs", {})
    if not isinstance(caches, dict) or any(name != lib_file_name(url) for url, name in caches.items()):
        raise BackupError("Недопустимое имя кеша библиотеки")
    modules_dir = artifacts.source_directory(modules_dir)
    paths = {stem: artifacts.source_path(modules_dir, stem) for stem in modules}
    for url in caches:
        artifacts.source_path(modules_dir / "libs", lib_file_name(url).removesuffix(".py"))
    recover(db, modules_dir)
    old = _saved_sources(modules_dir)
    modules_dir.mkdir(parents=True, exist_ok=True)
    service_state.sync_directory(modules_dir.parent)
    root = _journal_path(modules_dir)
    root.parent.mkdir(mode=0o700, exist_ok=True)
    root.mkdir(mode=0o700)
    service_state.sync_directory(root.parent)
    token = secrets.token_hex(16)
    staged, previous = root / "staged", root / "previous"
    try:
        staged.mkdir(mode=0o700)
        previous.mkdir(mode=0o700)
        for stem, source in modules.items():
            service_state.atomic_write(staged / f"{stem}.py", source.encode("utf-8"))
        for stem, path in old.items():
            service_state.atomic_write(previous / f"{stem}.py", path.read_bytes())
        service_state.sync_directory(root)
        record = [token, modules_dir.name, sorted(old), sorted(paths)]
        payload = json.dumps(record, sort_keys=True).encode("ascii")
        signature = service_state.sign(modules_dir.parent, _RESTORE_PURPOSE, payload)
        service_state.atomic_write(root / "journal.json", json.dumps([record, signature]).encode("ascii"))
        for stem, path in old.items():
            if stem not in paths:
                path.unlink()
        for stem, path in paths.items():
            (staged / f"{stem}.py").replace(path)
        service_state.sync_directory(modules_dir)
        db.replace_all(dump, restore_id=token)
        db.freeze()
    except Exception:
        recover(db, modules_dir)
        raise
    return Restored(keys=sum(len(keys) for keys in dump.values()), modules=sorted(modules))

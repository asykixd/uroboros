"""Local inspection and recovery commands that never connect to Telegram."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import artifacts, backup, download, github, logs, migrations, scan, service_state
from .database import LOADER_OWNER, MAIN_OWNER, Database
from .errors import LoadError
from .extension_source import parse_meta, parse_requires, parse_requires_modules, source_hash
from .lock import InstanceLock

COMMANDS = {"doctor", "modules", "backup"}


def _read_database(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)


def _setting(conn: sqlite3.Connection, owner: str, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM kv WHERE owner = ? AND key = ?", (owner, key)).fetchone()
    return default if row is None else json.loads(row[0])


def doctor(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "uroboros.db"
    result: dict[str, Any] = {
        "database": "missing",
        "schema": None,
        "supported_schema": migrations.LATEST,
        "last_manual_backup": None,
        "last_automatic_backup": None,
    }
    if path.is_file():
        try:
            with closing(_read_database(path)) as conn:
                checks = conn.execute("PRAGMA quick_check")
                if checks.fetchone() != ("ok",) or checks.fetchone() is not None:
                    raise ValueError("SQLite check failed")
                schema = _setting(conn, MAIN_OWNER, migrations.SCHEMA_KEY, 0)
                if type(schema) is not int or schema < 0:
                    raise ValueError("Invalid schema version")
                result.update(database="ok", schema=schema)
                for name, key in (("manual", "last_manual"), ("automatic", "last_auto")):
                    stamp = _setting(conn, "Backup", key)
                    if type(stamp) in (int, float) and 0 < stamp < 2**53:
                        result[f"last_{name}_backup"] = stamp
        except (OSError, sqlite3.Error, ValueError):
            result["database"] = "unreadable"
    return result


def _source(path: Path) -> str:
    with path.open("rb") as file:
        raw = file.read(download.MAX_SIZE + 1)
    if len(raw) > download.MAX_SIZE:
        raise LoadError("Исходник больше 2 МБ")
    return download.decode(raw)


def _origin(value: str) -> str:
    if value.startswith("file:"):
        return "file:" + Path(value[5:]).name
    url = urlsplit(value)
    if url.scheme == "https" and url.hostname:
        return f"https://{url.hostname}{url.path}"
    return "unknown"


def _describe(source: str) -> dict[str, Any]:
    report = scan.scan(source)
    return {
        "sha256": source_hash(source),
        "packages": parse_requires(source),
        "modules": [_origin(url) for url in parse_requires_modules(source)],
        "declared_permissions": None if report.declared is None else sorted(report.declared),
        "observed_permissions": sorted(report.uses),
        "broker": parse_meta(source).get("broker") == "reply",
        "scan_requires_confirmation": bool(report.dangerous),
    }


def modules(data_dir: Path, path: Path | None = None, against: str | None = None) -> tuple[Any, bool]:
    directory = data_dir / "modules"
    db_path = data_dir / "uroboros.db"
    installed, hashes, pins = {}, {}, {}
    if db_path.is_file():
        with closing(_read_database(db_path)) as conn:
            installed = _setting(conn, LOADER_OWNER, "installed", {})
            hashes = _setting(conn, LOADER_OWNER, "hashes", {})
            pins = _setting(conn, LOADER_OWNER, "pins", {})
    if path is not None:
        plan = _describe(_source(path))
        old = hashes.get(against) if against else None
        if against is not None and against not in installed:
            raise LoadError("Указанный модуль не установлен")
        permissions = None
        if against is not None:
            previous = artifacts.source_path(directory, against)
            if previous.is_file():
                source = _source(previous)
                if source_hash(source) == old:
                    permissions = _describe(source)
        scopes = None
        if permissions is not None:
            previous_scopes = set(permissions["observed_permissions"]) | set(permissions["declared_permissions"] or ())
            new_scopes = set(plan["observed_permissions"]) | set(plan["declared_permissions"] or ())
            scopes = {"added": sorted(new_scopes - previous_scopes), "removed": sorted(previous_scopes - new_scopes)}
        plan.update(
            source=f"file:{path.name}",
            previous_sha256=old,
            permissions_delta=scopes,
            broker_changed=None if permissions is None else plan["broker"] != permissions["broker"],
            requires_approval=old != plan["sha256"],
            commit_pin=None,
            publisher="unverified",
        )
        return plan, True
    records = []
    for stem, origin in sorted(installed.items()):
        target = artifacts.source_path(directory, stem)
        record: dict[str, Any] = {
            "module": stem,
            "source": _origin(origin),
            "approved_sha256": hashes.get(stem),
            "commit_pin": github.commit_link(pins[stem]) if stem in pins else None,
            "publisher": "unverified",
            "sha256_matches": False,
        }
        if target.is_file():
            source = _source(target)
            record.update(_describe(source), sha256_matches=record["approved_sha256"] == source_hash(source))
        records.append(record)
    return records, all(record["sha256_matches"] for record in records)


def _backup_operation(args: argparse.Namespace, data_dir: Path) -> dict[str, Any]:
    with args.archive.open("rb") as file:
        data = file.read(backup.MAX_FULL_ARCHIVE + 1)
    archive = backup.parse(data, authenticate_at=data_dir)
    digest = hashlib.sha256(data).hexdigest()
    result = {
        "sha256": digest,
        "authenticated": archive.authenticated,
        "schema": migrations.dump_version(archive.dump),
        "files": len(archive.modules),
        "settings": sum(map(len, archive.dump.values())),
        "dangerous_modules": sorted(stem for stem, source in archive.modules.items() if scan.scan(source).dangerous),
    }
    if args.action == "verify":
        return result
    if args.apply and args.sha256 != digest:
        raise LoadError("Для записи передайте SHA-256 проверенного архива через --sha256")
    directory, db_path = data_dir / "modules", data_dir / "uroboros.db"
    snapshot_path = service_state.directory(data_dir) / backup.PREVIOUS_ARCHIVE
    lock = InstanceLock(data_dir / "uroboros.lock")
    if not lock.acquire():
        raise LoadError("Остановите Uroboros перед локальным восстановлением")
    try:
        # Use a scratch database for the preview so checking a missing DB does not create it.
        with closing(
            Database(
                db_path if args.apply or db_path.is_file() else ":memory:",
                readonly=not args.apply and db_path.is_file(),
            )
        ) as db:
            if args.apply:
                artifacts.recover(directory, db)
                backup.recover(db, directory)
            dump = archive.dump if archive.authenticated else backup.import_settings(archive, db)
            result.update(backup.preview(db, directory, archive, dump), snapshot=str(snapshot_path))
            if args.apply:
                backup.save_previous(db, directory)
                backup.apply(dump, archive.modules, db, directory)
                result["applied"] = True
    finally:
        lock.release()
    return result


def run(argv: list[str], data_dir: Path) -> int:
    parser = argparse.ArgumentParser(prog=f"uroboros {argv[0]}")
    if argv[0] == "doctor":
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args(argv[1:])
        data = doctor(data_dir)
        print(json.dumps(data, ensure_ascii=True) if args.json else "\n".join(f"{k} = {v}" for k, v in data.items()))
        return int(data["database"] != "ok" or data["schema"] > migrations.LATEST)
    actions = parser.add_subparsers(dest="action", required=True)
    verify = actions.add_parser("verify")
    if argv[0] == "modules":
        plan = actions.add_parser("plan")
        plan.add_argument("source", type=Path)
        plan.add_argument("--against", metavar="MODULE")
    else:
        verify.add_argument("archive", type=Path)
        restore = actions.add_parser("restore")
        restore.add_argument("archive", type=Path)
        restore.add_argument("--apply", action="store_true")
        restore.add_argument("--sha256")
    args = parser.parse_args(argv[1:])
    try:
        if argv[0] == "modules":
            data, ok = modules(data_dir, getattr(args, "source", None), getattr(args, "against", None))
        else:
            data, ok = _backup_operation(args, data_dir), True
        print(logs.redact(json.dumps(data, ensure_ascii=True, indent=2)))
        return int(not ok)
    except (OSError, ValueError, sqlite3.Error, LoadError) as error:
        parser.exit(1, logs.redact(str(error)) + "\n")

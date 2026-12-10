"""Local, content-verified wheels for the previous core environment."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from importlib import metadata
from pathlib import Path, PurePosixPath

from packaging.requirements import Requirement
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from . import service_state

CORE = "uroboros-userbot"
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_WHEELS = 64
MAX_BYTES = 256 * 1024 * 1024
MAX_MANIFEST = 32 * 1024


def installed() -> dict[str, str]:
    """Record exact versions of the installed core requirements and their selected extras."""
    pending: list[tuple[metadata.Distribution, frozenset[str]]] = [(metadata.distribution(CORE), frozenset())]
    seen: set[tuple[str, frozenset[str]]] = set()
    pinned: dict[str, str] = {}
    while pending:
        dist, extras = pending.pop()
        name = canonicalize_name(dist.metadata["Name"])
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        if name != CORE:
            pinned[name] = str(Version(dist.version))
        if len(pinned) > MAX_WHEELS:
            raise ValueError("Слишком много зависимостей для отката")
        for item in dist.requires or ():
            requirement = Requirement(item)
            if requirement.marker and not any(requirement.marker.evaluate({"extra": extra}) for extra in extras | {""}):
                continue
            pending.append((metadata.distribution(requirement.name), frozenset(requirement.extras)))
    return pinned


def _root(data_dir: Path, digest: str) -> Path:
    if DIGEST.fullmatch(digest) is None:
        raise ValueError("Некорректный хеш набора зависимостей")
    target = service_state.directory(data_dir) / f"dependencies-{digest}"
    if target.resolve() != target:
        raise ValueError("Каталог зависимостей перенаправлен")
    return target


def _wheel_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _check_size(paths: list[Path]) -> None:
    if sum(path.stat().st_size for path in paths) > MAX_BYTES:
        raise ValueError("Набор зависимостей для отката слишком большой")


def pack_installed_wheel(dist: metadata.Distribution, directory: Path, remaining: int) -> tuple[Path, int]:
    """Rebuild a local wheel from the existing wheel installation."""
    files = dist.files or ()
    metadata_files = [file for file in files if file.name == "WHEEL" and file.parent.name.endswith(".dist-info")]
    name = canonicalize_name(dist.metadata["Name"])
    if len(metadata_files) != 1 or len(metadata_files[0].parts) != 2:
        raise ValueError(f"У {name} нет списка файлов установленного wheel")
    info = metadata_files[0].parent
    allowed_tags = set(map(str, sys_tags()))
    wheel_info = dist.read_text("WHEEL") or ""
    tag = next(
        (line[5:] for line in wheel_info.splitlines() if line.startswith("Tag: ") and line[5:] in allowed_tags), ""
    )
    version = Version(dist.version)
    wheel_name = f"{name.replace('-', '_')}-{version}-{tag}.whl"
    parse_wheel_filename(wheel_name)
    path = directory / wheel_name
    site = Path(str(dist.locate_file(""))).resolve()
    scripts = {item.name for item in dist.entry_points if item.group in ("console_scripts", "gui_scripts")}
    output = io.StringIO(newline="")
    record = csv.writer(output, lineterminator="\n")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file in files:
            if "__pycache__" in file.parts or file.suffix == ".pyc":
                continue
            if file.parent == info and file.name in {"RECORD", "INSTALLER", "REQUESTED", "direct_url.json"}:
                continue
            if ".." in file.parts:
                script = file.name.removesuffix(".exe").removesuffix("-script.py")
                if script in scripts:
                    continue  # pip regenerates command-line entry points from entry_points.txt.
                raise ValueError(f"Пакет {name} хранит данные вне каталога зависимостей")
            if file.is_absolute() or "\\" in file.as_posix():
                raise ValueError(f"Некорректный путь в RECORD пакета {name}")
            source = Path(str(dist.locate_file(file))).resolve()
            if not source.is_relative_to(site) or not source.is_file():
                raise ValueError(f"Недоступный или перенаправленный файл пакета {name}: {file}")
            # A pip --target install may keep generated scripts under bin/ in its distribution root.
            if file.parts[0] in ("bin", "Scripts") and file.name.removesuffix(".exe") in scripts:
                continue
            size = 0
            checksum = hashlib.sha256()
            filename = file.as_posix()
            member_info = zipfile.ZipInfo(filename)
            member_info.compress_type = zipfile.ZIP_DEFLATED
            member_info.external_attr = (source.stat().st_mode & 0o777) << 16
            with source.open("rb") as contents, archive.open(member_info, "w") as member:
                for block in iter(lambda: contents.read(65536), b""):
                    remaining -= len(block)
                    if remaining < 0:
                        raise ValueError("Набор зависимостей для отката слишком большой")
                    member.write(block)
                    checksum.update(block)
                    size += len(block)
            digest = base64.urlsafe_b64encode(checksum.digest()).rstrip(b"=").decode("ascii")
            record.writerow((filename, f"sha256={digest}", size))
        record_name = (PurePosixPath(info) / "RECORD").as_posix()
        record.writerow((record_name, "", ""))
        archive.writestr(record_name, output.getvalue())
    with path.open("rb+") as wheel:
        os.fsync(wheel.fileno())
    return path, remaining


def prepare(data_dir: Path) -> str:
    pinned = installed()
    if not pinned:
        return ""
    root = service_state.directory(data_dir)
    root.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dependencies-", dir=root) as temp:
        wheel_dir = Path(temp) / "wheels"
        wheel_dir.mkdir()
        remaining = MAX_BYTES
        wheels = []
        for name, version in sorted(pinned.items()):
            dist = metadata.distribution(name)
            if str(Version(dist.version)) != version:
                raise ValueError(f"Установленная версия {name} изменилась при подготовке снимка")
            wheel, remaining = pack_installed_wheel(dist, wheel_dir, remaining)
            wheels.append(wheel)
        _check_size(wheels)
        payload = json.dumps({wheel.name: _wheel_digest(wheel) for wheel in wheels}, sort_keys=True).encode("ascii")
        digest = hashlib.sha256(payload).hexdigest()
        target = _root(data_dir, digest)
        if not target.exists():
            service_state.atomic_write(wheel_dir / "manifest.json", payload)
            try:
                wheel_dir.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
            service_state.sync_directory(root)
        step(data_dir, digest)
        return digest


def step(data_dir: Path, digest: str) -> tuple[str, ...]:
    root = _root(data_dir, digest)
    manifest = root / "manifest.json"
    if manifest.resolve() != manifest:
        raise ValueError("Манифест зависимостей перенаправлен")
    with manifest.open("rb") as file:
        payload = file.read(MAX_MANIFEST + 1)
    if len(payload) > MAX_MANIFEST or hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("Хеш манифеста зависимостей не совпал")
    record = json.loads(payload)
    if not isinstance(record, dict) or not 1 <= len(record) <= MAX_WHEELS:
        raise ValueError("Некорректный манифест зависимостей")
    paths = []
    for name, checksum in sorted(record.items()):
        parse_wheel_filename(name)
        path = root / name
        if (
            path.name != name
            or path.resolve() != path
            or not isinstance(checksum, str)
            or not DIGEST.fullmatch(checksum)
        ):
            raise ValueError("Некорректное колесо в манифесте")
        paths.append(path)
    _check_size(paths)
    if any(_wheel_digest(path) != record[path.name] for path in paths):
        raise ValueError("Хеш колеса зависимости не совпал")
    return (
        sys.executable,
        "-m",
        "pip",
        "--isolated",
        "install",
        "--disable-pip-version-check",
        "--no-index",
        "--no-deps",
        "--force-reinstall",
        *map(str, paths),
    )


def discard(data_dir: Path, digest: str) -> None:
    root = _root(data_dir, digest)
    for path in root.glob("*.whl"):
        path.unlink()
    (root / "manifest.json").unlink()
    root.rmdir()

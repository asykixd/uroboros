"""Source metadata and validation without extension execution."""

from __future__ import annotations

import hashlib
import re
from importlib import metadata

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from . import __version__, artifacts, github, scan
from .errors import LoadError

REQUIRES_RE = re.compile(r"^\s*#\s*requires:\s*(.+)$", re.MULTILINE)
META_RE = re.compile(r"^\s*#\s*meta\s+(\w+)\s*:\s*(.+?)\s*$", re.MULTILINE)
REQUIRES_CORE_RE = re.compile(r"^\s*#\s*requires_uroboros\s*:\s*(?:>=)?\s*(\S+)\s*$", re.MULTILINE)
REQUIRES_MODULE_RE = re.compile(r"^\s*#\s*requires_module\s*:\s*(.+)$", re.MULTILINE)


def parse_requires(source: str) -> list[str]:
    return [pkg for match in REQUIRES_RE.findall(source) for pkg in match.split()]


# Имя пакета, необязательные extras и ограничения версии: requests, pillow>=10, httpx[http2]==0.27.*
REQUIREMENT_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
    r"(?:\[[A-Za-z0-9._-]+(?:,[A-Za-z0-9._-]+)*\])?"
    r"(?:(?:==|!=|>=|<=|~=|>|<)[A-Za-z0-9.*+!_-]+(?:,(?:==|!=|>=|<=|~=|>|<)[A-Za-z0-9.*+!_-]+)*)?$"
)


def check_requires(source: str) -> None:
    """В ``# requires:`` — только имена пакетов с версиями: без ссылок, путей и опций pip."""
    bad = [pkg for pkg in parse_requires(source) if not REQUIREMENT_RE.match(pkg)]
    if bad:
        raise LoadError(
            f"В # requires: допустимы только имена пакетов с версиями (например pillow>=10), а не: {', '.join(bad)}"
        )


def missing_packages(source: str) -> list[str]:
    """Check declared requirements against installed metadata without importing plugin code."""
    check_requires(source)
    missing = []
    seen: set[Requirement] = set()

    def satisfied(requirement: Requirement) -> bool:
        if requirement in seen:
            return True
        try:
            dist = metadata.distribution(requirement.name)
        except metadata.PackageNotFoundError:
            return False
        if not requirement.specifier.contains(dist.version, prereleases=True):
            return False
        extras = {canonicalize_name(extra) for extra in requirement.extras}
        if not extras.issubset(canonicalize_name(extra) for extra in dist.metadata.get_all("Provides-Extra", [])):
            return False
        seen.add(requirement)
        for declaration in dist.requires or ():
            dependency = Requirement(declaration)
            if dependency.marker and not any(dependency.marker.evaluate({"extra": extra}) for extra in (extras | {""})):
                continue
            if not satisfied(dependency):
                seen.discard(requirement)
                return False
        return True

    for spec in parse_requires(source):
        seen.clear()
        try:
            if not satisfied(Requirement(spec)):
                missing.append(spec)
        except (InvalidRequirement, ValueError) as error:
            raise LoadError(f"Не удалось проверить # requires: {spec}") from error
    return missing


def check_packages(source: str) -> None:
    missing = missing_packages(source)
    if missing:
        raise LoadError(f"Не удовлетворены зависимости # requires: {', '.join(missing)}. Код не загружен.")


def parse_permissions(source: str) -> set[str] | None:
    """Known permissions from ``# meta permissions``; None if the module has no such header."""
    parsed = scan.parse_permissions(source)
    return None if parsed is None else parsed[0] & set(scan.PERMISSIONS)


def parse_meta(source: str) -> dict[str, str]:
    """``# meta developer: @me`` → ``{"developer": "@me"}``."""
    return {key.lower(): value for key, value in META_RE.findall(source)}


def version_tuple(version: str) -> tuple[int, ...]:
    """``"0.2"`` → ``(0, 2, 0)``, ``"0.1.1b2"`` → ``(0, 1, 1)``: суффиксы бет не учитываются."""
    match = re.match(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", version.strip())
    if not match:
        raise ValueError(version)
    return tuple(int(part or 0) for part in match.groups())


def check_core_version(source: str) -> None:
    match = REQUIRES_CORE_RE.search(source)
    if not match:
        return
    try:
        required = version_tuple(match[1])
    except ValueError:
        raise LoadError(f"Непонятная версия в requires_uroboros: {match[1]}") from None
    if version_tuple(__version__) < required:
        raise LoadError(f"Модулю нужен Uroboros {match[1]} или новее, установлен {__version__}. Обновитесь: .update")


def parse_requires_modules(source: str) -> list[str]:
    """``# requires_module: owner/repo/name`` (or a URL) → download URLs of the modules this one needs."""
    urls = []
    for spec in (spec for match in REQUIRES_MODULE_RE.findall(source) for spec in match.split()):
        url = github.to_raw_url(spec) or (spec if spec.startswith("https://") else None)
        if url is None:
            raise LoadError(f"В # requires_module: нужна ссылка или owner/repo/модуль, а не: {spec}")
        if url not in urls:
            urls.append(url)
    return urls


def same_module_url(a: str, b: str) -> bool:
    """Same file, ignoring the GitHub branch or commit: ``.../o/r/HEAD/m.py`` is ``.../o/r/<sha>/m.py``."""
    if a == b:
        return True
    raw_a, raw_b = github.split_raw(a), github.split_raw(b)
    return raw_a is not None and raw_b is not None and (raw_a[0].lower(), raw_a[2]) == (raw_b[0].lower(), raw_b[2])


def lib_file_name(url: str) -> str:
    """Имя файла кеша: читаемое начало и хеш ссылки, чтобы не было коллизий."""
    base = make_stem(url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".py"))[:40]
    return f"{base}_{hashlib.sha256(url.encode()).hexdigest()[:10]}.py"


def source_hash(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def make_stem(name: str) -> str:
    stem = re.sub(r"[^a-z0-9_]", "_", name.lower())[:200] or "module"
    return stem if artifacts.valid_stem(stem) else f"module_{stem}"

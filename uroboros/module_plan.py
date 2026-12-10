"""Prepare and inspect an exact set of extension sources before activation."""

import asyncio
from dataclasses import dataclass, field

from . import download, github, scan
from .errors import LoadError
from .extension_source import same_module_url

DEPENDENCY_DEPTH = 8
DEPENDENCY_COUNT = 32
DEPENDENCY_BYTES = 8 * 1024 * 1024
DEPENDENCY_TIMEOUT = 60


@dataclass
class Candidate:
    source: str
    origin: str
    pin: str | None
    report: scan.Report
    verified: bool = False
    deps: list["Candidate"] = field(default_factory=list)

    @property
    def everything(self) -> list["Candidate"]:
        """Dependencies first, in activation order."""
        return [*self.deps, self]


async def resolve_deps(loader, candidate: Candidate, strings) -> Candidate:
    """Download missing dependencies under a single depth, size and time budget."""
    ordered: list[Candidate] = []
    seen: list[str] = []
    size = len(candidate.source.encode())

    async def visit(current, path):
        nonlocal size
        for url in loader.missing_modules(current.source):
            if any(same_module_url(url, step) for step in path):
                raise LoadError(strings("cycle", chain=" → ".join([*path, url])))
            if any(same_module_url(url, done) for done in seen):
                continue
            if len(path) >= DEPENDENCY_DEPTH or len(seen) >= DEPENDENCY_COUNT:
                raise LoadError("Превышен предел глубины или количества зависимостей")
            seen.append(url)
            dep = await fetch_candidate(url)
            size += len(dep.source.encode())
            if size > DEPENDENCY_BYTES:
                raise LoadError("Превышен суммарный размер исходников зависимостей")
            await visit(dep, [*path, url])
            ordered.append(dep)

    try:
        await asyncio.wait_for(visit(candidate, [candidate.origin]), DEPENDENCY_TIMEOUT)
    except asyncio.TimeoutError as error:
        raise LoadError("Истёк срок загрузки зависимостей") from error
    candidate.deps = ordered
    return candidate


async def _fetch_candidate(url: str, data: bytes | None) -> Candidate:
    pinned = await github.pin(url)
    if pinned is not None:
        data = await download.download(pinned[0])
    elif data is None:
        data = await download.download(url)
    expected = await github.manifest_hash(pinned[0] if pinned else url)
    if expected is not None:
        github.verify(data, expected)
    source = download.decode(data)
    return Candidate(source, url, pinned[0] if pinned else None, scan.scan(source), expected is not None)


async def fetch_candidate(url: str, data: bytes | None = None) -> Candidate:
    """Resolve the source and verify any published content hash within one deadline."""
    try:
        return await asyncio.wait_for(_fetch_candidate(url, data), download.TIMEOUT)
    except asyncio.TimeoutError as error:
        raise LoadError("Истёк срок загрузки расширения") from error

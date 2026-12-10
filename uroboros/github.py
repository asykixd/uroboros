"""Разбор ссылок на GitHub: модули и репозитории модулей."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .errors import LoadError

log = logging.getLogger(__name__)

RAW = "https://raw.githubusercontent.com"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MANIFEST = "manifest.json"
MANIFEST_SIZE = 256 * 1024
MAX_REPO_LIST = 2 * 1024 * 1024
REQUEST_TIMEOUT = 30
_NAME = r"[A-Za-z0-9_.-]+"

_REPO_URL_RE = re.compile(rf"^(?:https?://)?(?:www\.)?github\.com/({_NAME})/({_NAME}?)(?:\.git)?/?$")
_REPO_SHORT_RE = re.compile(rf"^({_NAME})/({_NAME})$")
_FILE_URL_RE = re.compile(rf"^(?:https?://)?(?:www\.)?github\.com/({_NAME})/({_NAME})/(?:blob|raw)/([^/]+)/(.+)$")
_FILE_SHORT_RE = re.compile(rf"^({_NAME})/({_NAME})/(.+)$")


class _GitHubRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = urlsplit(newurl)
        if (
            destination.scheme != "https"
            or destination.hostname != urlsplit(req.full_url).hostname
            or destination.port not in (None, 443)
            or destination.username is not None
            or destination.password is not None
        ):
            raise LoadError("GitHub перенаправил запрос за пределы исходного HTTPS-адреса")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_GitHubRedirect())


def _read(request: urllib.request.Request, limit: int) -> bytes:
    deadline = time.monotonic() + REQUEST_TIMEOUT
    result = bytearray()
    with _opener.open(request, timeout=REQUEST_TIMEOUT) as response:
        while len(result) <= limit:
            if time.monotonic() >= deadline:
                raise TimeoutError("Истёк срок запроса к GitHub")
            chunk = response.read1(min(64 * 1024, limit + 1 - len(result)))
            if not chunk:
                break
            result.extend(chunk)
    if time.monotonic() >= deadline:
        raise TimeoutError("Истёк срок запроса к GitHub")
    return bytes(result)


def parse_repo(spec: str) -> str | None:
    """``owner/repo`` или ``https://github.com/owner/repo`` → ``owner/repo``."""
    spec = spec.strip()
    match = _REPO_URL_RE.match(spec) or _REPO_SHORT_RE.match(spec)
    return f"{match[1]}/{match[2]}" if match else None


def to_raw_url(spec: str) -> str | None:
    """Ссылка или короткий путь к файлу на GitHub → прямая ссылка на содержимое.

    Поддерживается:
      https://github.com/owner/repo/blob/main/path/mod.py
      https://raw.githubusercontent.com/owner/repo/main/mod.py (как есть)
      owner/repo/path/mod  (ветка по умолчанию, .py можно не писать)
    """
    spec = spec.strip()
    if spec.startswith(RAW + "/"):
        return spec
    if match := _FILE_URL_RE.match(spec):
        owner, repo, ref, path = match.groups()
        return f"{RAW}/{owner}/{repo}/{ref}/{path}"
    if not spec.startswith(("http://", "https://")) and (match := _FILE_SHORT_RE.match(spec)):
        owner, repo, path = match.groups()
        if not path.endswith(".py"):
            path += ".py"
        return f"{RAW}/{owner}/{repo}/HEAD/{path}"
    return None


def repo_of(url: str) -> str | None:
    """Из какого репозитория прямая ссылка: ``https://raw.githubusercontent.com/o/r/...`` → ``o/r``."""
    if not url.startswith(RAW + "/"):
        return None
    parts = url[len(RAW) + 1 :].split("/")
    return f"{parts[0]}/{parts[1]}" if len(parts) > 2 else None


def split_raw(url: str) -> tuple[str, str, str] | None:
    """``https://raw.githubusercontent.com/o/r/ref/path`` → ``("o/r", "ref", "path")``."""
    if not url.startswith(RAW + "/"):
        return None
    parts = url[len(RAW) + 1 :].split("/", 3)
    if len(parts) < 4 or not all(parts):
        return None
    return f"{parts[0]}/{parts[1]}", parts[2], parts[3]


def resolve_commit(repo: str, ref: str) -> str:
    """SHA коммита, на который сейчас указывает ветка или ``HEAD`` (синхронно, вызывать через to_thread)."""
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/commits/{ref}",
        headers={"User-Agent": "Uroboros", "Accept": "application/vnd.github.sha"},
    )
    sha = _read(request, 100).decode().strip()
    if not SHA_RE.match(sha):
        raise ValueError(f"GitHub вернул не SHA: {sha[:50]}")
    return sha


async def pin(url: str) -> tuple[str, str] | None:
    """Прямая ссылка на GitHub → (ссылка на тот же файл в конкретном коммите, SHA).

    Содержимое по такой ссылке не меняется. None — ссылка не на GitHub или GitHub API недоступен
    (например, кончился лимит запросов): тогда модуль качается по исходной ссылке.
    """
    parts = split_raw(url)
    if parts is None:
        return None
    repo, ref, path = parts
    if SHA_RE.match(ref):
        return url, ref
    try:
        sha = await asyncio.wait_for(asyncio.to_thread(resolve_commit, repo, ref), REQUEST_TIMEOUT)
    except Exception as e:
        log.warning("Не удалось узнать коммит %s@%s: %s", repo, ref, e)
        return None
    return f"{RAW}/{repo}/{sha}/{path}", sha


def commit_link(pinned_url: str) -> str | None:
    """Ссылка на коммит для показа пользователю."""
    parts = split_raw(pinned_url)
    if parts is None or not SHA_RE.match(parts[1]):
        return None
    return f"https://github.com/{parts[0]}/commit/{parts[1]}"


def module_url(repo: str, name: str) -> str:
    name = name if name.endswith(".py") else f"{name}.py"
    return f"{RAW}/{repo}/HEAD/{name}"


def fetch_manifest(repo: str, ref: str) -> bytes | None:
    """``manifest.json`` from the repo root at ``ref``; None if the repo has none (sync, call via to_thread)."""
    request = urllib.request.Request(f"{RAW}/{repo}/{ref}/{MANIFEST}", headers={"User-Agent": "Uroboros"})
    try:
        data = _read(request, MANIFEST_SIZE)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if len(data) > MANIFEST_SIZE:
        raise ValueError(f"{MANIFEST} больше {MANIFEST_SIZE // 1024} КБ")
    return data


def parse_manifest(data: bytes) -> dict[str, str]:
    """``{"modules": {"weather.py": "<sha256>"}}`` → path → sha256. A value may also be ``{"sha256": ...}``."""
    manifest = json.loads(data)
    modules = manifest.get("modules") if isinstance(manifest, dict) else None
    if not isinstance(modules, dict):
        raise ValueError('нет словаря "modules"')
    hashes = {}
    for path, value in modules.items():
        digest = value.get("sha256") if isinstance(value, dict) else value
        if not isinstance(digest, str) or not SHA256_RE.match(digest.lower()):
            raise ValueError(f"неверный sha256 у {path}")
        hashes[str(path).lstrip("/")] = digest.lower()
    return hashes


async def manifest_hash(url: str) -> str | None:
    """sha256 the repo's ``manifest.json`` (same commit as ``url``) lists for this file.

    None: not a GitHub link, the repo has no manifest, or the file isn't listed. A manifest that can't be fetched
    or parsed raises ``LoadError``: a repo that publishes hashes must not silently lose that check.
    """
    parts = split_raw(url)
    if parts is None:
        return None
    repo, ref, path = parts
    try:
        data = await asyncio.wait_for(asyncio.to_thread(fetch_manifest, repo, ref), REQUEST_TIMEOUT)
        if data is None:
            return None
        hashes = parse_manifest(data)
    except Exception as e:
        raise LoadError(f"Не удалось прочитать {MANIFEST} репозитория {repo}: {e}") from e
    return hashes.get(path) or hashes.get(path.removesuffix(".py"))


def verify(data: bytes, expected: str) -> None:
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise LoadError(
            f"Файл не совпадает с {MANIFEST} репозитория: sha256 {actual[:12]}…, ожидался {expected[:12]}…. "
            "Модуль подменён или манифест устарел"
        )


def list_modules(repo: str) -> list[str]:
    """Имена .py-файлов в корне репозитория (синхронно, вызывать через to_thread)."""
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/contents/",
        headers={"User-Agent": "Uroboros", "Accept": "application/vnd.github+json"},
    )
    raw = _read(request, MAX_REPO_LIST)
    if len(raw) > MAX_REPO_LIST:
        raise LoadError("Список файлов репозитория слишком большой")
    items = json.loads(raw)
    return sorted(
        item["name"].removesuffix(".py")
        for item in items
        if item.get("type") == "file" and item["name"].endswith(".py") and not item["name"].startswith("_")
    )

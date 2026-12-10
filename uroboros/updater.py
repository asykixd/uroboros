"""Обновление из git: каналы ``stable`` (последний тег) и ``beta`` (ветка), список изменений, откат.

Ветки: ``master`` — стабильная, ``dev`` — разработка; ``switch`` переключает между ними.
Установка через pip (без git) обновляется с PyPI: ``check_pip`` / ``install_pip``. Ветка ``dev`` в ней —
архив коммита с GitHub (``pip install .../archive/<sha>.zip``): ``prepare_switch_pip`` / ``switch_pip``.

Обновление — только перемотка вперёд (``merge --ff-only``): локальные коммиты и правки не теряются,
а если версия расходится с каналом, обновление отменяется с понятной причиной.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import os
import re
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from . import github, processes, service_state, update_dependencies
from .download import download_source
from .errors import LoadError

REPO_DIR = Path(__file__).resolve().parent.parent
CHANNELS = ("stable", "beta")
DEFAULT_CHANNEL = "beta"
MAX_CHANGELOG = 30
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(.*)$")
VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
BRANCHES = ("master", "dev")
PYPI_URL = "https://pypi.org/pypi/{}/json"
VERSION_KEY_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(.*)$")
GITHUB_REPO = "asykixd/uroboros"
RELEASE_REMOTE = f"https://github.com/{GITHUB_REPO}"
RELEASE_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")
ARCHIVE_URL = "https://github.com/{repo}/archive/{sha}.zip"
ARCHIVE_RE = re.compile(rf"https://github\.com/{GITHUB_REPO}/archive/([0-9a-f]{{40}})\.zip\Z")
DIST_NAME = "uroboros-userbot"
PYPI_INDEX = "https://pypi.org/simple"
SHA_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
RELEASE_LIMIT = 16 * 1024 * 1024


class UpdateError(LoadError):
    """Обновиться нельзя; текст показывается пользователю."""


class InstallError(UpdateError):
    """Новая версия не встала. ``rolled_back`` — вернулась ли прежняя."""

    def __init__(self, stage: str, output: str, *, rolled_back: bool, rollback_output: str = ""):
        super().__init__(f"{stage}:\n{output}")
        self.stage = stage
        self.output = output
        self.rolled_back = rolled_back
        self.rollback_output = rollback_output


@dataclass
class Rollback:
    """How to return to the version installed before an update (see ``healthcheck``)."""

    kind: str  # "git" or "pip"
    ref: str  # git: commit SHA; pip: previous official source
    branch: str = ""
    wheel: str = ""
    digest: str = ""
    dependencies: str = ""


@dataclass
class Update:
    target: str  # что ставим: origin/<ветка> или тег
    label: str  # как показать пользователю
    sha: str
    commits: list[str] = field(default_factory=list)  # «хеш сообщение», новые сверху
    release_tag: str = ""


def in_docker() -> bool:
    return bool(os.environ.get("UROBOROS_DOCKER"))


def is_git_checkout() -> bool:
    return (REPO_DIR / ".git").exists()


async def run_process(*args: str) -> tuple[int, str]:
    """Run an updater subprocess with a time and output budget."""
    return await processes.run(
        args,
        timeout=900,
        limit=1024 * 1024,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},  # git не должен ждать логин в консоли
    )


async def git(*args: str) -> tuple[int, str]:
    return await run_process("git", "-C", str(REPO_DIR), *args)


async def _git_ok(*args: str) -> str:
    code, output = await git(*args)
    if code != 0:
        raise UpdateError(f"git {' '.join(args)}: {output[-500:]}")
    return output


def official_git_remote(url: str) -> bool:
    return url.rstrip("/").removesuffix(".git") in {
        RELEASE_REMOTE,
        f"git@github.com:{GITHUB_REPO}",
        f"ssh://git@github.com/{GITHUB_REPO}",
    }


async def _check_git_origin() -> None:
    if not official_git_remote(await _git_ok("remote", "get-url", "origin")):
        raise UpdateError("Git origin не указывает на официальный репозиторий Uroboros")


def tag_key(tag: str) -> tuple[int, int, int, int] | None:
    """``v0.3.0`` новее ``v0.3.0-dev`` и ``v0.3.0b1``: релиз без суффикса — последним."""
    match = TAG_RE.match(tag)
    if not match:
        return None
    major, minor, patch, suffix = match.groups()
    return int(major), int(minor), int(patch), 0 if suffix else 1


def latest_tag(tags: list[str]) -> str | None:
    keyed = [(tag_key(tag), tag) for tag in tags if tag_key(tag) is not None]
    return max(keyed)[1] if keyed else None


async def check(channel: str) -> Update | None:
    """Скачивает новости канала. Есть что ставить — ``Update``, нет — None."""
    if channel not in CHANNELS:
        raise UpdateError(f"Канал — {' или '.join(CHANNELS)}")
    if channel == "beta":
        await _git_ok("fetch", "--quiet", "origin")
        branch = await _git_ok("rev-parse", "--abbrev-ref", "HEAD")
        if branch == "HEAD":
            raise UpdateError("Репозиторий не на ветке (detached HEAD): переключитесь на master")
        target = label = f"origin/{branch}"
        sha = await _git_ok("rev-parse", f"{target}^{{commit}}")
    else:
        target, sha = await _stable_target()
        label = target

    head = await _git_ok("rev-parse", "HEAD")
    if head == sha:
        return None
    code, _ = await git("merge-base", "--is-ancestor", "HEAD", sha)
    if code != 0:
        code, _ = await git("merge-base", "--is-ancestor", sha, "HEAD")
        if code == 0:
            return None  # стоит версия новее канала (например, переключились с beta на stable)
        raise UpdateError(f"Локальная версия расходится с {label}: обновите вручную (git status, git pull)")
    log = await _git_ok("log", "--oneline", "--no-decorate", f"-{MAX_CHANGELOG + 1}", f"HEAD..{sha}")
    return Update(
        target=target,
        label=label,
        sha=sha,
        commits=[line for line in log.splitlines() if line],
        release_tag=target if channel == "stable" else "",
    )


async def _stable_target() -> tuple[str, str]:
    advertised = await _git_ok("ls-remote", "--tags", RELEASE_REMOTE, "refs/tags/v*")
    refs = {}
    prefix = "refs/tags/"
    for line in advertised.splitlines():
        digest, _, ref = line.partition("\t")
        if SHA_RE.fullmatch(digest) and ref.startswith(prefix):
            refs[ref.removeprefix(prefix)] = digest
    tag = latest_tag([name for name in refs if not name.endswith("^{}")])
    if tag is None:
        raise UpdateError("В канале stable ещё нет релизов")
    await _git_ok("fetch", "--quiet", "--no-tags", RELEASE_REMOTE, f"refs/tags/{tag}")
    sha = await _git_ok("rev-parse", "FETCH_HEAD^{commit}")
    if sha != refs.get(f"{tag}^{{}}", refs[tag]):
        raise UpdateError(f"Тег {tag} изменился во время загрузки")
    return tag, sha


async def install(update: Update, *, data_dir: Path | None = None) -> Rollback:
    """Перематывает на ``update`` и ставит зависимости. При ошибке откатывает git и бросает ``UpdateError``."""
    old = await _git_ok("rev-parse", "HEAD")
    if data_dir is not None:
        await _check_git_origin()
    with tempfile.TemporaryDirectory(prefix="uroboros-release-") as temp:
        constraints = None
        if update.release_tag:
            constraints = Path(temp) / "constraints.txt"
            await asyncio.to_thread(_prepare_git_release, update.release_tag, update.sha, constraints)
            source = await _git_ok("rev-parse", f"{update.sha}:.github/constraints.txt")
            if source != await _git_ok("hash-object", "--no-filters", str(constraints)):
                raise UpdateError("Файл версий зависимостей релиза не совпадает с коммитом")
        dependencies = await _prepare_dependencies(data_dir)
        rollback = Rollback("git", old, dependencies=dependencies)
        if data_dir is not None:
            if not SHA_RE.fullmatch(update.sha):
                raise UpdateError("Не указан точный коммит обновления")
            code, _ = await git("merge-base", "--is-ancestor", old, update.sha)
            if code != 0:
                raise UpdateError("Локальная версия изменилась с момента проверки обновления")
            from . import __version__

            await _prepare_git_install(
                data_dir, rollback, __version__, update.label, branch=await current_branch(), commit=update.sha
            )
        code, output = await git("merge", "--ff-only", update.sha)
        if code != 0:
            raise UpdateError(f"Не удалось обновиться: {output[-500:]}")
        await _finish(("reset", "--keep", old), data_dir, dependencies, constraints=constraints)
    return rollback


async def _prepare_git_install(
    data_dir: Path, rollback: Rollback, previous: str, target: str, *, branch: str, commit: str
) -> None:
    from . import healthcheck

    try:
        await asyncio.to_thread(
            healthcheck.prepare_git_install, data_dir, rollback, previous, target, branch=branch, commit=commit
        )
    except (OSError, ValueError) as error:
        raise UpdateError(f"Не удалось записать состояние перед обновлением: {error}") from error


@dataclass
class Switch:
    branch: str  # куда переходим
    previous: str  # ветка сейчас
    version: str  # версия в целевой ветке
    current_version: str
    spec: str = ""  # что ставить через pip (установка без git)
    sha: str = ""  # exact git revision presented for confirmation


async def current_branch() -> str:
    branch = await _git_ok("rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        raise UpdateError("Репозиторий не на ветке (detached HEAD): переключитесь вручную, git switch master")
    return branch


async def prepare_switch(branch: str, current_version: str) -> Switch:
    """Проверяет, что на ``branch`` можно перейти, и скачивает её."""
    if branch not in BRANCHES:
        raise UpdateError(f"Ветки: {', '.join(BRANCHES)}")
    previous = await current_branch()
    if previous == branch:
        raise UpdateError(f"Уже стоит ветка {branch}")
    changed = await _git_ok("status", "--porcelain", "--untracked-files=no")
    if changed:
        raise UpdateError(f"В папке бота есть изменённые файлы, переключение их затронет:\n{changed[:500]}")
    await _git_ok("fetch", "--quiet", "origin", branch)
    sha = await _git_ok("rev-parse", f"origin/{branch}^{{commit}}")
    source = await _git_ok("show", f"{sha}:uroboros/__init__.py")
    match = VERSION_RE.search(source)
    return Switch(branch, previous, match[1] if match else "?", current_version, sha=sha)


async def switch(target: Switch, *, data_dir: Path | None = None) -> Rollback:
    """Переходит на ветку и ставит зависимости. При ошибке возвращает прежнюю ветку и бросает ``UpdateError``."""
    old = await _git_ok("rev-parse", "HEAD")
    if data_dir is not None:
        await _check_git_origin()
        if target.previous not in BRANCHES or await current_branch() != target.previous:
            raise UpdateError("Исходная ветка изменилась или не поддерживает автоматический откат")
    if target.branch not in BRANCHES or not SHA_RE.fullmatch(target.sha):
        raise UpdateError("Не указан подтверждённый коммит целевой ветки")
    local = f"refs/heads/{target.branch}"
    code, local_sha = await git("rev-parse", "--verify", "--quiet", local)
    exists = code == 0
    if exists:
        code, output = await git("merge-base", "--is-ancestor", local_sha, target.sha)
        if code != 0:
            raise InstallError(f"Локальная ветка {target.branch} расходится с origin", output, rolled_back=True)

    dependencies = await _prepare_dependencies(data_dir)
    rollback = Rollback("git", old, branch=target.previous, dependencies=dependencies)
    if data_dir is not None:
        await _prepare_git_install(
            data_dir,
            rollback,
            target.current_version,
            f"{target.branch} {target.version}",
            branch=target.branch,
            commit=target.sha,
        )
    if exists:
        if local_sha != target.sha:
            # Fetch the already-local commit without forcing the ref or updating a checked-out branch.
            await _git_ok(
                "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", ".", f"{target.sha}:{local}"
            )
        await _git_ok("switch", "--no-guess", target.branch)
        code, output = 0, ""
    else:
        await _git_ok("switch", "--no-track", "-c", target.branch, target.sha)
        code, output = await git("branch", "--set-upstream-to", f"origin/{target.branch}", target.branch)
    if code == 0 and await _git_ok("rev-parse", "HEAD") != target.sha:
        code, output = 1, "Целевая ветка изменилась во время переключения"
    if code != 0:
        back, back_output = await git("switch", target.previous)
        raise InstallError(
            f"Не удалось переключиться на {target.branch}",
            output[-2000:],
            rolled_back=back == 0,
            rollback_output=back_output,
        )
    await _finish(("switch", target.previous), data_dir, dependencies)
    return rollback


async def _finish(
    rollback: tuple[str, ...], data_dir: Path | None, dependencies: str, *, constraints: Path | None = None
) -> None:
    """Ставит зависимости и проверяет, что новая версия импортируется. Нет — ``git <rollback>``."""
    # Новые зависимости ставятся до рестарта: если не встанут, бот после рестарта не запустится.
    stage = "Не удалось установить зависимости"
    pip = (sys.executable, "-m", "pip")
    install = ("install", "-q", "--disable-pip-version-check", "-e", str(REPO_DIR))
    command: tuple[str, ...]
    if constraints is not None:
        command = (*pip, "--isolated", *install, "--index-url", PYPI_INDEX, "--constraint", str(constraints))
    else:
        command = (*pip, *install)
    code, output = await run_process(*command)
    if code == 0:
        stage = "Новая версия не запускается"
        code, output = await run_process(sys.executable, "-c", "import uroboros.main")
    if code == 0:
        return

    rollback_code, rollback_output = await git(*rollback)
    if rollback_code == 0 and data_dir is not None and dependencies:
        rollback_code, rollback_output = await _restore_dependencies(data_dir, dependencies)
    raise InstallError(stage, output[-2000:], rolled_back=rollback_code == 0, rollback_output=rollback_output)


async def _prepare_dependencies(data_dir: Path | None) -> str:
    if data_dir is None:
        return ""
    try:
        return await asyncio.to_thread(update_dependencies.prepare, data_dir)
    except (OSError, ValueError, importlib.metadata.PackageNotFoundError) as error:
        raise UpdateError(f"Не удалось сохранить прежние зависимости: {error}") from error


async def _restore_dependencies(data_dir: Path, digest: str) -> tuple[int, str]:
    try:
        code, output = await run_process(*update_dependencies.step(data_dir, digest))
        if code == 0:
            update_dependencies.discard(data_dir, digest)
        return code, output
    except (OSError, ValueError) as error:
        return 1, str(error)


# --- установка через pip ---


def distribution() -> str | None:
    """Имя пакета на PyPI, из которого установлен Uroboros (None — не через pip)."""
    try:
        names = importlib.metadata.packages_distributions().get("uroboros") or []
    except Exception:
        return None
    return next((name for name in names if canonicalize_name(name) == DIST_NAME), None)


def is_pip_install() -> bool:
    return not is_git_checkout() and distribution() is not None


def version_key(version: str) -> tuple[int, int, int, int] | None:
    """``1.1.0`` новее ``1.1.0.dev0`` и ``1.1.0-dev``: версия без суффикса — последней."""
    match = VERSION_KEY_RE.match(version.strip())
    if not match:
        return None
    major, minor, patch, suffix = match.groups()
    return int(major), int(minor), int(patch), 0 if suffix else 1


def latest_release(releases: dict[str, list], channel: str) -> str | None:
    """Новейшая версия из ответа PyPI: в канале stable — только без суффиксов, отозванные не считаются."""
    candidates = []
    for version, files in releases.items():
        key = version_key(version)
        if key is None or not files or all(file.get("yanked") for file in files):
            continue
        if channel == "stable" and key[3] == 0:
            continue
        candidates.append((key, version))
    return max(candidates)[1] if candidates else None


def _pypi_releases(dist: str) -> dict[str, list]:
    data = _release_fetch(PYPI_URL.format(dist), 4 * 1024 * 1024, ("pypi.org",))
    return json.loads(data)["releases"]


async def _releases(dist: str) -> dict[str, list]:
    try:
        return await asyncio.to_thread(_pypi_releases, dist)
    except Exception as e:
        raise UpdateError(f"Не удалось узнать версии на PyPI: {e}") from e


def _require_dist() -> str:
    dist = distribution()
    if dist is None:
        raise UpdateError("Uroboros установлен не через pip")
    return dist


def _direct_url() -> str | None:
    """Откуда pip поставил пакет (PEP 610); пусто — из индекса, None — источник не удалось прочитать."""
    dist = distribution()
    if dist is None:
        return None
    try:
        raw = importlib.metadata.distribution(dist).read_text("direct_url.json")
        if raw is None:
            return ""
        url = json.loads(raw)["url"]
        return url if isinstance(url, str) and url else None
    except (OSError, ValueError, KeyError, TypeError, importlib.metadata.PackageNotFoundError):
        return None


def pip_commit() -> str | None:
    """SHA коммита dev, из архива которого поставлен Uroboros; None — версия с PyPI."""
    match = ARCHIVE_RE.fullmatch(_direct_url() or "")
    return match[1] if match else None


def pip_branch() -> str:
    return "dev" if pip_commit() else "master"


def archive_url(sha: str) -> str:
    return ARCHIVE_URL.format(repo=GITHUB_REPO, sha=sha)


def _current_spec(dist: str, current: str) -> str:
    """Чем вернуть установленную сейчас версию, если новая не встанет."""
    sha = pip_commit()
    return archive_url(sha) if sha else f"{dist}=={current}"


def official_spec(spec: str) -> bool:
    if ARCHIVE_RE.fullmatch(spec):
        return True
    name, separator, version = spec.partition("==")
    if name != DIST_NAME or not separator or not version or version != version.strip():
        return False
    try:
        Version(version)
    except InvalidVersion:
        return False
    return True


def official_installation() -> str | None:
    if distribution() is None:
        return None
    url = _direct_url()
    if url is None:
        return None
    if url:
        return url if ARCHIVE_RE.fullmatch(url) else None
    try:
        spec = f"{DIST_NAME}=={importlib.metadata.version(DIST_NAME)}"
    except importlib.metadata.PackageNotFoundError:
        return None
    return spec if official_spec(spec) else None


def _wheel_matches(ref: str, name: str) -> bool:
    if re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", name) is None or not official_spec(ref):
        return False
    try:
        dist, version, _, _ = parse_wheel_filename(name)
    except InvalidWheelFilename:
        return False
    return dist == DIST_NAME and (ARCHIVE_RE.fullmatch(ref) is not None or version == Version(ref.partition("==")[2]))


def _wheel_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def rollback_wheel(data_dir: Path, rollback: Rollback) -> Path:
    if not SHA256_RE.fullmatch(rollback.digest) or not _wheel_matches(rollback.ref, rollback.wheel):
        raise ValueError("Invalid rollback wheel metadata")
    root = service_state.directory(data_dir) / rollback.digest
    path = root / rollback.wheel
    if (
        path.resolve() != path
        or not path.is_file()
        or path.stat().st_size > RELEASE_LIMIT
        or _wheel_digest(path) != rollback.digest
    ):
        raise ValueError("Invalid rollback wheel contents")
    return path


def _prepare_wheel(data_dir: Path, expected: str) -> Rollback:
    ref = official_installation()
    if ref is None:
        raise UpdateError("Текущую установку Uroboros не удалось связать с официальным источником")
    try:
        dist = importlib.metadata.distribution(DIST_NAME)
        if Version(dist.version) != Version(expected):
            raise ValueError("Установленная версия Uroboros изменилась")
        root = service_state.directory(data_dir)
        root.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="wheel-", dir=root) as staging:
            wheel, _ = update_dependencies.pack_installed_wheel(dist, Path(staging), RELEASE_LIMIT)
            if not _wheel_matches(ref, wheel.name) or wheel.stat().st_size > RELEASE_LIMIT:
                raise ValueError("Подготовленный пакет отката не соответствует текущей установке")
            digest = _wheel_digest(wheel)
            target = root / digest / wheel.name
            if target.resolve() != target:
                raise OSError("Rollback wheel directory must not be redirected")
            target.parent.mkdir(mode=0o700, exist_ok=True)
            wheel.replace(target)
            service_state.sync_directory(target.parent)
            service_state.sync_directory(root)
    except (OSError, ValueError, importlib.metadata.PackageNotFoundError) as error:
        raise UpdateError(f"Не удалось сохранить пакет отката: {error}") from error
    return Rollback("pip", ref, wheel=target.name, digest=digest)


def wheel_install_step(path: Path) -> tuple[str, ...]:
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
        str(path),
    )


def restore_pip_origin(ref: str) -> None:
    """Keep the previous source metadata after installing its locally prepared wheel."""
    dist = importlib.metadata.distribution(DIST_NAME)
    for file in dist.files or ():
        if file.name != "METADATA" or not file.parent.name.endswith(".dist-info"):
            continue
        path = Path(str(dist.locate_file(file))).with_name("direct_url.json")
        if ARCHIVE_RE.fullmatch(ref):
            path.write_text(json.dumps({"url": ref, "archive_info": {}}), "utf-8")
        else:
            path.unlink(missing_ok=True)
        return
    raise OSError("Missing Uroboros distribution metadata")


async def _dev_head() -> str:
    try:
        return await asyncio.to_thread(github.resolve_commit, GITHUB_REPO, "dev")
    except Exception as e:
        raise UpdateError(f"Не удалось узнать последний коммит dev на GitHub: {e}") from e


def _compare(old: str, new: str) -> list[str]:
    request = urllib.request.Request(
        f"https://api.github.com/repos/{GITHUB_REPO}/compare/{old}...{new}",
        headers={"User-Agent": "Uroboros", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        commits = json.load(response).get("commits", [])
    lines = [f"{c['sha'][:7]} {c['commit']['message'].splitlines()[0]}" for c in reversed(commits)]
    return lines[: MAX_CHANGELOG + 1]


async def _dev_update(installed: str) -> Update | None:
    sha = await _dev_head()
    if sha == installed:
        return None
    try:
        commits = await asyncio.to_thread(_compare, installed, sha)
    except Exception:
        commits = []  # список изменений — не главное, ставить можно и без него
    return Update(target=archive_url(sha), label=f"dev {sha[:7]}", sha=sha, commits=commits)


async def check_pip(channel: str, current: str) -> Update | None:
    """Есть ли на PyPI версия новее ``current`` в канале ``channel``."""
    if channel not in CHANNELS:
        raise UpdateError(f"Канал — {' или '.join(CHANNELS)}")
    dist = _require_dist()
    installed = pip_commit()
    if installed:
        return await _dev_update(installed)  # ветка dev: следим за её коммитами, а не за PyPI
    latest = latest_release(await _releases(dist), channel)
    # latest_release returns only versions version_key can parse.
    if latest is None or (version_key(current) or (0, 0, 0, 0)) >= (version_key(latest) or (0, 0, 0, 0)):
        return None
    return Update(target=f"{dist}=={latest}", label=f"PyPI {latest}", sha=latest)


async def install_pip(update: Update, current: str, *, data_dir: Path | None = None) -> Rollback:
    """Ставит версию с PyPI или архив dev. Если она не встала или не запускается — возвращает ``current``."""
    if data_dir is not None and not ARCHIVE_RE.fullmatch(update.target):
        with tempfile.TemporaryDirectory(prefix="uroboros-release-") as temp:
            command = await asyncio.to_thread(_prepare_pip_release, update.target, Path(temp))
            previous = await asyncio.to_thread(_prepare_wheel, data_dir, current)
            previous.dependencies = await _prepare_dependencies(data_dir)
            await _pip_replace(update.target, previous, data_dir, verified_install=command)
            return previous
    previous = (
        await asyncio.to_thread(_prepare_wheel, data_dir, current)
        if data_dir is not None
        else Rollback("pip", _current_spec(_require_dist(), current))
    )
    previous.dependencies = await _prepare_dependencies(data_dir)
    await _pip_replace(update.target, previous, data_dir)
    return previous


def _release_fetch(url: str, limit: int, hosts: tuple[str, ...]) -> bytes:
    def allowed(value: str) -> bool:
        parsed = urlsplit(value)
        return parsed.scheme == "https" and parsed.netloc in hosts

    if not allowed(url):
        raise ValueError("Unexpected release asset source")

    class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not allowed(newurl):
                raise ValueError("Unexpected release asset redirect")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(ReleaseRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": "Uroboros"})
    with opener.open(request, timeout=30) as response:
        if not allowed(response.geturl()):
            raise ValueError("Unexpected release asset redirect")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release asset exceeds size limit")
    return data


def _read_release_manifest(tag: str, version: Version) -> dict:
    if re.fullmatch(r"v[0-9][0-9A-Za-z.+-]*", tag) is None or Version(tag[1:]) != version:
        raise ValueError("Invalid release tag")
    url = f"{RELEASE_REMOTE}/releases/download/{tag}/release.json"
    manifest = json.loads(_release_fetch(url, 65536, RELEASE_HOSTS))
    if (
        manifest["schema"] != 1
        or manifest["repository"] != GITHUB_REPO
        or manifest["tag"] != tag
        or manifest["version"] != str(version)
        or not SHA_RE.fullmatch(manifest["commit"])
    ):
        raise ValueError("Release source metadata does not match the official tag")
    return manifest


def _release_constraints(tag: str, hashes: dict) -> bytes:
    lock = _release_fetch(f"{RELEASE_REMOTE}/releases/download/{tag}/constraints.txt", 65536, RELEASE_HOSTS)
    if hashlib.sha256(lock).hexdigest() != hashes.get("constraints.txt"):
        raise ValueError("The downloaded constraints differ from the release manifest")
    return lock


def _prepare_git_release(tag: str, commit: str, constraints: Path) -> None:
    try:
        manifest = _read_release_manifest(tag, Version(tag[1:]))
        if manifest["commit"] != commit:
            raise ValueError("Release source metadata does not match the fetched commit")
        constraints.write_bytes(_release_constraints(tag, manifest["sha256"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise UpdateError(f"Не удалось проверить релиз {tag}: {error}") from error


def _prepare_pip_release(spec: str, path: Path) -> tuple[str, ...]:
    """Require the same wheel digest in GitHub release metadata, PyPI and the downloaded file."""
    if not official_spec(spec) or ARCHIVE_RE.fullmatch(spec):
        raise UpdateError("Ожидалась точная версия официального пакета Uroboros")
    version = Version(spec.partition("==")[2])
    tag = f"v{version}"
    try:
        try:
            manifest = _read_release_manifest(tag, version)
        except HTTPError as error:
            if error.code != 404 or version.dev != 0:
                raise
            tag = f"v{version.base_version}-dev"
            manifest = _read_release_manifest(tag, version)
        if manifest["commit"] != github.resolve_commit(GITHUB_REPO, f"refs/tags/{tag}"):
            raise ValueError("Release source metadata does not match the official tag")
        hashes = manifest["sha256"]
        urls = json.loads(
            _release_fetch(f"https://pypi.org/pypi/{DIST_NAME}/{version}/json", 512 * 1024, ("pypi.org",))
        )["urls"]
        candidates = [
            item
            for item in urls
            if not item.get("yanked")
            and item["filename"].endswith("-py3-none-any.whl")
            and _wheel_matches(spec, item["filename"])
        ]
        if len(candidates) != 1:
            raise ValueError("Expected one universal Uroboros wheel")
        artifact = candidates[0]
        filename, digest = artifact["filename"], artifact["digests"]["sha256"]
        if not SHA256_RE.fullmatch(digest) or hashes.get(filename) != digest:
            raise ValueError("The wheel digest on PyPI differs from the release manifest")
        wheel = _release_fetch(artifact["url"], RELEASE_LIMIT, ("files.pythonhosted.org",))
        if hashlib.sha256(wheel).hexdigest() != digest:
            raise ValueError("The downloaded bytes differ from the release manifest")
        lock = _release_constraints(tag, hashes)
        source = f"{github.RAW}/{GITHUB_REPO}/{manifest['commit']}/.github/constraints.txt"
        if lock != _release_fetch(source, 65536, ("raw.githubusercontent.com",)):
            raise ValueError("The release constraints differ from the official commit")
        (path / filename).write_bytes(wheel)
        (path / "constraints.txt").write_bytes(lock)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise UpdateError(f"Не удалось проверить релиз {version}: {error}") from error
    return (
        sys.executable,
        "-m",
        "pip",
        "--isolated",
        "install",
        "-q",
        "--disable-pip-version-check",
        "--index-url",
        PYPI_INDEX,
        "--constraint",
        str(path / "constraints.txt"),
        str(path / filename),
    )


async def prepare_switch_pip(branch: str, current_version: str) -> Switch:
    """Как ``prepare_switch``, но для установки через pip: dev — архив последнего коммита, master — релиз с PyPI."""
    if branch not in BRANCHES:
        raise UpdateError(f"Ветки: {', '.join(BRANCHES)}")
    dist = _require_dist()
    previous = pip_branch()
    if previous == branch:
        raise UpdateError(f"Уже стоит ветка {branch}")
    if branch == "dev":
        sha = await _dev_head()
        source = await download_source(f"{github.RAW}/{GITHUB_REPO}/{sha}/uroboros/__init__.py")
        match = VERSION_RE.search(source)
        return Switch(branch, previous, match[1] if match else "?", current_version, spec=archive_url(sha))
    version = latest_release(await _releases(dist), "stable")
    if version is None:
        raise UpdateError("На PyPI ещё нет релизов")
    return Switch(branch, previous, version, current_version, spec=f"{dist}=={version}")


async def switch_pip(target: Switch, *, data_dir: Path | None = None) -> Rollback:
    """Ставит ветку через pip. При ошибке возвращает прежнюю версию и бросает ``InstallError``."""
    update = Update(target.spec, target.branch, target.version)
    return await install_pip(update, target.current_version, data_dir=data_dir)


def _pip_steps(spec: str) -> list[tuple[str, ...]]:
    pip = (sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check")
    if ARCHIVE_RE.match(spec):
        # Версия в архивах dev одна и та же (X.Y.Z.dev0), без переустановки pip решит, что всё уже стоит.
        # --no-deps — чтобы не пересобирать зависимости (pydantic-core в Termux), они ставятся вторым шагом.
        return [(*pip, "--force-reinstall", "--no-deps", spec), (*pip, spec)]
    return [(*pip, spec)]


async def _run_steps(spec: str) -> tuple[int, str]:
    code, output = 0, ""
    for step in _pip_steps(spec):
        code, output = await run_process(*step)
        if code != 0:
            break
    return code, output


async def _pip_replace(
    spec: str, previous: Rollback, data_dir: Path | None, *, verified_install: tuple[str, ...] | None = None
) -> None:
    stage = "Не удалось установить новую версию"
    code, output = await run_process(*verified_install) if verified_install is not None else await _run_steps(spec)
    if code == 0 and verified_install is not None:
        try:
            restore_pip_origin(spec)
        except (OSError, ValueError, importlib.metadata.PackageNotFoundError) as error:
            code, output = 1, str(error)
    if code == 0:
        stage = "Новая версия не запускается"
        code, output = await run_process(sys.executable, "-c", "import uroboros.main")
    if code == 0:
        return
    if data_dir is None:
        rollback, rollback_output = await _run_steps(previous.ref)
    else:
        try:
            path = rollback_wheel(data_dir, previous)
            rollback, rollback_output = await run_process(*wheel_install_step(path))
            if rollback == 0 and previous.dependencies:
                rollback, rollback_output = await _restore_dependencies(data_dir, previous.dependencies)
            if rollback == 0:
                restore_pip_origin(previous.ref)
        except (OSError, ValueError, importlib.metadata.PackageNotFoundError) as error:
            rollback, rollback_output = 1, str(error)
    raise InstallError(stage, output[-2000:], rolled_back=rollback == 0, rollback_output=rollback_output)

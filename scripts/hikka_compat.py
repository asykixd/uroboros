"""Download pinned Hikka inputs, check them in offline containers, and render the validated report."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import html
import json
import logging
import os
import re
import sys
import tempfile
import urllib.request
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from unittest import mock
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LOCK = Path(__file__).with_name("hikka_sources.json")
OUTPUT = ROOT / "docs" / "hikka-compat.md"
OUTPUT_RU = ROOT / "docs" / "hikka-compat.ru.md"
TEXTS = {
    "en": {
        "title": "Hikka/FTG module compatibility",
        "intro": [
            "Built by `scripts/hikka_compat.py` from pinned revisions. Each module runs in an offline container",
            "with a stub Telegram client. `# requires:` dependencies aren't installed.",
            '"Loads" means the module executed, registered commands and passed `client_ready`;',
            "commands aren't tested against a real account.",
        ],
        "ok": "loads: **{ok}** of {total} ({percent}%)",
        "deps": "needs dependencies (can't check without them): **{deps}**",
        "fail": "fails: **{fail}**",
        "header": "| Repo | Module | | Details |",
    },
    "ru": {
        "title": "Совместимость с модулями Hikka/FTG",
        "intro": [
            "Собрано `scripts/hikka_compat.py` из зафиксированных ревизий. Каждый модуль запускается в контейнере",
            "без сети, с клиентом-заглушкой. Зависимости из `# requires:` не ставятся.",
            "«Загружается» — модуль исполнился, зарегистрировал команды и прошёл `client_ready`;",
            "сами команды на настоящем аккаунте не проверяются. Подробности — на английском, как их выдал модуль.",
        ],
        "ok": "загружается: **{ok}** из {total} ({percent}%)",
        "deps": "нужны зависимости (без них не проверить): **{deps}**",
        "fail": "не загружается: **{fail}**",
        "header": "| Репозиторий | Модуль | | Подробности |",
    },
}
TIMEOUT = 20
CONTAINER_TIMEOUT = 35
MAX_OUTPUT = 4096
MAX_SOURCE = 2 * 1024 * 1024
MAX_METADATA = 2 * 1024 * 1024
MAX_MODULES = 1000
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"[0-9a-f]{64}")

OK, DEPS, FAIL = "✅", "📦", "❌"


@dataclass
class Result:
    repo: str
    name: str
    status: str
    detail: str = ""
    revision: str = ""


@dataclass(frozen=True)
class Input:
    repo: str
    revision: str
    name: str
    sha256: str


def _bounded_read(file, limit: int) -> bytes:
    data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Input exceeds {limit} bytes")
    return data


def _read_json(path: Path):
    with path.open("rb") as file:
        return json.loads(_bounded_read(file, MAX_METADATA))


def _get(url: str, limit: int) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Uroboros-compat"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return _bounded_read(response, limit)


def read_lock() -> dict[str, str]:
    pins = _read_json(LOCK)
    if (
        not isinstance(pins, dict)
        or not pins
        or not all(
            REPO_RE.fullmatch(repo) and isinstance(pin, str) and COMMIT_RE.fullmatch(pin) for repo, pin in pins.items()
        )
    ):
        raise ValueError("Invalid Hikka source lock")
    return pins


def _module_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and 4 < len(name) <= 255
        and name.endswith(".py")
        and not name.startswith(("_", "."))
        and name.isprintable()
        and "/" not in name
        and "\\" not in name
    )


def list_modules(repo: str, revision: str) -> list[tuple[str, str]]:
    items = json.loads(_get(f"https://api.github.com/repos/{repo}/contents/?ref={revision}", MAX_METADATA))
    return sorted(
        (item["name"], item["sha"]) for item in items if item.get("type") == "file" and _module_name(item.get("name"))
    )


def prepare(directory: Path, repos: list[str] | None, limit: int | None) -> None:
    pins = read_lock()
    if limit is not None and not 1 <= limit <= MAX_MODULES:
        raise ValueError(f"--limit must be between 1 and {MAX_MODULES}")
    selected = list(dict.fromkeys(repos or pins))
    if any(repo not in pins for repo in selected):
        raise ValueError("Every selected repository must be in the Hikka source lock")
    directory.mkdir(parents=True, exist_ok=False)
    records = []
    for repo in selected:
        revision = pins[repo]
        for name, blob in list_modules(repo, revision)[:limit]:
            if len(records) >= MAX_MODULES:
                raise ValueError(f"Input snapshot exceeds {MAX_MODULES} modules")
            url = f"https://raw.githubusercontent.com/{repo}/{revision}/{quote(name, safe='')}"
            source = _get(url, MAX_SOURCE)
            blob_header = f"blob {len(source)}\0".encode("ascii")
            if hashlib.sha1(blob_header + source, usedforsecurity=False).hexdigest() != blob:
                raise ValueError(f"Git blob mismatch in {repo} at {revision}")
            (directory / f"{len(records):04}.py").write_bytes(source)
            records.append(Input(repo, revision, name, hashlib.sha256(source).hexdigest()))
    _write_records(directory / "inputs.json", records)


def _write_records(path: Path, records: list) -> None:
    path.write_text(json.dumps({"schema": 1, "modules": [asdict(record) for record in records]}) + "\n", "utf-8")


def _records(path: Path) -> list[dict]:
    value = _read_json(path)
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "modules"}
        or type(value["schema"]) is not int
        or value["schema"] != 1
        or not isinstance(value["modules"], list)
        or not 1 <= len(value["modules"]) <= MAX_MODULES
        or not all(isinstance(row, dict) for row in value["modules"])
    ):
        raise ValueError(f"Invalid report schema in {path.name}")
    return value["modules"]


def read_inputs(path: Path) -> list[Input]:
    pins = read_lock()
    seen = set()
    inputs = []
    for row in _records(path):
        if set(row) != {"repo", "revision", "name", "sha256"} or not all(isinstance(x, str) for x in row.values()):
            raise ValueError("Invalid input record")
        entry = Input(**row)
        key = (entry.repo, entry.name)
        if (
            pins.get(entry.repo) != entry.revision
            or not _module_name(entry.name)
            or not DIGEST_RE.fullmatch(entry.sha256)
            or key in seen
        ):
            raise ValueError("Input does not match the Hikka source lock or repeats a module")
        seen.add(key)
        inputs.append(entry)
    return inputs


def fake_client() -> mock.MagicMock:
    from telethon import TelegramClient

    client = mock.MagicMock(spec=TelegramClient)
    client.list_event_handlers.return_value = []
    return client


async def check_source(source: str, tmp: Path) -> tuple[str, str]:
    """Tries to load a module: (status, details)."""

    from uroboros import loader as core_loader
    from uroboros.database import Database
    from uroboros.errors import LoadError

    db = Database(":memory:")
    loader = core_loader.Loader(fake_client(), db, tmp)
    loader.security.me_id = 1
    try:
        missing = core_loader.missing_packages(source)
        if missing:
            return DEPS, "needs packages: " + " ".join(missing)
        instances = await asyncio.wait_for(loader.install(source, "file:compat.py", force=True), TIMEOUT)
        commands = sum(len(loader.module_commands(inst)) for inst in instances)
        await asyncio.wait_for(loader.unload_all(), TIMEOUT)
        return OK, f"commands: {commands}"
    except LoadError as e:
        return FAIL, (str(e).splitlines() or [type(e).__name__])[0][:200]
    except asyncio.TimeoutError:
        return FAIL, "load hung"
    except BaseException as e:  # a module may raise anything, even SystemExit
        return FAIL, f"{type(e).__name__}: {e}".splitlines()[0][:200]
    finally:
        db.close()


def _verdict(record: object) -> tuple[str, str]:
    if not isinstance(record, dict) or set(record) != {"status", "detail"}:
        raise ValueError("Invalid verdict record")
    status, detail = record["status"], record["detail"]
    if status not in (OK, DEPS, FAIL) or not isinstance(detail, str) or len(detail) > 200 or not detail.isprintable():
        raise ValueError("Invalid verdict data")
    return status, detail


async def _read_verdict(process: asyncio.subprocess.Process) -> tuple[str, str]:
    assert process.stdout is not None
    try:
        await process.stdout.readexactly(MAX_OUTPUT + 1)
    except asyncio.IncompleteReadError as error:
        code = await process.wait()
        if code in (125, 126, 127):
            raise RuntimeError(f"Docker could not start the compatibility worker (exit {code})") from None
        if code:
            return FAIL, f"worker exited ({code})"
        try:
            return _verdict(json.loads(error.partial))
        except (ValueError, RecursionError):
            return FAIL, "invalid worker response"
    return FAIL, "worker output exceeded limit"


async def _container(path: Path, entry: Input, image: str, docker: list[str]) -> tuple[str, str]:
    name = f"uroboros-compat-{uuid.uuid4().hex}"
    with path.open("rb") as source:
        payload = _bounded_read(source, MAX_SOURCE)
    if hashlib.sha256(payload).hexdigest() != entry.sha256:
        raise ValueError(f"Snapshot digest mismatch for {path.name}")
    env = {key: os.environ[key] for key in ("PATH", "TMPDIR") if key in os.environ}
    process = None
    with tempfile.TemporaryFile() as verified_source:
        verified_source.write(payload)
        verified_source.seek(0)
        try:
            process = await asyncio.create_subprocess_exec(
                *docker,
                "run",
                "--name",
                name,
                "--pull",
                "never",
                "--init",
                "--interactive",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                "65534:65534",
                "--pids-limit",
                "48",
                "--memory",
                "256m",
                "--memory-swap",
                "256m",
                "--cpus",
                "1",
                "--log-driver",
                "none",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,noexec,size=16m,mode=1777",
                image,
                "_worker",
                stdin=verified_source,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            return await asyncio.wait_for(_read_verdict(process), CONTAINER_TIMEOUT)
        except asyncio.TimeoutError:
            return FAIL, "worker exceeded wall-clock limit"
        finally:
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            try:
                # The Docker CLI may exit before the container itself has stopped.
                cleanup = await asyncio.create_subprocess_exec(
                    *docker,
                    "rm",
                    "-fv",
                    name,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                )
                try:
                    removed = await asyncio.wait_for(cleanup.wait(), 10)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        cleanup.kill()
                    await cleanup.wait()
                    raise RuntimeError("Docker did not finish removing the compatibility worker") from None
                if removed and process is not None:
                    raise RuntimeError(f"Docker could not remove the compatibility worker (exit {removed})")
            finally:
                if process is not None:
                    await asyncio.wait_for(_reap(process), 5)


async def _reap(process: asyncio.subprocess.Process) -> None:
    assert process.stdout is not None
    while await process.stdout.read(8192):
        pass
    await process.wait()


async def run(directory: Path, output: Path, image: str) -> None:
    inputs = read_inputs(directory / "inputs.json")
    report = []
    # An empty Docker config avoids inheriting proxy settings that inject environment variables into containers.
    with tempfile.TemporaryDirectory() as docker_config:
        docker = ["docker", "--config", docker_config, "--host", "unix:///var/run/docker.sock"]
        for index, entry in enumerate(inputs):
            status, detail = await _container(directory / f"{index:04}.py", entry, image, docker)
            report.append({**asdict(entry), "status": status, "detail": detail})
            print(f"{index + 1}/{len(inputs)} {entry.repo} {status}", flush=True)
    output.write_text(json.dumps({"schema": 1, "modules": report}) + "\n", "utf-8")


def read_report(inputs_path: Path, report_path: Path) -> list[Result]:
    inputs = read_inputs(inputs_path)
    rows = _records(report_path)
    if len(rows) != len(inputs):
        raise ValueError("Report and input snapshot have different module counts")
    results = []
    for entry, row in zip(inputs, rows, strict=True):
        verdict = {key: row[key] for key in ("status", "detail") if key in row}
        if {key: value for key, value in row.items() if key not in verdict} != asdict(entry):
            raise ValueError("Report does not match the input snapshot")
        status, detail = _verdict(verdict)
        results.append(Result(entry.repo, entry.name, status, detail, entry.revision))
    return results


def _cell(text: str) -> str:
    """Table cell from third-party text: the docs site renders raw HTML in Markdown, so escape it."""
    return html.escape(text, quote=False).replace("|", "\\|").replace("`", "'").replace("\n", " ")


def render(results: list[Result], lang: str = "en") -> str:
    texts = TEXTS[lang]
    counts = Counter(r.status for r in results)
    total = len(results) or 1
    lines = [
        f"# {texts['title']}",
        "",
        *texts["intro"],
        "",
        f"- {OK} " + texts["ok"].format(ok=counts[OK], total=len(results), percent=counts[OK] * 100 // total),
        f"- {DEPS} " + texts["deps"].format(deps=counts[DEPS]),
        f"- {FAIL} " + texts["fail"].format(fail=counts[FAIL]),
        "",
        texts["header"],
        "|---|---|---|---|",
    ]
    for r in results:
        repo = f"{r.repo}@{r.revision[:12]}" if r.revision else r.repo
        detail = _cell(r.detail.replace("\\", "\\\\")).replace("[", "&#91;").replace("]", "&#93;")
        lines.append(f"| {_cell(repo)} | `{_cell(r.name)}` | {r.status} | {detail} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    fetch = commands.add_parser("prepare")
    fetch.add_argument("snapshot", type=Path)
    fetch.add_argument("--limit", type=int, help="modules per repo")
    fetch.add_argument("--repo", action="append", help="check only this pinned repo (repeatable)")
    execute = commands.add_parser("run")
    execute.add_argument("snapshot", type=Path)
    execute.add_argument("report", type=Path)
    execute.add_argument("--image", default="uroboros-compat:local")
    publish = commands.add_parser("render")
    publish.add_argument("inputs", type=Path)
    publish.add_argument("report", type=Path)
    publish.add_argument("--output", type=Path, default=OUTPUT)
    publish.add_argument("--output-ru", type=Path, default=OUTPUT_RU)
    commands.add_parser("_worker")
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.snapshot, args.repo, args.limit)
    elif args.action == "run":
        asyncio.run(run(args.snapshot, args.report, args.image))
    elif args.action == "render":
        results = read_report(args.inputs, args.report)
        args.output.write_text(render(results), "utf-8")
        args.output_ru.write_text(render(results, "ru"), "utf-8")
    else:
        logging.basicConfig(level=logging.CRITICAL)
        result_stream = sys.stdout
        with tempfile.TemporaryDirectory() as temp, open(os.devnull, "w", encoding="utf-8") as discard:
            try:
                source = _bounded_read(sys.stdin.buffer, MAX_SOURCE).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                status, detail = FAIL, "invalid source encoding or size"
            else:
                with contextlib.redirect_stdout(discard), contextlib.redirect_stderr(discard):
                    status, detail = asyncio.run(check_source(source, Path(temp)))
        detail = "".join(char if char.isprintable() else " " for char in detail)[:200] or "no details"
        print(json.dumps({"status": status, "detail": detail}), file=result_stream)


if __name__ == "__main__":
    main()

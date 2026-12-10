"""Explicitly prepare an isolated worker image from an operator-supplied wheel lock."""

from __future__ import annotations

import hashlib
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .errors import LoadError
from .worker_runtime import BASE_IMAGE, docker_client, docker_env

INDEX = "https://pypi.org/simple"
LOCK_LIMIT = 64 * 1024
PIN = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?)==([0-9][A-Za-z0-9_.!+-]*)")
DIGEST = re.compile(r"--hash=sha256:[0-9a-f]{64}")
DOCKERFILE = f"""FROM {BASE_IMAGE} AS packages
USER 0:0
ENV PIP_CONFIG_FILE=/dev/null
COPY requirements.lock /tmp/requirements.lock
RUN python -I -m pip --isolated download --disable-pip-version-check --no-cache-dir \\
    --index-url {INDEX} --only-binary=:all: --require-hashes --no-deps -r /tmp/requirements.lock -d /tmp/wheels
RUN --network=none python -I -m pip --isolated install --disable-pip-version-check --no-cache-dir \\
    --no-index --find-links=/tmp/wheels --only-binary=:all: --require-hashes --no-deps --no-compile \\
    --target=/worker-packages -r /tmp/requirements.lock
FROM {BASE_IMAGE}
COPY --from=packages /worker-packages /worker-packages
"""


@dataclass(frozen=True)
class Plan:
    lock: bytes
    image: str

    def describe(self) -> str:
        return f"Base image: {BASE_IMAGE}\nApproved index: {INDEX}\nResult: {self.image}\n{self.lock.decode('ascii')}"


def plan(path: Path) -> Plan:
    try:
        with path.open("rb") as file:
            contents = file.read(LOCK_LIMIT + 1)
        if len(contents) > LOCK_LIMIT:
            raise ValueError("Файл больше допустимого размера")
        lines = []
        seen = set()
        for number, line in enumerate(contents.decode("ascii").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            requirement, *hashes = line.split()
            match = PIN.fullmatch(requirement)
            if match is None or not hashes or not all(DIGEST.fullmatch(digest) for digest in hashes):
                raise ValueError(f"Строка {number}: требуется name==version --hash=sha256:…")
            name, version = canonicalize_name(match[1]), Version(match[2])
            if name in seen:
                raise ValueError(f"Пакет {name} повторяется")
            seen.add(name)
            lines.append(" ".join((f"{name}=={version}", *sorted(set(hashes)))))
        if not lines:
            raise ValueError("Файл не содержит зависимостей")
    except (OSError, ValueError, InvalidVersion) as error:
        raise LoadError(f"Некорректный файл зависимостей worker: {error}") from error
    lock = ("\n".join(sorted(lines)) + "\n").encode("ascii")
    return Plan(lock, f"uroboros-worker:pinned-{hashlib.sha256(lock).hexdigest()}")


def prepare(approved: Plan) -> None:
    try:
        with tempfile.TemporaryDirectory(prefix="uroboros-worker-build-") as directory:
            root = Path(directory)
            config = root / "config"
            config.mkdir()
            context = root / "context"
            context.mkdir()
            (context / "requirements.lock").write_bytes(approved.lock)
            (context / "Dockerfile").write_text(DOCKERFILE, "ascii")
            docker = docker_client(str(config))
            env = docker_env()
            subprocess.run(
                [*docker, "image", "inspect", BASE_IMAGE],
                env=env,
                stdout=subprocess.DEVNULL,
                check=True,
                timeout=10,
            )
            subprocess.run(
                [*docker, "build", "--pull=false", "--tag", approved.image, str(context)],
                env={**env, "DOCKER_BUILDKIT": "1"},
                check=True,
                timeout=600,
            )
    except (OSError, subprocess.SubprocessError) as error:
        raise LoadError("Сборка worker завершилась ошибкой. Проверьте Docker Engine, базовый образ и lock.") from error

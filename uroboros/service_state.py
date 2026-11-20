"""Local authentication for state written by the core."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DIRECTORY = ".service"
NONCE_SIZE = 12
SEALED_OVERHEAD = NONCE_SIZE + 16


def directory(data_dir: Path) -> Path:
    path = data_dir.resolve() / DIRECTORY
    if path.resolve() != path:
        raise OSError("Service state directory must not be redirected")
    return path


def atomic_write(path: Path, data: bytes) -> None:
    """Write a private file and publish it after flushing its contents."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        staged.replace(path)
        sync_directory(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _key(data_dir: Path, *, create: bool) -> bytes:
    root = directory(data_dir)
    path = root / "state.key"
    if path.resolve() != path:
        raise OSError("Service state key must not be redirected")
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as file:
                file.write(secrets.token_bytes(32))
                file.flush()
                os.fsync(file.fileno())
    with path.open("rb") as file:
        key = file.read(33)
    if len(key) != 32:
        raise OSError("Invalid service state key")
    return key


def sign(data_dir: Path, purpose: bytes, payload: bytes) -> str:
    return hmac.new(_key(data_dir, create=True), purpose + b"\0" + payload, hashlib.sha256).hexdigest()


def verify(data_dir: Path, purpose: bytes, payload: bytes, signature: object) -> bool:
    if not isinstance(signature, str) or len(signature) != 64 or not signature.isascii():
        return False
    try:
        expected = hmac.new(_key(data_dir, create=False), purpose + b"\0" + payload, hashlib.sha256).hexdigest()
    except OSError:
        return False
    return hmac.compare_digest(expected, signature)


def seal(data_dir: Path, purpose: bytes, payload: bytes) -> bytes:
    key = hmac.digest(_key(data_dir, create=True), b"encryption\0" + purpose, "sha256")
    nonce = secrets.token_bytes(NONCE_SIZE)
    return nonce + AESGCM(key).encrypt(nonce, payload, purpose)


def unseal(data_dir: Path, purpose: bytes, payload: bytes) -> bytes:
    key = hmac.digest(_key(data_dir, create=False), b"encryption\0" + purpose, "sha256")
    return AESGCM(key).decrypt(payload[:NONCE_SIZE], payload[NONCE_SIZE:], purpose)

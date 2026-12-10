"""Скачивание исходников модулей и библиотек."""

from __future__ import annotations

import asyncio
import io
import socket
from ipaddress import ip_address
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.helpers import is_ip_address

from .errors import LoadError

if TYPE_CHECKING:
    from typing_extensions import Buffer

MAX_SIZE = 2 * 1024 * 1024
TIMEOUT = 30
REDIRECT_LIMIT = 4
_slots = asyncio.Semaphore(4)


class BoundedFile(io.BytesIO):
    """Limit the bytes received even if the attachment has no advertised size."""

    def __init__(self, limit: int, error: LoadError):
        super().__init__()
        self._limit = limit
        self._error = error

    def write(self, data: Buffer, /) -> int:
        if self.tell() + memoryview(data).nbytes > self._limit:
            raise self._error
        return super().write(data)


def _public(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_global and not address.is_multicast and not address.is_reserved


class _PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        answers = await super().resolve(host, port, family)
        if not answers or any(not _public(answer["host"]) for answer in answers):
            raise LoadError("Источник расширения разрешается во внутренний сетевой адрес")
        return answers


def _check_url(url: str) -> None:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
    ):
        raise LoadError("Для расширений разрешены публичные HTTPS-адреса без учётных данных")
    # aiohttp handles literal IP addresses directly, bypassing the resolver.
    if is_ip_address(parts.hostname) and not _public(parts.hostname):
        raise LoadError("Источник расширения указывает на внутренний сетевой адрес")


async def _fetch(url: str) -> bytes:
    async with _slots:
        connector = aiohttp.TCPConnector(resolver=_PublicResolver())
        async with aiohttp.ClientSession(connector=connector, headers={"User-Agent": "Uroboros"}) as session:
            for _ in range(REDIRECT_LIMIT + 1):
                _check_url(url)
                async with session.get(url, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308) and "Location" in response.headers:
                        url = urljoin(url, response.headers["Location"])
                        continue
                    if response.status == 404:
                        raise LoadError("Не найдено (HTTP 404)")
                    if response.status != 200:
                        raise LoadError(f"Не удалось скачать расширение (HTTP {response.status})")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        data.extend(chunk)
                        if len(data) > MAX_SIZE:
                            raise LoadError("Файл больше 2 МБ")
                    return bytes(data)
    raise LoadError("Слишком много перенаправлений при загрузке расширения")


async def download(url: str) -> bytes:
    """Download a bounded extension source from a public HTTPS address."""
    try:
        return await asyncio.wait_for(_fetch(url), TIMEOUT)
    except LoadError:
        raise
    except asyncio.TimeoutError as error:
        raise LoadError("Истёк срок загрузки расширения") from error
    except (OSError, ValueError, aiohttp.ClientError) as error:
        raise LoadError("Не удалось скачать расширение") from error


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise LoadError("Файл не в UTF-8") from None


async def download_source(url: str) -> str:
    return decode(await download(url))

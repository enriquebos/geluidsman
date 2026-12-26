from __future__ import annotations

import asyncio
import base64
import re
import socket
import time
from collections import OrderedDict
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from app.audio_processing import ffmpeg_command, process
from app.network import public_addresses

ARTWORK = re.compile(
    r"https://(?:i\.ytimg\.com/vi/[a-zA-Z0-9_-]{11}/(?:default|mqdefault|hqdefault|sddefault|maxresdefault)\.jpg"
    r"|i\.scdn\.co/image/[a-fA-F0-9]{40}|mosaic\.scdn\.co/(?:300|640)/[a-fA-F0-9]{160})"
)
MAX_SOURCE = 1_000_000
MAX_URI = 45_000
MAX_CACHED = 128
MAX_PENDING = 24
MIME_TYPES = {"image/jpeg", "image/png", "image/webp"}


def artwork_url(value: object) -> str | None:
    return value if isinstance(value, str) and ARTWORK.fullmatch(value) else None


class PublicResolver(AbstractResolver):
    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[ResolveResult]:
        addresses = await asyncio.to_thread(public_addresses, host, port)
        return [
            ResolveResult(
                hostname=host, host=address[0], port=port, family=kind, proto=protocol, flags=socket.AI_NUMERICHOST
            )
            for kind, _, protocol, _, address in addresses
            if family in (socket.AF_UNSPEC, kind)
        ]

    async def close(self) -> None:
        pass


async def fetch(url: str) -> tuple[str, bytes] | None:
    if not artwork_url(url):
        return None
    async with (
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False),
            timeout=aiohttp.ClientTimeout(total=4),
            auto_decompress=False,
            trust_env=False,
            headers={"Accept-Encoding": "identity"},
        ) as client,
        client.get(url, allow_redirects=False) as response,
    ):
        if (
            response.status != HTTPStatus.OK
            or response.content_type not in MIME_TYPES
            or response.headers.get("Content-Encoding", "identity") != "identity"
            or (response.content_length or 0) > MAX_SOURCE
        ):
            return None
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            if len(data) + len(chunk) > MAX_SOURCE:
                return None
            data.extend(chunk)
        return response.content_type, bytes(data)


def image_codec(mime: str, data: bytes) -> str | None:
    if mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "mjpeg"
    if mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"IEND\xae\x42\x60\x82"):
        return "png"
    if (
        mime == "image/webp"
        and data.startswith(b"RIFF")
        and data[8:12] == b"WEBP"
        and int.from_bytes(data[4:8], "little") == len(data) - 8
    ):
        return "webp"
    return None


async def thumbnail(executable: str, mime: str, data: bytes) -> str | None:
    codec = image_codec(mime, data)
    if not codec:
        return None
    with TemporaryDirectory(prefix="deck-art-") as folder:
        path = Path(folder) / "cover"
        await asyncio.to_thread(path.write_bytes, data)
        command = ffmpeg_command(
            executable,
            "-v",
            "error",
            "-xerror",
            "-max_alloc",
            "16777216",
            "-max_pixels",
            "4194304",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-f",
            "image2pipe",
            "-c:v",
            codec,
            "-i",
            path,
            "-map_metadata",
            "-1",
            "-frames:v",
            "1",
            "-vf",
            "crop='min(iw,ih)':'min(iw,ih)',scale=160:160,setsar=1,format=yuvj420p,sidedata=mode=delete",
            "-c:v",
            "mjpeg",
            "-threads",
            "1",
            "-q:v",
            "5",
            "-f",
            "image2pipe",
            "pipe:1",
        )
        jpg = await process(command, deadline_seconds=3, low_priority=True)
    if not image_codec("image/jpeg", jpg):
        return None
    uri = "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii")
    return uri if len(uri) <= MAX_URI else None


class DeckArtwork:
    def __init__(self, ffmpeg_path: str = "ffmpeg") -> None:
        self.ffmpeg_path = ffmpeg_path
        self.cache: OrderedDict[str, tuple[float, str | None]] = OrderedDict()
        self.pending: dict[str, asyncio.Task[str | None]] = {}
        self.slots = asyncio.Semaphore(3)

    async def image(self, url: str) -> str | None:
        if not artwork_url(url):
            return None
        cached = self.cache.get(url)
        if cached and cached[0] > time.monotonic():
            self.cache.move_to_end(url)
            return cached[1]
        task = self.pending.get(url)
        if not task:
            if len(self.pending) >= MAX_PENDING:
                return None
            task = asyncio.create_task(self.load(url))
            self.pending[url] = task
        return await asyncio.shield(task)

    async def load(self, url: str) -> str | None:
        try:
            async with asyncio.timeout(6), self.slots:
                source = await fetch(url)
                result = await thumbnail(self.ffmpeg_path, *source) if source else None
        except (aiohttp.ClientError, OSError, ValueError):
            result = None
        finally:
            self.pending.pop(url, None)
        self.cache[url] = (time.monotonic() + (3600 if result else 30), result)
        self.cache.move_to_end(url)
        if len(self.cache) > MAX_CACHED:
            self.cache.popitem(last=False)
        return result

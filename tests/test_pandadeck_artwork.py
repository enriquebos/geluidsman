from __future__ import annotations

import asyncio
import base64
import shutil
import socket
from unittest.mock import MagicMock, patch

import pytest

from app import pandadeck_artwork as art
from app.audio_processing import process

YOUTUBE = "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"
SPOTIFY = "https://i.scdn.co/image/" + "ab" * 20
MOSAIC = "https://mosaic.scdn.co/640/" + "12" * 80


def test_artwork_allows_only_public_provider_thumbnail_paths() -> None:
    for url in (YOUTUBE, SPOTIFY, MOSAIC):
        assert art.artwork_url(url) == url
    with patch.object(art, "fetch") as fetch:
        for invalid in (
            YOUTUBE.replace("https", "http"),
            YOUTUBE.replace("i.ytimg.com", "127.0.0.1"),
            YOUTUBE.replace("i.ytimg.com", "i.ytimg.com.invalid"),
            YOUTUBE.replace("i.ytimg.com", "admin@i.ytimg.com"),
            YOUTUBE.replace("i.ytimg.com", "i.ytimg.com:443"),
            YOUTUBE.replace("i.ytimg.com", "i.ytimg.com@localhost"),
            YOUTUBE + "?key=private",
            YOUTUBE + "#fragment",
            YOUTUBE + "\n",
            YOUTUBE.replace("/vi/", "/%2e%2e/vi/"),
            SPOTIFY.replace("/image/", "/callback/"),
            SPOTIFY + "/../private",
            "data:image/jpeg;base64,abc",
        ):
            assert art.artwork_url(invalid) is None
            assert asyncio.run(art.DeckArtwork().image(invalid)) is None
        fetch.assert_not_called()
    assert art.artwork_url(None) is None


def test_artwork_resolver_pins_public_addresses_and_blocks_mixed_destinations() -> None:
    public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
    local = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
    with patch("socket.getaddrinfo", return_value=[public]):
        resolved = asyncio.run(art.PublicResolver().resolve("i.ytimg.com", 443))
        assert resolved[0]["host"] == "8.8.8.8"
        assert resolved[0]["flags"] == socket.AI_NUMERICHOST
        assert resolved[0]["hostname"] == "i.ytimg.com"
    with (
        patch("socket.getaddrinfo", return_value=[public, local]) as lookup,
        patch("aiohappyeyeballs.start_connection") as connect,
    ):
        assert asyncio.run(art.DeckArtwork().image(YOUTUBE)) is None
        lookup.assert_called_once_with("i.ytimg.com", 443, type=socket.SOCK_STREAM)
        connect.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"status": 302, "headers": {"Location": "https://127.0.0.1/"}},
        {"content_type": "image/svg+xml"},
        {"headers": {"Content-Encoding": "gzip"}},
        {"content_length": art.MAX_SOURCE + 1},
    ],
)
def test_artwork_rejects_redirects_encodings_and_invalid_headers(changes: dict) -> None:
    response = MagicMock(status=200, content_type="image/jpeg", content_length=None, headers={})
    response.configure_mock(**changes)
    with patch("aiohttp.ClientSession.get") as get:
        get.return_value.__aenter__.return_value = response
        assert asyncio.run(art.fetch(YOUTUBE)) is None
        get.assert_called_once_with(YOUTUBE, allow_redirects=False)
        response.content.iter_chunked.assert_not_called()


def test_artwork_enforces_actual_bytes_without_content_length() -> None:
    response = MagicMock(status=200, content_type="image/png", content_length=None, headers={})
    with patch("aiohttp.ClientSession.get") as get:
        get.return_value.__aenter__.return_value = response
        chunks = response.content.iter_chunked.return_value.__aiter__
        chunks.return_value = [b"a", b"b"]
        assert asyncio.run(art.fetch(SPOTIFY)) == ("image/png", b"ab")
        chunks.return_value = [b"x" * art.MAX_SOURCE, b"y"]
        assert asyncio.run(art.fetch(SPOTIFY)) is None


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires FFmpeg")
@pytest.mark.parametrize(("mime", "codec"), [("image/png", "png"), ("image/jpeg", "mjpeg"), ("image/webp", "webp")])
def test_artwork_reencodes_valid_images_and_strips_metadata(mime: str, codec: str) -> None:
    async def scenario() -> None:
        raw = base64.b64decode("UklGRhwAAABXRUJQVlA4TA8AAAAvD8ADAAcQ9Y/+ByKi/wEA")
        if codec != "webp":
            raw = await process(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=320x240",
                    "-frames:v",
                    1,
                    "-c:v",
                    codec,
                    "-f",
                    "image2pipe",
                    "pipe:1",
                ]
            )
        if codec == "mjpeg":
            raw = raw[:2] + b"\xff\xfe\x00\x09private" + raw[2:]
        with patch.object(art, "fetch", return_value=(mime, raw)):
            result = await art.DeckArtwork().image(YOUTUBE)
        assert result is not None
        assert result.startswith("data:image/jpeg;base64,")
        assert len(result) <= 45000
        jpeg = base64.b64decode(result.split(",", 1)[1], validate=True)
        assert art.image_codec("image/jpeg", jpeg) == "mjpeg"
        assert b"private" not in jpeg
        assert jpeg != raw

    asyncio.run(scenario())


def test_artwork_rejects_malformed_and_oversized_images() -> None:
    invalid = b"\xff\xd8\xffnot-an-image\xff\xd9"
    with patch.object(art, "fetch", return_value=("image/jpeg", invalid)):
        assert asyncio.run(art.DeckArtwork().image(YOUTUBE)) is None
    oversized = b"\xff\xd8\xff" + b"x" * 34000 + b"\xff\xd9"
    with patch.object(art, "process", return_value=oversized) as conversion:
        assert asyncio.run(art.thumbnail("ffmpeg", "image/png", invalid)) is None
        conversion.assert_not_called()
        assert asyncio.run(art.thumbnail("ffmpeg", "image/jpeg", invalid)) is None
        conversion.assert_awaited_once()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires FFmpeg")
def test_compressed_artwork_cannot_exceed_pixel_budget() -> None:
    data = asyncio.run(
        process(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=blue:s=3072x2048",
                "-frames:v",
                1,
                "-c:v",
                "png",
                "-f",
                "image2pipe",
                "pipe:1",
            ]
        )
    )
    assert len(data) < art.MAX_SOURCE
    with patch.object(art, "fetch", return_value=("image/png", data)):
        assert asyncio.run(art.DeckArtwork().image(SPOTIFY)) is None


def test_shared_artwork_waiter_cancellation_and_cache() -> None:
    async def scenario() -> None:
        service = art.DeckArtwork()
        started = asyncio.Event()
        release = asyncio.Event()

        async def fetch(url: str) -> tuple[str, bytes]:
            assert url == YOUTUBE
            started.set()
            await release.wait()
            return "image/jpeg", b"data"

        with (
            patch.object(art, "fetch", side_effect=fetch) as load,
            patch.object(art, "thumbnail", return_value="result"),
        ):
            first = asyncio.create_task(service.image(YOUTUBE))
            await asyncio.wait_for(started.wait(), 1)
            second = asyncio.create_task(service.image(YOUTUBE))
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            assert await second == "result"
            assert await service.image(YOUTUBE) == "result"
            load.assert_awaited_once()
            assert not service.pending

    asyncio.run(scenario())


def test_artwork_limits_concurrent_and_pending_fetches_and_expires_failures() -> None:
    async def scenario() -> None:
        service = art.DeckArtwork()
        running = 0
        high = 0

        async def fetch(_url: str) -> None:
            nonlocal running, high
            running += 1
            high = max(high, running)
            await asyncio.sleep(0)
            running -= 1
            raise TimeoutError

        urls = ["https://i.scdn.co/image/" + f"{i:040x}" for i in range(art.MAX_PENDING + 1)]
        with patch.object(art, "fetch", side_effect=fetch) as load, patch.object(art, "MAX_CACHED", 4):
            results = await asyncio.gather(*(service.image(url) for url in urls))
            assert all(result is None for result in results)
            assert high == 3
            assert load.await_count == art.MAX_PENDING
            assert len(service.cache) == 4
            assert not service.pending
            assert await service.image(urls[-2]) is None
            assert load.await_count == art.MAX_PENDING
            service.cache[urls[-2]] = (0, None)
            assert await service.image(urls[-2]) is None
            assert load.await_count == art.MAX_PENDING + 1

    asyncio.run(scenario())

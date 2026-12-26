from __future__ import annotations

import asyncio
import json
import secrets
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.bot import GuildVoice, VoiceError
from app.config import Settings
from app.main import create_app
from tests.test_music_mode import mode_components

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


STATUS = "/api/pandadeck/status"
ACTION = "/api/pandadeck/action"
MUSIC = "/api/pandadeck/music"


@pytest.mark.parametrize("target", ["music", "soundboard"])
def test_mode_switch_rechecks_deck_session_inside_voice_lock(tmp_path: Path, target: str) -> None:
    async def scenario() -> None:
        db, bot, conversation, actions, voice, mixer = mode_components(tmp_path)
        member = SimpleNamespace(id=100, bot=False, session_id="original")
        voice.channel.members.append(member)

        async def guard() -> None:
            assert bot.state.lock.locked()
            if member.session_id != "original":
                raise HTTPException(409)

        async with bot.state.lock:
            request = asyncio.create_task(bot.state.select_mode(target, "100", guard=guard))
            await asyncio.sleep(0)
            assert not request.done()
            member.session_id = "rejoined"
        with pytest.raises(HTTPException) as stale:
            await request
        assert stale.value.status_code == 409
        voice.channel.members.clear()
        allowed = AsyncMock()
        with pytest.raises(VoiceError, match="Join the bot"):
            await bot.state.select_mode(target, "100", guard=allowed)
        allowed.assert_not_awaited()
        assert bot.state.audio_mode == "soundboard"
        bot.state.music.pause.assert_not_awaited()
        mixer.cleanup.assert_not_called()
        voice.stop.assert_not_called()
        await bot.close()
        await conversation.close()
        await actions.close()
        db.close()

    asyncio.run(scenario())


@pytest.fixture
def application(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    key = secrets.token_hex(32)
    monkeypatch.setenv("PANDADECK_KEY", key)
    monkeypatch.setenv("PANDADECK_USER_ID", "100")
    settings = Settings(_env_file=None, data_dir=tmp_path, discord_token=SecretStr(""), database_url=SecretStr(""))
    app = create_app(settings)
    with TestClient(app, headers={"X-PandaDeck-Key": key}) as web:
        state = app.state
        state.db.execute(
            "INSERT INTO users(id,username,display_name,created_at,last_login) VALUES (?,?,?,?,?)",
            ("100", "member", "Test Member", 1, 1),
        )
        member = SimpleNamespace(id=100, bot=False, display_name="Test Member", display_avatar=SimpleNamespace(url=""))
        channel = SimpleNamespace(
            id=42,
            name="Room",
            category=None,
            members=[member],
            permissions_for=lambda _: SimpleNamespace(view_channel=True, connect=True, speak=True),
        )
        member.voice = SimpleNamespace(
            channel=channel, session_id="member", self_mute=False, self_deaf=False, mute=False, deaf=False
        )
        voice = Mock(channel=channel, session_id="bot", disconnect=AsyncMock())
        voice.is_connected.return_value = True
        guild = Mock(voice_client=voice, voice_channels=[channel], change_voice_state=AsyncMock())
        guild.get_member.return_value = member
        guild.get_channel.return_value = channel
        member.guild = guild
        state.bot.client.get_guild = lambda _: guild
        state.bot.client.is_ready = lambda: True
        state.music_sources.prioritize = Mock()
        state.music_sources.download = AsyncMock()
        state.music_sources.search = AsyncMock(
            return_value=[{"provider": "youtube", "title": "Synthetic", "source_id": "abcdefghijk", "duration": 30}]
        )
        yield web


def test_full_app_mode_switch_and_idle_enqueue(application: TestClient) -> None:
    web = application
    state = web.app.state
    voice = state.bot.state.voice
    board = web.post(STATUS, json={}).json()
    assert board["canSwitch"]
    switch = {"session": board["session"], "requestId": "a" * 32, "action": "mode", "mode": "music"}
    assert web.post(ACTION, json=switch).json() == {"ok": True}
    current = web.post(STATUS, json={}).json()
    assert current["mode"] == "music"
    assert current["state"] == "idle"
    assert current["canEdit"]
    search = {"session": current["session"], "view": "search", "offset": 0, "query": "Synthetic"}
    response = web.post(MUSIC, json=search)
    assert response.headers["Cache-Control"] == "private, no-store"
    item = response.json()["items"][0]
    add = {"session": current["session"], "requestId": "b" * 32, "action": "enqueue", "item": item["id"]}
    assert web.post(ACTION, json=add).json() == {"ok": True}
    assert web.post(STATUS, json={}).json()["title"] == "Synthetic"
    state.music_sources.download.assert_not_awaited()
    voice.play.assert_not_called()
    voice.play_music.assert_not_called()
    switch.update(session=current["session"], requestId="c" * 32, mode="soundboard")
    assert web.post(ACTION, json=switch).json() == {"ok": True}
    assert web.post(STATUS, json={}).json()["session"] != board["session"]
    assert web.post(MUSIC, json=search).status_code == 409
    assert state.music_store.load_player()["queue"][0]["track"]["title"] == "Synthetic"


def allow_volume(web: TestClient, *, allowed: bool) -> None:
    web.app.state.db.execute(
        "UPDATE users SET permission_overrides=? WHERE id=?", (json.dumps({"master_volume": allowed}), "100")
    )


def test_music_volume_live_source_muting_and_mode_persistence(application: TestClient) -> None:
    web = application
    state = web.app.state
    voice = state.bot.state
    allow_volume(web, allowed=True)
    web.portal.call(voice.volume, 0.63)
    web.portal.call(voice.select_mode, "music")
    original = web.post(STATUS, json={}).json()
    query = {"session": original["session"], "view": "queue", "offset": 0}
    first = web.post(MUSIC, json=query).json()
    assert first["volume"] == 63
    assert not first["canClear"]
    source = SimpleNamespace(volume=voice.master_volume, cleanup=Mock())
    state.music.source = source
    for level in (0, 100, 41):
        body = {"session": original["session"], "requestId": secrets.token_hex(16), "action": "volume", "volume": level}
        assert web.post(ACTION, json=body).json() == {"ok": True}
        assert web.post(ACTION, json=body).status_code == 409
        assert source.volume == level / 100
        assert state.music.source is source
        assert voice.status()["master_volume"] == level / 100
        current = web.post(STATUS, json={}).json()
        assert set(current) == set(original)
        assert current["revision"] != original["revision"]
        assert current["session"] == original["session"]
        assert web.post(MUSIC, json=query).json() == {**first, "volume": level}
    source.cleanup.assert_not_called()
    voice.update_flags(muted=True, deafened=True)
    web.portal.call(voice.volume, 0.29)
    assert source.volume == 0
    assert web.post(MUSIC, json=query).json()["volume"] == 29
    voice.update_flags(muted=False, deafened=True)
    assert source.volume == 0.29
    web.portal.call(voice.select_mode, "soundboard")
    assert voice.master_volume == 0.63
    assert voice.mixer.volume == 0.63
    web.portal.call(voice.volume, 0.51)
    web.portal.call(voice.select_mode, "music")
    assert voice.master_volume == 0.29
    restored = web.portal.call(
        GuildVoice, voice.settings, state.db, state.events, voice.client, voice.settings.discord_guild_id
    )
    assert restored.master_volume == 0.29
    assert restored.soundboard_volume == 0.51


@pytest.mark.parametrize(("change", "code"), [("permission", 403), ("session", 409)])
def test_music_volume_reauthorizes_inside_voice_lock(application: TestClient, change: str, code: int) -> None:
    web = application
    voice = web.app.state.bot.state
    allow_volume(web, allowed=True)
    web.portal.call(voice.select_mode, "music")
    session = web.post(STATUS, json={}).json()["session"]
    body = {"session": session, "requestId": secrets.token_hex(16), "action": "volume", "volume": 4}
    waiting = asyncio.Event()
    volume = voice.volume

    async def blocked(value: float, **kwargs: object) -> None:
        waiting.set()
        await volume(value, **kwargs)

    async def race() -> None:
        voice.volume = blocked
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.app), base_url="http://testserver", headers=web.headers
        ) as client:
            async with voice.lock:
                pending = asyncio.create_task(client.post(ACTION, json=body))
                await asyncio.wait_for(waiting.wait(), timeout=3)
                assert not pending.done()
                if change == "permission":
                    allow_volume(web, allowed=False)
                else:
                    voice.voice.session_id = "rejoined"
            assert (await pending).status_code == code

    web.portal.call(race)
    assert voice.master_volume == 0.8
    assert web.app.state.db.setting(f"guild:{voice.settings.discord_guild_id}:music_volume") is None

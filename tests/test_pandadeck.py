from __future__ import annotations

import json
import secrets
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.events import Events
from app.pandadeck import register_pandadeck

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

STATUS = "/api/pandadeck/status"
ACTION = "/api/pandadeck/action"
SOUNDS = "/api/pandadeck/sounds"


@pytest.fixture
def deck(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    key = secrets.token_hex(32)
    monkeypatch.setenv("PANDADECK_KEY", key)
    monkeypatch.setenv("PANDADECK_USER_ID", "123")
    app = FastAPI()
    member = SimpleNamespace(bot=False, id=123, voice=None)
    channel = SimpleNamespace(id=42, name="Lounge", members=[member])
    voice = SimpleNamespace(
        channel=channel, session_id="guest", self_mute=False, self_deaf=False, mute=False, deaf=False
    )
    service = SimpleNamespace(channel=channel, session_id="bot", is_connected=lambda: True)
    guild = SimpleNamespace(get_member=lambda uid: member if uid == 123 else None)
    client = SimpleNamespace(get_guild=lambda _: guild, is_ready=lambda: True)
    bot = SimpleNamespace(
        settings=SimpleNamespace(discord_guild_id=98, app_admin_ids=["123"]),
        closing=False,
        client=client,
        channels=lambda *_: [{"id": "42"}],
        state=SimpleNamespace(voice=service, audio_mode="soundboard", mixer=None),
    )
    app.state.bot = bot
    app.state.events = Events()
    clips = [
        {"id": str(i), "name": f"Sound {i}", "emoji": "🐼", "pinned": i == 3, "user_play_count": i, "play_count": i}
        for i in range(17)
    ]
    clips[16]["emoji"] = "<a:" + "A" * 32 + ":12345678901234567890>"
    overrides = {}

    async def run(fn: Callable, *args: object) -> object:
        return fn(*args)

    def one(sql: str, _: tuple) -> dict:
        if "users" in sql:
            return {"id": "123", "permission_overrides": json.dumps(overrides)}
        return clips[0]

    async def command(action: str, *, guard: Callable) -> None:
        await guard()
        app.state.music.state = "paused" if action == "pause" else "playing"

    app.state.db = SimpleNamespace(one=one, run=run, clips=lambda *_: clips)
    app.state.music = SimpleNamespace(
        current={"track": {"title": "Night", "artist": "Panda"}},
        queue=[{}, {}],
        index=0,
        state="playing",
        command=AsyncMock(side_effect=command),
    )
    play = AsyncMock()
    stop = AsyncMock()
    register_pandadeck(app, play, stop)
    with TestClient(app, headers={"X-PandaDeck-Key": key}) as web:
        yield SimpleNamespace(
            web=web,
            member=member,
            voice=voice,
            bot=bot,
            play=play,
            stop=stop,
            overrides=overrides,
            player=app.state.music,
        )


def test_scoped_voice_and_playback(deck: SimpleNamespace) -> None:
    post = deck.web.post
    assert post(STATUS, json={}, headers={"X-PandaDeck-Key": "other"}).status_code == 403
    assert post(STATUS, json={}, headers={"Origin": "http://example.test"}).status_code == 403
    assert post(STATUS, json={"user": "other"}).status_code == 422
    assert post(STATUS, json={}).json()["mode"] == "hidden"
    deck.member.voice = deck.voice
    result = post(STATUS, json={}).json()
    assert result["connected"]
    assert result["canPlay"]
    assert result["channel"] == "Lounge"
    assert result["mode"] == "soundboard"
    body = {"session": result["session"], "action": "sound", "clip": "0", "requestId": "b" * 32}
    assert post(ACTION, json=body).json() == {"ok": True}
    assert post(ACTION, json=body).status_code == 409
    deck.play.assert_awaited_once()
    stop = {"session": result["session"], "action": "stop", "requestId": "a" * 32}
    assert post(ACTION, json=stop).json() == {"ok": True}
    deck.stop.assert_awaited_once()
    deck.overrides["play_sounds"] = False
    assert post(ACTION, json={**body, "requestId": "c" * 32}).status_code == 403
    deck.overrides.clear()
    deck.member.voice.session_id = "rejoined"
    assert post(ACTION, json={**body, "requestId": "d" * 32}).status_code == 409
    deck.member.voice = None
    assert post(ACTION, json={**body, "requestId": "e" * 32}).status_code == 409
    deck.play.assert_awaited_once()


def test_browse_and_voice_mismatch(deck: SimpleNamespace) -> None:
    deck.member.voice = deck.voice
    post = deck.web.post
    board = post(STATUS, json={}).json()
    query = {"session": board["session"], "filter": "all", "offset": 0, "query": ""}
    response = post(SOUNDS, json=query).json()
    assert response["more"]
    assert len(response["sounds"]) == 12
    assert response["sounds"][1]["emoji"] == "<a:" + "A" * 32 + ":12345678901234567890>"
    assert response["sounds"][0] == {"id": "3", "name": "Sound 3", "pinned": True, "emoji": "🐼"}
    assert post(SOUNDS, json={**query, "filter": "frequent"}).json()["sounds"][0]["id"] == "16"
    assert len(post(SOUNDS, json={**query, "query": "sOUND 16"}).json()["sounds"]) == 1
    assert post(SOUNDS, json={**query, "offset": 1}).status_code == 422
    deck.bot.state.voice = None
    blocked = post(STATUS, json={}).json()
    assert not blocked["canPlay"]
    assert not blocked["connected"]
    assert post(SOUNDS, json=query).status_code == 409
    deck.member.voice = None
    assert post(SOUNDS, json={**query, "session": blocked["session"]}).status_code == 409


def test_music_uses_current_mode_and_rechecks_at_execution(deck: SimpleNamespace) -> None:
    post = deck.web.post
    deck.bot.state.audio_mode = "music"
    assert not post(STATUS, json={}).json()["canControl"]
    deck.member.voice = deck.voice
    info = post(STATUS, json={}).json()
    assert info["mode"] == "music"
    assert info["title"] == "Night"
    assert info["queued"] == 1
    tap = {"session": info["session"], "action": "pause", "requestId": "a" * 32}
    assert post(ACTION, json=tap).json() == {"ok": True}
    assert post(STATUS, json={}).json()["state"] == "paused"
    assert post(ACTION, json={**tap, "action": "stop", "requestId": "b" * 32}).status_code == 409
    deck.stop.assert_not_awaited()
    deck.overrides["control_music"] = False
    assert post(ACTION, json={**tap, "action": "next", "requestId": "c" * 32}).status_code == 403
    deck.overrides.clear()

    async def move(_action: str, *, guard: Callable) -> None:
        deck.bot.state.audio_mode = "soundboard"
        await guard()

    deck.player.command.side_effect = move
    assert post(ACTION, json={**tap, "action": "previous", "requestId": "d" * 32}).status_code == 409
    assert post(ACTION, json={**tap, "action": "join", "requestId": "e" * 32}).status_code == 422


def test_voice_flags_are_private_and_do_not_reset_the_soundboard(deck: SimpleNamespace) -> None:
    def status() -> dict:
        return deck.web.post(STATUS, json={}).json()

    assert "voice" not in status()
    deck.member.voice = deck.voice
    initial = status()
    assert initial["voice"] == {"muted": False, "deafened": False, "serverMuted": False, "serverDeafened": False}
    for attribute, flag in (
        ("self_mute", "muted"),
        ("self_deaf", "deafened"),
        ("mute", "serverMuted"),
        ("deaf", "serverDeafened"),
    ):
        setattr(deck.voice, attribute, True)
        updated = status()
        assert updated["revision"] != initial["revision"]
        assert updated["session"] == initial["session"]
        assert updated["voice"] == {**initial["voice"], flag: True}
        setattr(deck.voice, attribute, False)
    deck.bot.state.audio_mode = "music"
    assert status()["voice"] == initial["voice"]
    deck.member.voice = None
    assert "voice" not in status()

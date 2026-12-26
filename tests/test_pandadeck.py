from __future__ import annotations

import asyncio
import json
import re
import secrets
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db import Database
from app.events import Events
from app.music_models import MusicTrack
from app.music_player import MusicPlayer
from app.music_sources import MusicSourceError
from app.music_store import MusicStore
from app.pandadeck import register_pandadeck

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

STATUS = "/api/pandadeck/status"
ACTION = "/api/pandadeck/action"
SOUNDS = "/api/pandadeck/sounds"
MUSIC = "/api/pandadeck/music"
IDENTIFIER = r"[a-zA-Z0-9_-]{1,64}"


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
        current={"id": "test", "track": {"title": "Night", "artist": "Panda"}},
        occurrence=1,
        generation=0,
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


def test_mode_switching_and_idle_music_edit_permissions(deck: SimpleNamespace) -> None:
    def status() -> dict:
        return deck.web.post(STATUS, json={}).json()

    async def switch(mode: str, user_id: str, *, guard: Callable) -> None:
        assert user_id == "123"
        await guard()
        deck.bot.state.audio_mode = mode

    deck.bot.state.select_mode = AsyncMock(side_effect=switch)
    deck.member.voice = deck.voice
    deck.player.state = "idle"
    deck.player.index = None
    deck.player.current = None
    deck.player.queue = []
    deck.overrides["control_music"] = False
    board = status()
    assert board["canSwitch"] is True
    enter = {"session": board["session"], "requestId": "a" * 32, "action": "mode", "mode": "music"}
    assert deck.web.post(ACTION, json=enter).json() == {"ok": True}
    music = status()
    assert music["mode"] == "music"
    assert music["canSwitch"] is True
    assert music["canEdit"] is False
    deck.overrides["control_music"] = True
    assert status()["canEdit"] is True
    deck.overrides["switch_audio_mode"] = False
    disabled = status()
    assert disabled["canSwitch"] is False
    assert disabled["canEdit"] is True
    leave = {"session": disabled["session"], "requestId": "b" * 32, "action": "mode", "mode": "soundboard"}
    assert deck.web.post(ACTION, json=leave).status_code == 403
    deck.overrides.clear()
    leave.update(session=status()["session"], requestId="c" * 32)
    assert deck.web.post(ACTION, json=leave).json() == {"ok": True}
    assert status()["mode"] == "soundboard"
    assert deck.web.post(ACTION, json=enter).status_code == 409
    assert deck.bot.state.select_mode.await_count == 2
    deck.player.command.assert_not_awaited()


@pytest.mark.parametrize("permission", ["switch_audio_mode", "view_music"])
def test_mode_switch_requires_view_and_switch_permissions(deck: SimpleNamespace, permission: str) -> None:
    deck.member.voice = deck.voice
    deck.bot.state.select_mode = AsyncMock()
    deck.overrides[permission] = False
    board = deck.web.post(STATUS, json={}).json()
    assert board["canSwitch"] is False
    tap = {"session": board["session"], "requestId": "a" * 32, "action": "mode", "mode": "music"}
    assert deck.web.post(ACTION, json=tap).status_code == 403
    deck.bot.state.select_mode.assert_not_awaited()
    if permission == "view_music":
        deck.bot.state.audio_mode = "music"
        assert deck.web.post(STATUS, json={}).json()["mode"] == "hidden"


@pytest.mark.parametrize("mode", ["music", "soundboard"])
def test_mode_actions_require_same_voice_channel_and_session(deck: SimpleNamespace, mode: str) -> None:
    async def rejoin(mode: str, user_id: str, *, guard: Callable) -> None:
        assert mode == target
        assert user_id == "123"
        deck.member.voice.session_id = "rejoined"
        await guard()
        pytest.fail("A previous voice session must not switch modes.")

    deck.bot.state.select_mode = AsyncMock(side_effect=rejoin)
    deck.member.voice = deck.voice
    deck.bot.state.audio_mode = mode
    deck.overrides["outside_voice_control"] = True
    target = "soundboard" if mode == "music" else "music"
    session = deck.web.post(STATUS, json={}).json()["session"]
    tap = {"session": session, "requestId": "a" * 32, "action": "mode", "mode": target}
    assert deck.web.post(ACTION, json=tap).status_code == 409
    assert deck.web.post(ACTION, json={**tap, "requestId": "b" * 32}).status_code == 409
    deck.bot.state.voice.channel = SimpleNamespace(id=77)
    blocked = deck.web.post(STATUS, json={}).json()
    assert blocked["canSwitch"] is False
    if mode == "music":
        assert blocked["canEdit"] is False
    tap.update(session=blocked["session"], requestId="c" * 32)
    assert deck.web.post(ACTION, json=tap).status_code == 409
    deck.bot.state.select_mode.assert_awaited_once()


@pytest.mark.parametrize(
    "fields",
    [
        {"action": "mode"},
        {"action": "mode", "mode": "invalid"},
        {"action": "mode", "mode": "music", "item": "abc"},
        {"action": "mode", "mode": "music", "clip": "2"},
        {"action": "pause", "mode": "music"},
    ],
)
def test_mode_action_has_strict_fields(deck: SimpleNamespace, fields: dict) -> None:
    deck.member.voice = deck.voice
    deck.bot.state.select_mode = AsyncMock()
    session = deck.web.post(STATUS, json={}).json()["session"]
    tap = {"session": session, "requestId": "a" * 32, **fields}
    assert deck.web.post(ACTION, json=tap).status_code == 422
    deck.bot.state.select_mode.assert_not_awaited()
    deck.player.command.assert_not_awaited()


def track(number: int) -> dict:
    return MusicTrack(
        provider="youtube", source_id=f"{number:011}", title=f"Track {number}", artist="Artist", duration=123.75
    ).model_dump()


class DeckClient:
    def __init__(self, deck: SimpleNamespace, db: Database) -> None:
        self.deck = deck
        self.web = deck.web
        self.db = db
        self.user = {"id": "123", "display_name": "Deck owner", "admin": True}
        self.store = MusicStore(db)
        self.state = self.web.app.state
        self.state.db = db
        self.state.music_store = self.store
        self.state.music_sources = SimpleNamespace(
            search=AsyncMock(return_value=[track(1)]), settings=SimpleNamespace(max_source_seconds=600)
        )
        deck.member.voice = deck.voice
        deck.bot.state.audio_mode = "music"
        self.player = MusicPlayer(
            deck.bot.settings, db, self.state.events, deck.bot.state, sources=self.state.music_sources, store=self.store
        )
        self.player.launch = Mock()
        self.state.music = self.player
        self.session = self.status()["session"]

    def status(self) -> dict:
        return self.web.post(STATUS, json={}).json()

    def read(self, view: str, **fields: object) -> httpx.Response:
        return self.web.post(MUSIC, json={"session": self.session, "view": view, "offset": 0, **fields})

    def page(self, view: str, **fields: object) -> dict:
        response = self.read(view, **fields)
        assert response.status_code == 200
        page = response.json()
        expected = {"items", "total", "version"}
        if view == "queue":
            expected.add("canClear")
            assert isinstance(page["canClear"], bool)
            if "volume" in page:
                expected.add("volume")
                assert type(page["volume"]) is int
                assert 0 <= page["volume"] <= 100
        assert set(page) == expected
        assert len(page["items"]) <= 12
        assert re.fullmatch(IDENTIFIER, page["version"])
        for item in page["items"]:
            assert set(item) == {"id", "title", "artist", "seconds"}
            assert re.fullmatch(IDENTIFIER, item["id"])
            assert item["seconds"] is None or (isinstance(item["seconds"], int) and item["seconds"] >= 0)
        return page

    def tap(self, action: str, item: str | None = None, **fields: object) -> httpx.Response:
        body = {"session": self.session, "requestId": secrets.token_hex(16), "action": action}
        if item is not None:
            body["item"] = item
        return self.web.post(ACTION, json={**body, **fields})

    def playlist(self, title: str, tracks: list[dict]) -> dict:
        row = self.store.create(title, self.user)
        return self.store.update(row["id"], self.user, {"tracks": tracks})

    def permissions(self, **overrides: bool) -> None:
        self.db.execute("UPDATE users SET permission_overrides=? WHERE id=?", (json.dumps(overrides), self.user["id"]))


@pytest.fixture
def music(deck: SimpleNamespace, tmp_path: Path) -> Iterator[DeckClient]:
    db = Database(tmp_path / "deck.sqlite3")
    try:
        db.execute(
            "INSERT INTO users(id,username,display_name,created_at,last_login) VALUES (?,?,?,?,?)",
            ("123", "owner", "Deck owner", 1, 1),
        )
        yield DeckClient(deck, db)
    finally:
        db.close()


def test_playlist_pages_private_likes_and_saved_selection(music: DeckClient) -> None:
    music.store.set_like(music.user, track(60), liked=True)
    music.store.set_like({"id": "456", "display_name": "Hidden"}, track(61), liked=True)
    for i in range(12):
        music.playlist(f"List {i}", [track(i)])
    saved = music.playlist("Newest", [track(7), track(7), *[track(i) for i in range(11)]])
    library = music.page("playlists")
    more = music.page("playlists", offset=12)
    assert more["version"] == library["version"]
    assert more["total"] == library["total"] == 14
    assert [row["title"] for row in more["items"]] == ["List 1", "List 0"]
    likes, newest = library["items"][:2]
    assert likes["title"] == "Liked Songs"
    assert newest["title"] == "Newest"
    assert newest["artist"] == "Deck owner"
    assert newest["seconds"] is None
    assert newest["id"] != saved["id"]
    assert music.tap("play-now", saved["id"]).status_code == 409
    liked = music.page("playlist", item=likes["id"])
    assert liked["total"] == 1
    assert liked["items"][0]["title"] == "Track 60"
    first = music.page("playlist", item=newest["id"])
    second = music.page("playlist", item=newest["id"], offset=12)
    assert first["version"] == second["version"]
    assert second["items"][0]["title"] == "Track 10"
    assert len({row["id"] for row in first["items"]}) == 12
    assert first == music.page("playlist", item=newest["id"])
    assert music.read("playlist", item=first["items"][0]["id"]).status_code == 409
    assert music.tap("enqueue", first["items"][1]["id"]).json() == {"ok": True}
    assert music.player.current["saved_origin"] == {"playlist_id": saved["id"], "owner_id": "123"}
    assert music.player.current["requester_name"] == "Deck owner"
    assert music.player.state == "paused"
    music.player.launch.assert_not_called()
    assert music.tap("play-now", likes["id"]).json() == {"ok": True}
    assert music.player.playlist["id"] == "liked:123"
    assert music.player.current["track"]["title"] == "Track 60"
    assert music.tap("enqueue", newest["id"]).json() == {"ok": True}
    assert [entry["track"] for entry in music.player.queue[-13:]] == saved["tracks"]
    assert music.tap("play-now", newest["id"]).json() == {"ok": True}
    assert music.player.playlist == {"id": saved["id"], "name": "Newest"}
    assert len(music.player.playlist_entries) == 13
    assert music.tap("play-now", liked["items"][0]["id"]).json() == {"ok": True}
    assert music.player.current["saved_origin"] == {"playlist_id": "liked", "owner_id": "123"}
    assert music.player.launch.call_count == 3


def test_search_opaque_results_replay_and_session_binding(music: DeckClient) -> None:
    result = {**track(1), "title": "a\nhttps://private.test/key \u202e" + "b" * 216, "artist": "\x00" + "c" * 130}
    search = music.state.music_sources.search
    search.return_value = [result, result]
    page = music.page("search", query="  test  ")
    search.assert_awaited_once_with("test")
    row, duplicate = page["items"]
    assert row["id"] != duplicate["id"]
    assert "private" not in row["title"]
    assert "\n" not in row["title"]
    assert "\u202e" not in row["title"]
    assert len(row["title"]) == 180
    assert row["artist"] == "c" * 120
    assert row["seconds"] == 123
    assert music.tap("enqueue", result["source_id"]).status_code == 409
    assert music.tap("enqueue", row["id"], requestId="f" * 32).json() == {"ok": True}
    assert music.tap("enqueue", row["id"], requestId="f" * 32).status_code == 409
    assert len(music.player.queue) == 1
    assert music.tap("play-now", duplicate["id"]).json() == {"ok": True}
    music.player.launch.assert_called_once()
    search.assert_awaited_once()
    assert "private" not in music.status()["title"]
    music.deck.voice.session_id = "rejoined"
    assert music.tap("enqueue", row["id"]).status_code == 409
    music.session = music.status()["session"]
    assert music.tap("enqueue", row["id"]).status_code == 409
    search.side_effect = MusicSourceError("private https://private.test/")
    failure = music.read("search", query="test")
    assert failure.status_code == 400
    assert "private" not in failure.text


def test_queue_edits_by_identity_require_current_version(music: DeckClient) -> None:
    player = music.player
    player.queue = [player.entry(track(1), music.user) for _ in range(16)]
    assert music.status()["queued"] == 0
    assert not music.page("queue")["items"]
    player.index = 1
    player.notify()
    prefix = player.queue[:2]
    status = music.status()
    first = music.page("queue")
    last = music.page("queue", offset=12)
    assert first["total"] == status["queued"] == 14
    assert len({item["id"] for item in first["items"] + last["items"]}) == 14
    version = first["version"]
    assert version == last["version"]
    for row in prefix:
        assert music.tap("remove", row["id"], version=version).status_code == 409
    target = last["items"][1]["id"]
    assert music.tap("move", target, version=version, to=14).status_code == 409
    assert music.tap("move", target, version=version, to=0).json() == {"ok": True}
    assert player.queue[:2] == prefix
    assert status["revision"] != music.status()["revision"]
    assert music.tap("remove", target, version=version).status_code == 409
    updated = music.page("queue")
    assert updated["items"][0]["id"] == target
    player.position = 7
    assert music.tap("remove", target, version=updated["version"]).json() == {"ok": True}
    assert player.queue[:2] == prefix
    assert target not in {entry["id"] for entry in player.queue}
    assert music.store.load_player()["queue"] == player.queue
    player.launch.assert_not_called()


def test_version_and_priority_rechecked_when_queue_changes(music: DeckClient) -> None:
    player = music.player
    player.queue = [player.entry(track(i), music.user) for i in range(3)]
    player.queue.append(player.entry(track(3), music.user, {"id": "list", "name": "List"}))
    player.index = 0
    initial = music.page("queue")
    target = initial["items"][0]["id"]
    assert music.tap("move", target, version=initial["version"], to=2).status_code == 409
    reorder = player.reorder

    async def concurrent_reorder(ids: list[str], *, guard: Callable) -> None:
        player.queue[1], player.queue[2] = player.queue[2], player.queue[1]
        await reorder(ids, guard=guard)

    player.reorder = concurrent_reorder
    assert music.tap("move", target, version=initial["version"], to=1).status_code == 409
    changed = music.page("queue")
    player.queue[2]["track"] = track(7)
    assert music.tap("remove", target, version=changed["version"]).status_code == 409
    assert player.queue[2]["id"] == target
    assert not music.store.load_player()


def test_playlist_changed_before_or_during_action(music: DeckClient) -> None:
    row = music.playlist("Saved", [track(1)])
    choice = music.page("playlists")["items"][1]["id"]
    song = music.page("playlist", item=choice)["items"][0]["id"]
    play = music.player.play_playlist

    async def edited(tracks: list[dict], user: dict, playlist: dict, *, guard: Callable) -> None:
        music.store.update(row["id"], music.user, {"tracks": [track(2)]})
        await play(tracks, user, playlist, guard=guard)

    music.player.play_playlist = edited
    assert music.tap("play-now", choice).status_code == 409
    assert music.tap("enqueue", song).status_code == 409
    assert music.read("playlist", item=choice).status_code == 409
    assert music.page("playlists")["items"][1]["id"] != choice
    assert not music.player.queue
    music.player.launch.assert_not_called()


def test_music_uses_current_access_after_async_work(music: DeckClient) -> None:
    music.permissions(control_music=False)
    choice = music.page("search", query="song")["items"][0]["id"]
    assert music.tap("enqueue", choice).status_code == 403
    music.permissions()
    music.store.set_like(music.user, track(7), liked=True)
    likes = music.page("playlists")["items"][0]["id"]
    confirm = music.player.confirm_saved_tracks

    async def revoke(tracks: list[dict], reference: dict) -> None:
        await confirm(tracks, reference)
        music.permissions(control_music=False)

    music.player.confirm_saved_tracks = revoke
    assert music.tap("enqueue", likes).status_code == 403
    assert not music.player.queue

    async def leave(_query: str) -> list:
        music.deck.member.voice = None
        return [track(7)]

    music.state.music_sources.search.side_effect = leave
    assert music.read("search", query="song").status_code == 409
    assert music.read("playlists").status_code == 409
    music.deck.member.voice = music.deck.voice
    music.permissions(view_music=False)
    assert music.status()["mode"] == "hidden"
    assert music.read("queue").status_code == 409


def test_deck_status_scopes_library_and_session_changes(music: DeckClient) -> None:
    initial = music.status()
    events = music.state.events
    events.publish("music_likes", {"user_id": "456"})
    assert music.status() == initial
    events.publish("music_likes", {"user_id": "123"})
    updated = music.status()
    assert updated["revision"] != initial["revision"]
    assert updated["session"] == initial["session"]
    events.publish("music_playlists")
    assert music.status()["revision"] != updated["revision"]
    events.publish("audio-mode")
    assert music.read("playlists").status_code == 409


def test_music_validation_rejects_fields_without_echoing_them(music: DeckClient) -> None:
    body = {"session": music.session, "view": "queue", "offset": 0}
    for headers in ({"Origin": "https://example.test"}, {"X-PandaDeck-Key": "wrong"}):
        assert music.web.post(MUSIC, json=body, headers=headers).status_code == 403
    for request in (
        music.read("search", query=" "),
        music.read("search", query="x" * 81),
        music.read("queue", query="private"),
        music.read("playlists", item="private"),
        music.read("playlist"),
        music.read("queue", offset=True),
        music.tap("move", "a", to=True, version="b"),
        music.tap("move", "a", to=0),
        music.tap("remove", "a", version="b", to=0),
        music.tap("enqueue", "https://private.test/"),
        music.tap("play-now", "a", version="private"),
    ):
        assert request.status_code == 422
        assert "private" not in request.text
    music.state.music_sources.search.assert_not_awaited()


def test_concurrent_taps_preserve_single_commit(music: DeckClient) -> None:
    async def race(first: dict, second: dict) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=music.web.app), base_url="http://testserver", headers=music.web.headers
        ) as client:
            results = await asyncio.gather(client.post(ACTION, json=first), client.post(ACTION, json=second))
        assert sorted(response.status_code for response in results) == [200, 409]

    music.player.queue = [music.player.entry(track(i), music.user) for i in range(3)]
    music.player.index = 0
    page = music.page("queue")
    one, two = page["items"]
    body = {"action": "remove", "session": music.session, "version": page["version"]}
    music.web.portal.call(
        race,
        {**body, "item": one["id"], "requestId": "1" * 32},
        {**body, "item": two["id"], "requestId": "2" * 32},
    )
    assert music.page("queue")["total"] == 1
    item = music.page("search", query="test")["items"][0]
    add = {"action": "enqueue", "session": music.session, "item": item["id"], "requestId": "3" * 32}
    music.web.portal.call(race, add, add)
    assert music.page("queue")["total"] == 2
    assert music.player.current["track"] == track(0)


def test_transition_and_duration_limit_block_music_actions(music: DeckClient) -> None:
    item = music.page("search", query="test")["items"][0]["id"]
    music.state.music_sources.settings.max_source_seconds = 60
    assert music.tap("play-now", item).status_code == 422
    music.deck.bot.state.switching_mode = True
    assert music.status()["mode"] == "hidden"
    assert music.tap("enqueue", item).status_code == 409
    assert music.read("queue").status_code == 409
    assert not music.player.queue
    music.player.launch.assert_not_called()


def test_opaque_labels_fit_widget_and_strip_provider_data(music: DeckClient) -> None:
    recording = {
        **track(9),
        "title": "Artist youtu.be/example www.example.test/path " + "🎶" * 100,
        "artist": "Artist access_token=private Bearer private",
    }
    music.state.music_sources.search.return_value = [recording]
    item = music.page("search", query="title")["items"][0]
    assert len(item["title"].encode("utf-16-le")) <= 360
    assert "example" not in item["title"]
    assert item["artist"] == "Artist"
    assert music.tap("enqueue", item["id"]).json() == {"ok": True}
    assert music.player.current["track"] == recording


def test_clear_removes_every_upcoming_page_and_preserves_playback(music: DeckClient) -> None:
    player = music.player
    player.queue = [player.entry(track(i), music.user) for i in range(4)]
    player.index = 1
    player.position = 17
    player.state = "paused"
    player.remember()
    player.manual_entries = list(player.queue)
    player.playlist = {"id": "test", "name": "Automatic"}
    player.playlist_entries = [player.entry(track(i), music.user, player.playlist) for i in range(18)]
    player.queue.extend(player.playlist_entries)
    history, current = player.queue[:2]
    recent = list(player.recent)
    player.notify()
    first = music.page("queue")
    last = music.page("queue", offset=12)
    assert first["canClear"]
    assert first["total"] == 20
    assert last["canClear"]
    assert last["version"] == first["version"]
    assert music.tap("clear", version=last["version"], requestId="a" * 32).json() == {"ok": True}
    assert player.current is current
    assert player.queue == [history, current]
    assert player.position == 17
    assert player.state == "paused"
    assert player.recent == recent
    saved = music.store.load_player()
    assert saved["queue"] == player.queue
    assert saved["playlist_entries"] == saved["manual_entries"] == []
    assert saved["playlist"] is None
    cleared = music.page("queue")
    assert not cleared["canClear"]
    assert cleared["total"] == 0
    assert cleared["version"] != first["version"]
    assert music.tap("clear", version=cleared["version"]).status_code == 409
    player.queue.append(player.entry(track(42), music.user, {"id": "test", "name": "Automatic"}))
    automatic = music.page("queue")
    assert automatic["canClear"]
    assert music.tap("clear", version=automatic["version"], requestId="a" * 32).status_code == 409
    assert music.tap("clear", version=first["version"]).status_code == 409
    assert player.queue[-1]["track"] == track(42)
    player.launch.assert_not_called()


@pytest.mark.parametrize(("change", "code"), [("rejoin", 409), ("queue", 409), ("permission", 403)])
def test_clear_rechecks_version_session_and_privileges_under_lock(music: DeckClient, change: str, code: int) -> None:
    player = music.player
    player.queue = [player.entry(track(i), music.user) for i in range(3)]
    player.index = 0
    player.notify()
    page = music.page("queue")
    clear = player.clear

    async def blocked(*, guard: Callable) -> dict:
        async def change_before_guard() -> None:
            assert player.lock.locked()
            if change == "rejoin":
                music.deck.voice.session_id = "rejoined"
            elif change == "queue":
                player.queue.append(player.entry(track(4), music.user))
            else:
                music.permissions(control_music=False)
            await guard()

        return await clear(guard=change_before_guard)

    player.clear = blocked
    assert music.tap("clear", version=page["version"]).status_code == code
    assert len(player.queue) == (4 if change == "queue" else 3)
    assert not music.store.load_player()


def test_volume_and_clear_permissions_are_independent(music: DeckClient) -> None:
    voice = music.deck.bot.state
    player = music.player
    player.queue = [player.entry(track(i), music.user) for i in range(2)]
    player.index = 0
    assert "volume" not in music.page("queue")
    voice.master_volume = 0.6
    voice.volume = AsyncMock()
    music.permissions(master_volume=False)
    before = music.status()
    page = music.page("queue")
    assert page["canClear"]
    assert "volume" not in page
    assert music.tap("volume", volume=10).status_code == 403
    voice.volume.assert_not_awaited()
    music.permissions(master_volume=True)
    assert music.status()["revision"] != before["revision"]
    music.permissions(master_volume=True, control_music=False)
    limited = music.page("queue")
    assert not limited["canClear"]
    assert limited["volume"] == 60
    assert limited["version"] == page["version"]
    assert music.tap("clear", version=limited["version"]).status_code == 403
    assert music.tap("volume", volume=15).json() == {"ok": True}
    voice.volume.assert_awaited_once()
    assert voice.volume.await_args.args == (0.15,)
    assert len(player.queue) == 2
    assert "volume" not in music.status()
    assert "canClear" not in music.status()
    music.page("playlists")
    music.page("search", query="test")
    music.deck.bot.state.audio_mode = "soundboard"
    assert music.tap("volume", volume=10).status_code == 409
    voice.volume.assert_awaited_once()


@pytest.mark.parametrize(
    "fields",
    [
        {"action": "volume"},
        {"action": "volume", "volume": -1},
        {"action": "volume", "volume": 101},
        {"action": "volume", "volume": 1.5},
        {"action": "volume", "volume": True},
        {"action": "volume", "volume": "50"},
        {"action": "volume", "volume": 50, "version": "v"},
        {"action": "clear"},
        {"action": "clear", "version": ""},
        {"action": "clear", "version": "v", "item": "item"},
        {"action": "clear", "version": "v", "volume": 25},
    ],
)
def test_new_action_payloads_are_strict(music: DeckClient, fields: dict) -> None:
    assert music.tap(**fields).status_code == 422
    assert not music.store.load_player()

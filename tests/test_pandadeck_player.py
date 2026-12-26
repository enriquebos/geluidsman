from __future__ import annotations

import asyncio
import re
import secrets
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from app.pandadeck_artwork import DeckArtwork
from tests.test_music_player import Audio
from tests.test_pandadeck import ACTION, IDENTIFIER, MUSIC, deck, music, track

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.test_pandadeck import DeckClient

__all__ = ["deck", "music"]

SPOTIFY = "https://i.scdn.co/image/" + "ab" * 20


def seed(music: DeckClient) -> None:
    player = music.player
    player.queue = [player.entry(track(i), music.user) for i in (7, 7, 9)]
    player.index = 0
    player.position = 2.125
    player.state = "paused"
    player.notify()


def timeline(music: DeckClient, *, artwork: bool = False) -> dict:
    response = music.read("player", **({"artwork": True} if artwork else {}))
    assert response.status_code == 200
    page = response.json()
    assert page["revision"] == music.status()["revision"]
    assert re.fullmatch(r"[a-f0-9]{32}", page["revision"])
    return page


def test_timeline_seek_and_replay_preserve_paused_queue_and_authoritative_revision(music: DeckClient) -> None:
    before = music.status()
    assert timeline(music, artwork=True) == {
        "track": None,
        "positionMs": 0,
        "durationMs": None,
        "canSeek": False,
        "revision": before["revision"],
    }
    assert music.tap("seek", track="old", positionMs=0).status_code == 409
    seed(music)
    page = timeline(music)
    assert re.fullmatch(IDENTIFIER, page["track"])
    assert page["track"] != music.player.current["id"]
    assert page == {
        "track": page["track"],
        "positionMs": 2125,
        "durationMs": 123750,
        "canSeek": True,
        "revision": music.status()["revision"],
    }
    assert set(music.status()) == set(before)
    queue = music.page("queue")
    request = {"track": page["track"], "positionMs": 23501, "requestId": secrets.token_hex(16)}
    assert music.tap("seek", **request).json() == {"ok": True}
    assert music.tap("seek", **request).status_code == 409
    moved = timeline(music)
    assert moved["revision"] != page["revision"]
    assert moved == {**page, "positionMs": 23501, "revision": moved["revision"]}
    assert music.store.load_player()["position"] == 23.501
    assert music.page("queue") == queue
    assert music.tap("seek", track=page["track"], positionMs=123749).json() == {"ok": True}
    assert music.tap("seek", track=page["track"], positionMs=0).json() == {"ok": True}
    assert music.player.position == 0
    assert music.player.state == "paused"
    music.player.launch.assert_not_called()


def test_playing_seek_uses_audio_clock_and_keeps_occurrence_through_pause_resume(music: DeckClient) -> None:
    seed(music)
    player = music.player
    del player.launch
    voice = music.deck.bot.state
    voice.muted = False
    voice.master_volume = 0.6
    voice.voice.source = None
    voice.voice.stop = Mock()
    voice.voice.play_music = Mock()
    started = asyncio.Event()

    async def source(song: dict, _position: float, volume: float) -> Audio:
        audio = Audio(song, volume)
        audio.played_seconds = 0
        started.set()
        return audio

    async def resolved() -> None:
        await asyncio.wait_for(started.wait(), 2)
        await player.resolving
        started.clear()

    music.state.music_sources.source = AsyncMock(side_effect=source)
    page = timeline(music)
    assert music.tap("play").json() == {"ok": True}
    music.web.portal.call(resolved)
    playing = timeline(music)
    assert playing["track"] == page["track"]
    player.source.played_seconds = 4.25
    assert timeline(music) == {**playing, "positionMs": 6375}
    assert music.tap("seek", track=playing["track"], positionMs=9350).json() == {"ok": True}
    music.web.portal.call(resolved)
    assert player.state == "playing"
    assert timeline(music)["positionMs"] == 9350
    assert timeline(music)["track"] == playing["track"]
    assert music.state.music_sources.source.await_args.args[1] == 9.35
    assert music.tap("pause").json() == {"ok": True}
    assert timeline(music)["track"] == playing["track"]
    assert music.tap("play").json() == {"ok": True}
    music.web.portal.call(resolved)
    assert timeline(music)["track"] == playing["track"]
    assert len(player.recent) == 1
    music.web.portal.call(player.close)


def test_repeat_previous_duplicate_entries_and_queue_drag_have_distinct_semantics(music: DeckClient) -> None:
    seed(music)
    player = music.player
    original = timeline(music)
    order = music.read("queue", artwork=True).json()
    move = {"item": order["items"][1]["id"], "version": order["version"], "to": 0}
    assert music.tap("move", **move).json() == {"ok": True}
    assert timeline(music)["track"] == original["track"]
    assert music.tap("move", **move).status_code == 409
    updated = music.read("queue", artwork=True).json()
    assert updated["items"] == order["items"][::-1]
    assert music.tap("move", move["item"], version=updated["version"], to=1).json() == {"ok": True}
    assert music.tap("next").json() == {"ok": True}
    duplicate = timeline(music)
    assert duplicate["track"] != original["track"]
    assert music.tap("previous").json() == {"ok": True}
    returned = timeline(music)
    assert returned["track"] not in (original["track"], duplicate["track"])
    assert music.tap("seek", track=original["track"], positionMs=3000).status_code == 409
    player.state = "playing"
    player.repeat = "one"
    player.source = SimpleNamespace(played_seconds=0)
    first = timeline(music)
    entry = player.current
    music.web.portal.call(player.finished, player.generation, None)
    assert player.current is entry
    player.source = SimpleNamespace(played_seconds=0)
    repeated = timeline(music)
    assert repeated["revision"] != first["revision"]
    assert repeated["track"] != first["track"]
    assert music.tap("seek", track=first["track"], positionMs=5000).status_code == 409
    assert player.position == 0


def test_seeks_reject_invalid_ranges_unknown_duration_and_unprivileged_control(music: DeckClient) -> None:
    seed(music)
    player = music.player
    page = timeline(music)
    for position in (123750, 123751, 234000):
        assert music.tap("seek", track=page["track"], positionMs=position).status_code == 409
    for duration in (None, 0, float("inf"), float("nan")):
        player.current["track"]["duration"] = duration
        unknown = timeline(music)
        assert unknown["durationMs"] is None
        assert unknown["canSeek"] is False
        assert music.tap("seek", track=page["track"], positionMs=0).status_code == 409
    player.current["track"]["duration"] = 20
    music.permissions(control_music=False)
    assert not timeline(music)["canSeek"]
    assert music.tap("seek", track=page["track"], positionMs=0).status_code == 403
    assert music.player.position == 2.125
    assert not music.store.load_player()
    player.launch.assert_not_called()


@pytest.mark.parametrize(("change", "code"), [("repeat", 409), ("shorter", 409), ("session", 409), ("revoke", 403)])
def test_seek_revalidates_under_transport_lock(music: DeckClient, change: str, code: int) -> None:
    seed(music)
    player = music.player
    page = timeline(music)
    command = player.command

    async def blocked(action: str, value: float, *, guard: Callable) -> None:
        async def change_before_guard() -> None:
            assert player.lock.locked()
            if change == "repeat":
                player.repeat = "one"
                player.advance()
            elif change == "shorter":
                player.current["track"]["duration"] = 3
            elif change == "session":
                music.deck.voice.session_id = "rejoined"
            else:
                music.permissions(control_music=False)
            await guard()

        await command(action, value, guard=change_before_guard)

    player.command = blocked
    assert music.tap("seek", track=page["track"], positionMs=6000).status_code == code
    assert not music.store.load_player()
    assert player.generation == 0
    player.launch.assert_not_called()


def test_duplicate_seek_in_flight_only_executes_once(music: DeckClient) -> None:
    seed(music)
    body = {
        "session": music.session,
        "requestId": secrets.token_hex(16),
        "action": "seek",
        "track": timeline(music)["track"],
        "positionMs": 3456,
    }

    async def race() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=music.web.app), base_url="http://testserver", headers=music.web.headers
        ) as client:
            responses = await asyncio.gather(client.post(ACTION, json=body), client.post(ACTION, json=body))
        assert sorted(response.status_code for response in responses) == [200, 409]

    music.web.portal.call(race)
    assert music.player.generation == 1
    assert timeline(music)["positionMs"] == 3456


def test_strict_player_artwork_and_seek_requests(music: DeckClient) -> None:
    for response in (
        music.read("player", offset=1),
        music.read("player", offset=False),
        music.read("player", query="private"),
        music.read("player", item="private"),
        music.read("player", artwork=1),
        music.read("queue", artwork=False),
        music.read("search", query="test", artwork="true"),
        music.read("playlists", artwork=None),
        music.read("artwork"),
        music.read("artwork", offset=1, item="x"),
        music.read("artwork", item="x", artwork=True),
        music.read("artwork", item="https://private.example/"),
        music.tap("seek", track="x"),
        music.tap("seek", positionMs=0),
        music.tap("seek", track="x", positionMs=0, version="v"),
        music.tap("seek", track="x", position_ms=0),
        music.tap("seek", track="a" * 65, positionMs=0),
        music.tap("seek", track="x", positionMs=86_400_000),
        music.tap("seek", track="x", positionMs=-1),
        music.tap("seek", track="x", positionMs=True),
        music.tap("seek", track="x", positionMs=1.5),
        music.tap("seek", track="x", positionMs="10"),
    ):
        assert response.status_code == 422
        assert "private" not in response.text
    assert music.read("artwork", item="unissued").status_code == 409
    body = {"session": music.session, "view": "player", "offset": 0}
    assert music.web.post(MUSIC, json=body, headers={"X-PandaDeck-Key": "wrong"}).status_code == 403
    assert music.web.post(MUSIC, json=body, headers={"Origin": "https://example.test"}).status_code == 403
    assert not music.store.load_player()


def test_representative_covers_are_opaque_stable_opt_in_and_shared_across_views(music: DeckClient) -> None:
    seed(music)
    song = {**track(7), "thumbnail": SPOTIFY}
    music.player.current["track"] = song
    music.player.queue[1]["track"] = song
    music.state.music_sources.search.return_value = [song]
    music.store.set_like(music.user, song, liked=True)
    music.playlist("Cover", [song, track(9)])
    saved = music.page("playlists")["items"][1]["id"]
    with patch.object(DeckArtwork, "image", return_value=None) as image:
        cover = timeline(music, artwork=True)["artwork"]
        assert re.fullmatch(IDENTIFIER, cover)
        assert "artwork" not in timeline(music)
        for view, fields in (
            ("playlists", {}),
            ("playlist", {"item": saved}),
            ("queue", {}),
            ("search", {"query": "test"}),
        ):
            legacy = music.page(view, **fields)
            opted = music.read(view, **fields, artwork=True).json()
            assert "https" not in str(opted)
            assert opted["items"][0]["artwork"] == cover
            if view == "playlists":
                assert opted["items"][1]["artwork"] == cover
            for item in opted["items"]:
                item.pop("artwork", None)
            assert opted == legacy
        image.assert_not_awaited()
        assert music.read("artwork", item=cover).json() == {"image": None}
        image.assert_awaited_once_with(SPOTIFY)
        assert music.tap("enqueue", cover).status_code == 409
        assert music.tap("seek", track=cover, positionMs=0).status_code == 409
        assert music.read("artwork", item=saved).status_code == 409
        assert music.tap("enqueue", saved).json() == {"ok": True}


def test_queue_and_player_cover_handles_survive_unrelated_library_eviction(music: DeckClient) -> None:
    seed(music)
    parent = timeline(music, artwork=True)
    queue = music.read("queue", artwork=True).json()
    assert parent["artwork"] == queue["items"][0]["artwork"]
    image = "data:image/jpeg;base64,/9j/2Q=="
    with patch("app.pandadeck_music.MAX_CHOICES", 2), patch.object(DeckArtwork, "image", return_value=image) as load:
        music.state.music_sources.search.return_value = [track(i) for i in range(10, 14)]
        search = music.read("search", query="test", artwork=True).json()["items"]
        assert music.read("artwork", item=search[0]["artwork"]).status_code == 409
        assert music.read("artwork", item=parent["artwork"]).json() == {"image": image}
        load.assert_awaited_once_with("https://i.ytimg.com/vi/00000000007/hqdefault.jpg")
        assert music.read("queue", artwork=True).json() == queue
        assert timeline(music, artwork=True) == parent


def test_playlist_representative_falls_back_to_recording_without_loading_entire_playlist(music: DeckClient) -> None:
    missing = {**track(1), "provider": "spotify", "source_id": "a" * 22, "youtube_id": None}
    music.playlist("Without cover", [missing] * 4 + [track(7)])
    music.playlist("Recording", [missing, track(7), *[track(i) for i in range(50)]])
    assert all(not row["tracks"] for row in music.store.playlists("123")["playlists"])
    previews = music.store.playlists("123", preview_tracks=True)["playlists"]
    assert [len(row["tracks"]) for row in previews] == [4, 4]
    with patch.object(music.store, "playlist", side_effect=AssertionError):
        likes, recording, empty = music.read("playlists", artwork=True).json()["items"]
    assert "artwork" not in likes
    assert "artwork" not in empty
    with patch.object(DeckArtwork, "image", return_value=None) as load:
        assert music.read("artwork", item=recording["artwork"]).json() == {"image": None}
        load.assert_awaited_once_with("https://i.ytimg.com/vi/00000000007/hqdefault.jpg")


@pytest.mark.parametrize("change", ["mode", "rejoin", "permission", "account"])
def test_artwork_authorization_rechecked_after_download(music: DeckClient, change: str) -> None:
    seed(music)
    handle = timeline(music, artwork=True)["artwork"]

    async def revoked(_url: str) -> str:
        if change == "mode":
            music.deck.bot.state.audio_mode = "soundboard"
        elif change == "rejoin":
            music.deck.voice.session_id = "other"
        elif change == "permission":
            music.permissions(view_music=False)
        else:
            music.db.execute("DELETE FROM users WHERE id=?", (music.user["id"],))
        return "private"

    with patch.object(DeckArtwork, "image", side_effect=revoked) as load:
        response = music.read("artwork", item=handle)
        assert response.status_code in {403, 409}
        assert "private" not in response.text
        assert music.read("player").status_code in {403, 409}
        if change != "account":
            music.permissions()
            music.deck.bot.state.audio_mode = "music"
            music.session = music.status()["session"]
            assert music.read("artwork", item=handle).status_code == 409
        load.assert_awaited_once()

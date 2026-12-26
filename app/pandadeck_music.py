from __future__ import annotations

import math
import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import HTTPException, status

from app.music_models import MusicTracksInput
from app.music_routes import tracks_for_player
from app.pandadeck_artwork import DeckArtwork, artwork_url
from app.pandadeck_models import (
    CLIP,
    PAGE,
    ArtworkPage,
    ClearTap,
    MoveTap,
    PlaylistPage,
    SearchPage,
    label,
    mark,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import FastAPI, Request

    from app.bot import GuildVoice
    from app.music_player import MusicPlayer
    from app.pandadeck_models import MusicPage, PlayerPage, PlayTap, RemoveTap, SeekTap

MAX_CHOICES = 2048
MAX_DURATION_SECONDS = 86_400


@dataclass(frozen=True)
class Saved:
    playlist_id: str
    updated_at: float
    index: int | None = None


def track_cover(track: dict) -> str | None:
    if cover := artwork_url(track.get("thumbnail")):
        return cover
    video = track.get("source_id") if track.get("provider") == "youtube" else track.get("youtube_id")
    if isinstance(video, str) and re.fullmatch(r"[a-zA-Z0-9_-]{11}", video):
        return f"https://i.ytimg.com/vi/{video}/hqdefault.jpg"
    return None


class Covers:
    def __init__(self) -> None:
        self.library: OrderedDict[str, str] = OrderedDict()
        self.playback: OrderedDict[str, str] = OrderedDict()

    def add(self, session: str, url: str | None, *, playback: bool = False) -> dict:
        if not url:
            return {}
        identity = mark(session, "artwork", url)
        handles = self.playback if playback else self.library
        handles[identity] = url
        handles.move_to_end(identity)
        if len(handles) > MAX_CHOICES:
            handles.popitem(last=False)
        return {"artwork": identity}

    def url(self, identity: str) -> str:
        url = self.playback.get(identity) or self.library.get(identity)
        if not url:
            raise HTTPException(409)
        return url


def song(identity: str, track: dict, covers: Covers, body: MusicPage | SearchPage | PlaylistPage) -> dict:
    duration = track.get("duration")
    known = isinstance(duration, (int, float)) and math.isfinite(duration) and duration >= 0
    return {
        "id": identity,
        "title": label(track.get("title"), 180) or "Untitled song",
        "artist": label(track.get("artist"), 120),
        "seconds": int(duration) if known else None,
        **(covers.add(body.session, track_cover(track), playback=body.view == "queue") if body.artwork else {}),
    }


def playback_id(player: MusicPlayer, session: str) -> str | None:
    if not player.current:
        return None
    return mark(session, "player", player.current["id"], player.occurrence)


def duration_ms(player: MusicPlayer) -> int | None:
    duration = player.current["track"].get("duration") if player.current else None
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 0 < duration <= MAX_DURATION_SECONDS:
        return None
    return max(1, round(duration * 1000))


def player_page(player: MusicPlayer, body: PlayerPage, permissions: dict, covers: Covers) -> dict:
    if not player.current:
        return {"track": None, "positionMs": 0, "durationMs": None, "canSeek": False}
    duration = duration_ms(player)
    position = round(player.elapsed() * 1000)
    return {
        "track": playback_id(player, body.session),
        "positionMs": min(position, duration) if duration else position,
        "durationMs": duration,
        "canSeek": permissions["control_music"] and duration is not None,
        **(covers.add(body.session, track_cover(player.current["track"]), playback=True) if body.artwork else {}),
    }


async def seek(player: MusicPlayer, body: SeekTap, check: Callable[[], Awaitable[None]]) -> None:
    async def verify() -> None:
        await check()
        duration = duration_ms(player)
        if playback_id(player, body.session) != body.track or duration is None or body.position_ms >= duration:
            raise HTTPException(409)

    await player.command("seek", body.position_ms / 1000, guard=verify)


def queue_version(player: MusicPlayer, session: str) -> str:
    start = len(player.queue) if player.index is None else player.index + 1
    return mark(
        session,
        "queue",
        player.events.deck_queue,
        [entry["id"] for entry in player.queue[:start]],
        [
            (
                entry["id"],
                entry["origin"],
                player.recording_identity(entry["track"]),
                entry["track"].get("title"),
                entry["track"].get("artist"),
                entry["track"].get("duration"),
            )
            for entry in player.queue[start:]
        ],
    )


def volume_percent(voice: GuildVoice, permissions: dict) -> int | None:
    if not permissions["master_volume"]:
        return None
    value = getattr(voice, "master_volume", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        return None
    return int(value * 100 + 0.5)


def queue_page(player: MusicPlayer, body: MusicPage, permissions: dict, covers: Covers) -> dict:
    start = len(player.queue) if player.index is None else player.index + 1
    offset = start + body.offset
    entries = player.queue[offset : offset + PAGE]
    if any(not re.fullmatch(CLIP, entry["id"]) for entry in entries):
        raise HTTPException(409)
    result = {
        "items": [song(entry["id"], entry["track"], covers, body) for entry in entries],
        "total": len(player.queue) - start,
        "version": queue_version(player, body.session),
        "canClear": permissions["control_music"] and len(player.queue) > start,
    }
    volume = volume_percent(player.voice_state, permissions)
    if volume is not None:
        result["volume"] = volume
    return result


async def edit_queue(
    player: MusicPlayer, body: MoveTap | RemoveTap | ClearTap, check: Callable[[], Awaitable[None]]
) -> None:
    async def verify() -> None:
        await check()
        if body.version != queue_version(player, body.session):
            raise HTTPException(409)

    if (
        player.index is None
        or player.index + 1 >= len(player.queue)
        or body.version != queue_version(player, body.session)
    ):
        raise HTTPException(409)
    if isinstance(body, ClearTap):
        await player.clear(guard=verify)
        return
    start = player.index + 1
    entries = player.queue
    ids = [entry["id"] for entry in entries]
    if body.item not in ids[start:]:
        raise HTTPException(409)
    if isinstance(body, MoveTap):
        source, target = ids.index(body.item, start), start + body.to
        if target >= len(entries) or entries[source]["origin"] != entries[target]["origin"]:
            raise HTTPException(409)
        ids.insert(target, ids.pop(source))
        await player.reorder(ids, guard=verify)
    else:
        await player.remove(body.item, guard=verify)


class DeckMusic:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.choices: OrderedDict[str, Saved | dict] = OrderedDict()
        self.covers = Covers()
        self.images: DeckArtwork | None = None
        self.session = ""

    def activate(self, session: str) -> None:
        if self.session != session:
            self.session = session
            self.choices.clear()
            self.covers = Covers()

    def remember(self, identity: str, choice: Saved | dict) -> str:
        self.choices[identity] = choice
        self.choices.move_to_end(identity)
        if len(self.choices) > MAX_CHOICES:
            self.choices.popitem(last=False)
        return identity

    def choice(self, session: str, identity: str) -> Saved | dict:
        if session != self.session or identity not in self.choices:
            raise HTTPException(409)
        self.choices.move_to_end(identity)
        return self.choices[identity]

    def collections(self, user: dict, body: MusicPage) -> tuple[list[dict], int]:
        store = self.app.state.music_store
        with self.app.state.db.lock:
            rows = [] if body.offset else [store.liked(user)]
            page = store.playlists(user["id"], max(0, body.offset - 1), PAGE - len(rows), preview_tracks=body.artwork)
            return rows + page["playlists"], page["total"] + 1

    def collection(self, saved: Saved, user: dict) -> dict:
        store = self.app.state.music_store
        try:
            row = store.liked(user) if saved.playlist_id == "liked" else store.playlist(saved.playlist_id)
        except HTTPException as error:
            if error.status_code != status.HTTP_404_NOT_FOUND:
                raise
            raise HTTPException(409) from None
        if saved.updated_at != row["updated_at"]:
            raise HTTPException(409)
        return row

    def playlist_item(self, row: dict, *, artwork: bool) -> dict:
        saved = Saved(row["id"], row["updated_at"])
        identity = mark(self.session, "playlist", saved.playlist_id, saved.updated_at)
        cover = None
        if artwork:
            cover = next((url for track in row["tracks"][:4] if (url := track_cover(track))), None)
        return {
            "id": self.remember(identity, saved),
            "title": label(row["name"], 180) or "Untitled playlist",
            "artist": label(row["creator_name"], 120),
            "seconds": None,
            **self.covers.add(self.session, cover),
        }

    async def artwork(self, body: ArtworkPage, check: Callable[[], Awaitable[None]]) -> dict:
        url = self.covers.url(body.item)
        if self.images is None:
            self.images = DeckArtwork(getattr(self.app.state.bot.settings, "ffmpeg_path", "ffmpeg"))
        image = await self.images.image(url)
        await check()
        if self.covers.url(body.item) != url:
            raise HTTPException(409)
        return {"image": image}

    async def page(
        self,
        body: MusicPage | PlaylistPage | SearchPage | ArtworkPage,
        user: dict,
        check: Callable[[], Awaitable[None]],
    ) -> dict:
        state = self.app.state
        if isinstance(body, ArtworkPage):
            return await self.artwork(body, check)
        if body.view == "queue":
            return queue_page(state.music, body, user["permissions"], self.covers)
        if isinstance(body, SearchPage):
            try:
                tracks = await state.music_sources.search(body.query.strip())
            except ValueError:
                raise HTTPException(400, "Music search failed.") from None
            await check()
            version = mark(body.session, "search", body.query.strip(), tracks)
            items = [
                song(self.remember(mark(version, i), tracks[i]), tracks[i], self.covers, body)
                for i in range(body.offset, min(body.offset + PAGE, len(tracks)))
            ]
            return {"items": items, "total": len(tracks), "version": version}
        revision = state.events.deck_music
        if isinstance(body, PlaylistPage):
            choice = self.choice(body.session, body.item)
            if not isinstance(choice, Saved) or choice.index is not None:
                raise HTTPException(409)
            row = await state.db.run(self.collection, choice, user)
            await check()
            if revision != state.events.deck_music:
                raise HTTPException(409)
            items = []
            for index, track in enumerate(row["tracks"][body.offset : body.offset + PAGE], body.offset):
                saved = Saved(choice.playlist_id, choice.updated_at, index)
                items.append(song(self.remember(mark(body.item, index), saved), track, self.covers, body))
            return {"items": items, "total": len(row["tracks"]), "version": mark("tracks", body.item)}
        rows, total = await state.db.run(self.collections, user, body)
        await check()
        if revision != state.events.deck_music:
            raise HTTPException(409)
        return {
            "items": [self.playlist_item(row, artwork=body.artwork) for row in rows],
            "total": total,
            "version": mark(body.session, "playlists", revision, total),
        }

    async def play(self, body: PlayTap, user: dict, request: Request, check: Callable[[], Awaitable[None]]) -> None:
        state = self.app.state
        choice = self.choice(body.session, body.item)
        origin = playlist = None
        if isinstance(choice, Saved):
            row = await state.db.run(self.collection, choice, user)
            origin = {"playlist_id": choice.playlist_id, "owner_id": user["id"]}
            if choice.index is None:
                playlist_id = "liked:" + user["id"] if choice.playlist_id == "liked" else choice.playlist_id
                playlist = {"id": playlist_id, "name": row["name"]}
                tracks = row["tracks"]
            else:
                tracks = row["tracks"][choice.index : choice.index + 1]
        else:
            tracks = [choice]
        tracks = tracks_for_player(MusicTracksInput(tracks=tracks), request)

        async def verify() -> None:
            revision = state.events.deck_music
            if isinstance(choice, Saved):
                await state.db.run(self.collection, choice, user)
            await check()
            if isinstance(choice, Saved) and revision != state.events.deck_music:
                raise HTTPException(409)
            if self.choice(body.session, body.item) != choice:
                raise HTTPException(409)

        if body.action == "enqueue":
            await state.music.enqueue(tracks, user, guard=verify, saved_origin=origin)
        elif playlist:
            await state.music.play_playlist(tracks, user, playlist, guard=verify)
        else:
            await state.music.play_now(tracks[0], user, guard=verify, saved_origin=origin)

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import time
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.music_access import music_voice_access
from app.pandadeck_models import (
    CLIP,
    PAGE,
    Action,
    ClearTap,
    ControlTap,
    Library,
    ModeTap,
    MoveTap,
    MusicRead,
    PlayerPage,
    PlayTap,
    Poll,
    RemoveTap,
    SeekTap,
    SessionRequest,
    SoundTap,
    Tap,
    VolumeTap,
    label,
    mark,
)
from app.pandadeck_music import DeckMusic, edit_queue, playback_id, player_page, seek, volume_percent
from app.permissions import can_use_voice_channel, check_permission, effective_permissions

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import FastAPI, Response

PENDING = 16
MAX_TAPS = 512


class DeckRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422) from None

        return handle


def sounds_page(data: list[dict], body: Library) -> dict:
    term = body.query.strip().casefold()
    rows = (c for c in data if term in c["name"].casefold() and re.fullmatch(CLIP, c["id"]))
    if body.filter == "pinned":
        ranked = [c for c in rows if c["pinned"]]
    elif body.filter in {"frequent", "top"}:
        key = "user_play_count" if body.filter == "frequent" else "play_count"
        ranked = sorted((c for c in rows if c[key]), key=lambda c: c[key], reverse=True)[:20]
    else:
        ranked = sorted(rows, key=lambda c: (c["pinned"], c["user_play_count"]), reverse=True)
    return {
        "sounds": [
            {"id": c["id"], "name": label(c["name"], 160), "emoji": label(c["emoji"], 64), "pinned": c["pinned"]}
            for c in ranked[body.offset : body.offset + PAGE]
        ],
        "more": len(ranked) > body.offset + PAGE,
    }


class PandaDeck:
    def __init__(self, app: FastAPI, owner: str, play: Callable, stop: Callable) -> None:
        self.app = app
        self.owner = owner
        self.play = play
        self.stop = stop
        self.catalogue = DeckMusic(app)
        self.taps: dict[str, float] = {}
        self.readers = 0

    async def user(self) -> dict:
        state = self.app.state
        row = await state.db.run(
            state.db.one, "SELECT id, display_name, permission_overrides FROM users WHERE id=?", (self.owner,)
        )
        if not row:
            self.catalogue.activate("")
            raise HTTPException(403)
        row["permissions"] = effective_permissions(
            json.loads(row["permission_overrides"]), admin=self.owner in state.bot.settings.app_admin_ids
        )
        return row

    def presence(self) -> tuple:
        bot = self.app.state.bot
        guild_id = bot.settings.discord_guild_id
        guild = bot.client.get_guild(guild_id)
        if bot.closing or not bot.client.is_ready() or not guild:
            return None, False, "", None
        member = guild.get_member(int(self.owner))
        voice = member.voice if member and not member.bot else None
        channel = voice.channel if voice else None
        if not channel or str(channel.id) not in {str(c["id"]) for c in bot.channels(guild_id, member)}:
            return None, False, "", None
        target = bot.state.voice
        connected = bool(target and target.is_connected() and target.channel.id == channel.id)
        bot_session = target.session_id if connected else ""
        flags = {
            "muted": voice.self_mute,
            "deafened": voice.self_deaf,
            "serverMuted": voice.mute,
            "serverDeafened": voice.deaf,
        }
        return channel, connected, mark(channel.id, voice.session_id, bot_session), flags

    def view(self, user: dict) -> dict:
        state = self.app.state
        channel, connected, voice, flags = self.presence()
        mode = state.bot.state.audio_mode
        perms = user["permissions"]
        allowed = connected and can_use_voice_channel(self.owner, perms, state.bot.state.voice.channel)
        if (
            getattr(state.bot.state, "switching_mode", False)
            or (mode == "soundboard" and not channel)
            or (mode == "music" and not perms["view_music"])
        ):
            result = {"mode": "hidden"}
        else:
            result = {
                "mode": mode,
                "session": mark(state.events.epoch, self.owner, voice, mode, connected, state.events.deck_mode),
                "channel": label(channel.name, 100) if channel else "",
                "connected": connected,
                "canSwitch": allowed and perms["view_music"] and perms["switch_audio_mode"],
            }
            if flags:
                result["voice"] = flags
            if mode == "music":
                self.music_view(result, perms, connected=allowed)
            else:
                mixer = state.bot.state.mixer
                result.update(
                    canPlay=connected and perms["play_sounds"],
                    canStop=connected and perms["stop_sounds"],
                    playing=len(mixer.snapshot()) if mixer and connected else 0,
                    library=mark(state.events.epoch, state.events.deck_library),
                )
        active = result["mode"] == "music" and allowed
        self.catalogue.activate(result["session"] if active else "")
        result["revision"] = (
            mark(
                result,
                state.events.deck_music,
                state.events.deck_queue,
                volume_percent(state.bot.state, perms),
                playback_id(state.music, result["session"]),
                state.music.generation,
            )
            if active
            else mark(result)
        )
        return result

    def music_view(self, result: dict, perms: dict, *, connected: bool) -> None:
        player = self.app.state.music
        track = player.current["track"] if connected and player.current else {}
        queued = len(player.queue) - player.index - 1 if player.index is not None else 0
        result.update(
            state=player.state if connected else "idle",
            canControl=connected and perms["control_music"],
            canEdit=connected and perms["control_music"],
            title=label(track.get("title"), 180),
            artist=label(track.get("artist"), 120),
            queued=max(0, queued) if connected else 0,
        )

    async def status(self, body: Poll) -> dict:
        if self.readers >= PENDING:
            raise HTTPException(429)
        self.readers += 1
        try:
            view = self.view(await self.user())
            if body.after == view["revision"]:
                changed = self.app.state.events.deck_changed
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), 2.5)
                view = self.view(await self.user())
        finally:
            self.readers -= 1
        return view

    async def sounds(self, body: Library) -> dict:
        user = await self.user()
        self.verify(user, body.session, "soundboard")
        state = self.app.state

        def load() -> dict:
            return sounds_page(state.db.clips(self.owner, str(state.bot.settings.discord_guild_id)), body)

        result = await state.db.run(load)
        self.verify(user, body.session, "soundboard")
        return result

    def verify(self, user: dict, session: str, mode: str) -> dict:
        view = self.view(user)
        if view["mode"] != mode or view.get("session") != session:
            raise HTTPException(409)
        return view

    def reserve(self, body: Tap) -> None:
        now = time.monotonic()
        self.taps = {key: expiry for key, expiry in self.taps.items() if expiry > now}
        if body.request_id in self.taps:
            raise HTTPException(409)
        if len(self.taps) >= MAX_TAPS:
            raise HTTPException(429)
        self.taps[body.request_id] = float("inf")

    async def music_access(self, body: SessionRequest, request: Request, *, control: bool) -> tuple[dict, dict]:
        user, view = await self.guard(body, request, "music")
        check_permission(user, "view_music")
        music_voice_access(self.app, user, control_required=control)
        return user, view

    async def music(self, body: MusicRead, request: Request) -> dict:
        async def check() -> None:
            await self.music_access(body, request, control=False)

        user, view = await self.music_access(body, request, control=False)
        if isinstance(body, PlayerPage):
            page = player_page(self.app.state.music, body, user["permissions"], self.catalogue.covers)
            page["revision"] = view["revision"]
            return page
        return await self.catalogue.page(body, user, check)

    async def switch(self, body: ModeTap, request: Request) -> None:
        voice = self.app.state.bot.state
        mode = voice.audio_mode

        async def check() -> None:
            user, _ = await self.guard(body, request, mode)
            check_permission(user, "view_music")
            check_permission(user, "switch_audio_mode")
            music_voice_access(self.app, user, mode_required=False, control_required=False)

        await check()
        await voice.select_mode(body.mode, self.owner, guard=check)

    async def set_volume(self, body: VolumeTap, request: Request) -> None:
        voice = self.app.state.bot.state

        async def check() -> None:
            user, _ = await self.music_access(body, request, control=False)
            check_permission(user, "master_volume")
            if volume_percent(voice, user["permissions"]) is None:
                raise HTTPException(409)

        await check()
        await voice.volume(body.volume / 100, guard=check)

    async def music_action(
        self, body: ControlTap | MoveTap | RemoveTap | PlayTap | ClearTap | SeekTap, request: Request
    ) -> None:
        async def check() -> None:
            await self.music_access(body, request, control=True)

        user, _ = await self.music_access(body, request, control=True)
        player = self.app.state.music
        if isinstance(body, PlayTap):
            await self.catalogue.play(body, user, request, check)
        elif isinstance(body, SeekTap):
            await seek(player, body, check)
        elif isinstance(body, (MoveTap, RemoveTap, ClearTap)):
            await edit_queue(player, body, check)
        else:
            await player.command(body.action, guard=check)

    async def action(self, body: Action, request: Request) -> dict:
        self.reserve(body)
        state = self.app.state
        try:
            if isinstance(body, ModeTap):
                await self.switch(body, request)
            elif isinstance(body, VolumeTap):
                await self.set_volume(body, request)
            elif body.action == "stop":
                user, _ = await self.guard(body, request, "soundboard")
                check_permission(user, "stop_sounds")
                await self.stop(self.app, state.bot.state, user["id"])
            elif isinstance(body, SoundTap):
                clip = await state.db.run(state.db.one, "SELECT * FROM clips WHERE id=?", (body.clip,))
                user, _ = await self.guard(body, request, "soundboard")
                check_permission(user, "play_sounds")
                if not clip:
                    raise HTTPException(409)
                await self.play(self.app, state.bot.state, user["id"], clip)
            else:
                await self.music_action(body, request)
        except ValueError:
            raise HTTPException(409) from None
        finally:
            self.taps[body.request_id] = time.monotonic() + 120
        return {"ok": True}

    async def guard(self, body: SessionRequest, request: Request, mode: str) -> tuple[dict, dict]:
        user = await self.user()
        if await request.is_disconnected():
            raise HTTPException(409)
        view = self.verify(user, body.session, mode)
        if not view["connected"]:
            raise HTTPException(409)
        return user, view


def register_pandadeck(app: FastAPI, play: Callable, stop: Callable) -> None:
    key = os.environ.get("PANDADECK_KEY", "")
    owner = os.environ.get("PANDADECK_USER_ID", "")
    if not re.fullmatch(r"[a-f0-9]{64}", key) or not re.fullmatch(r"\d{1,20}", owner):
        return

    def authenticate(request: Request) -> None:
        if request.headers.get("origin") or not secrets.compare_digest(
            request.headers.get("x-pandadeck-key", "").encode(), key.encode()
        ):
            raise HTTPException(403)

    bridge = PandaDeck(app, owner, play, stop)
    router = APIRouter(prefix="/api/pandadeck", route_class=DeckRoute, dependencies=[Depends(authenticate)])
    for route in ("status", "sounds", "music", "action"):
        router.add_api_route(f"/{route}", getattr(bridge, route), methods=["POST"])
    app.include_router(router)

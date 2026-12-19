from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import time
from typing import TYPE_CHECKING, Literal

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.music_access import music_voice_access
from app.permissions import check_permission, effective_permissions

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI

PAGE = 12
PENDING = 16
MAX_TAPS = 512
REVISION_PATTERN = r"^[a-f0-9]{32}$"
CLIP = r"^[a-zA-Z0-9_-]{1,64}$"


class Poll(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    after: str | None = Field(default=None, pattern=REVISION_PATTERN)


class Library(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session: str = Field(pattern=REVISION_PATTERN)
    query: str = Field(max_length=80)
    offset: int = Field(ge=0, le=120000, multiple_of=PAGE)
    filter: Literal["all", "pinned", "frequent", "top"]


class Tap(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session: str = Field(pattern=REVISION_PATTERN)
    request_id: str = Field(alias="requestId", pattern=REVISION_PATTERN)
    action: Literal["sound", "stop", "play", "pause", "next", "previous"]
    clip: str | None = Field(default=None, pattern=CLIP)


def label(value: object, size: int) -> str:
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", str(value or ""))[:size]


def mark(*fields: object) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:32]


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
        self.taps: dict[str, float] = {}
        self.readers = 0

    async def user(self) -> dict:
        state = self.app.state
        row = await state.db.run(state.db.one, "SELECT id, permission_overrides FROM users WHERE id=?", (self.owner,))
        if not row:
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
        if (mode == "soundboard" and not channel) or (mode == "music" and not perms["view_music"]):
            result = {"mode": "hidden"}
        else:
            result = {
                "mode": mode,
                "session": mark(state.events.epoch, self.owner, voice, mode, connected),
                "channel": label(channel.name, 100) if channel else "",
                "connected": connected,
            }
            if flags:
                result["voice"] = flags
            if mode == "music":
                self.music_view(result, perms, connected=connected)
            else:
                mixer = state.bot.state.mixer
                result.update(
                    canPlay=connected and perms["play_sounds"],
                    canStop=connected and perms["stop_sounds"],
                    playing=len(mixer.snapshot()) if mixer and connected else 0,
                    library=mark(state.events.epoch, state.events.deck_library),
                )
        result["revision"] = mark(result)
        return result

    def music_view(self, result: dict, perms: dict, *, connected: bool) -> None:
        player = self.app.state.music
        track = player.current["track"] if connected and player.current else {}
        queued = len(player.queue) - (player.index + 1 if player.index is not None else 0)
        result.update(
            state=player.state if connected else "idle",
            canControl=connected and perms["control_music"],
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
        if (body.action == "sound") != bool(body.clip):
            raise HTTPException(400)
        now = time.monotonic()
        self.taps = {key: expiry for key, expiry in self.taps.items() if expiry > now}
        if body.request_id in self.taps:
            raise HTTPException(409)
        if len(self.taps) >= MAX_TAPS:
            raise HTTPException(429)
        self.taps[body.request_id] = now + 120

    async def action(self, body: Tap, request: Request) -> dict:
        self.reserve(body)
        state = self.app.state
        if body.action in {"sound", "stop"}:
            clip = (
                await state.db.run(state.db.one, "SELECT * FROM clips WHERE id=?", (body.clip,)) if body.clip else None
            )
            user = await self.guard(body, request, "soundboard")
            if body.action == "stop":
                check_permission(user, "stop_sounds")
                await self.stop(self.app, state.bot.state, user["id"])
            else:
                check_permission(user, "play_sounds")
                if not clip:
                    raise HTTPException(409)
                await self.play(self.app, state.bot.state, user["id"], clip)
        else:

            async def check() -> None:
                user = await self.guard(body, request, "music")
                check_permission(user, "view_music")
                music_voice_access(self.app, user)

            await check()
            await state.music.command(body.action, guard=check)
        return {"ok": True}

    async def guard(self, body: Tap, request: Request, mode: str) -> dict:
        user = await self.user()
        if await request.is_disconnected() or not self.verify(user, body.session, mode)["connected"]:
            raise HTTPException(409)
        return user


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
    for route in ("status", "sounds", "action"):
        app.add_api_route(
            f"/api/pandadeck/{route}", getattr(bridge, route), methods=["POST"], dependencies=[Depends(authenticate)]
        )

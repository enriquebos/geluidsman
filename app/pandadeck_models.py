from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PAGE = 12
CLIP = r"^[a-zA-Z0-9_-]{1,64}$"
Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Item = Annotated[str, Field(pattern=CLIP)]


def label(value: object, size: int) -> str:
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]", " ", str(value or ""))
    text = re.sub(r"(?i)(?:[a-z][a-z0-9+.-]*://|(?<!\w)//|www\.|\b(?:[\w-]+\.)+[a-z]{2,}/)\S+", "", text)
    text = re.sub(
        r"(?i)\b(?:bearer\s+\S+|(?:access_token|refresh_token|client_secret|api_key)\s*[:=]\s*\S+|[a-f0-9]{64}\b)",
        "",
        text,
    )
    return text.strip().encode("utf-16-le", "ignore")[: 2 * size].decode("utf-16-le", "ignore")


def mark(*fields: object) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:32]


class Poll(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    after: Revision | None = None


class SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    session: Revision


class Page(SessionRequest):
    offset: int = Field(ge=0, le=120000)
    artwork: bool = False

    @field_validator("artwork")
    @classmethod
    def opt_in(cls, value: object) -> Literal[True]:
        if value is not True:
            message = "Omit artwork or enable it."
            raise ValueError(message)
        return True


class Library(SessionRequest):
    offset: int = Field(ge=0, le=120000, multiple_of=PAGE)
    query: str = Field(max_length=80)
    filter: Literal["all", "pinned", "frequent", "top"]


class MusicPage(Page):
    view: Literal["playlists", "queue"]


class PlaylistPage(Page):
    view: Literal["playlist"]
    item: Item


class SearchPage(Page):
    view: Literal["search"]
    query: str = Field(min_length=1, max_length=80, pattern=r"\S")


class PlayerPage(Page):
    view: Literal["player"]
    offset: int = Field(ge=0, le=0)


class ArtworkPage(SessionRequest):
    view: Literal["artwork"]
    offset: int = Field(ge=0, le=0)
    item: Item


MusicRead = Annotated[MusicPage | PlaylistPage | SearchPage | PlayerPage | ArtworkPage, Field(discriminator="view")]


class Tap(SessionRequest):
    request_id: Revision = Field(alias="requestId")


class SoundTap(Tap):
    action: Literal["sound"]
    clip: Item


class ControlTap(Tap):
    action: Literal["stop", "play", "pause", "next", "previous"]
    clip: None = None


class ModeTap(Tap):
    action: Literal["mode"]
    mode: Literal["music", "soundboard"]


class VolumeTap(Tap):
    action: Literal["volume"]
    volume: int = Field(ge=0, le=100)


class SeekTap(Tap):
    action: Literal["seek"]
    track: Item
    position_ms: int = Field(alias="positionMs", ge=0, lt=86_400_000)


class ClearTap(Tap):
    action: Literal["clear"]
    version: Item


class PlayTap(Tap):
    action: Literal["enqueue", "play-now"]
    item: Item


class RemoveTap(Tap):
    action: Literal["remove"]
    item: Item
    version: Item


class MoveTap(Tap):
    action: Literal["move"]
    item: Item
    version: Item
    to: int = Field(ge=0, le=120000)


Action = Annotated[
    SoundTap | ControlTap | ModeTap | VolumeTap | SeekTap | PlayTap | RemoveTap | MoveTap | ClearTap,
    Field(discriminator="action"),
]

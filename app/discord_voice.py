from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord.ext.voice_recv import VoiceRecvClient as DiscordVoiceRecvClient
from discord.ext.voice_recv import gateway
from discord.voice_state import VoiceConnectionState

from app.music_transport import MusicAudioPlayer

if TYPE_CHECKING:
    from collections.abc import Callable

    from discord.gateway import DiscordVoiceWebSocket


async def voice_gateway_hook(websocket: DiscordVoiceWebSocket, message: dict) -> None:
    if message["op"] == gateway.VIDEO:
        data = message["d"]
        streams = [
            stream
            for stream in data.get("streams") or ()
            if isinstance(stream, dict)
            and isinstance(resolution := stream.get("max_resolution"), dict)
            and {"width", "height", "type"} <= resolution.keys()
        ]
        message = {**message, "d": {**data, "streams": streams}}
    await gateway.hook(websocket, message)


class VoiceRecvClient(DiscordVoiceRecvClient):
    def create_connection_state(self) -> VoiceConnectionState:
        return VoiceConnectionState(self, hook=voice_gateway_hook)

    def play_music(
        self,
        source: discord.AudioSource,
        *,
        bitrate: int = 384,
        after: Callable[[Exception | None], None] | None = None,
    ) -> None:
        if not self.is_connected():
            message = "Not connected to voice."
            raise discord.ClientException(message)
        if self.is_playing():
            message = "Already playing audio."
            raise discord.ClientException(message)
        if not isinstance(source, discord.AudioSource):
            message = "Music requires a Discord audio source."
            raise TypeError(message)
        if not source.is_opus():
            self.encoder = discord.opus.Encoder(bitrate=bitrate, signal_type="music")
        self._player = MusicAudioPlayer(source, self, after=after)
        self._player.start()

    def _remove_ssrc(self, *, user_id: int) -> None:
        ssrc = self._id_to_ssrc.pop(user_id, None)
        if ssrc is None:
            return
        reader = self._reader
        if reader:
            reader.speaking_timer.drop_ssrc(ssrc)
        self._ssrc_to_id.pop(ssrc, None)

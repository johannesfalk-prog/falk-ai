"""Server-owned WebSocket transport for FALK Live Voice."""

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from urllib.parse import urlencode

from websockets.asyncio.client import connect

from realtime_session import (
    VoiceSessionError,
    build_session_config,
)
from realtime_audio import LIVE_VOICE_MODEL


class RealtimeGateway:
    """Bounded server-owned Realtime connection."""

    BASE_URL = "wss://api.openai.com/v1/realtime"
    MAX_EVENT_BYTES = 2 * 1024 * 1024
    MAX_AUDIO_BYTES = 48000
    HANDSHAKE_TIMEOUT = 15
    SEND_TIMEOUT = 5

    def __init__(self, api_key, connector=None):
        if not isinstance(api_key, str) or not api_key.strip():
            raise VoiceSessionError("Missing API configuration.")

        self._api_key = api_key.strip()
        self._connector = connector or connect

    @staticmethod
    def _decode_event(raw):
        if not isinstance(raw, str):
            raise VoiceSessionError("Invalid provider event.")

        if not 0 < len(raw.encode("utf-8")) <= RealtimeGateway.MAX_EVENT_BYTES:
            raise VoiceSessionError("Invalid event size.")

        try:
            event = json.loads(raw)
        except (ValueError, TypeError):
            raise VoiceSessionError("Invalid provider JSON.") from None

        if not isinstance(event, dict):
            raise VoiceSessionError("Invalid provider event.")

        if not isinstance(event.get("type"), str):
            raise VoiceSessionError("Missing event type.")

        if event["type"] == "error":
            raise VoiceSessionError("Provider protocol error.")

        return event

    @staticmethod
    def _verify_config(event):
        try:
            session = event["session"]
            audio = session["audio"]["input"]
            vad = audio["turn_detection"]
            transcription = audio["transcription"]

            valid = (
                session["type"] == "realtime"
                and vad["type"] == "server_vad"
                and vad["create_response"] is False
                and vad["interrupt_response"] is False
                and transcription["model"] == "whisper-1"
                and transcription["language"] == "sv"
                and session.get("tools") == []
            )
        except (KeyError, TypeError, AttributeError):
            valid = False

        if not valid:
            raise VoiceSessionError("Unsafe session configuration.")

    async def _send(self, socket, event):
        payload = json.dumps(event, ensure_ascii=False)

        if len(payload.encode("utf-8")) > self.MAX_EVENT_BYTES:
            raise VoiceSessionError("Outgoing event too large.")

        await asyncio.wait_for(
            socket.send(payload),
            timeout=self.SEND_TIMEOUT,
        )

    async def _initialize(self, socket, instructions, voice):
        created = self._decode_event(await socket.recv())

        if created["type"] != "session.created":
            raise VoiceSessionError("Unexpected session initialization.")

        config = build_session_config(instructions, voice)
        config.pop("model", None)
        config["tools"] = []
        config["tool_choice"] = "none"

        config["audio"]["input"]["format"] = {
            "type": "audio/pcm",
            "rate": 24000,
        }

        config["audio"]["output"]["format"] = {
            "type": "audio/pcm",
            "rate": 24000,
        }

        await self._send(socket, {
            "type": "session.update",
            "session": config,
        })

        updated = self._decode_event(await socket.recv())

        if updated["type"] != "session.updated":
            raise VoiceSessionError("Session configuration unconfirmed.")

        self._verify_config(updated)

    @asynccontextmanager
    async def open_session(self, instructions, voice=None):
        url = self.BASE_URL + "?" + urlencode({
            "model": LIVE_VOICE_MODEL,
        })

        try:
            async with self._connector(
                url,
                additional_headers={
                    "Authorization": "Bearer " + self._api_key,
                },
                open_timeout=10,
                close_timeout=3,
                ping_interval=20,
                ping_timeout=20,
                max_size=self.MAX_EVENT_BYTES,
                max_queue=16,
                proxy=None,
            ) as socket:
                await asyncio.wait_for(
                    self._initialize(socket, instructions, voice),
                    timeout=self.HANDSHAKE_TIMEOUT,
                )

                yield socket

        except VoiceSessionError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception:
            raise VoiceSessionError(
                "Realtime connection failed."
            ) from None

    async def append_audio(self, socket, audio):
        if not isinstance(audio, bytes):
            raise VoiceSessionError("Invalid audio payload.")

        if not 0 < len(audio) <= self.MAX_AUDIO_BYTES:
            raise VoiceSessionError("Invalid audio size.")

        if len(audio) % 2:
            raise VoiceSessionError("Invalid PCM alignment.")

        await self._send(socket, {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(audio).decode("ascii"),
        })

    async def receive_event(self, socket):
        return self._decode_event(await socket.recv())

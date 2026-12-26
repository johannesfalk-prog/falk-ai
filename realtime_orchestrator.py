"""Server-side safety orchestration for FALK Live Voice."""

import asyncio

from realtime_session import VoiceSessionError
from realtime_ws_router import RealtimeWebSocketRouter
from safety_guardrails import evaluate_safety_and_crisis


class RealtimeOrchestrator:
    """Coordinate reviewed turns without permanent transcript storage."""

    MAX_BUFFERED_AUDIO = 48000 * 90
    MAX_OUTPUT_TOKENS = 800
    SAFETY_TIMEOUT = 10

    def __init__(self, gateway, safety_evaluator=None):
        self.gateway = gateway
        self.router = RealtimeWebSocketRouter()
        self.safety_evaluator = (
            safety_evaluator or evaluate_safety_and_crisis
        )
        self.closed = False
        self._audio = bytearray()
        self._playback_response = None
        self._lock = asyncio.Lock()

    def _ensure_open(self):
        if self.closed or self.router.closed:
            raise VoiceSessionError("Session closed.")

    def close(self):
        self.closed = True
        self._audio.clear()
        self._playback_response = None
        self.router.closed = True
        self.router.committed_item = None
        self.router.audio_item_id = None
        self.router.controller._reset()
        self.router.controller.state = "failed"

    async def _review(self, text):
        if not isinstance(text, str) or not text.strip():
            raise VoiceSessionError("Missing review text.")

        result = await asyncio.wait_for(
            asyncio.to_thread(
                self.safety_evaluator,
                text,
                False,
            ),
            timeout=self.SAFETY_TIMEOUT,
        )

        if not isinstance(result, tuple) or len(result) != 3:
            raise VoiceSessionError("Invalid safety result.")

        allowed, override, _ = result

        if type(allowed) is not bool:
            raise VoiceSessionError("Invalid safety decision.")

        if not allowed:
            if not isinstance(override, str) or not override.strip():
                raise VoiceSessionError("Missing safety response.")

        return allowed, override

    async def append_audio(self, socket, audio):
        async with self._lock:
            self._ensure_open()

            try:
                if self.router.controller.state != "idle":
                    raise VoiceSessionError("Microphone not available.")

                if self.router.committed_item is not None:
                    raise VoiceSessionError("Transcript pending.")

                await self.gateway.append_audio(socket, audio)

            except BaseException:
                self.close()
                raise

    async def handle_provider_event(self, socket, event):
        async with self._lock:
            self._ensure_open()

            try:
                actions = self.router.handle(event)
                outgoing = []

                for action in actions:
                    kind = action["action"]

                    if kind == "review_user_turn":
                        allowed, override = await self._review(
                            action["text"]
                        )

                        if not allowed:
                            self.router.controller.reject(
                                action["item_id"]
                            )
                            self.close()

                            return ({
                                "action": "safety_response",
                                "text": override,
                                "close_session": True,
                            },)

                        self.router.controller.approve(
                            action["item_id"]
                        )

                        await self.gateway._send(socket, {
                            "type": "response.create",
                            "response": {
                                "output_modalities": ["audio"],
                                "max_output_tokens": self.MAX_OUTPUT_TOKENS,
                                "tools": [],
                                "tool_choice": "none",
                            },
                        })

                        outgoing.append({
                            "action": "response_requested",
                        })

                    elif kind == "output_audio":
                        audio = action["audio"]

                        if (
                            len(self._audio) + len(audio)
                            > self.MAX_BUFFERED_AUDIO
                        ):
                            raise VoiceSessionError(
                                "Buffered audio limit reached."
                            )

                        self._audio.extend(audio)

                    elif kind == "await_playback_completion":
                        if not self._audio:
                            raise VoiceSessionError(
                                "Missing response audio."
                            )

                        allowed, override = await self._review(
                            self.router.controller.assistant_text
                        )

                        if not allowed:
                            self.close()

                            return ({
                                "action": "output_blocked",
                                "close_session": True,
                            },)

                        self._playback_response = action["response_id"]

                        outgoing.append({
                            "action": "approved_audio",
                            "response_id": self._playback_response,
                            "audio": bytes(self._audio),
                        })

                        self._audio.clear()

                    elif kind == "transcription_failed":
                        outgoing.append({
                            "action": "transcription_failed",
                        })

                    else:
                        raise VoiceSessionError(
                            "Unexpected router action."
                        )

                return tuple(outgoing)

            except BaseException:
                self.close()
                raise

    async def playback_completed(self, response_id):
        async with self._lock:
            self._ensure_open()

            try:
                if (
                    self._playback_response is None
                    or response_id != self._playback_response
                ):
                    raise VoiceSessionError(
                        "Unexpected playback confirmation."
                    )

                actions = self.router.playback_completed(
                    response_id
                )

                self._playback_response = None
                self.router.advance()

                return actions

            except BaseException:
                self.close()
                raise

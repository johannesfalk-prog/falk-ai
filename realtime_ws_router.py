"""WebSocket event routing for server-owned FALK Live Voice."""

import base64
import binascii

from realtime_session import (
    VoiceSessionError,
    VoiceTurnController,
)


class RealtimeWebSocketRouter:
    """Single-consumer router with fail-closed turn handling."""

    MAX_AUDIO_DELTA_BYTES = 192000

    def __init__(self):
        self.controller = VoiceTurnController()
        self.closed = False
        self.committed_item = None
        self.audio_item_id = None
        self.audio_generated = False
        self.audio_received = False
        self.completion_reported = False

    def _fail(self):
        self.closed = True
        self.controller.state = "failed"
        self.controller._reset()
        self.committed_item = None
        self.audio_item_id = None
        raise VoiceSessionError("WebSocket protocol failure.") from None

    def handle(self, event):
        if self.closed:
            raise VoiceSessionError("Router closed.")

        try:
            if not isinstance(event, dict):
                raise ValueError()

            kind = event["type"]

            if not isinstance(kind, str) or not kind:
                raise ValueError()

            return self._dispatch(kind, event)

        except Exception:
            self._fail()

    def _response_event(self, event):
        turn = self.controller

        if (
            turn.state != "responding"
            or event["response_id"] != turn.response_id
        ):
            raise VoiceSessionError("Unexpected response event.")

        for field in ("output_index", "content_index"):
            if type(event.get(field)) is not int or event[field] != 0:
                raise VoiceSessionError("Invalid response index.")

        item = turn._identifier(event["item_id"])

        if self.audio_item_id is None:
            self.audio_item_id = item
        elif self.audio_item_id != item:
            raise VoiceSessionError("Conflicting audio item.")

        return item

    def _dispatch(self, kind, event):
        turn = self.controller

        if kind in ("error", "session.created", "session.updated"):
            raise VoiceSessionError("Unexpected session event.")

        if kind.startswith((
            "response.function_call",
            "response.mcp_call",
            "mcp_list_tools",
        )):
            raise VoiceSessionError("Unauthorized tool call.")

        if kind == "input_audio_buffer.speech_started":
            turn._identifier(event["item_id"])

            if turn.state != "idle" or self.committed_item is not None:
                raise VoiceSessionError("Concurrent speech.")

        elif kind == "input_audio_buffer.committed":
            item = turn._identifier(event["item_id"])

            if item in turn.seen_items:
                return ()

            if turn.state != "idle":
                raise VoiceSessionError("Concurrent turn.")

            if self.committed_item not in (None, item):
                raise VoiceSessionError("Concurrent committed item.")

            self.committed_item = item

        elif kind == "conversation.item.input_audio_transcription.completed":
            item = turn._identifier(event["item_id"])

            if item in turn.seen_items:
                return ()

            if item != self.committed_item:
                raise VoiceSessionError("Uncommitted transcript.")

            if type(event.get("content_index")) is not int:
                raise VoiceSessionError("Invalid content index.")

            if event["content_index"] != 0:
                raise VoiceSessionError("Invalid content index.")

            if turn.accept_transcript(item, event["transcript"]):
                self.committed_item = None

                return ({
                    "action": "review_user_turn",
                    "item_id": item,
                    "text": turn.user_text,
                },)

        elif kind == "conversation.item.input_audio_transcription.failed":
            item = turn._identifier(event["item_id"])

            if item in turn.seen_items:
                return ()

            if item != self.committed_item:
                raise VoiceSessionError("Uncommitted item.")

            if turn.transcription_failed(item):
                self.committed_item = None

                return ({
                    "action": "transcription_failed",
                    "item_id": item,
                },)

        elif kind == "response.created":
            if not turn.response_started(event["response"]["id"]):
                raise VoiceSessionError("Duplicate response.")

        elif kind == "response.output_audio.delta":
            self._response_event(event)

            if self.audio_generated:
                raise VoiceSessionError("Audio already finalized.")

            delta = event["delta"]

            if not isinstance(delta, str):
                raise VoiceSessionError("Invalid audio delta.")

            if not 0 < len(delta) <= self.MAX_AUDIO_DELTA_BYTES * 2:
                raise VoiceSessionError("Invalid audio delta size.")

            try:
                audio = base64.b64decode(delta, validate=True)
            except (ValueError, binascii.Error):
                raise VoiceSessionError("Invalid audio encoding.") from None

            if (
                not 0 < len(audio) <= self.MAX_AUDIO_DELTA_BYTES
                or len(audio) % 2
            ):
                raise VoiceSessionError("Invalid PCM audio.")

            self.audio_received = True

            return ({
                "action": "output_audio",
                "response_id": turn.response_id,
                "audio": audio,
            },)

        elif kind == "response.output_audio.done":
            self._response_event(event)

            if self.audio_generated or not self.audio_received:
                raise VoiceSessionError("Unexpected audio completion.")

            self.audio_generated = True

        elif kind == "response.output_audio_transcript.done":
            item = self._response_event(event)

            turn.response_transcript(
                event["response_id"],
                item,
                event["transcript"],
            )

        elif kind == "response.done":
            response = event["response"]

            if (
                turn.state != "responding"
                or response["id"] != turn.response_id
                or response["status"] != "completed"
                or not self.audio_generated
                or turn.assistant_text is None
                or turn.assistant_item_id != self.audio_item_id
            ):
                raise VoiceSessionError("Incomplete response.")

            if not turn.response_finished(
                response["id"],
                response["status"],
            ):
                raise VoiceSessionError("Unexpected response completion.")

            return ({
                "action": "await_playback_completion",
                "response_id": turn.response_id,
            },)

        return ()

    def playback_completed(self, response_id):
        """Called only by the surrounding session controller."""

        if self.closed:
            raise VoiceSessionError("Router closed.")

        try:
            turn = self.controller

            if (
                turn.state != "responding"
                or response_id != turn.response_id
                or not turn.generated
                or not self.audio_generated
                or self.completion_reported
            ):
                raise VoiceSessionError("Invalid playback confirmation.")

            if not turn.audio_stopped(response_id):
                raise VoiceSessionError("Playback not accepted.")

            if turn.state != "completed":
                raise VoiceSessionError("Turn incomplete.")

            self.completion_reported = True

            return ({
                "action": "process_ephemeral_turn",
                "turn": turn.completed_turn(),
            },)

        except Exception:
            self._fail()

    def advance(self):
        if self.closed:
            raise VoiceSessionError("Router closed.")

        try:
            if (
                self.controller.state == "completed"
                and not self.completion_reported
            ):
                raise VoiceSessionError("Completion not reported.")

            self.controller.advance()

            self.committed_item = None
            self.audio_item_id = None
            self.audio_generated = False
            self.audio_received = False
            self.completion_reported = False

        except Exception:
            self._fail()

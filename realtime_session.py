"""Server-side lifecycle primitives for FALK Live Voice."""

import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from realtime_audio import LIVE_VOICE_MODEL, normalize_voice


MAX_ACTIVE_SESSIONS = 4
MAX_SESSION_SECONDS = 3600

MESSAGE_NAMESPACE = uuid.UUID(
    "17b68418-b6d0-4e51-94e1-9abf018f426e"
)


class VoiceSessionError(RuntimeError):
    pass


def canonical_uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise VoiceSessionError("Invalid identifier.") from None


def build_session_config(instructions, voice=None):
    if not isinstance(instructions, str) or not instructions.strip():
        raise VoiceSessionError("Missing session instructions.")

    return {
        "type": "realtime",
        "model": LIVE_VOICE_MODEL,
        "instructions": instructions,
        "output_modalities": ["audio"],
        "audio": {
            "input": {
                "transcription": {
                    "model": "whisper-1",
                    "language": "sv",
                },
                "turn_detection": {
                    "type": "server_vad",
                    "create_response": False,
                    "interrupt_response": False,
                }
            },
            "output": {
                "voice": normalize_voice(voice),
            },
        },
    }


def validate_call_id(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"rtc_[A-Za-z0-9_-]{1,200}", value
    ):
        raise VoiceSessionError("Invalid call identifier.")
    return value


def message_uuid(user_id, conversation_id, call_id, item_id, sender):
    user_id = canonical_uuid(user_id)
    conversation_id = canonical_uuid(conversation_id)
    call_id = validate_call_id(call_id)

    if sender not in ("user", "falk"):
        raise VoiceSessionError("Invalid message sender.")

    if not isinstance(item_id, str) or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,200}", item_id
    ):
        raise VoiceSessionError("Invalid item identifier.")

    return str(uuid.uuid5(
        MESSAGE_NAMESPACE,
        ":".join((
            user_id, conversation_id, call_id, item_id, sender
        ))
    ))


@dataclass(frozen=True)
class VoiceSession:
    session_id: str
    user_id: str
    conversation_id: str
    voice: str
    created_at: float
    deadline: float
    call_id: Optional[str] = None


class VoiceSessionRegistry:
    """Process-local registry; not a distributed authorization store."""

    def __init__(
        self,
        capacity=MAX_ACTIVE_SESSIONS,
        lifetime=MAX_SESSION_SECONDS,
    ):
        if not isinstance(capacity, int) or not 1 <= capacity <= 100:
            raise VoiceSessionError("Invalid session capacity.")

        if not isinstance(lifetime, int) or not 1 <= lifetime <= 3600:
            raise VoiceSessionError("Invalid session lifetime.")

        self.capacity = capacity
        self.lifetime = lifetime
        self._lock = threading.RLock()
        self._sessions = {}

    def reserve(self, user_id, conversation_id, voice=None):
        user_id = canonical_uuid(user_id)
        conversation_id = canonical_uuid(conversation_id)

        with self._lock:
            if any(
                s.user_id == user_id
                for s in self._sessions.values()
            ):
                raise VoiceSessionError("User already has a session.")

            if len(self._sessions) >= self.capacity:
                raise VoiceSessionError("Session capacity reached.")

            now = time.monotonic()

            session = VoiceSession(
                session_id=str(uuid.uuid4()),
                user_id=user_id,
                conversation_id=conversation_id,
                voice=normalize_voice(voice),
                created_at=now,
                deadline=now + self.lifetime,
            )

            self._sessions[session.session_id] = session
            return session

    def _owned(self, session_id, user_id):
        session_id = canonical_uuid(session_id)
        user_id = canonical_uuid(user_id)

        session = self._sessions.get(session_id)

        if session is None or session.user_id != user_id:
            raise VoiceSessionError("Session unavailable.")

        return session

    def get(self, session_id, user_id):
        with self._lock:
            session = self._owned(session_id, user_id)

            if time.monotonic() >= session.deadline:
                raise VoiceSessionError("Session expired.")

            return session

    def bind_call(self, session_id, user_id, call_id):
        from dataclasses import replace

        call_id = validate_call_id(call_id)

        with self._lock:
            session = self.get(session_id, user_id)

            if session.call_id == call_id:
                return session

            if session.call_id is not None:
                raise VoiceSessionError("Session already bound.")

            if any(
                s.call_id == call_id
                for s in self._sessions.values()
            ):
                raise VoiceSessionError("Call already bound.")

            session = replace(session, call_id=call_id)
            self._sessions[session.session_id] = session
            return session

    def release(self, session_id, user_id):
        with self._lock:
            session = self._owned(session_id, user_id)
            return self._sessions.pop(session.session_id)

    def expired(self):
        with self._lock:
            now = time.monotonic()
            return tuple(
                s for s in self._sessions.values()
                if now >= s.deadline
            )

    def count(self):
        with self._lock:
            return len(self._sessions)


class RealtimeTransport:
    """Bounded HTTP transport for server-created Realtime calls."""

    BASE_URL = "https://api.openai.com/v1/realtime"
    MAX_SDP_BYTES = 100000

    def __init__(self, api_key, http=None):
        import requests

        if not isinstance(api_key, str) or not api_key.strip():
            raise VoiceSessionError("Missing API configuration.")

        self._headers = {
            "Authorization": "Bearer " + api_key.strip()
        }
        self._http = http if http is not None else requests

    def create_call(self, sdp, instructions, voice=None):
        import json

        if not isinstance(sdp, str):
            raise VoiceSessionError("Invalid SDP.")

        if not 0 < len(sdp.encode("utf-8")) <= self.MAX_SDP_BYTES:
            raise VoiceSessionError("Invalid SDP size.")

        if not sdp.startswith("v=0"):
            raise VoiceSessionError("Invalid SDP format.")

        config = build_session_config(instructions, voice)

        try:
            response = self._http.post(
                self.BASE_URL + "/calls",
                headers=self._headers,
                files={
                    "sdp": (None, sdp, "application/sdp"),
                    "session": (
                        None,
                        json.dumps(config, ensure_ascii=False),
                        "application/json",
                    ),
                },
                timeout=(5, 25),
                allow_redirects=False,
            )
        except Exception:
            raise VoiceSessionError(
                "Realtime call creation failed."
            ) from None

        if response.status_code not in (200, 201):
            raise VoiceSessionError(
                "Realtime call creation rejected."
            )

        location = response.headers.get("Location", "")
        call_id = validate_call_id(
            location.rstrip("/").split("/")[-1]
        )

        try:
            answer = response.text

            if (
                not isinstance(answer, str)
                or not answer.startswith("v=0")
                or not 0 < len(answer.encode("utf-8"))
                    <= self.MAX_SDP_BYTES
            ):
                raise VoiceSessionError("Invalid SDP answer.")

        except Exception:
            if not self.hangup(call_id):
                raise VoiceSessionError(
                    "Invalid SDP answer; cleanup unconfirmed."
                ) from None

            raise VoiceSessionError(
                "Invalid SDP answer."
            ) from None

        return call_id, answer

    def connect_sideband(self, call_id, connector=None):
        from websockets.sync.client import connect

        call_id = validate_call_id(call_id)
        connector = connector if connector is not None else connect

        try:
            return connector(
                "wss://api.openai.com/v1/realtime?call_id="
                + call_id,
                additional_headers=self._headers,
                open_timeout=10,
                close_timeout=2,
                max_size=2 * 1024 * 1024,
            )
        except Exception:
            raise VoiceSessionError(
                "Sideband connection failed."
            ) from None

    def hangup(self, call_id):
        call_id = validate_call_id(call_id)

        try:
            response = self._http.post(
                self.BASE_URL + "/calls/" + call_id + "/hangup",
                headers=self._headers,
                timeout=(5, 10),
                allow_redirects=False,
            )
            return 200 <= response.status_code < 300

        except Exception:
            return False


class VoiceTurnController:
    """Single-consumer turn state machine.

    Transport, authorization, safety evaluation and persistence
    are responsibilities of the surrounding server controller.
    """

    MAX_TRANSCRIPT_LENGTH = 16000
    MAX_ITEMS = 2048

    def __init__(self):
        self.state = "idle"
        self.item_id = None
        self.response_id = None
        self.assistant_item_id = None
        self.user_text = None
        self.assistant_text = None
        self.generated = False
        self.audio_drained = False
        self.seen_items = set()
        self.seen_responses = set()

    @staticmethod
    def _identifier(value):
        if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,200}", value
        ):
            raise VoiceSessionError("Invalid event identifier.")
        return value

    def _transcript(self, value):
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > self.MAX_TRANSCRIPT_LENGTH
        ):
            raise VoiceSessionError("Invalid transcript.")
        return value.strip()

    def _remember(self, collection, value):
        if len(collection) >= self.MAX_ITEMS:
            self.state = "failed"
            raise VoiceSessionError("Session event limit reached.")
        collection.add(value)

    def _reset(self):
        self.item_id = None
        self.response_id = None
        self.assistant_item_id = None
        self.user_text = None
        self.assistant_text = None
        self.generated = False
        self.audio_drained = False

    def accept_transcript(self, item_id, transcript):
        item_id = self._identifier(item_id)

        if item_id in self.seen_items:
            return False

        if self.state != "idle":
            raise VoiceSessionError("Another turn is active.")

        text = self._transcript(transcript)
        self._remember(self.seen_items, item_id)
        self._reset()
        self.item_id = item_id
        self.user_text = text
        self.state = "awaiting_review"
        return True

    def approve(self, item_id):
        if (
            self.state != "awaiting_review"
            or item_id != self.item_id
        ):
            raise VoiceSessionError("Turn cannot be approved.")

        self.state = "awaiting_response"

    def reject(self, item_id):
        if (
            self.state != "awaiting_review"
            or item_id != self.item_id
        ):
            raise VoiceSessionError("Turn cannot be rejected.")

        self.state = "rejected"

    def response_started(self, response_id):
        response_id = self._identifier(response_id)

        if response_id in self.seen_responses:
            return False

        if self.state != "awaiting_response":
            self.state = "failed"
            raise VoiceSessionError("Unexpected response.")

        self._remember(self.seen_responses, response_id)
        self.response_id = response_id
        self.state = "responding"
        return True

    def _matches_response(self, response_id):
        return (
            self.response_id is not None
            and response_id == self.response_id
        )

    def response_transcript(
        self, response_id, item_id, transcript
    ):
        if not self._matches_response(response_id):
            return False

        if self.state != "responding":
            return False

        item_id = self._identifier(item_id)
        text = self._transcript(transcript)

        if self.assistant_text is not None:
            if (
                item_id == self.assistant_item_id
                and text == self.assistant_text
            ):
                return False

            self.state = "failed"
            raise VoiceSessionError(
                "Conflicting response transcript."
            )

        self.assistant_item_id = item_id
        self.assistant_text = text
        self._complete_if_ready()
        return True

    def response_finished(self, response_id, status):
        if not self._matches_response(response_id):
            return False

        if self.state != "responding":
            return False

        if status != "completed":
            self.state = "interrupted"
            return False

        if self.generated:
            return False

        self.generated = True
        self._complete_if_ready()
        return True

    def audio_stopped(self, response_id):
        if not self._matches_response(response_id):
            return False

        if self.state != "responding":
            return False

        if self.audio_drained:
            return False

        self.audio_drained = True
        self._complete_if_ready()
        return True

    def _complete_if_ready(self):
        if (
            self.state == "responding"
            and self.generated
            and self.audio_drained
            and self.assistant_text is not None
        ):
            self.state = "completed"

    def interrupt(self):
        if self.state in (
            "awaiting_review",
            "awaiting_response",
            "responding",
        ):
            self.state = "interrupted"
            return True

        return False

    def transcription_failed(self, item_id):
        item_id = self._identifier(item_id)

        if item_id in self.seen_items:
            return False

        if self.state != "idle":
            raise VoiceSessionError("Another turn is active.")

        self._remember(self.seen_items, item_id)
        return True

    def completed_turn(self):
        if self.state != "completed":
            raise VoiceSessionError("Turn is incomplete.")

        return {
            "user_item_id": self.item_id,
            "user_text": self.user_text,
            "response_id": self.response_id,
            "assistant_item_id": self.assistant_item_id,
            "assistant_text": self.assistant_text,
        }

    def advance(self):
        if self.state not in ("completed", "rejected"):
            raise VoiceSessionError(
                "Turn requires recovery or completion."
            )

        self._reset()
        self.state = "idle"


class VoiceEventRouter:
    """Route provider events without permanent transcript storage."""

    MAX_EVENT_BYTES = 2 * 1024 * 1024

    def __init__(self):
        self.controller = VoiceTurnController()
        self.committed_items = set()
        self.reported_responses = set()
        self.closed = False
        self.config_verified = False

    def handle(self, raw):
        import json

        if self.closed:
            raise VoiceSessionError("Event router closed.")

        try:
            if not isinstance(raw, (str, bytes)):
                raise ValueError()

            size = len(raw.encode("utf-8")) if isinstance(
                raw, str
            ) else len(raw)

            if not 0 < size <= self.MAX_EVENT_BYTES:
                raise ValueError()

            event = json.loads(raw)

            if not isinstance(event, dict):
                raise ValueError()

            kind = event["type"]

            if not isinstance(kind, str) or not kind:
                raise ValueError()

            return self._dispatch(kind, event)

        except Exception:
            self.closed = True
            self.controller.state = "failed"
            raise VoiceSessionError(
                "Realtime protocol failure."
            ) from None

    def _dispatch(self, kind, event):
        turn = self.controller

        if kind == "error":
            raise VoiceSessionError("Provider error.")

        if kind in ("session.created", "session.updated"):
            vad = event["session"]["audio"]["input"]["turn_detection"]

            if (
                vad.get("type") != "server_vad"
                or vad.get("create_response") is not False
                or vad.get("interrupt_response") is not False
            ):
                raise VoiceSessionError("Unsafe configuration.")

            self.config_verified = True
            return ({"action": "session_config_verified"},)

        if not self.config_verified:
            raise VoiceSessionError("Session not verified.")

        if kind == "input_audio_buffer.committed":
            item = turn._identifier(event["item_id"])

            if item not in turn.seen_items:
                if (
                    item not in self.committed_items
                    and len(self.committed_items) >= turn.MAX_ITEMS
                ):
                    raise VoiceSessionError("Pending item limit.")

                self.committed_items.add(item)

        elif kind == "conversation.item.input_audio_transcription.completed":
            item = turn._identifier(event["item_id"])

            if item in turn.seen_items:
                return ()

            if item not in self.committed_items:
                raise VoiceSessionError("Uncommitted transcript.")

            if type(event.get("content_index")) is not int:
                raise VoiceSessionError("Invalid content index.")

            if event["content_index"] != 0:
                raise VoiceSessionError("Invalid content index.")

            if turn.accept_transcript(item, event["transcript"]):
                self.committed_items.discard(item)

                return ({
                    "action": "review_user_turn",
                    "item_id": item,
                    "text": turn.user_text,
                },)

        elif kind == "conversation.item.input_audio_transcription.failed":
            item = turn._identifier(event["item_id"])

            if item in turn.seen_items:
                return ()

            if item not in self.committed_items:
                raise VoiceSessionError("Uncommitted item.")

            if turn.transcription_failed(item):
                self.committed_items.discard(item)

                return ({
                    "action": "transcription_failed",
                    "item_id": item,
                },)

        elif kind == "input_audio_buffer.speech_started":
            item = turn._identifier(event["item_id"])

            if item not in turn.seen_items and turn.interrupt():
                return ({
                    "action": "interrupt_turn",
                    "response_id": turn.response_id,
                    "new_item_id": item,
                },)

        elif kind == "response.created":
            turn.response_started(event["response"]["id"])

        elif kind == "response.output_audio_transcript.done":
            for field in ("content_index", "output_index"):
                if type(event.get(field)) is not int or event[field] != 0:
                    raise VoiceSessionError("Invalid response index.")

            turn.response_transcript(
                event["response_id"],
                event["item_id"],
                event["transcript"],
            )

        elif kind == "response.done":
            response = event["response"]

            turn.response_finished(
                response["id"], response["status"]
            )

            if (
                response["id"] == turn.response_id
                and turn.state == "interrupted"
            ):
                return ({
                    "action": "recover_turn",
                    "response_id": turn.response_id,
                },)

        elif kind == "output_audio_buffer.started":
            if (
                event["response_id"] != turn.response_id
                or turn.state != "responding"
            ):
                raise VoiceSessionError("Unexpected audio.")

        elif kind == "output_audio_buffer.stopped":
            turn.audio_stopped(event["response_id"])

        elif kind == "output_audio_buffer.cleared":
            if (
                turn.response_id is not None
                and event["response_id"] == turn.response_id
            ):
                turn.interrupt()

                if turn.state == "interrupted":
                    return ({
                        "action": "recover_turn",
                        "response_id": turn.response_id,
                    },)

        elif kind.startswith((
            "response.function_call",
            "response.mcp_call",
            "mcp_list_tools",
        )):
            raise VoiceSessionError("Unauthorized tool call.")

        if turn.state == "completed":
            if turn.response_id not in self.reported_responses:
                if len(self.reported_responses) >= turn.MAX_ITEMS:
                    raise VoiceSessionError("Response limit.")

                self.reported_responses.add(turn.response_id)

                return ({
                    "action": "process_ephemeral_turn",
                    "turn": turn.completed_turn(),
                },)

        return ()

"""Isolated entry point for FALK Live Voice."""

import os

# Disable reminder processing before importing the core backend.
os.environ["FALK_DISABLE_PUSH_WORKER"] = "1"

from flask import Flask, jsonify

from app import (
    _resolve_auth_user,
    _verify_voice_eligibility,
    _normalize_focus_sliders,
    _fetch_user_continuity,
    _build_active_compass_goal_loop,
)

from realtime_session import (
    VoiceSessionRegistry,
    RealtimeTransport,
    VoiceEventRouter,
    VoiceSessionError,
)

app = Flask(__name__)

session_registry = VoiceSessionRegistry()


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "falk-live-voice",
    }), 200

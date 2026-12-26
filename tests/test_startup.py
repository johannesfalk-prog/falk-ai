"""FALK isolated backend startup validation."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

STARTUP_CHECK = r"""
import os
import socket
import sys
import threading
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])

attempts = []


def deny_operation(*args, **kwargs):
    attempts.append("Blocked network or thread operation")
    raise RuntimeError("External operation forbidden during startup test")


with (
    patch("socket.socket.connect", deny_operation),
    patch("socket.socket.connect_ex", deny_operation),
    patch("socket.create_connection", deny_operation),
    patch("socket.getaddrinfo", deny_operation),
    patch("threading.Thread.start", deny_operation),
    patch("dotenv.load_dotenv", return_value=False),
    patch("dotenv.dotenv_values", return_value={}),
):
    import app as backend
    import wsgi
    from flask import Flask

    assert isinstance(backend.app, Flask), "Flask initialization failed"
    assert wsgi.app is backend.app, "WSGI application mismatch"

    # FALK_LEGACY_MODULE_GUARD
    # Deferred security findings in dialogue_router.py:
    # JWT fallback authentication and silent journal deletion failures.
    # Do not activate legacy modules without a separate security review.
    legacy_modules = {"dialogue_router", "calibration_engine"}

    loaded_legacy = sorted(
        name for name in sys.modules
        if name.split(".")[-1] in legacy_modules
    )

    assert not loaded_legacy, (
        "FALK: Legacy module activation blocked: "
        + ", ".join(loaded_legacy)
    )

    legacy_endpoints = [
        rule.endpoint
        for rule in backend.app.url_map.iter_rules()
        if getattr(
            backend.app.view_functions.get(rule.endpoint),
            "__module__",
            ""
        ).split(".")[-1] in legacy_modules
    ]

    assert not legacy_endpoints, (
        "FALK: Legacy endpoint registration blocked"
    )

    print("PASS: Legacy module activation guard")
    print("PASS: Legacy endpoint registration guard")

    assert backend.supabase is not None, "Supabase initialization failed"

    assert os.environ["FALK_DISABLE_PUSH_WORKER"] == "1"
    assert backend.OPENAI_API_KEY == "sk-synthetic-startup-test"
    assert backend.SUPABASE_URL == "https://falk-test.invalid"

    routes = {
        (rule.rule, method)
        for rule in backend.app.url_map.iter_rules()
        for method in rule.methods
    }

    assert ("/api/chat", "POST") in routes, "Chat API missing"
    assert ("/api/voice/session", "POST") in routes, "Voice API missing"

    assert not attempts, "Forbidden external operations detected"

    print("PASS: Flask application")
    print("PASS: WSGI identity")
    print("PASS: Synthetic Supabase initialization")
    print("PASS: Chat API registration")
    print("PASS: Live Voice API registration")
    print("PASS: No intercepted network or thread attempts")
    print(f"PASS: {len(list(backend.app.url_map.iter_rules()))} registered routes")
"""


class StartupTests(unittest.TestCase):

    def test_isolated_application_startup(self):
        with tempfile.TemporaryDirectory(prefix="falk-startup-") as tmp:
            env = {
                "PATH": os.defpath,
                "HOME": tmp,
                "TMPDIR": tmp,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1",
                "FALK_DISABLE_PUSH_WORKER": "1",
                "OPENAI_API_KEY": "sk-synthetic-startup-test",
                "SUPABASE_URL": "https://falk-test.invalid",
                "SUPABASE_SERVICE_ROLE_KEY": "synthetic-service-role-key",
                "SUPABASE_ANON_KEY": "synthetic-anon-key",
                "GROQ_API_KEY": "synthetic-groq-key",
            }

            result = subprocess.run(
                [sys.executable, "-c", STARTUP_CHECK, str(ROOT)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )

            print(result.stdout)

            self.assertEqual(
                result.returncode,
                0,
                msg=result.stdout + "\n" + result.stderr,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)

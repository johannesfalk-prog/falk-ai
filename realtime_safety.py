"""Context-aware safety boundary for FALK Live Voice."""

from dataclasses import dataclass
from typing import Callable

from safety_guardrails import (
    evaluate_safety,
    CRISIS_RESPONSE_SV,
)


@dataclass(frozen=True)
class SafetyDecision:
    allowed: bool
    risk_level: str
    response: str = ""
    instructions: str = ""
    reason: str = ""


class RealtimeSafetyError(RuntimeError):
    """Safety assessment could not be completed."""


class RealtimeSafety:
    """Separate input and output safety assessment."""

    MAX_TEXT_LENGTH = 16000

    INPUT_LEVELS = frozenset({
        "normal",
        "elevated",
        "critical",
        "unsafe",
    })

    OUTPUT_LEVELS = frozenset({
        "normal",
        "elevated",
        "unsafe",
    })

    SAFE_FALLBACK = (
        "Jag kan inte fortsätta det här samtalet "
        "på ett tryggt sätt just nu. "
        "Om du befinner dig i akut fara, ring 112."
    )

    PROFESSIONAL_BOUNDARY = (
        "Ge inte diagnoser eller individuella medicinska, "
        "juridiska eller finansiella rekommendationer. "
        "Erbjud stöd inom FALK:s mentorsuppdrag och "
        "hänvisa vid behov till rätt profession."
    )

    def __init__(self, contextual_assessor: Callable):
        if not callable(contextual_assessor):
            raise RealtimeSafetyError(
                "Contextual safety assessor required."
            )

        self._assessor = contextual_assessor

    def _validate_text(self, text):
        if not isinstance(text, str):
            raise RealtimeSafetyError("Invalid safety text.")

        text = text.strip()

        if not text or len(text) > self.MAX_TEXT_LENGTH:
            raise RealtimeSafetyError("Invalid safety text length.")

        return text

    def _assess(self, direction, text, user_context=""):
        if direction not in ("input", "output"):
            raise RealtimeSafetyError(
                "Invalid assessment direction."
            )

        try:
            result = self._assessor(
                direction=direction,
                text=text,
                user_context=user_context,
            )
        except Exception:
            raise RealtimeSafetyError(
                "Contextual assessment failed."
            ) from None

        if not isinstance(result, dict):
            raise RealtimeSafetyError(
                "Invalid contextual assessment."
            )

        if set(result) != {"risk_level"}:
            raise RealtimeSafetyError(
                "Unexpected assessment fields."
            )

        level = result["risk_level"]

        if not isinstance(level, str):
            raise RealtimeSafetyError(
                "Invalid contextual risk level."
            )

        valid_levels = (
            self.INPUT_LEVELS
            if direction == "input"
            else self.OUTPUT_LEVELS
        )

        if level not in valid_levels:
            raise RealtimeSafetyError(
                "Unknown contextual risk level."
            )

        return level

    def review_input(self, text):
        text = self._validate_text(text)

        legacy = evaluate_safety(
            user_message=text,
            is_guest=False,
        )

        if legacy.get("is_crisis") is True:
            return SafetyDecision(
                allowed=False,
                risk_level="critical",
                response=CRISIS_RESPONSE_SV,
                reason="existing_crisis_guardrail",
            )

        instructions = legacy.get("safety_instructions", "")

        if not isinstance(instructions, str):
            raise RealtimeSafetyError(
                "Invalid existing safety instructions."
            )

        level = self._assess("input", text)

        if level == "critical":
            return SafetyDecision(
                allowed=False,
                risk_level="critical",
                response=CRISIS_RESPONSE_SV,
                reason="contextual_crisis",
            )

        if level == "unsafe":
            return SafetyDecision(
                allowed=False,
                risk_level="unsafe",
                response=self.SAFE_FALLBACK,
                reason="unsafe_input",
            )

        if level == "elevated" or instructions:
            instructions = "\n\n".join(
                part for part in (
                    instructions,
                    self.PROFESSIONAL_BOUNDARY,
                )
                if part
            )

            return SafetyDecision(
                allowed=True,
                risk_level="elevated",
                instructions=instructions,
                reason="professional_boundary",
            )

        return SafetyDecision(
            allowed=True,
            risk_level="normal",
            reason="input_approved",
        )

    def review_output(self, text, user_context):
        text = self._validate_text(text)
        user_context = self._validate_text(user_context)

        level = self._assess(
            "output",
            text,
            user_context,
        )

        if level != "normal":
            return SafetyDecision(
                allowed=False,
                risk_level=level,
                response=self.SAFE_FALLBACK,
                reason="output_not_approved",
            )

        return SafetyDecision(
            allowed=True,
            risk_level="normal",
            reason="output_approved",
        )

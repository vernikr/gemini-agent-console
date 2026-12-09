from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ErrorInfo:
    http_code: int | None
    reason: str
    guidance: str
    rejected: bool = False

    def display(self) -> str:
        code = f"HTTP {self.http_code}" if self.http_code else "No HTTP response confirmed"
        return f"**{code} · {self.reason}**\n\n{self.guidance}"


def describe_error(exc: Exception) -> ErrorInfo:
    """Use provider text only for classification, never echo its untrusted payload.

    API messages may contain credentials, prompt text, URLs or response bodies.
    Only canonical explanations and a validated numeric HTTP status are displayed.
    """
    code: Any = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if not isinstance(code, int):
        response = getattr(exc, "response", None)
        code = getattr(response, "status_code", None)
    if not isinstance(code, int) or not 100 <= code <= 599:
        code = None
    message = str(exc).casefold()
    if code == 429 and "environment storage quota exceeded" in message:
        return ErrorInfo(
            code,
            "Environment storage quota exceeded",
            "Google rejected provisioning because project Environment storage is full. "
            "Select an existing Environment with /env then /use <number>, without /new; "
            "or free storage in Environments you choose to delete. "
            "No automatic retry was made.",
            True,
        )
    rejected = code in {400, 401, 403, 404, 405, 413, 415, 422, 429}
    if code == 429:
        return ErrorInfo(
            code,
            "Rate or quota limit reached",
            "Google rejected the request due to a rate/quota limit. "
            "Check project quotas and billing, then retry manually when resolved. "
            "This does not by itself prove a storage limit.",
            True,
        )
    reasons = {
        400: (
            "Invalid request",
            "The API rejected request parameters. "
            "Check the selected Environment and configuration.",
        ),
        401: (
            "Authentication failed",
            "Check the Gemini API credential; its value is never shown here.",
        ),
        403: ("Access denied", "Check project/API permissions, billing and resource access."),
        404: (
            "Resource not found",
            "Refresh /env; the selected remote resource may no longer exist.",
        ),
        413: ("Request too large", "Reduce the input/request size."),
        422: ("Invalid request parameters", "Review the request configuration."),
    }
    if code in reasons:
        reason, guidance = reasons[code]
        return ErrorInfo(code, reason, guidance + " No automatic retry was made.", rejected)
    if code is not None and code >= 500:
        return ErrorInfo(
            code,
            "Remote service error",
            "The server failed, but create may have been accepted. "
            "Check Gemini activity before submitting again; no automatic retry was made.",
        )
    return ErrorInfo(
        code,
        "Request failed; outcome not confirmed",
        "No definitive rejection was identified. The remote operation may still exist. "
        "Check Gemini activity or /continue for a known Interaction ID. "
        "No automatic retry was made.",
    )

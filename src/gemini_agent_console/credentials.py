from __future__ import annotations

import os
import subprocess
import sys


class CredentialError(RuntimeError):
    """Raised when the Gemini API key cannot be resolved safely."""


def get_api_key(*, keychain_service: str = "ma-orchestrator") -> str:
    """Read the key from the environment or macOS Keychain without logging it."""
    value = os.environ.get("GEMINI_API_KEY", "").strip()
    if value:
        return value

    if sys.platform != "darwin":
        raise CredentialError(
            "Set GEMINI_API_KEY; macOS Keychain lookup is available only on macOS."
        )

    try:
        result = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                keychain_service,
                "-a",
                "GEMINI_API_KEY",
                "-w",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # Never include command output or the key in the exception text.
        raise CredentialError(
            f"Gemini API key not found in Keychain service {keychain_service!r}; "
            "set GEMINI_API_KEY or add the Keychain item."
        ) from exc

    value = result.stdout.strip()
    if not value:
        raise CredentialError(f"Keychain item {keychain_service!r}/GEMINI_API_KEY is empty")
    return value

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_AGENT_ID = "antigravity-preview-09-2026"
API_VERSION = "v1beta"
DEFAULT_KEYCHAIN_SERVICE = "ma-orchestrator"


def default_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "gma"
    return Path.home() / ".local" / "share" / "gma"


@dataclass(frozen=True, slots=True)
class Settings:
    """Only local application metadata configuration; never a local project path."""

    agent_id: str = DEFAULT_AGENT_ID
    api_version: str = API_VERSION
    keychain_service: str = DEFAULT_KEYCHAIN_SERVICE
    data_dir: Path = default_data_dir()

    @classmethod
    def from_env(cls) -> Settings:
        """Read narrowly-scoped CLI settings without inspecting the current directory."""
        data_dir = Path(os.environ.get("GMA_DATA_DIR", default_data_dir())).expanduser()
        agent_id = os.environ.get("GMA_AGENT_ID", DEFAULT_AGENT_ID).strip()
        keychain_service = os.environ.get("GMA_KEYCHAIN_SERVICE", DEFAULT_KEYCHAIN_SERVICE).strip()
        if not agent_id:
            raise ValueError("GMA_AGENT_ID must not be empty")
        if not keychain_service:
            raise ValueError("GMA_KEYCHAIN_SERVICE must not be empty")
        return cls(
            agent_id=agent_id,
            keychain_service=keychain_service,
            data_dir=data_dir,
        )

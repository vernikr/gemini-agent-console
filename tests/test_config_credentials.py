from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gemini_agent_console.config import API_VERSION, DEFAULT_AGENT_ID, Settings, default_data_dir
from gemini_agent_console.credentials import CredentialError, get_api_key


def test_settings_pin_gemini_beta_and_never_take_a_project_path(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GMA_DATA_DIR", str(tmp_path / "app-data"))
    monkeypatch.delenv("GMA_AGENT_ID", raising=False)
    monkeypatch.delenv("GMA_KEYCHAIN_SERVICE", raising=False)
    settings = Settings.from_env()
    assert settings.api_version == API_VERSION == "v1beta"
    assert settings.agent_id == DEFAULT_AGENT_ID
    assert settings.data_dir == tmp_path / "app-data"
    assert settings.data_dir != Path.cwd()


def test_default_data_directory_is_app_support_not_current_directory() -> None:
    assert default_data_dir().name == "gma"
    assert "Application Support" in str(default_data_dir()) or ".local/share/gma" in str(
        default_data_dir()
    )


def test_api_key_environment_takes_precedence(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert get_api_key() == "test-key"


def test_non_macos_without_key_raises_actionable_error(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("gemini_agent_console.credentials.sys.platform", "linux")
    with pytest.raises(CredentialError, match="Set GEMINI_API_KEY"):
        get_api_key()


def test_keychain_failure_does_not_leak_subprocess_output(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("gemini_agent_console.credentials.sys.platform", "darwin")

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(
            1, ["security"], stderr="dummy-secret in process output"
        )

    monkeypatch.setattr("gemini_agent_console.credentials.subprocess.run", fail)
    with pytest.raises(CredentialError) as caught:
        get_api_key()
    assert "dummy-secret" not in str(caught.value)

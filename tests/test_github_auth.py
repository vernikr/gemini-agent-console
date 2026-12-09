from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gemini_agent_console.gateway import GeminiGateway
from gemini_agent_console.github_auth import (
    GitHubAuthError,
    GitHubProfile,
    get_github_token,
    load_profile,
    register_profile,
    save_profile,
)


class Missing(Exception):
    code = 404


@pytest.mark.parametrize("credential_id", ["bad/id", "../../key", "UPPER", ""])
def test_profile_validates_ids(credential_id):
    with pytest.raises(GitHubAuthError):
        GitHubProfile(credential_id, "api")


def test_profile_storage_contains_only_ids(tmp_path):
    assert load_profile(tmp_path) is None
    profile = GitHubProfile()
    save_profile(tmp_path, profile)
    assert load_profile(tmp_path) == profile
    text = (tmp_path / "github-profile.json").read_text()
    assert "token" not in text and "Authorization" not in text
    (tmp_path / "github-profile.json").write_text("malformed")
    with pytest.raises(GitHubAuthError):
        load_profile(tmp_path)


def test_registers_distinct_basic_and_bearer_credentials_without_rotation():
    import base64

    client = Mock()
    client.credentials.get.side_effect = Missing()
    profile = GitHubProfile()
    register_profile(client, "synthetic-test-token", profile)
    calls = client.credentials.create.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["prefix"] == "Basic "
    assert base64.b64decode(calls[0].kwargs["token"]).decode() == (
        "x-oauth-basic:synthetic-test-token"
    )
    assert calls[1].kwargs["prefix"] == "Bearer "
    assert calls[1].kwargs["token"] == "synthetic-test-token"
    client.credentials.update.assert_not_called()


def test_setup_reuses_metadata_without_overwriting_secrets():
    client = Mock()
    client.credentials.get.return_value = {"type": "bearer_token", "status": "active"}
    register_profile(client, "synthetic", GitHubProfile())
    client.credentials.create.assert_not_called()
    client.credentials.update.assert_not_called()


def test_registration_errors_are_redacted_and_not_retried():
    client = Mock()
    client.credentials.get.side_effect = Missing()
    client.credentials.create.side_effect = RuntimeError("SECRET-DO-NOT-PRINT")
    with pytest.raises(GitHubAuthError) as error:
        register_profile(client, "SECRET-DO-NOT-PRINT", GitHubProfile())
    assert "SECRET" not in str(error.value)
    assert client.credentials.create.call_count == 1


def test_new_environments_inherit_domain_scoped_credentials():
    create = Mock()
    read = Mock()
    create.interactions.create.return_value = {
        "id": "interaction",
        "environment_id": "env",
        "status": "in_progress",
    }
    gateway = GeminiGateway(
        "synthetic", read_client=read, create_client=create, github_profile=GitHubProfile()
    )
    gateway.create_interaction(prompt="synthetic prompt")
    body = create.interactions.create.call_args.kwargs
    rules = body["environment"]["network"]["allowlist"]
    assert rules == [
        {"domain": "github.com", "credential": "gma-github-git"},
        {"domain": "api.github.com", "credential": "gma-github-api"},
        {"domain": "*"},
    ]
    assert "token" not in str(body)


def test_existing_environment_is_verified_and_never_silently_replaced():
    read, create = Mock(), Mock()
    read.environments.get.return_value = {"id": "old-env", "network": {}}
    gateway = GeminiGateway(
        "synthetic", read_client=read, create_client=create, github_profile=GitHubProfile()
    )
    create.interactions.create.return_value = {
        "id": "interaction",
        "environment_id": "old-env",
        "status": "in_progress",
    }
    gateway.create_interaction(prompt="test", environment_id="old-env")
    config = create.interactions.create.call_args.kwargs["environment"]
    assert config["environment_id"] == "old-env"
    assert config["network"]["allowlist"][-1] == {"domain": "*"}
    read.environments.get.return_value = {
        "id": "old-env",
        "network": GitHubProfile().environment()["network"],
    }
    create.interactions.create.return_value = {
        "id": "interaction",
        "environment_id": "old-env",
        "status": "in_progress",
    }
    gateway.create_interaction(prompt="test", environment_id="old-env")
    assert create.interactions.create.call_args.kwargs["environment"]["environment_id"] == "old-env"


def test_github_token_environment_source(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    assert get_github_token("unused") == "synthetic-token"


def test_cli_enable_saves_ids_without_reading_github_token(monkeypatch, tmp_path):
    from google import genai

    from gemini_agent_console import cli

    client = Mock()
    client.credentials.get.return_value = SimpleNamespace(status="active", type="bearer_token")
    monkeypatch.setenv("GMA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "get_api_key", lambda **kwargs: "synthetic-gemini-key")
    monkeypatch.setattr(cli, "get_github_token", Mock(side_effect=AssertionError("not needed")))
    monkeypatch.setattr(genai, "Client", Mock(return_value=client))
    assert cli.main(["github", "enable"]) == 0
    assert load_profile(tmp_path) == GitHubProfile()
    assert cli.main(["github", "disable"]) == 0
    assert load_profile(tmp_path) is None
    client.credentials.delete.assert_not_called()


@pytest.mark.parametrize("network", ["disabled", {"allowlist": [{"domain": "pypi.org"}]}])
def test_existing_restricted_network_is_not_broadened_with_wildcard(network):
    from gemini_agent_console.github_auth import environment_request

    client = Mock()
    client.environments.get.return_value = {"network": network}
    request = environment_request(client, "env-1", GitHubProfile())
    rules = request["network"]["allowlist"]
    assert not any(r["domain"] == "*" for r in rules)
    if isinstance(network, dict):
        assert {"domain": "pypi.org"} in rules
    assert request["environment_id"] == "env-1"
    assert "sources" not in request


def test_network_fetch_failure_is_sanitized_without_creating_interaction():
    read, create = Mock(), Mock()
    read.environments.get.side_effect = RuntimeError("SECRET")
    gateway = GeminiGateway(
        "synthetic", read_client=read, create_client=create, github_profile=GitHubProfile()
    )
    with pytest.raises(GitHubAuthError) as error:
        gateway.create_interaction(prompt="test", environment_id="old-env")
    assert "SECRET" not in str(error.value)
    create.interactions.create.assert_not_called()

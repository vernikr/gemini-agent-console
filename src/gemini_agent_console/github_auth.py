from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class GitHubAuthError(RuntimeError):
    """Sanitized GitHub profile error. Never include SDK exception bodies."""


@dataclass(frozen=True)
class GitHubProfile:
    git_credential_id: str = "gma-github-git"
    api_credential_id: str = "gma-github-api"

    def __post_init__(self) -> None:
        for value in (self.git_credential_id, self.api_credential_id):
            if not re.fullmatch(r"[a-z0-9_-]{1,100}", value):
                raise GitHubAuthError("Invalid managed credential ID")
        if self.git_credential_id == self.api_credential_id:
            raise GitHubAuthError("Git and API credentials must have different IDs")

    def environment(self) -> dict[str, Any]:
        return {
            "type": "remote",
            "network": {
                "allowlist": [
                    {"domain": "github.com", "credential": self.git_credential_id},
                    {"domain": "api.github.com", "credential": self.api_credential_id},
                    {"domain": "*"},
                ]
            },
        }


def load_profile(data_dir: Path) -> GitHubProfile | None:
    path = data_dir / "github-profile.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        return GitHubProfile(**data)
    except (ValueError, TypeError, OSError) as exc:
        raise GitHubAuthError("Invalid GitHub profile; run gma github setup or disable") from exc


def save_profile(data_dir: Path, profile: GitHubProfile) -> None:
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = data_dir / "github-profile.json"
    # These are public resource IDs only, never a PAT or Authorization header.
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        os.chmod(temporary, 0o600)
        json.dump(vars(profile), stream)
    temporary.replace(path)


def get_github_token(service: str) -> str:
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if value := os.environ.get(name, "").strip():
            return value
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                [
                    "/usr/bin/security",
                    "find-generic-password",
                    "-s",
                    service,
                    "-a",
                    "GH_TOKEN",
                    "-w",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            if value := result.stdout.strip():
                return value
        except OSError, subprocess.SubprocessError:
            pass
    raise GitHubAuthError(
        "Set GH_TOKEN/GITHUB_TOKEN or Keychain service ma-orchestrator, account GH_TOKEN"
    )


def _field(value: Any, name: str, default: Any = None) -> Any:
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def register_profile(client: Any, token: str, profile: GitHubProfile) -> None:
    basic = base64.b64encode(f"x-oauth-basic:{token}".encode()).decode()
    for credential_id, secret, prefix in (
        (profile.git_credential_id, basic, "Basic "),
        (profile.api_credential_id, token, "Bearer "),
    ):
        try:
            existing = client.credentials.get(id=credential_id)
        except Exception as exc:
            if getattr(exc, "code", None) != 404 and getattr(exc, "status_code", None) != 404:
                raise GitHubAuthError(
                    "Credential lookup failed; no credential was overwritten"
                ) from None
        else:
            # Metadata is write-only: no header configuration/token can be read back.
            # Reuse active dedicated IDs, never overwrite or rotate them.
            if _field(existing, "type") != "bearer_token" or _field(existing, "status") != "active":
                raise GitHubAuthError("Existing credential metadata differs; choose different IDs")
            continue
        try:
            client.credentials.create(
                id=credential_id,
                type="bearer_token",
                token=secret,
                header_name="Authorization",
                prefix=prefix,
            )
        except Exception:
            raise GitHubAuthError(
                "Credential creation failed or outcome unknown; not retried. "
                "Run setup again to reconcile metadata"
            ) from None


def environment_request(
    client: Any, environment_id: str | None, profile: GitHubProfile
) -> dict[str, Any]:
    request = profile.environment()
    if not environment_id:
        return request
    try:
        environment = client.environments.get(id=environment_id)
        network = _field(environment, "network")
        if hasattr(network, "model_dump"):
            network = network.model_dump(exclude_none=True, by_alias=True)
        if network == "disabled":
            old_rules = []
        elif not network:
            old_rules = [{"domain": "*"}]
        elif isinstance(network, dict) and isinstance(network.get("allowlist"), list):
            old_rules = network["allowlist"]
        else:
            raise GitHubAuthError("Unknown network schema; existing rules were not overwritten")
        github_rules = request["network"]["allowlist"][:2]
        # Replace only exact GitHub rules; retain unrelated policies, including
        # a disabled/limited network (never silently add a catch-all to those).
        retained = []
        for rule in old_rules:
            if hasattr(rule, "model_dump"):
                rule = rule.model_dump(exclude_none=True, by_alias=True)
            if not isinstance(rule, dict):
                raise GitHubAuthError("Unknown network rule; existing policy was not overwritten")
            if rule.get("domain") not in {"github.com", "api.github.com"}:
                retained.append(rule)
        request["environment_id"] = environment_id
        request["network"]["allowlist"] = github_rules + retained
        return request
    except GitHubAuthError:
        raise
    except Exception:
        raise GitHubAuthError(
            "Could not read Environment network policy; no turn was created"
        ) from None

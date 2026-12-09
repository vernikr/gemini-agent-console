from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from .config import API_VERSION, DEFAULT_AGENT_ID
from .github_auth import GitHubProfile, environment_request
from .models import EnvironmentSummary, InteractionSnapshot, StreamEvent


class GeminiGateway:
    """Narrow adapter over the official Google Gen AI SDK.

    The API origin is intentionally not configurable. Interaction creation uses a
    separate SDK client with retries disabled because POST outcomes can be ambiguous.
    """

    def __init__(
        self,
        api_key: str,
        *,
        agent_id: str = DEFAULT_AGENT_ID,
        github_profile: GitHubProfile | None = None,
        read_client: Any | None = None,
        create_client: Any | None = None,
    ) -> None:
        if not api_key and (read_client is None or create_client is None):
            raise ValueError("Gemini API key is required")
        self.agent_id = agent_id
        self.github_profile = github_profile

        if read_client is None or create_client is None:
            from google import genai

            if read_client is None:
                read_client = genai.Client(
                    api_key=api_key,
                    http_options={"api_version": API_VERSION},
                )
            if create_client is None:
                create_client = genai.Client(
                    api_key=api_key,
                    http_options={
                        "api_version": API_VERSION,
                        "retry_options": {"attempts": 1},
                    },
                )

        self._read_client = read_client
        self._create_client = create_client

    def create_interaction(
        self,
        *,
        prompt: str,
        environment_id: str | None = None,
        previous_interaction_id: str | None = None,
    ) -> InteractionSnapshot:
        if previous_interaction_id and not environment_id:
            raise ValueError("Continuing a conversation requires its Environment ID")
        if not prompt.strip():
            raise ValueError("Prompt must not be empty")

        environment = (
            environment_request(self._read_client, environment_id, self.github_profile)
            if self.github_profile
            else environment_id or "remote"
        )
        request: dict[str, Any] = {
            "agent": self.agent_id,
            "input": prompt,
            "environment": environment,
            "background": True,
            "store": True,
        }
        if previous_interaction_id:
            request["previous_interaction_id"] = previous_interaction_id

        result = self._create_client.interactions.create(**request)
        snapshot = InteractionSnapshot.from_sdk(result)
        if not snapshot.environment_id and environment_id:
            return InteractionSnapshot(
                interaction_id=snapshot.interaction_id,
                environment_id=environment_id,
                status=snapshot.status,
                output_text=snapshot.output_text,
                errors=snapshot.errors,
            )
        return snapshot

    def check_environment_auth(self, environment_id: str | None) -> None:
        if environment_id and self.github_profile:
            environment_request(self._read_client, environment_id, self.github_profile)

    def get_interaction(self, interaction_id: str) -> InteractionSnapshot:
        result = self._read_client.interactions.get(id=interaction_id)
        return InteractionSnapshot.from_sdk(result, fallback_id=interaction_id)

    def stream_interaction(self, interaction_id: str) -> Iterator[StreamEvent]:
        """Reattach to a background stream; Managed Agent reconnect replays from start."""
        stream = self._read_client.interactions.get(id=interaction_id, stream=True)
        try:
            for event in stream:
                yield StreamEvent.from_sdk(event)
        finally:
            close = getattr(stream, "close", None)
            if close:
                close()

    def cancel_interaction(self, interaction_id: str) -> InteractionSnapshot:
        result = self._read_client.interactions.cancel(id=interaction_id)
        return InteractionSnapshot.from_sdk(result, fallback_id=interaction_id)

    def list_environments(self) -> list[EnvironmentSummary]:
        environments: list[EnvironmentSummary] = []
        page_token: str | None = None
        while True:
            page = self._read_client.environments.list(page_size=1000, page_token=page_token)
            environments.extend(
                EnvironmentSummary.from_sdk(item)
                for item in (_field(page, "environments", None) or ())
            )
            page_token = _field(page, "next_page_token") or None
            if not page_token:
                return environments

    def get_environment(self, environment_id: str) -> EnvironmentSummary:
        environment = self._read_client.environments.get(id=environment_id)
        return EnvironmentSummary.from_sdk(environment)

    def delete_environment(self, environment_id: str) -> None:
        self._read_client.environments.delete(id=environment_id)


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)

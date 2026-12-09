from __future__ import annotations

from types import SimpleNamespace

from gemini_agent_console.gateway import GeminiGateway
from gemini_agent_console.models import StreamEvent


class FakeInteractions:
    def __init__(self) -> None:
        self.create_args = None
        self.get_calls: list[dict] = []
        self.cancel_id = None
        self.events = [
            {"event_type": "step.start", "index": 0, "step": {"type": "model_output"}},
            {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "hello"}},
            {
                "event_type": "interaction.completed",
                "interaction": {"id": "int-1", "status": "completed"},
            },
        ]

    def create(self, **kwargs):
        self.create_args = kwargs
        return SimpleNamespace(
            id="int-1",
            environment_id=kwargs["environment"] if kwargs["environment"] != "remote" else "env-1",
            status="in_progress",
            output_text=None,
            errors=[],
        )

    def get(self, *, id, **kwargs):
        self.get_calls.append({"id": id, **kwargs})
        if kwargs.get("stream"):
            return iter(self.events)
        return SimpleNamespace(
            id=id,
            environment_id="env-1",
            status="completed",
            output_text="hello",
            errors=[],
        )

    def cancel(self, *, id):
        self.cancel_id = id
        return SimpleNamespace(id=id, environment_id="env-1", status="cancelled", errors=[])


class FakeEnvironments:
    def __init__(self) -> None:
        self.list_calls = []
        self.delete_id = None

    def list(self, *, page_size, page_token):
        self.list_calls.append({"page_size": page_size, "page_token": page_token})
        if page_token is None:
            return SimpleNamespace(
                environments=[
                    SimpleNamespace(
                        id="env-1",
                        status="active",
                        size_bytes="4096",
                        file_count="3",
                        last_accessed="2026-12-08T12:00:00Z",
                    )
                ],
                next_page_token="next",
            )
        return {
            "environments": [
                {"id": "env-2", "status": "expired", "size_bytes": "0", "file_count": "0"}
            ],
            "next_page_token": "",
        }

    def get(self, *, id):
        return {"id": id, "status": "active", "size_bytes": "1024", "file_count": "1"}

    def delete(self, *, id):
        self.delete_id = id


class FakeClient:
    def __init__(self) -> None:
        self.interactions = FakeInteractions()
        self.environments = FakeEnvironments()


def test_create_uses_fixed_managed_agent_and_background_remote_environment() -> None:
    client = FakeClient()
    gateway = GeminiGateway("test-key", read_client=client, create_client=client)

    result = gateway.create_interaction(prompt="Do useful work")

    assert result.interaction_id == "int-1"
    assert result.environment_id == "env-1"
    assert client.interactions.create_args == {
        "agent": "antigravity-preview-09-2026",
        "input": "Do useful work",
        "environment": "remote",
        "background": True,
        "store": True,
    }


def test_follow_up_uses_environment_and_previous_interaction_id() -> None:
    client = FakeClient()
    gateway = GeminiGateway("test-key", read_client=client, create_client=client)

    gateway.create_interaction(
        prompt="Continue",
        environment_id="env-existing",
        previous_interaction_id="int-previous",
    )

    assert client.interactions.create_args["environment"] == "env-existing"
    assert client.interactions.create_args["previous_interaction_id"] == "int-previous"
    assert "agent" in client.interactions.create_args


def test_follow_up_without_environment_is_rejected_before_network() -> None:
    client = FakeClient()
    gateway = GeminiGateway("test-key", read_client=client, create_client=client)

    try:
        gateway.create_interaction(prompt="Continue", previous_interaction_id="int-previous")
    except ValueError as exc:
        assert "Environment ID" in str(exc)
    else:
        raise AssertionError("A follow-up without an Environment must be rejected")
    assert client.interactions.create_args is None


def test_blank_prompt_is_rejected_before_network() -> None:
    client = FakeClient()
    gateway = GeminiGateway("test-key", read_client=client, create_client=client)
    try:
        gateway.create_interaction(prompt="  ")
    except ValueError as exc:
        assert "empty" in str(exc)
    else:
        raise AssertionError("An empty prompt must be rejected")
    assert client.interactions.create_args is None


def test_stream_reattaches_by_interaction_id_and_maps_text_events() -> None:
    client = FakeClient()
    gateway = GeminiGateway("test-key", read_client=client, create_client=client)

    events = list(gateway.stream_interaction("int-1"))

    assert client.interactions.get_calls == [{"id": "int-1", "stream": True}]
    assert all(isinstance(event, StreamEvent) for event in events)
    assert [event.text for event in events if event.text] == ["hello"]


def test_cancel_and_get_use_remote_interaction_id() -> None:
    client = FakeClient()
    gateway = GeminiGateway("test-key", read_client=client, create_client=client)

    result = gateway.cancel_interaction("int-7")
    snapshot = gateway.get_interaction("int-8")

    assert client.interactions.cancel_id == "int-7"
    assert result.status == "cancelled"
    assert snapshot.interaction_id == "int-8"
    assert client.interactions.get_calls[-1] == {"id": "int-8"}


def test_environment_list_follows_all_pages_and_uses_api_size_fields() -> None:
    client = FakeClient()
    gateway = GeminiGateway("test-key", read_client=client, create_client=client)

    environments = gateway.list_environments()

    assert client.environments.list_calls == [
        {"page_size": 1000, "page_token": None},
        {"page_size": 1000, "page_token": "next"},
    ]
    assert [(item.environment_id, item.size_bytes, item.file_count) for item in environments] == [
        ("env-1", 4096, 3),
        ("env-2", 0, 0),
    ]


def test_environment_get_delete_use_id() -> None:
    client = FakeClient()
    gateway = GeminiGateway("test-key", read_client=client, create_client=client)

    assert gateway.get_environment("env-3").environment_id == "env-3"
    gateway.delete_environment("env-3")
    assert client.environments.delete_id == "env-3"


def test_sdk_client_creation_pins_beta_api_and_disables_create_retries(monkeypatch) -> None:
    import google.genai

    calls = []

    class StubClient:
        def __init__(self, *, api_key, http_options):
            calls.append({"api_key": api_key, "http_options": http_options})
            self.interactions = FakeInteractions()
            self.environments = FakeEnvironments()

    monkeypatch.setattr(google.genai, "Client", StubClient)
    gateway = GeminiGateway("dummy-secret")
    gateway.create_interaction(prompt="test")

    assert len(calls) == 2
    assert calls[0]["http_options"]["api_version"] == "v1beta"
    assert calls[1]["http_options"]["api_version"] == "v1beta"
    assert calls[1]["http_options"]["retry_options"]["attempts"] == 1
    assert calls[0]["api_key"] == "dummy-secret"

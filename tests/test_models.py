from __future__ import annotations

from types import SimpleNamespace

from gemini_agent_console.models import (
    EnvironmentSummary,
    InteractionSnapshot,
    StreamEvent,
    is_terminal_status,
)


def test_environment_api_numeric_strings_are_normalized() -> None:
    summary = EnvironmentSummary.from_sdk(
        {"id": "env-1", "size_bytes": "2048", "file_count": "5", "status": "active"}
    )
    assert summary.environment_id == "env-1"
    assert summary.size_bytes == 2048
    assert summary.file_count == 5


def test_interaction_errors_are_projected_and_truncated() -> None:
    snapshot = InteractionSnapshot.from_sdk(
        SimpleNamespace(
            id="int-1",
            environment_id="env-1",
            status="failed",
            errors=[{"code": "RESOURCE_EXHAUSTED", "message": "x" * 2500}],
        )
    )
    assert snapshot.interaction_id == "int-1"
    assert snapshot.environment_id == "env-1"
    assert snapshot.errors[0].code == "RESOURCE_EXHAUSTED"
    assert len(snapshot.errors[0].message) == 2000


def test_stream_projection_keeps_user_facing_text_only() -> None:
    event = StreamEvent.from_sdk(
        {
            "event_type": "step.delta",
            "index": 2,
            "delta": {"type": "text", "text": "Visible answer"},
        }
    )
    assert event.event_type == "step.delta"
    assert event.index == 2
    assert event.text == "Visible answer"

    secret = StreamEvent.from_sdk(
        {
            "event_type": "step.delta",
            "delta": {"type": "thought_signature", "signature": "do-not-surface"},
        }
    )
    assert secret.text is None
    assert not hasattr(secret, "signature")


def test_terminal_status_detection_is_case_insensitive_and_covers_incomplete() -> None:
    assert is_terminal_status("COMPLETED")
    assert is_terminal_status("cancelled")
    assert is_terminal_status("INCOMPLETE")
    assert not is_terminal_status("in_progress")
    assert not is_terminal_status("requires_continuation")

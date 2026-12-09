from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


@dataclass(frozen=True, slots=True)
class EnvironmentSummary:
    environment_id: str
    status: str = "unknown"
    size_bytes: int | None = None
    file_count: int | None = None
    last_accessed: str | None = None

    @classmethod
    def from_sdk(cls, environment: Any) -> EnvironmentSummary:
        environment_id = _field(environment, "id")
        if not environment_id:
            raise ValueError("Environment response has no ID")
        return cls(
            environment_id=str(environment_id),
            status=str(_field(environment, "status", "unknown") or "unknown"),
            size_bytes=_as_int(_field(environment, "size_bytes")),
            file_count=_as_int(_field(environment, "file_count")),
            last_accessed=_field(environment, "last_accessed"),
        )


@dataclass(frozen=True, slots=True)
class InteractionError:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class InteractionSnapshot:
    interaction_id: str
    environment_id: str | None
    status: str
    output_text: str | None = None
    errors: tuple[InteractionError, ...] = ()

    @classmethod
    def from_sdk(cls, interaction: Any, *, fallback_id: str = "") -> InteractionSnapshot:
        interaction_id = _field(interaction, "id", fallback_id)
        if not interaction_id:
            raise ValueError("Interaction response has no ID")
        raw_errors = _field(interaction, "errors", None) or ()
        errors = tuple(
            InteractionError(
                code=str(_field(error, "code", "UNKNOWN") or "UNKNOWN"),
                message=str(_field(error, "message", "") or "")[:2000],
            )
            for error in raw_errors
        )
        environment_id = _field(interaction, "environment_id")
        return cls(
            interaction_id=str(interaction_id),
            environment_id=str(environment_id) if environment_id else None,
            status=str(_field(interaction, "status", "unknown") or "unknown"),
            output_text=_field(interaction, "output_text"),
            errors=errors,
        )


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """Small, safe event projection; thought signatures and summaries are discarded."""

    event_type: str
    interaction_id: str | None = None
    status: str | None = None
    step_type: str | None = None
    delta_type: str | None = None
    text: str | None = None
    index: int | None = None

    @classmethod
    def from_sdk(cls, event: Any) -> StreamEvent:
        event_type = str(_field(event, "event_type", "unknown") or "unknown")
        interaction = _field(event, "interaction")
        interaction_id = _field(event, "interaction_id") or _field(interaction, "id")
        status = _field(event, "status") or _field(interaction, "status")
        step = _field(event, "step")
        step_type = _field(step, "type")
        delta = _field(event, "delta")
        delta_type = _field(delta, "type")
        text: str | None = None
        if delta_type == "text":
            text = _field(delta, "text")
        index = _as_int(_field(event, "index"))
        return cls(
            event_type=event_type,
            interaction_id=str(interaction_id) if interaction_id else None,
            status=str(status) if status else None,
            step_type=str(step_type) if step_type else None,
            delta_type=str(delta_type) if delta_type else None,
            text=str(text) if text is not None else None,
            index=index,
        )


def is_terminal_status(status: str | None) -> bool:
    return (status or "").casefold() in {
        "completed",
        "failed",
        "cancelled",
        "expired",
        "incomplete",
    }

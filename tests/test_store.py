from __future__ import annotations

import pytest

from gemini_agent_console.store import SQLiteStore


def test_store_keeps_only_local_ids_and_statuses() -> None:
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="agent-test", environment_id="env-1")
    local_id = store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.attach_remote_interaction(
        local_id,
        remote_id="int-1",
        environment_id="env-1",
        status="in_progress",
    )

    refreshed = store.get_conversation(conversation.conversation_id)
    assert refreshed is not None
    assert refreshed.environment_id == "env-1"
    assert refreshed.latest_interaction_id == "int-1"
    assert refreshed.status == "in_progress"

    conversation_columns = {
        row[1] for row in store._connection.execute("PRAGMA table_info(conversations)").fetchall()
    }
    interaction_columns = {
        row[1] for row in store._connection.execute("PRAGMA table_info(interactions)").fetchall()
    }
    assert not conversation_columns.intersection({"prompt", "output", "response", "transcript"})
    assert not interaction_columns.intersection({"prompt", "output", "response", "transcript"})
    store.close()


def test_latest_interaction_record_keeps_remote_pointer_for_recovery() -> None:
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="agent-test", environment_id="env-1")
    local_id = store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.attach_remote_interaction(
        local_id,
        remote_id="int-recover-me",
        environment_id="env-1",
        status="in_progress",
    )

    interaction = store.latest_interaction(conversation.conversation_id)
    assert interaction is not None
    assert interaction.local_id == local_id
    assert interaction.remote_id == "int-recover-me"
    assert interaction.status == "in_progress"
    store.close()


def test_unresolved_or_ambiguous_interaction_blocks_chained_turn() -> None:
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="agent-test", environment_id="env-1")
    local_id = store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.mark_outcome_unknown(local_id)

    with pytest.raises(RuntimeError, match="unresolved Interaction"):
        store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.close()


def test_requires_continuation_blocks_next_turn_until_token_support_exists() -> None:
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="agent-test", environment_id="env-1")
    local_id = store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.attach_remote_interaction(
        local_id,
        remote_id="int-needs-continuation",
        environment_id="env-1",
        status="requires_continuation",
    )

    with pytest.raises(RuntimeError, match="unresolved Interaction"):
        store.begin_interaction(conversation.conversation_id, previous_id="int-needs-continuation")
    store.close()


def test_completed_interaction_allows_next_turn_and_updates_pointer() -> None:
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="agent-test", environment_id="env-1")
    first_local_id = store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.attach_remote_interaction(
        first_local_id, remote_id="int-1", environment_id="env-1", status="in_progress"
    )
    store.set_interaction_status(first_local_id, "completed")

    second_local_id = store.begin_interaction(conversation.conversation_id, previous_id="int-1")
    assert second_local_id != first_local_id
    refreshed = store.latest_conversation()
    assert refreshed is not None
    assert refreshed.latest_interaction_id == "int-1"
    assert refreshed.status == "creating"
    store.close()


def test_schema_never_contains_prompt_or_cloud_file_content() -> None:
    store = SQLiteStore(":memory:")
    tables = {
        row[0]
        for row in store._connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert tables == {"conversations", "interactions"}
    assert not any("file" in table or "content" in table for table in tables)
    store.close()


def test_database_file_is_created_under_explicit_app_data_path(tmp_path) -> None:
    path = tmp_path / "state.sqlite3"
    store = SQLiteStore(path)
    assert path.exists()
    assert store.latest_conversation() is None
    store.close()


def test_rejected_followup_preserves_completed_remote_chain():
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="test", environment_id="env")
    first = store.begin_interaction(conversation.conversation_id, None)
    store.attach_remote_interaction(
        first, remote_id="remote-1", environment_id="env", status="completed"
    )
    rejected = store.begin_interaction(conversation.conversation_id, "remote-1")
    store.mark_create_rejected(rejected)
    restored = store.get_conversation(conversation.conversation_id)
    assert restored.status == "completed"
    assert restored.latest_interaction_id == "remote-1"
    store.begin_interaction(conversation.conversation_id, "remote-1")
    store.close()

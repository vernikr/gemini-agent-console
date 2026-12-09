from __future__ import annotations

import pytest
from textual.widgets import Markdown

from gemini_agent_console.models import EnvironmentSummary, InteractionSnapshot, StreamEvent
from gemini_agent_console.store import SQLiteStore
from gemini_agent_console.tui import ConsoleApp
from gemini_agent_console.tui import PromptInput as Input


class FakeGateway:
    def __init__(self) -> None:
        self.create_calls = []
        self.stream_calls = []

    def create_interaction(self, **kwargs):
        self.create_calls.append(kwargs)
        return InteractionSnapshot(
            interaction_id="int-1",
            environment_id=kwargs.get("environment_id") or "env-1",
            status="in_progress",
        )

    def stream_interaction(self, interaction_id):
        self.stream_calls.append(interaction_id)
        return iter(
            [
                StreamEvent(event_type="step.delta", delta_type="text", text="Cloud response"),
                StreamEvent(
                    event_type="interaction.completed",
                    interaction_id=interaction_id,
                    status="completed",
                ),
            ]
        )

    def get_interaction(self, interaction_id):
        return InteractionSnapshot(
            interaction_id=interaction_id,
            environment_id="env-1",
            status="completed",
            output_text="Cloud response",
        )

    def cancel_interaction(self, interaction_id):
        return InteractionSnapshot(interaction_id, "env-1", "cancelled")

    def list_environments(self):
        return [EnvironmentSummary("env-1", "active", 2048, 2)]

    def get_environment(self, environment_id):
        return EnvironmentSummary(environment_id, "active", 2048, 2)

    def delete_environment(self, environment_id):
        return None


class AmbiguousCreateGateway(FakeGateway):
    def create_interaction(self, **kwargs):
        self.create_calls.append(kwargs)
        raise TimeoutError("Simulated lost create response")


class IncompleteGateway(FakeGateway):
    def create_interaction(self, **kwargs):
        self.create_calls.append(kwargs)
        return InteractionSnapshot(
            interaction_id="int-incomplete",
            environment_id=kwargs.get("environment_id") or "env-1",
            status="incomplete",
            output_text="Partial result",
        )


class RequiresContinuationGateway(FakeGateway):
    def create_interaction(self, **kwargs):
        self.create_calls.append(kwargs)
        return InteractionSnapshot(
            interaction_id="int-requires-continuation",
            environment_id=kwargs.get("environment_id") or "env-1",
            status="requires_continuation",
            output_text="More work is required",
        )


class ReattachingGateway(FakeGateway):
    def __init__(self) -> None:
        super().__init__()
        self.get_count = 0

    def get_interaction(self, interaction_id):
        self.get_count += 1
        status = "in_progress" if self.get_count == 1 else "completed"
        return InteractionSnapshot(
            interaction_id=interaction_id,
            environment_id="env-1",
            status=status,
            output_text="Cloud response" if status == "completed" else None,
        )


class ReplayOnReconnectGateway(FakeGateway):
    def __init__(self) -> None:
        super().__init__()
        self.get_count = 0

    def stream_interaction(self, interaction_id):
        self.stream_calls.append(interaction_id)
        if len(self.stream_calls) == 1:
            events = [
                StreamEvent(
                    event_type="step.delta",
                    delta_type="text",
                    text="The answer is ",
                )
            ]
        else:
            events = [
                StreamEvent(event_type="step.delta", delta_type="text", text="The "),
                StreamEvent(event_type="step.delta", delta_type="text", text="answer"),
                StreamEvent(event_type="step.delta", delta_type="text", text=" is "),
                StreamEvent(event_type="step.delta", delta_type="text", text="42"),
                StreamEvent(
                    event_type="interaction.completed",
                    interaction_id=interaction_id,
                    status="completed",
                ),
            ]
        return iter(events)

    def get_interaction(self, interaction_id):
        self.get_count += 1
        status = "completed" if self.get_count >= 3 else "in_progress"
        return InteractionSnapshot(
            interaction_id=interaction_id,
            environment_id="env-1",
            status=status,
            output_text="The answer is 42" if status == "completed" else None,
        )


@pytest.mark.asyncio
async def test_tui_mounts_with_cloud_only_notice_and_help_command() -> None:
    gateway = FakeGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        sources = [widget.source for widget in app.query(Markdown)]
        assert any("does not inspect your current folder" in source for source in sources)

        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = "/help"
        await pilot.press("enter")
        await pilot.pause()
        sources = [widget.source for widget in app.query(Markdown)]
        assert any("/new-chat" in source and "/cancel" in source for source in sources)
        assert gateway.create_calls == []
    store.close()


@pytest.mark.asyncio
async def test_tui_sends_prompt_and_streams_without_persisting_text() -> None:
    gateway = FakeGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = "Please do cloud work"
        await pilot.press("enter")
        await pilot.pause(0.2)

        conversation = store.latest_conversation()
        assert conversation is not None
        assert conversation.status == "completed"
        assert conversation.environment_id == "env-1"
        assert conversation.latest_interaction_id == "int-1"
        assert gateway.create_calls[0]["prompt"] == "Please do cloud work"
        assert gateway.stream_calls == ["int-1"]
        database_dump = "\n".join(store._connection.iterdump())
        assert "Please do cloud work" not in database_dump
        assert "Cloud response" not in database_dump
    store.close()


@pytest.mark.asyncio
async def test_ambiguous_create_is_not_retried_and_blocks_another_turn() -> None:
    gateway = AmbiguousCreateGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = "Run one cloud operation"
        await pilot.press("enter")
        await pilot.pause(0.2)

        conversation = store.latest_conversation()
        assert conversation is not None
        interaction = store.latest_interaction(conversation.conversation_id)
        assert interaction is not None
        assert interaction.status == "outcome_unknown"
        assert interaction.remote_id is None
        sources = [widget.source for widget in app.query(Markdown)]
        assert any("retried automatically" in source for source in sources)
        assert any("Check Gemini activity" in source for source in sources)

        app.query_one("#prompt", Input).value = "Do not send this as a second turn"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert len(gateway.create_calls) == 1
        refreshed = store.get_conversation(conversation.conversation_id)
        assert refreshed is not None
        assert refreshed.status == "outcome_unknown"

    store.close()


@pytest.mark.asyncio
async def test_incomplete_interaction_is_terminal_but_not_chainable() -> None:
    gateway = IncompleteGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = "Produce a bounded result"
        await pilot.press("enter")
        await pilot.pause(0.2)

        conversation = store.latest_conversation()
        assert conversation is not None
        assert conversation.status == "incomplete"
        interaction = store.latest_interaction(conversation.conversation_id)
        assert interaction is not None
        assert interaction.completed_at is not None
        assert gateway.stream_calls == []
        sources = [widget.source for widget in app.query(Markdown)]
        assert any("incomplete results" in source for source in sources)

        app.query_one("#prompt", Input).value = "Do not chain from incomplete output"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert len(gateway.create_calls) == 1

    store.close()


@pytest.mark.asyncio
async def test_create_with_requires_continuation_does_not_open_stream() -> None:
    gateway = RequiresContinuationGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = "Start a bounded task"
        await pilot.press("enter")
        await pilot.pause(0.2)

        conversation = store.latest_conversation()
        assert conversation is not None
        assert conversation.status == "requires_continuation"
        assert gateway.stream_calls == []
        assert len(gateway.create_calls) == 1
        sources = [widget.source for widget in app.query(Markdown)]
        assert any("continuation_token" in source for source in sources)
        assert any("More work is required" in source for source in sources)

        app.query_one("#prompt", Input).value = "/delete-env env-1"
        await pilot.press("enter")
        await pilot.pause()
        sources = [widget.source for widget in app.query(Markdown)]
        assert any("Type `y`" in source for source in sources)
        assert app._pending_delete_id == "env-1"

    store.close()


@pytest.mark.asyncio
async def test_requires_continuation_is_explained_but_deletion_is_user_controlled() -> None:
    gateway = FakeGateway()
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="agent-test", environment_id="env-1")
    local_id = store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.attach_remote_interaction(
        local_id,
        remote_id="int-needs-continuation",
        environment_id="env-1",
        status="requires_continuation",
    )
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = f"/continue {conversation.conversation_id}"
        await pilot.press("enter")
        await pilot.pause()

        sources = [widget.source for widget in app.query(Markdown)]
        assert any("continuation_token" in source for source in sources)
        assert gateway.create_calls == []
        assert gateway.stream_calls == []

        app.query_one("#prompt", Input).value = "/delete-env env-1"
        await pilot.press("enter")
        await pilot.pause()
        sources = [widget.source for widget in app.query(Markdown)]
        assert any("Type `y`" in source for source in sources)
        assert app._pending_delete_id == "env-1"

    store.close()


@pytest.mark.asyncio
async def test_conversations_command_shows_full_ids_for_resuming() -> None:
    gateway = FakeGateway()
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(
        agent_id="agent-test", environment_id="env-full-123456"
    )
    local_id = store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.attach_remote_interaction(
        local_id,
        remote_id="interaction-full-123456",
        environment_id="env-full-123456",
        status="completed",
    )
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = "/conversations"
        await pilot.press("enter")
        await pilot.pause()

        tables = [widget.source for widget in app.query(Markdown)]
        conversation_table = next(
            source for source in tables if conversation.conversation_id in source
        )
        assert "env-full-123456" in conversation_table
        assert "interaction-full-123456" in conversation_table

    store.close()


@pytest.mark.asyncio
async def test_reattach_suppresses_replayed_text_and_appends_only_new_suffix() -> None:
    gateway = ReplayOnReconnectGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    app.RECONNECT_DELAYS = ()  # Exercise explicit manual recovery separately.

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = "Answer from the cloud"
        await pilot.press("enter")
        await pilot.pause(0.2)

        conversation = store.latest_conversation()
        assert conversation is not None
        assert conversation.status == "in_progress"
        agent_sources = [
            widget.source
            for widget in app.query(Markdown)
            if widget.source.startswith("**Gemini Agent**")
        ]
        assert len(agent_sources) == 1
        assert "The answer is " in agent_sources[0]

        app.query_one("#prompt", Input).value = f"/continue {conversation.conversation_id}"
        await pilot.press("enter")
        await pilot.pause(0.2)

        refreshed = store.get_conversation(conversation.conversation_id)
        assert refreshed is not None
        assert refreshed.status == "completed"
        assert gateway.stream_calls == ["int-1", "int-1"]
        assert len(gateway.create_calls) == 1
        agent_sources = [
            widget.source
            for widget in app.query(Markdown)
            if widget.source.startswith("**Gemini Agent**")
        ]
        assert len(agent_sources) == 2
        rendered_outputs = "\n".join(agent_sources)
        assert rendered_outputs.count("The answer is ") == 1
        assert rendered_outputs.count("42") == 1

        database_dump = "\n".join(store._connection.iterdump())
        assert "The answer is" not in database_dump
        assert "'42'" not in database_dump

    store.close()


@pytest.mark.asyncio
async def test_tui_reattaches_to_an_unfinished_saved_interaction() -> None:
    gateway = ReattachingGateway()
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="agent-test", environment_id="env-1")
    local_id = store.begin_interaction(conversation.conversation_id, previous_id=None)
    store.attach_remote_interaction(
        local_id,
        remote_id="int-1",
        environment_id="env-1",
        status="in_progress",
    )
    app = ConsoleApp(gateway, store, agent_id="agent-test")

    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        await pilot.click("#prompt")
        app.query_one("#prompt", Input).value = f"/continue {conversation.conversation_id}"
        await pilot.press("enter")
        await pilot.pause(0.2)

        refreshed = store.get_conversation(conversation.conversation_id)
        assert refreshed is not None
        assert refreshed.status == "completed"
        assert gateway.stream_calls == ["int-1"]
        assert gateway.create_calls == []
        agent_sources = [
            widget.source
            for widget in app.query(Markdown)
            if widget.source.startswith("**Gemini Agent**")
        ]
        assert sum(source.count("Cloud response") for source in agent_sources) == 1
    store.close()


class PausedStreamGateway(FakeGateway):
    """Hold the stream open until the test (or cancellation) releases it."""

    def __init__(self):
        import threading

        super().__init__()
        self.release = threading.Event()
        self.cancelled = False

    def stream_interaction(self, interaction_id):
        yield StreamEvent(event_type="step.delta", delta_type="text", text="First fragment")
        if not self.release.wait(15):
            raise TimeoutError("Test did not release the stream")
        if not self.cancelled:
            yield StreamEvent(event_type="step.delta", delta_type="text", text=" and second")
        yield StreamEvent(
            event_type="interaction.cancelled" if self.cancelled else "interaction.completed",
            status="cancelled" if self.cancelled else "completed",
        )

    def get_interaction(self, interaction_id):
        return InteractionSnapshot(
            interaction_id,
            "env-1",
            "cancelled" if self.cancelled else "completed",
            output_text="First fragment" if self.cancelled else "First fragment and second",
        )

    def cancel_interaction(self, interaction_id):
        self.cancelled = True
        self.release.set()
        return self.get_interaction(interaction_id)


@pytest.mark.asyncio
async def test_stream_renders_before_completion_and_resize_remains_responsive():
    from textual.containers import VerticalScroll

    gateway = PausedStreamGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")
    try:
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.click("#prompt")
            prompt = app.query_one("#prompt", Input)
            prompt.value = "hello"
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert app._busy
            assert any("First fragment" in w.source for w in app.query(Markdown))
            assert not gateway.release.is_set()
            for width, height in [(50, 16), (120, 40), (80, 24)]:
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                transcript = app.query_one("#transcript", VerticalScroll)
                assert transcript.region.bottom <= prompt.region.y
                assert prompt.region.bottom <= height - 1
                assert transcript.size.height > 0
            prompt.value = "/help"
            await pilot.press("enter")
            await pilot.pause()
            assert any("/cancel" in w.source for w in app.query(Markdown))
            assert app._busy
            gateway.release.set()
            await app.workers.wait_for_complete()
            assert any("First fragment and second" in w.source for w in app.query(Markdown))
    finally:
        gateway.release.set()
        store.close()


@pytest.mark.asyncio
async def test_cancel_is_processed_while_stream_is_waiting():
    gateway = PausedStreamGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")
    try:
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.click("#prompt")
            app.query_one("#prompt", Input).value = "hello"
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert app._busy
            await pilot.press("ctrl+c")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert gateway.cancelled
            assert not app._busy
    finally:
        gateway.release.set()
        store.close()


@pytest.mark.asyncio
async def test_wheel_scroll_and_stream_updates_preserve_history_position():
    from textual import events
    from textual.containers import VerticalScroll

    store = SQLiteStore(":memory:")
    app = ConsoleApp(FakeGateway(), store, agent_id="agent-test")
    async with app.run_test(size=(80, 24)) as pilot:
        await app._begin_agent_message()
        await app._append_agent_text("\n\n".join(f"Line {i}" for i in range(100)))
        await pilot.pause()
        transcript = app.query_one("#transcript", VerticalScroll)
        transcript.scroll_end(animate=False)
        await pilot.pause()
        bottom = transcript.scroll_y
        assert bottom > 0
        transcript.post_message(
            events.MouseScrollUp(
                transcript,
                5,
                5,
                0,
                -1,
                0,
                False,
                False,
                False,
            )
        )
        await pilot.pause(0.3)
        assert transcript.scroll_y < bottom
        reading_position = transcript.scroll_y
        await app._append_agent_text("\n\nNew streamed fragment")
        await pilot.pause()
        assert transcript.scroll_y == reading_position
        await pilot.press("pageup")
        await pilot.pause()
        assert transcript.scroll_y < reading_position
    store.close()


@pytest.mark.asyncio
async def test_ctrl_p_opens_palette_from_input_and_during_active_stream():
    from textual.command import CommandPalette

    gateway = PausedStreamGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="agent-test")
    try:
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.click("#prompt")
            prompt = app.query_one("#prompt", Input)
            prompt.value = "draft message"
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert isinstance(app.screen, CommandPalette)
            await pilot.press("escape")
            await pilot.pause()
            assert prompt.value == "draft message"
            assert not gateway.create_calls
            await pilot.press("enter")
            await pilot.pause(0.2)
            assert app._busy
            await pilot.press("ctrl+p")
            await pilot.pause()
            assert isinstance(app.screen, CommandPalette)
            await pilot.press("escape")
            gateway.release.set()
            await app.workers.wait_for_complete()
    finally:
        gateway.release.set()
        store.close()


class BulkDeleteGateway(FakeGateway):
    def __init__(self):
        super().__init__()
        self.deleted = []
        self.remote_status = "completed"
        self.fail = False

    def list_environments(self):
        return [EnvironmentSummary("env-1"), EnvironmentSummary("untracked-env")]

    def get_interaction(self, interaction_id):
        return InteractionSnapshot(interaction_id, "env-1", self.remote_status)

    def delete_environment(self, environment_id):
        if self.fail:
            raise RuntimeError("Simulated delete failure")
        self.deleted.append(environment_id)


def bulk_delete_store():
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="test", environment_id="env-1")
    local_id = store.begin_interaction(conversation.conversation_id, None)
    store.attach_remote_interaction(
        local_id, remote_id="int-1", environment_id="env-1", status="completed"
    )
    return store


@pytest.mark.asyncio
async def test_bulk_delete_requires_confirmation_and_includes_untracked_snapshot():
    gateway = BulkDeleteGateway()
    store = bulk_delete_store()
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._handle_command("/delete-all-env")
        assert not gateway.deleted
        token, candidates = app._pending_delete_all
        assert candidates == ("env-1", "untracked-env")
        app._environment_id = "env-1"
        app._conversation = store.latest_conversation()
        await app._handle_command(f"/confirm-delete-all {token}")
        assert gateway.deleted == ["env-1", "untracked-env"]
        assert app._environment_id is None
        assert app._conversation is None
        await app._handle_command(f"/confirm-delete-all {token}")
        assert gateway.deleted == ["env-1", "untracked-env"]
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["in_progress", "requires_continuation", "unknown"])
async def test_bulk_delete_ignores_interaction_status_after_explicit_confirmation(status):
    gateway = BulkDeleteGateway()
    store = bulk_delete_store()
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._handle_command("/delete-all-env")
        token, _ = app._pending_delete_all
        gateway.remote_status = status
        await app._handle_command(f"/confirm-delete-all {token}")
        assert gateway.deleted == ["env-1", "untracked-env"]
    store.close()


@pytest.mark.asyncio
async def test_bulk_delete_wrong_token_allows_busy_and_handles_failure():
    gateway = BulkDeleteGateway()
    store = bulk_delete_store()
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._handle_command("/delete-all-env")
        await app._handle_command("/confirm-delete-all wrong")
        assert not gateway.deleted
        assert app._pending_delete_all is None
        app._busy = True
        await app._handle_command("/delete-all-env")
        assert app._pending_delete_all is not None
        token, _ = app._pending_delete_all
        gateway.fail = True
        await app._handle_command(f"/confirm-delete-all {token}")
        assert not gateway.deleted
        assert app._pending_delete_all is None
    store.close()


@pytest.mark.asyncio
async def test_prompt_is_focused_at_start_and_terminal_paste_does_not_submit():
    from textual import events

    gateway = FakeGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test() as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", Input)
        assert app.focused is prompt
        prompt.post_message(events.Paste("pasted message"))
        await pilot.pause()
        assert prompt.value == "pasted message"
        assert not gateway.create_calls
    store.close()


@pytest.mark.asyncio
async def test_mac_copy_and_paste_use_native_clipboard(monkeypatch):
    from types import SimpleNamespace

    from textual.document._document import Selection

    from gemini_agent_console import tui

    gateway = FakeGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout="native paste", returncode=0)

    async with app.run_test() as pilot:
        await pilot.pause()
        monkeypatch.setattr(tui.sys, "platform", "darwin")
        monkeypatch.setattr(tui.subprocess, "run", fake_run)
        prompt = app.query_one("#prompt", Input)
        prompt.value = "copy this"
        prompt.selection = Selection((0, 0), (0, len(prompt.value)))
        await pilot.press("super+c")
        await pilot.pause()
        assert calls[-1][0] == ["/usr/bin/pbcopy"]
        assert calls[-1][1]["input"] == "copy this"
        await pilot.press("super+v")
        await pilot.pause()
        assert calls[-1][0] == ["/usr/bin/pbpaste"]
        assert prompt.value == "native paste"
        assert not gateway.create_calls
    store.close()


@pytest.mark.asyncio
async def test_y_confirms_bulk_deletion_without_sending_prompt_and_n_cancels():
    gateway = BulkDeleteGateway()
    store = bulk_delete_store()
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test() as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", Input)
        prompt.value = "/delete-all-env"
        await pilot.press("enter")
        await pilot.pause()
        assert not gateway.deleted
        prompt.value = "n"
        await pilot.press("enter")
        await pilot.pause()
        assert app._pending_delete_all is None
        assert not gateway.deleted
        prompt.value = "/delete-all-env"
        await pilot.press("enter")
        await pilot.pause()
        prompt.value = "y"
        await pilot.press("enter")
        await pilot.pause()
        assert gateway.deleted == ["env-1", "untracked-env"]
        assert not gateway.create_calls
    store.close()


@pytest.mark.asyncio
async def test_mac_history_selection_auto_copies_to_system_clipboard(monkeypatch):
    from textual.containers import VerticalScroll
    from textual.selection import Selection
    from textual.widgets import Static

    from gemini_agent_console import tui

    store = SQLiteStore(":memory:")
    app = ConsoleApp(FakeGateway(), store, agent_id="test")
    copied = []
    async with app.run_test() as pilot:
        await pilot.pause()
        monkeypatch.setattr(tui.sys, "platform", "darwin")
        monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
        widget = Static("Selected transcript text")
        await app.query_one("#transcript", VerticalScroll).mount(widget)
        await pilot.pause()
        app.screen.selections = {widget: Selection(None, None)}
        await pilot.pause(0.3)
        assert copied and "Selected transcript text" in copied[-1]
        copied.clear()
        await pilot.press("f6")
        await pilot.pause()
        assert copied and "Selected transcript text" in copied[-1]
    store.close()


@pytest.mark.asyncio
async def test_command_suggestions_filter_navigate_complete_without_executing():
    from textual.widgets import OptionList

    gateway = FakeGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", Input)
        prompt.value = "/delete"
        await pilot.pause()
        menu = app.query_one("#commands", OptionList)
        assert menu.display
        assert app._completion_matches == ["/delete-env", "/delete-all-env"]
        await pilot.press("down", "tab")
        await pilot.pause()
        assert prompt.value == "/delete-all-env"
        assert app._pending_delete_all is None
        assert not gateway.create_calls
        await pilot.press("escape")
        await pilot.pause()
        assert not menu.display
        prompt.value = "ordinary text"
        await pilot.pause()
        assert not menu.display
        prompt.value = "/de"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert prompt.value == "/delete-env "
        assert app._pending_delete_id is None
    store.close()


class PausedListGateway(FakeGateway):
    def __init__(self):
        import threading

        super().__init__()
        self.release = threading.Event()
        self.fail = False

    def list_environments(self):
        if not self.release.wait(15):
            raise TimeoutError("Test did not release the list")
        if self.fail:
            raise RuntimeError("Simulated network error")
        return super().list_environments()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_global_progress_animates_while_command_waits_and_clears_afterward(fail):
    from textual.widgets import Static

    gateway = PausedListGateway()
    gateway.fail = fail
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    try:
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.pause()
            app.query_one("#prompt", Input).value = "/env"
            await pilot.press("enter")
            await pilot.pause(0.2)
            progress = app.query_one("#progress", Static)
            assert app._activities
            first = str(progress.render())
            assert "/env" in first
            await pilot.resize_terminal(90, 30)
            await pilot.pause(0.3)
            assert str(progress.render()) != first
            assert app._command_running
            gateway.release.set()
            await app.workers.wait_for_complete()
            assert not app._activities
            assert not app._command_running
            assert "Ready" in str(progress.render())
    finally:
        gateway.release.set()
        store.close()


@pytest.mark.asyncio
async def test_multiline_prompt_grows_wraps_shrinks_and_keeps_history_visible():
    from textual.containers import VerticalScroll

    gateway = FakeGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test(size=(80, 30)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", Input)
        assert prompt.region.height == 3
        await pilot.press("a", "shift+enter", "b")
        await pilot.pause()
        assert prompt.value == "a\nb"
        assert prompt.region.height == 4
        assert not gateway.create_calls
        await pilot.press("up")
        assert prompt.cursor_location[0] == 0
        prompt.value = "wrap " * 100
        await pilot.pause()
        assert 3 < prompt.region.height <= 10
        assert app.query_one("#transcript", VerticalScroll).size.height > 0
        await pilot.resize_terminal(50, 18)
        await pilot.pause()
        assert prompt.region.height <= 6
        prompt.value = "short"
        await pilot.pause()
        assert prompt.region.height == 3
        await pilot.press("enter")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        assert gateway.create_calls[0]["prompt"] == "short"
    store.close()


@pytest.mark.asyncio
async def test_use_number_resolves_last_displayed_list_and_rejects_invalid_number():
    store = SQLiteStore(":memory:")
    app = ConsoleApp(FakeGateway(), store, agent_id="test")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app._handle_command("/use 1")
        assert app._environment_id is None
        await app._handle_command("/env")
        assert app._environment_choices == ("env-1",)
        await app._handle_command("/use 1")
        assert app._environment_id == "env-1"
        await app._handle_command("/use 2")
        assert app._environment_id == "env-1"
    store.close()


def test_compact_environment_timestamps_and_numbered_table():
    from gemini_agent_console.tui import _compact_time, _environment_table

    assert _compact_time(None) == "—"
    assert _compact_time("not-a-date") == "—"
    formatted = _compact_time("2026-12-09T17:37:03.333539+00:00")
    assert len(formatted) == 14
    assert ".333539" not in formatted
    table = _environment_table([EnvironmentSummary("env-1", last_accessed=None)])
    assert "| 1 | `env\\-1`" in table
    assert "Last accessed (local)" in table


@pytest.mark.asyncio
async def test_completed_turn_rings_once_but_unconfirmed_status_does_not():
    store = SQLiteStore(":memory:")
    app = ConsoleApp(FakeGateway(), store, agent_id="test")
    bells = []
    app.bell = lambda: bells.append(True)
    async with app.run_test() as pilot:
        await pilot.pause()
        app._notify_turn_finished("unconfirmed", "in_progress")
        assert not bells
        app.query_one("#prompt", Input).value = "hello"
        await pilot.press("enter")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        assert len(bells) == 1
        app._notify_turn_finished("int-1", "completed")
        assert len(bells) == 1
    store.close()


class RejectedCreateGateway(FakeGateway):
    def create_interaction(self, **kwargs):
        from test_errors import APIError

        self.create_calls.append(kwargs)
        raise APIError(429, "Project environment storage quota exceeded. secret-prompt-echo")


@pytest.mark.asyncio
async def test_create_rejection_shows_reason_and_allows_only_manual_retry():
    gateway = RejectedCreateGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test() as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", Input)
        prompt.value = "hello"
        await pilot.press("enter")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        text = "\n".join(w.source for w in app.query(Markdown))
        assert "HTTP 429" in text
        assert "Environment storage quota exceeded" in text
        assert "secret-prompt-echo" not in text
        assert len(gateway.create_calls) == 1
        assert store.latest_conversation().status == "idle"
        prompt.value = "manual retry"
        await pilot.press("enter")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        assert len(gateway.create_calls) == 2
    store.close()


@pytest.mark.asyncio
async def test_ambiguous_create_followup_explains_local_block_without_literal_newlines():
    gateway = AmbiguousCreateGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    async with app.run_test() as pilot:
        await pilot.pause()
        for message in ("hello", "again"):
            app.query_one("#prompt", Input).value = message
            await pilot.press("enter")
            await pilot.pause(0.2)
            await app.workers.wait_for_complete()
        text = "\n".join(w.source for w in app.query(Markdown))
        assert "Turn blocked by local conversation state" in text
        assert r"\n\n> Client error" not in text
        assert "No new request was sent" in text
        assert len(gateway.create_calls) == 1
    store.close()


@pytest.mark.asyncio
async def test_eof_reconnects_same_interaction_without_create_or_replayed_text():
    gateway = ReplayOnReconnectGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    app.RECONNECT_DELAYS = (0.01, 0.01)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#prompt", Input).value = "hello"
        await pilot.press("enter")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        assert len(gateway.create_calls) == 1
        assert gateway.stream_calls == ["int-1", "int-1"]
        text = "\n".join(w.source for w in app.query(Markdown))
        assert text.count("The answer is 42") == 1
        assert store.latest_conversation().status == "completed"
        assert not app._busy
    store.close()


class StreamRetryGateway(FakeGateway):
    def __init__(self, code=None, forever=False):
        super().__init__()
        self.code = code
        self.forever = forever

    def get_interaction(self, interaction_id):
        return InteractionSnapshot(interaction_id, "env-1", "in_progress")

    def stream_interaction(self, interaction_id):
        self.stream_calls.append(interaction_id)
        if len(self.stream_calls) == 1 or self.forever:
            if self.code:
                error = RuntimeError("synthetic transport error")
                error.code = self.code
                raise error
            raise ConnectionError("synthetic connection reset")
        return iter(
            [
                StreamEvent(event_type="interaction.created"),
                StreamEvent(event_type="step.delta", delta_type="text", text="Recovered"),
                StreamEvent(event_type="interaction.completed", status="completed"),
            ]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [None, 429, 503])
async def test_transient_stream_failures_retry_reads_only(code):
    gateway = StreamRetryGateway(code=code)
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    app.RECONNECT_DELAYS = (0.01,)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#prompt", Input).value = "hello"
        await pilot.press("enter")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        assert len(gateway.create_calls) == 1
        assert gateway.stream_calls == ["int-1", "int-1"]
        assert store.latest_conversation().status == "completed"
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("code, attempts", [(403, 1), (None, 3)])
async def test_reconnect_stops_on_permission_error_or_retry_limit(code, attempts):
    gateway = StreamRetryGateway(code=code, forever=True)
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    app.RECONNECT_DELAYS = (0.01, 0.01)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#prompt", Input).value = "hello"
        await pilot.press("enter")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        assert len(gateway.create_calls) == 1
        assert len(gateway.stream_calls) == attempts
        assert not app._busy
        assert any("Automatic reconnect stopped" in w.source for w in app.query(Markdown))
    store.close()


@pytest.mark.asyncio
async def test_reattached_connected_stream_does_not_keep_reconnecting_label():
    from textual.widgets import Static

    gateway = PausedStreamGateway()
    store = SQLiteStore(":memory:")
    conversation = store.create_conversation(agent_id="test", environment_id="env-1")
    local_id = store.begin_interaction(conversation.conversation_id, None)
    store.attach_remote_interaction(
        local_id, remote_id="int-1", environment_id="env-1", status="in_progress"
    )
    # First manual status check must report in_progress, not this fixture's completed snapshot.
    original = gateway.get_interaction
    gateway.get_interaction = lambda iid: (
        original(iid)
        if gateway.release.is_set()
        else InteractionSnapshot(iid, "env-1", "in_progress")
    )
    app = ConsoleApp(gateway, store, agent_id="test")
    try:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#prompt", Input).value = "/continue"
            await pilot.press("enter")
            await pilot.pause(0.3)
            progress = str(app.query_one("#progress", Static).render())
            assert "Connected" in progress
            assert "last event" in progress
            assert "Reconnecting" not in progress
            gateway.release.set()
            await app.workers.wait_for_complete()
    finally:
        gateway.release.set()
        store.close()


@pytest.mark.asyncio
async def test_cancel_wakes_reconnect_backoff_without_reopening_stream():
    class WaitingGateway(FakeGateway):
        cancelled = False

        def get_interaction(self, interaction_id):
            return InteractionSnapshot(
                interaction_id, "env-1", "cancelled" if self.cancelled else "in_progress"
            )

        def stream_interaction(self, interaction_id):
            self.stream_calls.append(interaction_id)
            return iter([])

        def cancel_interaction(self, interaction_id):
            self.cancelled = True
            return self.get_interaction(interaction_id)

    gateway = WaitingGateway()
    store = SQLiteStore(":memory:")
    app = ConsoleApp(gateway, store, agent_id="test")
    app.RECONNECT_DELAYS = (30,)
    async with app.run_test() as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt", Input)
        prompt.value = "hello"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert app._retry_at is not None
        prompt.value = "/cancel"
        await pilot.press("enter")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        assert gateway.cancelled
        assert gateway.stream_calls == ["int-1"]
        assert len(gateway.create_calls) == 1
        assert store.latest_conversation().status == "cancelled"
    store.close()

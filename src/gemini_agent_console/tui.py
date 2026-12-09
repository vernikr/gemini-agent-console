from __future__ import annotations

import asyncio
import secrets
import shlex
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime
from functools import wraps
from typing import Any

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.message import Message
from textual.widgets import Footer, Header, Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from .errors import describe_error
from .formatting import format_bytes
from .github_auth import GitHubAuthError
from .models import EnvironmentSummary, InteractionSnapshot, StreamEvent, is_terminal_status
from .store import ConversationRecord, SQLiteStore

TERMINAL_CREATE_STATUSES = {"completed", "failed", "cancelled", "expired", "incomplete"}


COMMANDS = {
    "/help": "Show commands and shortcuts",
    "/env": "List cloud Environments",
    "/use": "Select Environment · /use <number or id>",
    "/new": "New Environment on the next message",
    "/new-chat": "New chat in the current Environment",
    "/continue": "Resume conversation · /continue [id]",
    "/conversations": "Show saved conversation IDs/statuses",
    "/cancel": "Request remote cancellation",
    "/github": "Show automatic GitHub access profile",
    "/delete-env": "Delete one Environment · /delete-env <id>",
    "/delete-all-env": "Delete ALL listed Environments · confirmation y/n",
}


def activity(label):
    """Track overlapping operations without pretending to know percent complete."""

    def decorate(method):
        @wraps(method)
        async def tracked(self, *args, **kwargs):
            token = object()
            self._activities[token] = (label, time.monotonic())
            self._render_progress()
            try:
                return await method(self, *args, **kwargs)
            finally:
                self._activities.pop(token, None)
                self._render_progress()

        return tracked

    return decorate


def _next_or_end(iterator: Iterator[Any]) -> tuple[bool, Any | None]:
    try:
        return True, next(iterator)
    except StopIteration:
        return False, None


def _strip_replayed_prefix(prefix: str, matched: int, incoming: str) -> tuple[str, int]:
    if matched >= len(prefix):
        return incoming, matched
    visible: list[str] = []
    for character in incoming:
        if matched < len(prefix) and character == prefix[matched]:
            matched += 1
        else:
            matched = len(prefix)
            visible.append(character)
    return "".join(visible), matched


class PromptInput(TextArea):
    class Submitted(Message):
        def __init__(self, input_widget, value: str):
            super().__init__()
            self.input = input_widget
            self.value = value

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, text: str) -> None:
        self.load_text(text)

    @property
    def cursor_position(self) -> int:
        row, column = self.cursor_location
        return sum(len(line) + 1 for line in self.text.split("\n")[:row]) + column

    @cursor_position.setter
    def cursor_position(self, offset: int) -> None:
        before = self.text[:offset].split("\n")
        self.move_cursor((len(before) - 1, len(before[-1])))

    def action_newline(self) -> None:
        result = self.replace("\n", *self.selection)
        self.move_cursor(result.end_location)

    def action_submit(self) -> None:
        self.post_message(self.Submitted(self, self.text))

    def fit_height(self) -> None:
        # Wrapped-document height accounts for wide Unicode and explicit newlines.
        available = max(1, self.app.size.height // 3 - 2)
        self.styles.height = min(max(1, self.wrapped_document.height), available) + 2

    def on_resize(self, event: events.Resize) -> None:
        self.call_after_refresh(self.fit_height)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        self.call_after_refresh(self.fit_height)

    async def _on_paste(self, event: events.Paste) -> None:
        event.stop()
        event.prevent_default()
        await super()._on_paste(event)

    async def action_paste(self) -> None:
        # Terminal.app sends Cmd-V as a Paste event. Other terminals may forward
        # super+v: use the real macOS clipboard instead of Textual's private one.
        if sys.platform == "darwin":
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["/usr/bin/pbpaste"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=True,
                )
            except OSError, subprocess.SubprocessError:
                self.app.notify("Could not read the macOS clipboard", severity="warning")
                return
            result = self.replace(result.stdout, *self.selection)
            self.move_cursor(result.end_location)
        else:
            super().action_paste()

    BINDINGS = [
        Binding("enter", "submit", "Send", show=False, priority=True),
        Binding("shift+enter", "newline", "New line", show=False),
        Binding("ctrl+j", "newline", "New line", show=False),
        Binding("super+v", "paste", "Paste", show=False),
        Binding("tab", "complete_command", "Complete", show=False),
        Binding("up", "previous_command", "Previous command", show=False),
        Binding("down", "next_command", "Next command", show=False),
        Binding("escape", "hide_commands", "Close suggestions", show=False),
    ]

    def action_complete_command(self) -> None:
        self.app.complete_command()

    def action_previous_command(self) -> None:
        if self.app.query_one("#commands", OptionList).display:
            self.app.move_command(-1)
        else:
            self.action_cursor_up()

    def action_next_command(self) -> None:
        if self.app.query_one("#commands", OptionList).display:
            self.app.move_command(1)
        else:
            self.action_cursor_down()

    def action_hide_commands(self) -> None:
        self.app.query_one("#commands", OptionList).display = False


class ConsoleApp(App[None]):
    RECONNECT_DELAYS = (2, 4, 8, 15, 30, 30, 30, 30)
    AUTO_FOCUS = "#prompt"
    TITLE = "Gemini Agent Console"
    SUB_TITLE = "Managed Agents · Cloud Environments"
    CSS = """
    Screen { layout: vertical; }
    #status { height: 1; padding: 0 1; background: $panel; color: $text; }
    #transcript { height: 1fr; min-height: 1; border: round $accent; padding: 0 1;
                  overflow-x: hidden; overflow-y: auto; scrollbar-gutter: stable;
                  scrollbar-size: 1 1; }
    #transcript Markdown { height: auto; margin: 0 0 1 0; }
    #progress { height: 1; padding: 0 1; color: $accent; }
    #commands { height: auto; max-height: 7; margin: 0 1; border: round $accent; }
    #command-hint { height: 1; padding: 0 1; color: $text-muted; }
    #prompt { height: 3; min-height: 3; margin: 0 1; border: round $accent;
              scrollbar-size: 1 1; }
    """
    BINDINGS = [
        Binding("ctrl+p", "command_palette", "Commands", priority=True),
        Binding("super+c", "copy_selection", "Copy", show=False, priority=True),
        Binding("f6", "copy_selection", "Copy selection", priority=True),
        ("ctrl+c", "interrupt", "Cancel turn / quit"),
        ("ctrl+q", "quit", "Quit"),
        Binding("pageup", "history_up", "History up", priority=True),
        Binding("pagedown", "history_down", "History down", priority=True),
    ]

    def __init__(self, gateway: Any, store: SQLiteStore, *, agent_id: str) -> None:
        super().__init__()
        self.gateway = gateway
        self.store = store
        self.agent_id = agent_id
        self._conversation: ConversationRecord | None = None
        self._environment_id: str | None = None
        self._busy = False
        self._active_local_id: str | None = None
        self._active_interaction_id: str | None = None
        self._active_markdown: Markdown | None = None
        self._interaction_output_text: dict[str, str] = {}
        self._pending_delete_id: str | None = None
        self._pending_delete_all: tuple[str, tuple[str, ...]] | None = None
        self._cancel_requested = False
        self._selection_copy_timer = None
        self._activities: dict[object, tuple[str, float]] = {}
        self._command_running = False
        self._completion_matches: list[str] = []
        self._environment_choices: tuple[str, ...] = ()
        self._notified_turns: set[str] = set()
        self._stream_phase = "Connecting to stream"
        self._last_stream_event: float | None = None
        self._retry_at: float | None = None
        self._reconnect_wakeup = asyncio.Event()

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Starting…", id="status")
        yield Static("Ready", id="progress")
        yield VerticalScroll(id="transcript")
        yield OptionList(id="commands")
        yield Static(
            "/ commands · ↑/↓ choose · Tab complete · Enter send · Shift-Enter newline",
            id="command-hint",
        )
        yield PromptInput(placeholder="Message or / command · /help · /delete-all-env", id="prompt")
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#commands", OptionList).display = False
        self.set_interval(0.1, self._render_progress)
        self.watch(self.screen, "selections", self._selection_changed, init=False)
        await self._say(
            "# Gemini Agent Console\n\n"
            "Agent work and working files stay in Google Cloud. This client does not inspect your "
            "current folder or upload local files.\n\n"
            "Type a message to start a new cloud Environment, or use `/help`.\n"
            "Commands: `/env`, `/use <environment-id>`, `/new`, `/new-chat`, `/continue`, "
            "`/conversations`, `/cancel`, `/delete-env <id>`, `/delete-all-env`.\n"
            "Type `/` for suggestions; use arrows and Tab to complete."
        )
        self._set_status("New cloud Environment · Gemini Managed Agent")
        if getattr(self.gateway, "github_profile", None):
            await self._say(
                "GitHub access enabled for all next turns (Git HTTPS + API). "
                "Existing network rules are preserved; profile attaches on next turn."
            )
        latest = self.store.latest_conversation()
        if latest:
            self._set_status(
                f"Ready · last conversation {latest.conversation_id[:8]} · use /continue to resume"
            )

    def copy_to_clipboard(self, text: str) -> None:
        if sys.platform != "darwin":
            super().copy_to_clipboard(text)
            return
        try:
            subprocess.run(
                ["/usr/bin/pbcopy"],
                input=text,
                text=True,
                timeout=2,
                check=True,
                capture_output=True,
            )
        except OSError, subprocess.SubprocessError:
            self.notify("Could not write to the macOS clipboard", severity="warning")
            return
        self._clipboard = text

    def _selection_changed(self) -> None:
        # Terminal.app may consume Cmd-C before it reaches the TUI. Copy the
        # application selection after it settles, without reading the clipboard.
        if sys.platform != "darwin":
            return
        if self._selection_copy_timer is not None:
            self._selection_copy_timer.stop()
        self._selection_copy_timer = self.set_timer(0.15, self._copy_history_selection)

    def _copy_history_selection(self) -> None:
        selected = self.screen.get_selected_text()
        if selected:
            self.copy_to_clipboard(selected)

    def action_copy_selection(self) -> None:
        selected = self.screen.get_selected_text()
        if not selected and isinstance(self.focused, PromptInput):
            selected = self.focused.selected_text
        if selected:
            self.copy_to_clipboard(selected)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id != "prompt":
            return
        value = event.text_area.text
        menu = self.query_one("#commands", OptionList)
        self._completion_matches = [
            command
            for command in COMMANDS
            if value.startswith("/") and " " not in value and command.startswith(value)
        ]
        menu.clear_options()
        for command in self._completion_matches:
            menu.add_option(Option(f"{command}  —  {COMMANDS[command]}", id=command))
        menu.display = bool(self._completion_matches)
        if self._completion_matches:
            menu.highlighted = 0

    def move_command(self, delta: int) -> None:
        menu = self.query_one("#commands", OptionList)
        if menu.display and self._completion_matches:
            menu.highlighted = ((menu.highlighted or 0) + delta) % len(self._completion_matches)
            menu.scroll_to_highlight()

    def complete_command(self) -> bool:
        menu = self.query_one("#commands", OptionList)
        if not menu.display or not self._completion_matches:
            return False
        command = self._completion_matches[menu.highlighted or 0]
        prompt = self.query_one("#prompt", PromptInput)
        prompt.value = command + (" " if command in {"/use", "/delete-env"} else "")
        prompt.cursor_position = len(prompt.value)
        menu.display = False
        prompt.focus()
        return True

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "commands":
            self.complete_command()

    def _render_progress(self) -> None:
        if not self.is_mounted or not self.screen_stack:
            return
        widgets = list(self.screen_stack[0].query("#progress"))
        if not widgets:
            return
        widget = widgets[0]
        if not self._activities:
            widget.update("Ready")
            return
        label, started = next(reversed(self._activities.values()))
        if self._busy and label in {"Agent turn", "Reconnecting"}:
            label = self._stream_phase
            if self._retry_at is not None:
                remaining = max(0, self._retry_at - time.monotonic())
                label += f" · retry in {remaining:.0f}s"
            elif self._last_stream_event is not None and label.startswith("Connected"):
                label += f" · last event {time.monotonic() - self._last_stream_event:.0f}s ago"
        elapsed = time.monotonic() - started
        frame = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(time.monotonic() * 10) % 10]
        extra = f" · {len(self._activities)} operations" if len(self._activities) > 1 else ""
        widget.update(f"{frame} {label} · {elapsed:.1f}s{extra}")

    async def on_prompt_input_submitted(self, event: PromptInput.Submitted) -> None:
        value = event.value.strip()
        if value.startswith("/") and value not in COMMANDS and " " not in value:
            if self.complete_command():
                return
        event.input.value = ""
        self.query_one("#commands", OptionList).display = False
        if self._command_running:
            self.notify("An operation is already running; please wait.")
            event.input.value = value
            return
        self._command_running = True
        self.run_worker(self._submit_value(value), group="commands", exit_on_error=False)

    async def _submit_value(self, value: str) -> None:
        try:
            await self._process_submission(value)
        except Exception as exc:
            await self._say(describe_error(exc).display())
        finally:
            self._command_running = False

    async def _process_submission(self, value: str) -> None:
        if not value:
            return
        if self._pending_delete_all is not None or self._pending_delete_id is not None:
            if value.casefold() in {"y", "n"}:
                if value.casefold() == "n":
                    self._pending_delete_all = None
                    self._pending_delete_id = None
                    await self._say("Deletion cancelled.")
                elif self._pending_delete_all is not None:
                    await self._confirm_all_environments_delete(self._pending_delete_all[0])
                elif self._pending_delete_id is not None:
                    await self._confirm_environment_delete(self._pending_delete_id[-6:])
                return
            # Any other input cancels pending confirmation; it is handled normally.
            self._pending_delete_all = None
            self._pending_delete_id = None
        if value.startswith(("/", ":")):
            await self._handle_command(value)
            return
        if self._busy:
            await self._say("A turn is already running. Use Ctrl-C or `/cancel`.")
            return
        self.run_worker(self._start_turn(value), group="interaction", exit_on_error=False)

    async def action_interrupt(self) -> None:
        if not self._busy:
            self.exit()
            return
        if not self._active_interaction_id:
            self._set_status(
                "Waiting for the create response; no remote Interaction ID to cancel yet."
            )
            return
        self.run_worker(self._cancel_active(), group="cancellation", exit_on_error=False)

    @activity("Agent turn")
    async def _start_turn(self, prompt: str) -> None:
        if self._busy:
            await self._say(
                "A turn is already running. Use Ctrl-C or `/cancel` to request cancellation."
            )
            return

        self._busy = True
        self._reconnect_wakeup.clear()
        self._stream_phase = "Creating Interaction"
        self._last_stream_event = None
        self._retry_at = None
        self._cancel_requested = False
        self._active_local_id = None
        self._active_interaction_id = None
        self._active_markdown = None
        await self._say(f"**You**\n\n{_escape_markdown(prompt)}")
        await self._begin_agent_message()
        self._set_status("Creating a background Interaction…")

        try:
            conversation = self._conversation
            if conversation is None:
                conversation = await asyncio.to_thread(
                    self.store.create_conversation,
                    agent_id=self.agent_id,
                    environment_id=self._environment_id,
                )
                self._conversation = conversation

            previous_id = conversation.latest_interaction_id
            if previous_id and conversation.status != "completed":
                raise RuntimeError(
                    "Only a completed Interaction can be used as previous_interaction_id. "
                    "Wait for completion or start `/new-chat` in the same Environment."
                )
            if hasattr(self.gateway, "check_environment_auth"):
                await asyncio.to_thread(
                    self.gateway.check_environment_auth, conversation.environment_id
                )
            local_id = await asyncio.to_thread(
                self.store.begin_interaction,
                conversation.conversation_id,
                previous_id,
            )
            self._active_local_id = local_id

            try:
                snapshot = await asyncio.to_thread(
                    self.gateway.create_interaction,
                    prompt=prompt,
                    environment_id=conversation.environment_id,
                    previous_interaction_id=previous_id,
                )
            except GitHubAuthError:
                await asyncio.to_thread(self.store.set_interaction_status, local_id, "failed")
                raise
            except Exception as exc:
                error = describe_error(exc)
                if error.rejected:
                    await asyncio.to_thread(self.store.mark_create_rejected, local_id)
                    await self._append_agent_text("\n\n" + error.display())
                    self._set_status("Request rejected · no automatic retry")
                else:
                    await asyncio.to_thread(self.store.mark_outcome_unknown, local_id)
                    await self._append_agent_text(
                        "\n\n" + error.display() + "\n\n"
                        "The create request did not return a confirmed result. "
                        "It was **not** retried automatically."
                    )
                    self._set_status("Create outcome unknown · automatic retry disabled")
                return

            self._active_interaction_id = snapshot.interaction_id
            if not snapshot.environment_id and not conversation.environment_id:
                try:
                    refreshed = await asyncio.to_thread(
                        self.gateway.get_interaction, snapshot.interaction_id
                    )
                    if refreshed.environment_id:
                        snapshot = refreshed
                except Exception:
                    pass

            await asyncio.to_thread(
                self.store.attach_remote_interaction,
                local_id,
                remote_id=snapshot.interaction_id,
                environment_id=snapshot.environment_id or conversation.environment_id,
                status=snapshot.status,
            )
            self._conversation = await asyncio.to_thread(
                self.store.get_conversation, conversation.conversation_id
            )
            if snapshot.environment_id:
                self._environment_id = snapshot.environment_id

            if snapshot.status in TERMINAL_CREATE_STATUSES:
                await self._finish_from_snapshot(local_id, snapshot)
                return
            if snapshot.status == "requires_continuation":
                await self._append_snapshot_details(snapshot)
                await self._show_requires_continuation()
                return

            self._set_status(f"Running · {snapshot.interaction_id}")
            await self._consume_stream(None, local_id, snapshot.interaction_id)
        except GitHubAuthError as exc:
            await self._say(_escape_markdown(str(exc)))
            self._set_status("GitHub profile check failed · no turn sent")
        except RuntimeError as exc:
            await self._handle_turn_error(exc)
        except Exception as exc:
            await self._handle_turn_error(exc)
        finally:
            self._busy = False
            self._active_local_id = None
            self._active_interaction_id = None
            self._active_markdown = None
            self._cancel_requested = False
            if self._conversation:
                refreshed = await asyncio.to_thread(
                    self.store.get_conversation, self._conversation.conversation_id
                )
                if refreshed:
                    self._conversation = refreshed

    async def _consume_stream(
        self,
        stream: Iterator[StreamEvent] | None,
        local_id: str,
        interaction_id: str,
        *,
        replay_prefix: str = "",
        check_status_first: bool = False,
    ) -> None:
        """Retry reads only, never create; retain the displayed text prefix in memory."""
        attempts = 0
        while True:
            self._retry_at = None
            self._stream_phase = "Connecting to stream"
            self._set_status(f"Connecting · {interaction_id}")
            fatal = False
            try:
                if check_status_first:
                    snapshot = await asyncio.to_thread(self.gateway.get_interaction, interaction_id)
                    check_status_first = False
                    if (
                        is_terminal_status(snapshot.status)
                        or snapshot.status == "requires_continuation"
                    ):
                        await self._finish_from_snapshot(local_id, snapshot)
                        if snapshot.status == "requires_continuation":
                            await self._show_requires_continuation()
                        return
                if stream is None:
                    stream = await asyncio.to_thread(
                        self.gateway.stream_interaction, interaction_id
                    )
                status = await self._consume_stream_once(
                    stream, local_id, interaction_id, replay_prefix=replay_prefix
                )
                if is_terminal_status(status) or status == "requires_continuation":
                    return
            except Exception as exc:
                error = describe_error(exc)
                fatal = (
                    error.http_code is not None
                    and 400 <= error.http_code < 500
                    and error.http_code not in {408, 429}
                )
                await asyncio.to_thread(self.store.mark_outcome_unknown, local_id)
                if fatal:
                    await self._append_agent_text("\n\n" + error.display())
            finally:
                if stream is not None:
                    close = getattr(stream, "close", None)
                    if close:
                        try:
                            await asyncio.to_thread(close)
                        except Exception:
                            pass
                stream = None
            if fatal or attempts >= len(self.RECONNECT_DELAYS):
                self._stream_phase = "Automatic reconnect stopped"
                self._set_status("Auto-reconnect stopped · use /continue to check the same run")
                await self._append_agent_text(
                    "\n\n> Automatic reconnect stopped. The cloud run may still be active. "
                    "Use `/continue` to check the same Interaction; the prompt was not resent."
                )
                return
            delay = self.RECONNECT_DELAYS[attempts]
            attempts += 1
            self._stream_phase = f"Disconnected · reconnect {attempts}/{len(self.RECONNECT_DELAYS)}"
            self._retry_at = time.monotonic() + delay
            self._set_status(f"Stream disconnected · retrying in {delay}s · same Interaction ID")
            try:
                try:
                    await asyncio.wait_for(self._reconnect_wakeup.wait(), timeout=delay)
                    self._reconnect_wakeup.clear()
                except TimeoutError:
                    pass
                # Reconcile before opening another stream (also detects remote cancellation).
                snapshot = await asyncio.to_thread(self.gateway.get_interaction, interaction_id)
                if (
                    is_terminal_status(snapshot.status)
                    or snapshot.status == "requires_continuation"
                ):
                    await self._finish_from_snapshot(local_id, snapshot)
                    if snapshot.status == "requires_continuation":
                        await self._show_requires_continuation()
                    return
            except Exception as exc:
                error = describe_error(exc)
                if (
                    error.http_code is not None
                    and 400 <= error.http_code < 500
                    and error.http_code not in {408, 429}
                ):
                    await self._append_agent_text("\n\n" + error.display())
                    self._set_status("Reconnect blocked by API · use /continue after resolving it")
                    return
            finally:
                self._retry_at = None
            replay_prefix = self._interaction_output_text.get(interaction_id, "")

    async def _consume_stream_once(
        self,
        stream: Iterator[StreamEvent],
        local_id: str,
        interaction_id: str,
        *,
        replay_prefix: str = "",
    ) -> str:
        reported_status: str | None = None
        replay_matched = 0
        while True:
            has_event, event = await asyncio.to_thread(_next_or_end, stream)
            if not has_event:
                break
            if not isinstance(event, StreamEvent):
                continue
            self._stream_phase = "Connected · listening"
            self._last_stream_event = time.monotonic()
            self._render_progress()
            if event.event_type == "interaction.created":
                self._set_status(f"Connected · {interaction_id}")
            if event.event_type == "step.start":
                if event.step_type == "thought":
                    self._set_status("Agent is working…")
                elif event.step_type:
                    self._set_status(f"Last agent step · {event.step_type}")
            elif event.event_type == "interaction.status_update" and event.status:
                self._set_status(f"Interaction · {event.status}")
                if is_terminal_status(event.status) or event.status == "requires_continuation":
                    reported_status = event.status
            elif event.event_type == "interaction.completed":
                reported_status = event.status or "completed"
            elif event.event_type in {"interaction.failed", "interaction.cancelled"}:
                reported_status = event.status or event.event_type.rsplit(".", 1)[-1]

            if event.text:
                text = event.text
                if replay_prefix:
                    text, replay_matched = _strip_replayed_prefix(
                        replay_prefix, replay_matched, text
                    )
                if text:
                    await self._append_interaction_text(interaction_id, text)
            if reported_status:
                break

        try:
            snapshot = await asyncio.to_thread(self.gateway.get_interaction, interaction_id)
            status = snapshot.status or "unknown"
            if (
                not is_terminal_status(status)
                and reported_status
                and (
                    is_terminal_status(reported_status)
                    or reported_status == "requires_continuation"
                )
            ):
                status = reported_status
            await asyncio.to_thread(self.store.set_interaction_status, local_id, status)
            await self._append_snapshot_details(snapshot)
            self._notify_turn_finished(interaction_id, status)
            if status == "requires_continuation":
                await self._show_requires_continuation()
            elif is_terminal_status(status):
                self._set_status(f"Finished · {status}")
                if status == "incomplete":
                    await self._append_agent_text(
                        "\n\n> The Interaction finished with incomplete results; it cannot be used "
                        "as the previous turn for a follow-up."
                    )
            else:
                self._set_status(
                    f"Stream ended · remote status {status} · automatic recovery scheduled"
                )
            return status
        except Exception as exc:
            if reported_status:
                await asyncio.to_thread(
                    self.store.set_interaction_status, local_id, reported_status
                )
                self._notify_turn_finished(interaction_id, reported_status)
                if reported_status == "requires_continuation":
                    await self._show_requires_continuation()
                else:
                    self._set_status(f"Stream ended · terminal status: {reported_status}")
            else:
                await asyncio.to_thread(self.store.mark_outcome_unknown, local_id)
                self._set_status(
                    f"Stream disconnected ({type(exc).__name__}) · "
                    "status not confirmed; no new turn sent"
                )
                error = describe_error(exc)
                if (
                    error.http_code is not None
                    and 400 <= error.http_code < 500
                    and error.http_code not in {408, 429}
                ):
                    raise
            return reported_status or "unknown"

    async def _append_snapshot_details(self, snapshot: InteractionSnapshot) -> None:
        if snapshot.output_text:
            await self._append_interaction_snapshot_output(
                snapshot.interaction_id, snapshot.output_text
            )
        if snapshot.errors:
            details = "\n".join(
                f"- `{error.code}`: {_escape_markdown(error.message)}" for error in snapshot.errors
            )
            await self._append_agent_text(f"\n\n**Interaction errors**\n\n{details}")

    async def _show_requires_continuation(self) -> None:
        self._set_status("Interaction requires a continuation token · not supported yet")
        await self._append_agent_text(
            "\n\n> Gemini requires a `continuation_token` to finish this Interaction. "
            "This console does not resume continuation tokens yet; do not chain another "
            "turn from it. Use `/new-chat` for a separate conversation or "
            "inspect Gemini activity."
        )

    async def _finish_from_snapshot(self, local_id: str, snapshot: InteractionSnapshot) -> None:
        await asyncio.to_thread(self.store.set_interaction_status, local_id, snapshot.status)
        await self._append_snapshot_details(snapshot)
        if snapshot.status == "incomplete":
            await self._append_agent_text(
                "\n\n> The Interaction finished with incomplete results; it cannot be used "
                "as the previous turn for a follow-up."
            )
        self._notify_turn_finished(snapshot.interaction_id, snapshot.status)
        self._set_status(f"Finished · {snapshot.status}")

    async def _handle_turn_error(self, exc: Exception) -> None:
        local_id = self._active_local_id
        interaction_id = self._active_interaction_id
        reconciled_status: str | None = None
        if local_id:
            if interaction_id:
                try:
                    snapshot = await asyncio.to_thread(self.gateway.get_interaction, interaction_id)
                except Exception:
                    snapshot = None
                if snapshot and (
                    is_terminal_status(snapshot.status)
                    or snapshot.status == "requires_continuation"
                ):
                    reconciled_status = snapshot.status
                    await asyncio.to_thread(
                        self.store.set_interaction_status, local_id, snapshot.status
                    )
                    await self._append_snapshot_details(snapshot)
                else:
                    await asyncio.to_thread(self.store.mark_outcome_unknown, local_id)
            else:
                await asyncio.to_thread(self.store.mark_outcome_unknown, local_id)

        if isinstance(exc, RuntimeError) and not local_id:
            # Local state checks have canonical explanations; do not echo arbitrary exceptions.
            await self._append_agent_text(
                "\n\n**Turn blocked by local conversation state**\n\n"
                "The previous Interaction is unresolved or cannot be chained. "
                "No new request was sent. Use /conversations to inspect its status; "
                "/continue can reconcile a known remote ID. If no ID was returned, "
                "check Gemini activity before starting a separate /new-chat."
            )
        else:
            await self._append_agent_text("\n\n" + describe_error(exc).display())
        if reconciled_status == "requires_continuation":
            await self._show_requires_continuation()
        elif reconciled_status:
            self._set_status(f"Remote status reconciled · {reconciled_status}")
        else:
            self._set_status(
                "Turn blocked · inspect /conversations"
                if not local_id
                else "Client error · remote outcome requires reconciliation"
            )

    @activity("Requesting cancellation")
    async def _cancel_active(self) -> None:
        interaction_id = self._active_interaction_id
        local_id = self._active_local_id
        if not interaction_id or not local_id:
            self._set_status("No confirmed remote Interaction ID to cancel.")
            return
        if self._cancel_requested:
            return
        self._cancel_requested = True
        self._set_status("Sending remote cancellation…")
        try:
            await asyncio.to_thread(self.gateway.cancel_interaction, interaction_id)
        except Exception as exc:
            self._set_status(
                f"Cancel request failed ({type(exc).__name__}); checking remote status…"
            )

        for attempt in range(90):
            try:
                snapshot = await asyncio.to_thread(self.gateway.get_interaction, interaction_id)
            except Exception as exc:
                self._set_status(
                    f"Cannot confirm cancel yet ({type(exc).__name__}); still checking…"
                )
                await asyncio.sleep(1)
                continue
            if is_terminal_status(snapshot.status):
                await asyncio.to_thread(
                    self.store.set_interaction_status, local_id, snapshot.status
                )
                self._reconnect_wakeup.set()
                self._set_status(f"Remote terminal status confirmed · {snapshot.status}")
                if snapshot.output_text:
                    await self._append_interaction_snapshot_output(
                        interaction_id, snapshot.output_text
                    )
                return
            self._set_status(
                f"Remote status: {snapshot.status} · waiting for terminal status ({attempt + 1}/90)"
            )
            await asyncio.sleep(1)

        self._set_status(
            "Cancellation not confirmed yet · the cloud Interaction may still be running"
        )
        await self._append_agent_text(
            "\n\n> Remote cancellation was requested, but no terminal status arrived "
            "within 90 seconds. Wait for `/continue` recovery before starting another turn."
        )

    @activity("Command")
    async def _handle_command(self, raw: str) -> None:
        try:
            parts = shlex.split(raw[1:])
        except ValueError as exc:
            await self._say(f"Command syntax error: {_escape_markdown(str(exc))}")
            return
        if not parts:
            await self._show_help()
            return
        command, *args = parts
        if self._activities:
            token = next(reversed(self._activities))
            self._activities[token] = (f"/{command}", time.monotonic())
            self._render_progress()
        command = command.casefold().replace("_", "-")
        if self._busy and command not in {
            "help",
            "h",
            "?",
            "github",
            "cancel",
            "delete-all-env",
            "confirm-delete-all",
            "delete-env",
            "confirm-delete",
        }:
            await self._say(
                "Wait for the active turn or cancel it before changing the selected Environment."
            )
            return

        if command in {"help", "h", "?"}:
            await self._show_help()
        elif command in {"env", "environments"}:
            if args and args[0] == "use" and len(args) == 2:
                await self._use_environment(args[1])
            else:
                await self._list_environments()
        elif command == "use" and len(args) == 1:
            await self._use_environment(args[0])
        elif command == "new":
            self._conversation = None
            self._environment_id = None
            await self._say("Next message will start a new remote Environment and conversation.")
            self._set_status("New cloud Environment")
        elif command in {"new-chat", "newchat"}:
            env_id = self._environment_id or (
                self._conversation.environment_id if self._conversation else None
            )
            if not env_id:
                await self._say("Choose an Environment with `/use <id>` first, or use `/new`.")
                return
            self._environment_id = env_id
            self._conversation = None
            await self._say(
                f"Next message starts a fresh conversation in Environment "
                f"`{_escape_markdown(env_id)}`. "
                "Cloud files are shared; previous chat history is not chained."
            )
            self._set_status(f"New conversation · Environment {env_id}")
        elif command in {"continue", "resume"}:
            await self._continue_conversation(args[0] if args else None)
        elif command in {"conversations", "chats"}:
            await self._list_conversations()
        elif command == "delete-all-env" and not args:
            await self._request_all_environments_delete()
        elif command == "confirm-delete-all" and len(args) == 1:
            await self._confirm_all_environments_delete(args[0])
        elif command == "delete-env" and len(args) == 1:
            await self._request_environment_delete(args[0])
        elif command == "confirm-delete" and len(args) == 1:
            await self._confirm_environment_delete(args[0])
        elif command == "github":
            profile = getattr(self.gateway, "github_profile", None)
            if profile:
                await self._say(
                    "GitHub access enabled for subsequent turns in new and existing Environments. "
                    f"Managed IDs: `{profile.git_credential_id}`, `{profile.api_credential_id}`. "
                    "No PAT is stored in this console. Current active turns are unchanged."
                )
            else:
                await self._say("GitHub access disabled. Run `uv run gma github setup` in a shell.")
        elif command == "cancel":
            await self._cancel_active()
        else:
            await self._say("Unknown command. Type `/help` for commands.")

    async def _list_environments(self) -> None:
        self._set_status("Loading Environments…")
        try:
            environments = await asyncio.to_thread(self.gateway.list_environments)
        except Exception as exc:
            self._set_status("Environment list failed")
            await self._say("Could not list Environments.\n\n" + describe_error(exc).display())
            return
        self._environment_choices = tuple(e.environment_id for e in environments)
        await self._say(_environment_table(environments))
        self._set_status(f"{len(environments)} Environment(s) · API-reported file metadata")

    async def _use_environment(self, environment_id: str) -> None:
        if environment_id.isdecimal():
            number = int(environment_id)
            if not 1 <= number <= len(self._environment_choices):
                await self._say("Unknown Environment number. Run `/env` and use `/use <number>`.")
                return
            environment_id = self._environment_choices[number - 1]
        self._set_status(f"Checking Environment {environment_id}…")
        try:
            environment = await asyncio.to_thread(self.gateway.get_environment, environment_id)
        except Exception as exc:
            self._set_status("Environment lookup failed")
            await self._say(
                f"Could not load Environment `{_escape_markdown(environment_id)}` "
                "\n\n" + describe_error(exc).display()
            )
            return
        self._environment_id = environment.environment_id
        self._conversation = None
        await self._say(
            f"Selected Environment `{_escape_markdown(environment.environment_id)}` "
            f"({environment.status}, {format_bytes(environment.size_bytes)}, "
            f"{_format_count(environment.file_count, 'file')}). Use `/new-chat` to start a fresh "
            "conversation there, or `/continue <conversation-id>` to resume a saved one."
        )
        self._set_status(f"Environment {environment.environment_id} selected")

    async def _continue_conversation(self, conversation_id: str | None) -> None:
        if conversation_id:
            conversation = await asyncio.to_thread(self.store.get_conversation, conversation_id)
        else:
            conversation = await asyncio.to_thread(self.store.latest_conversation)
        if not conversation:
            await self._say(
                "No saved local conversation pointer found. Use `/new` or `/use <environment-id>`."
            )
            return
        if not conversation.environment_id:
            await self._say(
                "This saved conversation has no Environment ID. It cannot be continued safely; "
                "inspect the Gemini activity page before creating another turn."
            )
            return
        if not conversation.latest_interaction_id:
            await self._say(
                "This conversation has no confirmed remote Interaction to continue from. "
                "Its create outcome may be unknown; do not resubmit the prompt automatically."
            )
            return
        if conversation.status == "requires_continuation":
            await self._say(
                "Interaction "
                f"`{conversation.latest_interaction_id}` requires a `continuation_token`, "
                "which this console does not support yet. No follow-up will be sent. "
                "Use `/new-chat` for a separate context or inspect Gemini activity."
            )
            return

        if conversation.status == "completed":
            self._conversation = conversation
            self._environment_id = conversation.environment_id
            await self._say(
                f"Continuing conversation `{conversation.conversation_id}` in Environment "
                f"`{conversation.environment_id}` from completed Interaction "
                f"`{conversation.latest_interaction_id}`."
            )
            self._set_status(f"Conversation {conversation.conversation_id[:8]} · continue")
            return

        interaction = await asyncio.to_thread(
            self.store.latest_interaction, conversation.conversation_id
        )
        if not interaction or not interaction.remote_id:
            await self._say(
                f"Conversation `{conversation.conversation_id}` has status `{conversation.status}` "
                "but no confirmed remote Interaction ID. Check Gemini activity; the prompt will "
                "not be retried automatically."
            )
            return
        if conversation.status not in {
            "creating",
            "in_progress",
            "requires_action",
            "outcome_unknown",
        }:
            await self._say(
                f"The latest Interaction is `{conversation.status}`. Start `/new-chat` in this "
                "Environment rather than chaining from a non-completed Interaction."
            )
            return
        self.run_worker(
            self._reattach_interaction(conversation, interaction.local_id, interaction.remote_id),
            group="interaction",
            exit_on_error=False,
        )

    @activity("Reconnecting")
    async def _reattach_interaction(
        self, conversation: ConversationRecord, local_id: str, interaction_id: str
    ) -> None:
        if self._busy:
            await self._say("Another Interaction is already active in this console.")
            return
        self._conversation = conversation
        self._environment_id = conversation.environment_id
        self._busy = True
        self._active_local_id = local_id
        self._active_interaction_id = interaction_id
        self._active_markdown = None
        self._cancel_requested = False
        await self._say(
            f"Reattaching to Interaction `{interaction_id}`. Managed Agent streams may replay "
            "events from the beginning; only user-facing text is shown."
        )
        replay_prefix = self._interaction_output_text.get(interaction_id, "")
        await self._begin_agent_message(resumed=bool(replay_prefix))
        self._reconnect_wakeup.clear()
        self._stream_phase = "Checking remote status"
        self._last_stream_event = None
        self._retry_at = None
        self._set_status(f"Reattaching · {interaction_id}")
        try:
            await self._consume_stream(
                None,
                local_id,
                interaction_id,
                replay_prefix=replay_prefix,
                check_status_first=True,
            )
        except Exception as exc:
            await self._handle_turn_error(exc)
        finally:
            self._busy = False
            self._active_local_id = None
            self._active_interaction_id = None
            self._active_markdown = None
            self._cancel_requested = False
            refreshed = await asyncio.to_thread(
                self.store.get_conversation, conversation.conversation_id
            )
            if refreshed:
                self._conversation = refreshed

    async def _list_conversations(self) -> None:
        conversations = await asyncio.to_thread(self.store.list_conversations)
        if not conversations:
            await self._say("No local conversation pointers yet.")
            return
        lines = [
            "| Conversation ID | Environment | Last Interaction | Status |",
            "|---|---|---|---|",
        ]
        for conversation in conversations:
            lines.append(
                "| `{}` | `{}` | `{}` | {} |".format(
                    conversation.conversation_id,
                    conversation.environment_id or "—",
                    conversation.latest_interaction_id or "—",
                    conversation.status,
                )
            )
        await self._say("\n".join(lines) + "\n\nUse `/continue <full-conversation-id>` to resume.")

    async def _request_all_environments_delete(self) -> None:
        self._pending_delete_all = None
        self._pending_delete_id = None
        try:
            environments = await asyncio.to_thread(self.gateway.list_environments)
        except Exception as exc:
            await self._say(
                "Environment list failed. Nothing deleted.\n\n" + describe_error(exc).display()
            )
            return
        if not environments:
            await self._say("No Environments to delete.")
            return
        candidates = list(dict.fromkeys(e.environment_id for e in environments))
        await self._say(
            "## Delete ALL listed Environments\n\n"
            + _environment_table(environments)
            + f"\n\nWill request deletion of all {len(candidates)} Environments, "
            "including active and untracked ones. Interaction status is NOT checked. "
            "Running work and cloud files may be lost."
        )
        token = secrets.token_hex(4)
        self._pending_delete_all = (token, tuple(candidates))
        await self._say(
            "This permanently deletes cloud files in ALL listed Environments. "
            "Type `y` and press Enter to confirm, or `n` to cancel. "
            "New Environments will not be included."
        )

    @activity("Deleting Environments")
    async def _confirm_all_environments_delete(self, token: str) -> None:
        pending = self._pending_delete_all
        self._pending_delete_all = None
        if pending is None or not secrets.compare_digest(token, pending[0]):
            await self._say("Bulk confirmation did not match. Nothing was deleted; request again.")
            return
        deleted = 0
        for index, environment_id in enumerate(pending[1], 1):
            self._set_status(f"Deleting Environment {index}/{len(pending[1])} · {environment_id}")
            try:
                await asyncio.to_thread(self.gateway.delete_environment, environment_id)
            except Exception as exc:
                await self._say(
                    f"Delete failed for `{_escape_markdown(environment_id)}` "
                    "Not retried.\n\n" + describe_error(exc).display()
                )
                continue
            deleted += 1
            if self._environment_id == environment_id:
                self._environment_id = None
            if self._conversation and self._conversation.environment_id == environment_id:
                self._conversation = None
        await self._say(
            f"Bulk deletion finished: {deleted} deleted of {len(pending[1])} confirmed."
        )
        self._set_status("Bulk Environment deletion finished")

    async def _request_environment_delete(self, environment_id: str) -> None:
        self._set_status(f"Checking Environment {environment_id} before deletion…")
        try:
            environment = await asyncio.to_thread(self.gateway.get_environment, environment_id)
        except Exception as exc:
            self._set_status("Environment lookup failed")
            await self._say(
                "Could not load Environment; nothing was deleted.\n\n"
                + describe_error(exc).display()
            )
            return
        self._pending_delete_id = environment.environment_id
        await self._say(
            f"Delete Environment `{_escape_markdown(environment.environment_id)}`? "
            f"API-reported files: {format_bytes(environment.size_bytes)}, "
            f"{_format_count(environment.file_count, 'file')}.\n\n"
            f"This is destructive and cannot be undone. "
            "Type `y` and press Enter to confirm, or `n` to cancel."
        )
        self._set_status("Deletion pending explicit confirmation")

    @activity("Deleting Environment")
    async def _confirm_environment_delete(self, confirmation: str) -> None:
        environment_id = self._pending_delete_id
        if not environment_id or confirmation != environment_id[-6:]:
            await self._say(
                "Confirmation did not match a pending delete request. Nothing was deleted."
            )
            return
        self._pending_delete_id = None
        self._set_status(f"Deleting Environment {environment_id}…")
        try:
            await asyncio.to_thread(self.gateway.delete_environment, environment_id)
        except Exception as exc:
            self._set_status("Environment deletion failed")
            await self._say("Environment delete failed.\n\n" + describe_error(exc).display())
            return
        if self._environment_id == environment_id:
            self._environment_id = None
        if self._conversation and self._conversation.environment_id == environment_id:
            self._conversation = None
        await self._say(f"Environment `{_escape_markdown(environment_id)}` deleted.")
        self._set_status("Environment deleted")

    async def _show_help(self) -> None:
        await self._say(
            "## Commands\n\n"
            "- `/env` — list cloud Environments with API-reported size and file count.\n"
            "- `/use <number or id>` — select from the last `/env` list or by full ID.\n"
            "- `/new` — next message creates a new Environment and conversation.\n"
            "- `/new-chat` — next message creates a fresh conversation in the selected "
            "Environment.\n"
            "- `/continue [conversation-id]` — continue the latest or selected saved "
            "conversation.\n"
            "- `/conversations` — list locally saved IDs/statuses (no prompts or outputs).\n"
            "- `/delete-all-env` — delete ALL listed Environments after confirmation.\n"
            "- `/delete-env <id>` — inspect then request deletion; confirm with `y`.\n"
            "- `/github` — show automatic GitHub access profile.\n"
            "- `/cancel` or **Ctrl-C** — request remote cancellation and wait for "
            "terminal status.\n"
            "- **Ctrl-Q** — quit the TUI.\n\n"
            "A new prompt is never automatically resent after an ambiguous create request."
        )

    async def _begin_agent_message(self, *, resumed: bool = False) -> None:
        placeholder = ""
        self._active_markdown = Markdown(f"**Gemini Agent**\n\n{placeholder}")
        await self.query_one("#transcript", VerticalScroll).mount(self._active_markdown)
        self.query_one("#transcript", VerticalScroll).scroll_end(animate=False)

    async def _append_agent_text(self, text: str) -> None:
        if self._active_markdown is None:
            await self._say(text)
            return
        transcript = self.query_one("#transcript", VerticalScroll)
        follow = transcript.is_vertical_scroll_end
        await self._active_markdown.append(text)
        if follow:
            transcript.scroll_end(animate=False, immediate=False)

    async def _append_interaction_text(self, interaction_id: str, text: str) -> None:
        if not text:
            return
        await self._append_agent_text(text)
        self._interaction_output_text[interaction_id] = (
            self._interaction_output_text.get(interaction_id, "") + text
        )

    async def _append_interaction_snapshot_output(
        self, interaction_id: str, output_text: str
    ) -> None:
        previous = self._interaction_output_text.get(interaction_id, "")
        if not previous:
            unseen = output_text
        elif output_text.startswith(previous):
            unseen = output_text[len(previous) :]
        else:
            # A shorter or divergent snapshot is not safe to append after streamed text.
            unseen = ""
        await self._append_interaction_text(interaction_id, unseen)

    async def _say(self, markdown: str) -> None:
        transcript = self.query_one("#transcript", VerticalScroll)
        follow = transcript.is_vertical_scroll_end
        widget = Markdown(markdown)
        await transcript.mount(widget)
        if follow:
            transcript.scroll_end(animate=False, immediate=False)

    def on_resize(self, event: events.Resize) -> None:
        # Force a complete repaint after the terminal changes its cell geometry.
        self.refresh(layout=True, repaint=True)

    def action_history_up(self) -> None:
        self.query_one("#transcript", VerticalScroll).scroll_page_up(animate=False)

    def action_history_down(self) -> None:
        self.query_one("#transcript", VerticalScroll).scroll_page_down(animate=False)

    def _notify_turn_finished(self, interaction_id: str, status: str) -> None:
        if is_terminal_status(status) and interaction_id not in self._notified_turns:
            self._notified_turns.add(interaction_id)
            self.bell()

    def _set_status(self, message: str) -> None:
        if self.is_running:
            self.query_one("#status", Static).update(message)


def _environment_table(environments: list[EnvironmentSummary]) -> str:
    if not environments:
        return "No Environments returned by Gemini."
    lines = [
        "| # | Environment ID | Status | Files | API-reported size | Last accessed (local) |",
        "|---:|---|---|---:|---:|---|",
    ]
    for number, environment in enumerate(environments, 1):
        last_accessed = _compact_time(environment.last_accessed)
        lines.append(
            f"| {number} | `{_escape_markdown(environment.environment_id)}` | "
            f"{environment.status} | "
            f"{_format_count(environment.file_count, 'file')} | "
            f"{format_bytes(environment.size_bytes)} | {_escape_markdown(last_accessed)} |"
        )
    return "\n".join(lines)


def _compact_time(value: str | None) -> str:
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.strftime("%y-%m-%d %H:%M") + " ?"
        return parsed.astimezone().strftime("%y-%m-%d %H:%M")
    except ValueError:
        return "—"


def _format_count(value: int | None, singular: str) -> str:
    if value is None:
        return "—"
    noun = singular if value == 1 else f"{singular}s"
    return f"{value} {noun}"


def _escape_markdown(value: str) -> str:
    # Keep user-provided prompts and API metadata as text rather than Markdown controls.
    special = set(r"\\`*_{}[]()#+-.!>|~")
    return "".join(f"\\{character}" if character in special else character for character in value)

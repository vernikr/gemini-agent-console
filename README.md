# Gemini Agent Console

An early-stage, Gemini-only terminal console for Google Managed Agents and cloud Environments. The local program is an API client and TUI; agent execution and working files stay in Google's cloud Environment.

> **Status:** **89 mocked tests pass** on Python 3.15.2; Ruff 0.17.6 checks `py315` (lint and format-check), and GitHub Actions passes on `macos-15-intel`. A one-off live smoke test in disposable remote Environments verified create, background status, text-event mapping, completion, cancellation, and replay from `interaction.created`; all test Interactions and Environments were deleted. `/continue` deduplicates an already displayed text prefix in process memory. Because Managed Agent streams provide no event-ID cursor, this is best-effort, not exactly-once. Prompts and outputs are not persisted locally; ordinary CI makes no live Gemini API calls. See [`docs/design.md`](docs/design.md) for the accepted architecture and scope.

## Principles

- Fixed Gemini Developer API (`v1beta`) and the official `google-genai` SDK; no provider/model switcher or local model.
- No project-folder picker, `cwd` upload, local filesystem scan, attachments, or local shell/Git execution. Cloud GitHub authorization is available through managed credentials.
- Local SQLite stores only conversation/environment/Interaction identifiers and statuses. It never stores prompts, responses, or cloud working files.
- `Ctrl-C` during an active turn requests remote cancellation; closing the terminal alone is not treated as cancellation.
- An ambiguous create request is never automatically resubmitted.

## Requirements

- Python 3.15.x
- [`uv`](https://docs.astral.sh/uv/)
- A Gemini API key, supplied as `GEMINI_API_KEY` or available in macOS Keychain under service `ma-orchestrator`, account `GEMINI_API_KEY`.

## Run

```sh
uv tool install .
gma
```

Or from a checkout:

```sh
uv sync --extra dev
uv run gma
```

TUI commands: `/env`, `/use <environment-id>`, `/new`, `/new-chat`, `/continue [conversation-id]`, `/conversations`, `/delete-env <id>`, `/cancel`. `Ctrl-C` requests remote cancellation while a turn is active; `Ctrl-Q` exits. Deletion requires a second confirmation command.

To use a different Keychain service name, set `GMA_KEYCHAIN_SERVICE`. For local testing, `GEMINI_API_KEY` takes precedence over Keychain. Never commit keys or `.env` files.

## Current scope

The first increment provides the API adapter, streamed chat UI, local ID/status index, Environment list/use/delete, chaining from a completed Interaction, remote cancellation with status confirmation, and reattachment to a saved active Interaction. `incomplete` is terminal but cannot be chained; `requires_continuation` remains unresolved because the console does not yet handle its opaque continuation token. Since Managed Agent reconnect may replay from `interaction.created` without event-ID cursors, the console suppresses an already displayed text prefix in process memory; fixture tests cover replay split across different delta boundaries and final-snapshot deduplication. A live smoke on dedicated disposable remote Environments also confirmed the replay starts at `interaction.created`; all test Interactions and Environments were deleted. This is best-effort, not exactly-once, and no transcript is persisted. The current `v1beta` Interactions API reference exposes create, get-by-ID, cancel-by-ID, and delete-by-ID, but no list/search endpoint; if create returns no ID, the safe recovery is a manual Gemini activity check, with automatic resubmission disabled. Python 3.15 is the required runtime; the project targets 3.15.x, not 3.13. Ordinary CI has no live Gemini calls.

## Terminal interaction

Turns and reattachments run in Textual workers so incoming text can render while the
stream is open, and resize, cancellation and scrolling remain responsive. The transcript
follows new text only when already at the bottom; scrolling up preserves your reading
position. Use the mouse wheel or scrollbar in terminals with mouse reporting, or
Page Up / Page Down (Fn-Up / Fn-Down on a Mac keyboard). Apple Terminal may not forward
mouse-wheel events to the application; a mouse-reporting terminal such as iTerm2 is
needed for in-app wheel scrolling in that case. Resizing triggers a full layout/repaint.
Only text actually emitted by the API can be streamed: tool execution can have quiet
periods, and private thought summaries/signatures are not displayed.

Ctrl-P opens the command palette even when the message input has focus or a turn is running.

## Bulk Environment deletion

Use `/delete-all-env` to preview ALL API-listed Environments. After entering the
`y` followed by Enter, the client requests deletion of every Environment
in that fixed snapshot, including active, untracked, and unresolved ones. There are
no client-side Interaction-status checks or active-turn blocks for deletion. The same
policy applies to single-Environment deletion after confirmation. Running work and
cloud files may be permanently lost. The server may still reject a deletion; errors
are reported and the batch continues, without automatic retries. Newly created
Environments are not added to an already confirmed snapshot. Confirmations are single-use; `n` cancels. Any other input cancels the pending confirmation.

The message input is focused on startup. On macOS, application copy uses `pbcopy`
instead of OSC 52 (unsupported by Apple Terminal). If a terminal forwards Cmd-V,
the input explicitly reads `pbpaste`; otherwise Terminal's native Paste event is
accepted by the focused input. Clipboard content is not persisted or automatically
submitted. Cmd-C copies selected text, not the whole conversation. Ctrl-C remains
remote cancellation. Terminal-level key mappings can still intercept Cmd shortcuts.

On macOS, selecting transcript text automatically copies it to the system clipboard
after a short debounce. This handles Terminal.app consuming Cmd-C without forwarding
a key event to Textual. F6 explicitly copies the current selection as a fallback.
Both single and bulk deletion now ask for `y` + Enter (or `n` to cancel), with no
random token to copy. Clipboard writes happen only for selected text, never the
entire transcript.

## Progress and command completion

A persistent global activity line animates with the operation name and elapsed time
for agent turns, reattachment, commands, cancellation and deletion. Bulk deletion
also shows the current item count. This is an activity indicator, not a fabricated
completion percentage or proof that a remote agent is making useful progress.
Network commands run in Textual workers, leaving rendering, resize and input responsive.
Only one submitted command executes at a time; additional submissions are preserved
in the input with a notification instead of racing the in-flight command.

Type `/` to see command suggestions and descriptions, including `/delete-all-env`.
Type a prefix to filter, use Up/Down to select, Tab or a mouse click to complete,
and Escape to close. Enter on an incomplete command fills the selection without
executing it; Enter on the full command submits it. Destructive commands still
require the separate `y` + Enter confirmation.

## Input and Environment shortcuts

The multiline input grows with explicit newlines and soft-wrapped text, up to one
third of the terminal height, then scrolls internally. Enter sends; Shift-Enter or
Ctrl-J inserts a newline (some terminals cannot distinguish Shift-Enter from Enter;
use Ctrl-J in that case). Up/Down navigate the document unless command suggestions
are open. Existing clipboard paste preserves multiline text without submitting it.

`/env` numbers rows starting at 1; `/use 1` selects the first Environment from that
last displayed `/env` snapshot. Full IDs still work. Run `/env` before using numbers;
invalid numbers are rejected without changing selection. Last-access timestamps
are displayed in the client machine's local timezone as `YY-MM-DD HH:MM`.

Confirmed terminal turn statuses emit one terminal bell per Interaction per process,
including completion/failure/cancellation, but not an unconfirmed disconnection or
`requires_continuation`. Whether the bell is audible or visual depends on terminal
settings (enable Audible Bell in Terminal settings). Transcript and input scrollbars
are one cell wide.

## Automatic GitHub access

The global GitHub profile attaches managed credential references to every subsequent
Interaction created by this console, regardless of agent ID and whether the remote
Environment is new or reused via `/use`/conversation continuation. It does not change
already-running Interactions or agents launched by other clients.

Two managed credentials are used: `gma-github-git` injects Basic authentication for
`github.com` (base64 of `x-oauth-basic:PAT`); `gma-github-api` injects Bearer authentication
for `api.github.com`. Only IDs appear in Interaction payloads and the local
`github-profile.json`. No token is put in prompts, SQLite, Git URLs or sandbox files.
The egress proxy applies the actual authentication. The token's GitHub permissions,
repository access and branch protection still apply.

### One-time setup

Store a GitHub PAT in macOS Keychain, service `ma-orchestrator`, account `GH_TOKEN`
(or the configured `GMA_KEYCHAIN_SERVICE`). Alternatively supply `GH_TOKEN` or
`GITHUB_TOKEN` in the process environment. Do not put a token in shell command arguments.

```sh
uv run gma github setup
uv run gma github status
uv run gma
```

Setup registers the two managed secrets once, then saves only their IDs. Later launches
need only the Gemini key and this ID profile; they do not read the GitHub token again.
Existing active managed IDs are reused without updating their secrets; setup does NOT
rotate credentials and cannot read back or compare their write-only secret values.
Use `--git-id` and `--api-id` to choose different dedicated IDs if needed.

If credentials are already registered in the same Gemini project:

```sh
uv run gma github enable
```

Inside the console, `/github` displays profile status. To disable locally:

```sh
uv run gma github disable
```

Disabling does not revoke or delete any managed credential, and does not undo rules
already applied to an Environment.

### Existing Environment policy

On the next turn, the console passes the same `environment_id` with merged network
rules, preserving files and unrelated domain rules. Exact GitHub rules are replaced
with the profile; restricted/disabled policies are opened only to the two GitHub
domains, without adding wildcard access. If policy lookup/schema validation fails,
no create request is sent. Existing active streams are not retroactively reconfigured.
A fresh Environment retains normal unrestricted outbound access, with credential
injection scoped to the two exact GitHub domains. SSH remotes are not covered; use HTTPS.

### Verification status

Managed registration was verified live. A disposable end-to-end GitHub API / Git
`push --dry-run` test was blocked at Environment provisioning by HTTP 429:
`Project environment storage quota exceeded`. It was not retried. No existing user
Environment was deleted and no actual Git push was performed by the smoke test.
Git transport authentication remains unverified live until storage capacity is freed.

References: https://aistudio.google.com/docs/agent-credentials and
https://aistudio.google.com/docs/agent-environment#refresh-credentials .

## Error diagnostics and create outcomes

Errors display a validated HTTP status and a canonical explanation/recovery action.
In particular, HTTP 429 with the Environment storage quota message is distinguished
from a generic rate/quota limit. Raw exception payloads, headers and provider messages
are never echoed: they can contain credentials or prompt text. Diagnostics are only
shown in the current UI; SQLite still stores identifiers/statuses, not error messages.

Definitive create rejections (recognized client HTTP errors including 429) mark only
the rejected local intent as failed, restoring the prior conversation chain. No
automatic retry is made, but a manual retry is no longer blocked by a false unknown
outcome. Timeouts, unclassified failures and server errors remain ambiguous and block
resubmission until reconciled. A blocked local turn explains that no new request was
sent and points to `/conversations`, `/continue` or Gemini activity. Literal escaped
newline artifacts in client-error rendering have been removed. This does not silently
clear older unknown intents created by previous application versions.

## Automatic stream recovery

If a known Interaction stream ends while its status is nonterminal, or a transport /
HTTP 429 / server error interrupts reading, the console automatically reconnects to
that same ID. It never retries `interactions.create` or resends the prompt. The delays
are 2, 4, 8, 15, 30, 30, 30 and 30 seconds (eight reconnect attempts per attachment).
Before reopening, the console checks status and finishes immediately for terminal
statuses or pauses for `requires_continuation`. Permission/authentication and other
nontransient client errors stop recovery with a message. On exhaustion use `/continue`;
the cloud run is not automatically cancelled. `/cancel` remains available during
backoff, and confirmed cancellation wakes the wait. A quiet but still-open stream is
not forcibly reopened merely because a tool takes time.

The activity line distinguishes Connecting, Connected/listening, and Disconnected /
retry countdown. A connected stream displays time since the last received event, not
"Reconnecting" for the entire turn. The last step label describes the last reported
agent step, not proof it is still executing. Replay text-prefix suppression is kept
in process memory across automatic reconnects; it remains best-effort, not exactly-once.

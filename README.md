# Gemini Agent Console

An early-stage, Gemini-only terminal console for Google Managed Agents and cloud Environments. The local program is an API client and TUI; agent execution and working files stay in Google's cloud Environment.

> **Status:** the current implementation is covered by **35 mocked tests** on Python 3.15.2; Ruff 0.17.6 checks `py315` (including format-check). CI is configured for Python 3.15; no live Gemini API call has been made. `/continue` can reattach to a saved active Interaction by ID; a fixture verifies best-effort, in-memory prefix deduplication when the Managed Agent stream replays from the beginning. This is not an exactly-once guarantee and no transcript is persisted. See [`docs/design.md`](docs/design.md) for the accepted architecture and scope.

## Principles

- Fixed Gemini Developer API (`v1beta`) and the official `google-genai` SDK; no provider/model switcher or local model.
- No project-folder picker, `cwd` upload, local filesystem scan, attachments, shell, or Git integration.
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

The first increment provides the API adapter, streamed chat UI, local ID/status index, Environment list/use/delete, chaining from a completed Interaction, remote cancellation with status confirmation, and reattachment to a saved active Interaction. `incomplete` is terminal but cannot be chained; `requires_continuation` stays unresolved because the console does not yet handle its opaque continuation token. Since Managed Agent reconnect may replay from `interaction.created` without event-ID cursors, the console suppresses an already displayed text prefix in process memory; fixture tests cover replay split across different delta boundaries and final-snapshot deduplication. This is best-effort, not exactly-once, and does not persist transcript. A live Managed Agent smoke test has not yet run; it requires an available authorized API credential source and a dedicated disposable Environment. The current `v1beta` Interactions API reference exposes create, get-by-ID, cancel-by-ID, and delete-by-ID, but no list/search endpoint; if create returns no ID, the safe recovery is a manual Gemini activity check, with automatic resubmission disabled. Python 3.15 is the required runtime; the project targets 3.15.x, not 3.13. CI has no live Gemini calls.

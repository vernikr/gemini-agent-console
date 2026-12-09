from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from . import __version__
from .config import Settings
from .credentials import CredentialError, get_api_key
from .gateway import GeminiGateway
from .github_auth import (
    GitHubAuthError,
    GitHubProfile,
    get_github_token,
    load_profile,
    register_profile,
    save_profile,
)
from .store import SQLiteStore
from .tui import ConsoleApp


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gma",
        description="Gemini-only console for Google Managed Agents and cloud Environments.",
    )
    parser.add_argument("--version", action="version", version=f"gma {__version__}")
    github = parser.add_subparsers(dest="command").add_parser("github")
    github.add_argument("action", choices=["setup", "enable", "status", "disable"])
    github.add_argument("--git-id", default="gma-github-git")
    github.add_argument("--api-id", default="gma-github-api")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = Settings.from_env()
    if args.command == "github" and args.action == "disable":
        (settings.data_dir / "github-profile.json").unlink(missing_ok=True)
        print("GitHub profile disabled locally. Managed credentials were not revoked or changed.")
        return 0
    try:
        api_key = get_api_key(keychain_service=settings.keychain_service)
    except CredentialError as exc:
        print(f"gma: {exc}", file=sys.stderr)
        return 2

    try:
        if args.command == "github":
            from google import genai

            client = genai.Client(
                api_key=api_key,
                http_options={
                    "api_version": settings.api_version,
                    "retry_options": {"attempts": 1},
                },
            )
            if args.action == "setup":
                profile = GitHubProfile(args.git_id, args.api_id)
                register_profile(client, get_github_token(settings.keychain_service), profile)
                save_profile(settings.data_dir, profile)
                print("GitHub profile enabled for all subsequent turns from this console.")
                print(
                    "Existing Environment network rules attach on the next turn. "
                    "Git push still needs live verification."
                )
            elif args.action == "enable":
                profile = GitHubProfile(args.git_id, args.api_id)
                for credential_id in (profile.git_credential_id, profile.api_credential_id):
                    credential = client.credentials.get(id=credential_id)
                    if credential.status != "active" or credential.type != "bearer_token":
                        raise GitHubAuthError("Managed GitHub credential is not active")
                save_profile(settings.data_dir, profile)
                print("GitHub profile enabled using existing managed credential IDs.")
                print(
                    "Applies to new and existing Environments on next turn. "
                    "Live push verification is separate."
                )
            else:
                profile = load_profile(settings.data_dir)
                if profile:
                    for credential_id in (profile.git_credential_id, profile.api_credential_id):
                        credential = client.credentials.get(id=credential_id)
                        print(f"{credential_id}: {credential.status}")
                else:
                    print("GitHub profile is not configured. Run gma github setup.")
            return 0
        profile = load_profile(settings.data_dir)
    except Exception as exc:
        message = str(exc) if isinstance(exc, GitHubAuthError) else type(exc).__name__
        print(f"gma: {message}", file=sys.stderr)
        return 2

    store = SQLiteStore(settings.data_dir / "state.sqlite3")
    try:
        gateway = GeminiGateway(api_key, agent_id=settings.agent_id, github_profile=profile)
        ConsoleApp(gateway, store, agent_id=settings.agent_id).run()
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

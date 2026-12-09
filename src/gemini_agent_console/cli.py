from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from . import __version__
from .config import Settings
from .credentials import CredentialError, get_api_key
from .gateway import GeminiGateway
from .store import SQLiteStore
from .tui import ConsoleApp


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gma",
        description="Gemini-only console for Google Managed Agents and cloud Environments.",
    )
    parser.add_argument("--version", action="version", version=f"gma {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    build_parser().parse_args(argv)
    settings = Settings.from_env()
    try:
        api_key = get_api_key(keychain_service=settings.keychain_service)
    except CredentialError as exc:
        print(f"gma: {exc}", file=sys.stderr)
        return 2

    store = SQLiteStore(settings.data_dir / "state.sqlite3")
    try:
        gateway = GeminiGateway(api_key, agent_id=settings.agent_id)
        ConsoleApp(gateway, store, agent_id=settings.agent_id).run()
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

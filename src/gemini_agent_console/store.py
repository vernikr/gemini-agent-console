from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any

from .models import is_terminal_status


@dataclass(frozen=True, slots=True)
class ConversationRecord:
    conversation_id: str
    label: str
    environment_id: str | None
    agent_id: str
    latest_interaction_id: str | None
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class InteractionRecord:
    local_id: str
    remote_id: str | None
    conversation_id: str
    previous_id: str | None
    status: str
    started_at: str
    completed_at: str | None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _serialized(method):
    """Keep each operation atomic on the shared SQLite connection across workers."""

    @wraps(method)
    def locked(self, *args: Any, **kwargs: Any):
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


class SQLiteStore:
    """Local index of remote IDs and statuses only; never stores prompts or outputs."""

    def __init__(self, database: Path | str) -> None:
        self._lock = threading.RLock()
        self.database = str(database)
        if self.database != ":memory:":
            path = Path(self.database).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.database = str(path)
        self._connection = sqlite3.connect(self.database, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        if self.database != ":memory:":
            self._connection.execute("PRAGMA journal_mode = WAL")
        self._initialize()
        if self.database != ":memory:":
            try:
                os.chmod(self.database, 0o600)
            except OSError:
                pass

    @_serialized
    def _initialize(self) -> None:
        with self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    conversation_id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    environment_id TEXT,
                    agent_id TEXT NOT NULL,
                    latest_interaction_id TEXT,
                    status TEXT NOT NULL DEFAULT 'idle',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS interactions (
                    local_id TEXT PRIMARY KEY,
                    remote_id TEXT UNIQUE,
                    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id)
                        ON DELETE CASCADE,
                    previous_id TEXT,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS interactions_conversation_idx
                    ON interactions(conversation_id, started_at);
                """
            )

    @_serialized
    def create_conversation(
        self,
        *,
        agent_id: str,
        environment_id: str | None = None,
        label: str = "New conversation",
    ) -> ConversationRecord:
        conversation_id = str(uuid.uuid4())
        timestamp = _now()
        with self._connection:
            self._connection.execute(
                """INSERT INTO conversations
                   (conversation_id, label, environment_id, agent_id,
                    status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'idle', ?, ?)""",
                (conversation_id, label, environment_id, agent_id, timestamp, timestamp),
            )
        record = self.get_conversation(conversation_id)
        assert record is not None
        return record

    @_serialized
    def begin_interaction(self, conversation_id: str, previous_id: str | None) -> str:
        if self.get_conversation(conversation_id) is None:
            raise KeyError(f"Unknown conversation {conversation_id}")
        active = self._connection.execute(
            """SELECT local_id, status FROM interactions
               WHERE conversation_id = ? AND status IN
                 ('creating', 'in_progress', 'requires_action', 'requires_continuation',
                  'outcome_unknown')
               ORDER BY started_at DESC LIMIT 1""",
            (conversation_id,),
        ).fetchone()
        if active:
            raise RuntimeError(
                f"Conversation has an unresolved Interaction ({active['status']}); "
                "reconcile it before starting another turn."
            )

        local_id = str(uuid.uuid4())
        timestamp = _now()
        with self._connection:
            self._connection.execute(
                """INSERT INTO interactions
                   (local_id, conversation_id, previous_id, status, started_at)
                   VALUES (?, ?, ?, 'creating', ?)""",
                (local_id, conversation_id, previous_id, timestamp),
            )
            self._connection.execute(
                """UPDATE conversations SET status = 'creating', updated_at = ?
                   WHERE conversation_id = ?""",
                (timestamp, conversation_id),
            )
        return local_id

    @_serialized
    def attach_remote_interaction(
        self,
        local_id: str,
        *,
        remote_id: str,
        environment_id: str | None,
        status: str,
    ) -> None:
        timestamp = _now()
        with self._connection:
            row = self._connection.execute(
                "SELECT conversation_id FROM interactions WHERE local_id = ?", (local_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown local Interaction intent {local_id}")
            self._connection.execute(
                """UPDATE interactions SET remote_id = ?, status = ?,
                   completed_at = CASE WHEN ? THEN ? ELSE completed_at END
                   WHERE local_id = ?""",
                (remote_id, status, int(is_terminal_status(status)), timestamp, local_id),
            )
            self._connection.execute(
                """UPDATE conversations SET
                   environment_id = COALESCE(?, environment_id),
                   latest_interaction_id = ?, status = ?, updated_at = ?
                   WHERE conversation_id = ?""",
                (environment_id, remote_id, status, timestamp, row["conversation_id"]),
            )

    @_serialized
    def set_interaction_status(self, local_id: str, status: str) -> None:
        timestamp = _now()
        completed_at = timestamp if is_terminal_status(status) else None
        with self._connection:
            row = self._connection.execute(
                "SELECT conversation_id FROM interactions WHERE local_id = ?", (local_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown local Interaction intent {local_id}")
            self._connection.execute(
                """UPDATE interactions SET status = ?,
                   completed_at = COALESCE(?, completed_at) WHERE local_id = ?""",
                (status, completed_at, local_id),
            )
            self._connection.execute(
                "UPDATE conversations SET status = ?, updated_at = ? WHERE conversation_id = ?",
                (status, timestamp, row["conversation_id"]),
            )

    @_serialized
    def mark_create_rejected(self, local_id: str) -> None:
        """Record a definitive API rejection without poisoning the prior chain."""
        with self._connection:
            row = self._connection.execute(
                "SELECT conversation_id, remote_id FROM interactions WHERE local_id = ?",
                (local_id,),
            ).fetchone()
            if row is None or row["remote_id"]:
                raise RuntimeError("Cannot reject an intent with a confirmed remote ID")
            self._connection.execute(
                "UPDATE interactions SET status = 'failed', completed_at = ? WHERE local_id = ?",
                (_now(), local_id),
            )
            self._connection.execute(
                """UPDATE conversations SET status = COALESCE(
                    (SELECT status FROM interactions
                     WHERE remote_id = conversations.latest_interaction_id), 'idle'),
                    updated_at = ? WHERE conversation_id = ?""",
                (_now(), row["conversation_id"]),
            )

    @_serialized
    def mark_outcome_unknown(self, local_id: str) -> None:
        self.set_interaction_status(local_id, "outcome_unknown")

    @_serialized
    def get_conversation(self, conversation_id: str) -> ConversationRecord | None:
        row = self._connection.execute(
            "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)
        ).fetchone()
        return _conversation_from_row(row) if row else None

    @_serialized
    def latest_conversation(self) -> ConversationRecord | None:
        row = self._connection.execute(
            "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        return _conversation_from_row(row) if row else None

    @_serialized
    def list_conversations(self) -> list[ConversationRecord]:
        rows = self._connection.execute(
            "SELECT * FROM conversations ORDER BY updated_at DESC"
        ).fetchall()
        return [_conversation_from_row(row) for row in rows]

    @_serialized
    def latest_interaction(self, conversation_id: str) -> InteractionRecord | None:
        row = self._connection.execute(
            """SELECT * FROM interactions WHERE conversation_id = ?
               ORDER BY started_at DESC LIMIT 1""",
            (conversation_id,),
        ).fetchone()
        if row is None:
            return None
        return InteractionRecord(
            local_id=row["local_id"],
            remote_id=row["remote_id"],
            conversation_id=row["conversation_id"],
            previous_id=row["previous_id"],
            status=row["status"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
        )

    @_serialized
    def close(self) -> None:
        self._connection.close()


def _conversation_from_row(row: sqlite3.Row) -> ConversationRecord:
    return ConversationRecord(
        conversation_id=row["conversation_id"],
        label=row["label"],
        environment_id=row["environment_id"],
        agent_id=row["agent_id"],
        latest_interaction_id=row["latest_interaction_id"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )

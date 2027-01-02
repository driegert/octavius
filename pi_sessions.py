"""Which pi session file holds which conversation, so a restarted process can reopen it.

The history DB stays the authoritative record. A row says "this file held the whole
conversation up to message N"; anything recorded after N (a native image or file turn, a
crash before the row was updated) is replayed to the reopened session as text. A stale
row therefore repeats an exchange, it never loses one.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class SavedSession:
    session_file: str
    synced_message_id: int
    thinking: str | None  # the level the process started with, before any menu choice


class PiSessionStore:
    def __init__(self, connect):
        self._connect = connect  # HistoryRecorder.connect: a new connection per call

    def load(self, conv_id: int) -> SavedSession | None:
        """The saved session, or None when there is none or its file is gone."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT session_file, synced_message_id, thinking FROM pi_sessions WHERE conversation_id = ?",
                (conv_id,),
            ).fetchone()
        if row is None or not Path(row[0]).is_file():
            return None
        return SavedSession(row[0], row[1], row[2])

    def save(self, conv_id: int, session_file: str, thinking: str | None) -> None:
        """Record that the file is up to date with every message recorded so far."""
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO pi_sessions (conversation_id, session_file, synced_message_id, thinking, updated_at)
                   VALUES (?, ?, (SELECT COALESCE(MAX(id), 0) FROM messages WHERE conversation_id = ?), ?, ?)
                   ON CONFLICT(conversation_id) DO UPDATE SET
                       session_file = excluded.session_file, synced_message_id = excluded.synced_message_id,
                       thinking = excluded.thinking, updated_at = excluded.updated_at""",
                (conv_id, session_file, conv_id, thinking, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()

    def forget(self, conv_id: int) -> None:
        """Drop the row (never the file)."""
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM pi_sessions WHERE conversation_id = ?", (conv_id,))
            conn.commit()

    def messages_after(self, conv_id: int, message_id: int) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """SELECT role, content FROM messages
                   WHERE conversation_id = ? AND id > ? AND role IN ('user', 'assistant') ORDER BY id""",
                (conv_id, message_id),
            ).fetchall()
        return [{"role": r[0], "content": r[1]} for r in rows]

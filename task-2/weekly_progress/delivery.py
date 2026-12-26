"""Durable at-most-once attempt coordination; no network implementation."""

import hashlib
import sqlite3
from typing import Protocol
from .core import CHANNEL, GUILD, Summary


class Transport(Protocol):
    def verify_target(self, guild_id: str, channel_id: str) -> bool:
        """Read connected identity/channel and confirm channel belongs to expected guild."""
        ...

    def send(
        self, channel_id: str, content: str, *, delivery_key: str, allowed_mentions: dict
    ) -> str:
        """Return persisted Discord message ID; disable every automatic mention."""
        ...


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            key TEXT PRIMARY KEY, digest TEXT NOT NULL, content TEXT NOT NULL,
            state TEXT NOT NULL, message_id TEXT)""")

    def close(self):
        self.db.close()

    def deliver(self, summary: Summary, transport: Transport):
        # Revalidate even after restart. Failed verification never claims a delivery.
        if not transport.verify_target(GUILD, CHANNEL):
            raise ValueError("Discord guild/channel verification failed")
        digest = hashlib.sha256(summary.content.encode()).hexdigest()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute(
                "SELECT state, digest FROM deliveries WHERE key=?", (summary.key,)
            ).fetchone()
            if row:
                self.db.execute("COMMIT")
                return "already_sent" if row[0] == "sent" else "needs_reconciliation"
            self.db.execute(
                "INSERT INTO deliveries VALUES (?, ?, ?, ?, NULL)",
                (summary.key, digest, summary.content, "inflight"),
            )
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        # A crash from here through the receipt commit remains inflight; never blindly retry.
        try:
            message_id = transport.send(
                CHANNEL, summary.content, delivery_key=summary.key, allowed_mentions={"parse": []}
            )
            if not isinstance(message_id, str) or not message_id:
                raise ValueError("transport returned no message ID")
            self.db.execute(
                "UPDATE deliveries SET state=?, message_id=? WHERE key=?",
                ("sent", message_id, summary.key),
            )
        except BaseException:
            # The persisted inflight row is intentionally retained, including on interruption.
            raise
        return "sent"

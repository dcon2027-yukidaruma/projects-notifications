"""Optional composition around Worker; preserves the pinned four-file exclusion overlay.

No credentials are discovered, no service is registered, and importing this module does no I/O.
The launcher must explicitly supply approved read providers and a pinned Discord gateway.
"""

import json
from pathlib import Path

from mention_adapter import Hold, MentionDelivery, MentionJournal, collect_sources


class MentionRuntime:
    def __init__(
        self,
        worker,
        journal,
        *,
        source_get,
        directory_loader,
        github_user,
        guild_member,
        exclusion_loader=None,
    ):
        change_path = worker.journal.db.execute("PRAGMA database_list").fetchone()[2]
        weekly_path = worker.weekly_ledger.db.execute("PRAGMA database_list").fetchone()[2]
        mention_path = journal.db.execute("PRAGMA database_list").fetchone()[2]
        if mention_path and any(
            p and Path(p).resolve() == Path(mention_path).resolve()
            for p in (change_path, weekly_path)
        ):
            raise ValueError("Mention journal must use a separate database")
        self.worker, self.journal, self.source_get = worker, journal, source_get
        self.assignment_mode = "companion"
        self.delivery = MentionDelivery(
            journal,
            worker.gateway,
            directory_loader,
            github_user,
            guild_member,
            exclusion_loader=exclusion_loader,
        )
        journal.db.execute("""CREATE TABLE IF NOT EXISTS integration_cursor(
            id INTEGER PRIMARY KEY CHECK(id=1), project_seq INTEGER NOT NULL)""")
        if journal.db.execute("SELECT 1 FROM integration_cursor WHERE id=1").fetchone() is None:
            # Activating against an established Project DB must not replay old assignments.
            high_water = worker.journal.db.execute(
                "SELECT COALESCE(MAX(seq),0) FROM events"
            ).fetchone()[0]
            journal.db.execute("INSERT INTO integration_cursor VALUES(1,?)", (high_water,))

    @property
    def weekly_render(self):
        return self.worker.weekly_render

    @weekly_render.setter
    def weekly_render(self, renderer):
        # The latest launcher installs task-2's guard after build_worker returns.
        self.worker.weekly_render = renderer

    @property
    def weekly_ledger(self):
        return self.worker.weekly_ledger

    def stage_assignments(self):
        cursor = self.journal.db.execute(
            "SELECT project_seq FROM integration_cursor WHERE id=1"
        ).fetchone()[0]
        events = self.worker.journal.history(after_seq=cursor)
        self.journal.db.execute("BEGIN IMMEDIATE")
        try:
            for event in events:
                if self.assignment_mode != "inline":
                    self.journal.stage_assignment(event)
            if events:
                self.journal.db.execute(
                    "UPDATE integration_cursor SET project_seq=? WHERE id=1", (events[-1]["seq"],)
                )
            self.journal.db.execute("COMMIT")
        except BaseException:
            self.journal.db.execute("ROLLBACK")
            raise
        return len(events)

    def prepare_baselines(self, now):
        """Explicit read-only-network initialization: never tick or invoke a transport.

        Existing baselines/outboxes remain untouched; this is not a reset or reconciliation.
        A failed source read can be retried without losing the already-created Project baseline.
        """
        if now.tzinfo is None:
            raise ValueError("Baseline clock must have timezone")
        created = {"project_created": False, "mentions_created": False, "posts": 0}
        if self.worker.journal.db.execute("SELECT 1 FROM baseline WHERE id=1").fetchone() is None:
            self.worker.journal.observe(self.worker.collector(), now.isoformat())
            created["project_created"] = True
        if self.journal.db.execute("SELECT 1 FROM mention_baseline WHERE id=1").fetchone() is None:
            self.observe_sources(now)
            created["mentions_created"] = True
        return created

    def observe_sources(self, now):
        row = self.worker.journal.db.execute("SELECT snapshot FROM baseline WHERE id=1").fetchone()
        if row is None:
            raise Hold("No Project baseline; source scope unavailable")
        snapshot = json.loads(row[0])
        urls = []
        unsupported = 0
        for item in snapshot["items"].values():
            if item["kind"] == "Issue":
                urls.append(item["url"])
            else:
                unsupported += 1
        documents = collect_sources(urls, self.source_get)
        events = self.journal.observe_documents(documents, now.isoformat())
        return len(events), unsupported

    def tick(self, now, *, max_deliveries=50):
        # Keep the original weekly and change ledgers/semantics in their existing owner.
        result = self.worker.tick(now, max_deliveries=max_deliveries)
        mentions = {"sources": "not_due", "sent": 0, "suppressed": 0, "held": 0, "unknown": 0}
        result["mentions"] = mentions
        try:
            mentions["project_events_consumed"] = self.stage_assignments()
        except Exception:
            mentions["assignments"] = "held"
        if result["poll"] == "ok":
            try:
                created, unsupported = self.observe_sources(now)
                mentions.update(sources="ok", source_events=created, unsupported_items=unsupported)
            except Exception:
                # Source baseline and cursor remain unchanged: a later successful poll can recover.
                mentions["sources"] = "held"
        # Legacy assignment companions stay in the ledger, but cannot occupy the
        # entire limit and starve newly verified body/comment notices in inline mode.
        query = "SELECT event_id FROM mention_outbox WHERE state='pending'"
        if self.assignment_mode == "inline":
            query += " AND source_key NOT LIKE 'project-assignment:%'"
        pending = self.journal.db.execute(
            query + " ORDER BY seq LIMIT ?", (max_deliveries,)
        ).fetchall()
        for row in pending:
            try:
                outcome = self.delivery.deliver(row["event_id"], now)
                if outcome in ("sent", "suppressed"):
                    mentions[outcome] += 1
            except Exception:
                status = self.journal.db.execute(
                    "SELECT state FROM mention_outbox WHERE event_id=?", (row["event_id"],)
                ).fetchone()[0]
                mentions["unknown" if status == "unknown" else "held"] += 1
        return result

    def close(self):
        try:
            self.journal.close()
        finally:
            self.worker.close()


def attach_mentions(
    worker,
    mention_db,
    *,
    source_get,
    directory_loader,
    github_user,
    guild_member,
    exclusion_loader=None,
):
    """Call under the launcher's existing single-process state lock, before the first tick.

    Use an existing persistent mention_db across restarts; resetting it loses unknown receipts.
    All network-capable dependencies are supplied explicitly, with no hidden fallback credentials.
    """
    mention_db = Path(mention_db)
    if mention_db.is_symlink():
        raise Hold("Mention database must not be a symlink")
    for connection in (worker.journal.db, worker.weekly_ledger.db):
        existing = connection.execute("PRAGMA database_list").fetchone()[2]
        if existing and mention_db.resolve() == Path(existing).resolve():
            raise Hold("Mention journal requires a separate database before schema creation")
    mention_db.parent.mkdir(parents=True, exist_ok=True)
    journal = MentionJournal(mention_db)
    try:
        return MentionRuntime(
            worker,
            journal,
            source_get=source_get,
            directory_loader=directory_loader,
            github_user=github_user,
            guild_member=guild_member,
            exclusion_loader=exclusion_loader,
        )
    except BaseException:
        journal.close()
        raise

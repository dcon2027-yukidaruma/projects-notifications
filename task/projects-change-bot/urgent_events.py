"""Freeze native Priority on the ordinary Journal's first added event.

No second Project poll determines eligibility. Audit and normal event commit in
the same SQLite transaction. Separate durable delivery receipts never auto-retry
unknown results. Enable/restart boundaries exclude imported/offline-created Issues.
"""

import hashlib
import json
import sqlite3
from pathlib import Path
import urgent_alerts as a

MODE = "new_task_event"


def verify_configuration(config, transport, source, module, token, *, project_id, project_url):
    """Readonly identity, native-definition and everyone-rights check. No DB/POST."""
    import urgent_runtime as integration

    value = config.get("urgent_alerts", {"enabled": False})
    if value == {"enabled": False}:
        return {"ready": False, "enabled": False, "posts": 0}
    if (
        set(value) != {"enabled", "mode", "priority_field_id", "urgent_option_id", "issue_field_id"}
        or value.get("mode") != MODE
        or value.get("enabled") is not True
    ):
        raise ValueError("Invalid event activation")
    if (
        config.get("projects_channel_id") != getattr(transport, "projects_channel", None)
        or config.get("projects_channel_id") == config["channel_id"]
    ):
        raise ValueError("Unverified progress destination")
    if (
        Path(__file__).resolve()
        != Path(source).resolve() / "task/projects-change-bot/urgent_events.py"
    ):
        raise ValueError("Unpinned event verifier")
    policy = a.Policy(
        project_id,
        project_url,
        value["priority_field_id"],
        value["urgent_option_id"],
        config["application_id"],
        config["bot_user_id"],
        config["guild_id"],
        config["channel_id"],
        "\u4e00\u822c",
        issue_field_id=value["issue_field_id"],
    )
    data = module.GitHubReader(token).request(
        {
            "query": integration.NATIVE_METADATA,
            "variables": {"project": project_id, "issueField": policy.issue_field_id},
        }
    )
    if data.get("errors"):
        raise ValueError("Partial native definition")
    policy.validate_metadata(dict(data["data"]["node"], issue_field=data["data"]["issue_field"]))
    transport.bind_urgent_guard(lambda key: False)
    if not a.Gateway(policy, transport).verify():
        raise ValueError("Everyone destination or effective rights missing")
    return {"ready": True, "enabled": True, "mode": MODE, "posts": 0, "ledger_writes": 0}


def base_worker(worker):
    seen = set()
    for _ in range(12):
        if id(worker) in seen:
            break
        seen.add(id(worker))
        journal = getattr(worker, "journal", None)
        if (
            isinstance(getattr(journal, "db", None), sqlite3.Connection)
            and callable(getattr(worker, "collector", None))
            and hasattr(worker, "change_gateway")
        ):
            return worker
        worker = next(
            (
                getattr(worker, name)
                for name in ("worker", "runtime", "legacy")
                if getattr(worker, name, None) is not None
            ),
            None,
        )
        if worker is None:
            break
    raise ValueError("Ordinary Projects worker unavailable")


def aliases(item):
    if not item:
        return []
    evidence = item.get("_display", {}).get("urgent_creation", {})
    result = ["url:" + item["url"]] if isinstance(item.get("url"), str) else []
    if evidence.get("content_id"):
        result.append("node:" + evidence["content_id"])
    return result


def freeze(item):
    evidence = item.get("_display", {}).get("urgent_creation", {})
    return dict(
        item,
        content_id=evidence.get("content_id"),
        created_at=evidence.get("project_created_at"),
        fields={**item.get("fields", {}), **evidence.get("native_fields", {})},
    )


def disable(worker):
    try:
        db = base_worker(worker).journal.db
    except ValueError:
        return
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='urgent_event_decisions' AND type='table'"
    ).fetchone():
        db.execute(
            "CREATE TABLE IF NOT EXISTS urgent_event_cancellations(event_id TEXT PRIMARY KEY)"
        )
        db.execute(
            "INSERT OR IGNORE INTO urgent_event_cancellations SELECT event_id FROM urgent_event_decisions WHERE reason='qualified'"
        )
    journal = base_worker(worker).journal
    if isinstance(getattr(getattr(journal, "new_event_observer", None), "__self__", None), Audit):
        journal.new_event_observer = None


class Audit:
    def __init__(self, journal, policy, now, clock=None):
        from datetime import datetime, timezone

        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.journal, self.db, self.policy = journal, journal.db, policy
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS urgent_event_epochs(id INTEGER PRIMARY KEY,started_at TEXT NOT NULL,event_floor INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS urgent_event_seen(alias TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS urgent_event_cancellations(event_id TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS urgent_event_decisions(
            event_id TEXT PRIMARY KEY,item_id TEXT NOT NULL,content_id TEXT,reason TEXT NOT NULL,
            observed_at TEXT NOT NULL,epoch_id INTEGER NOT NULL,payload TEXT NOT NULL,payload_sha256 TEXT NOT NULL);
        """)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            floor = self.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
            self.epoch = self.db.execute(
                "INSERT INTO urgent_event_epochs(started_at,event_floor) VALUES(?,?)",
                (now.isoformat(), floor),
            ).lastrowid
            self.started = now
            row = self.db.execute("SELECT snapshot FROM baseline WHERE id=1").fetchone()
            if row:
                for item in json.loads(row[0])["items"].values():
                    self.mark(item)
            for row in self.db.execute("SELECT payload FROM events").fetchall():
                event = json.loads(row[0])
                self.mark(event.get("before"))
                self.mark(event.get("after"))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        if getattr(journal, "new_event_observer", None) is not None:
            raise ValueError("Journal observer already installed")
        journal.new_event_observer = self.observe

    def mark(self, item):
        for value in aliases(item):
            self.db.execute("INSERT OR IGNORE INTO urgent_event_seen VALUES(?)", (value,))

    def reason(self, item, observed_at):
        if any(
            self.db.execute("SELECT 1 FROM urgent_event_seen WHERE alias=?", (value,)).fetchone()
            for value in aliases(item)
        ):
            return "seen_content"
        if item.get("kind") != "Issue":
            return "unsupported_content_kind"
        evidence = item.get("_display", {}).get("urgent_creation", {})
        try:
            start = self.started
            now = a.timestamp(observed_at)
            coverage = self.db.execute(
                "SELECT last_observed_at FROM coverage WHERE id=1"
            ).fetchone()
            if coverage:
                previous = a.timestamp(coverage[0])
                if (now - previous).total_seconds() > 900:
                    return "poll_gap_baseline"
                start = max(start, previous)
            created = a.timestamp(evidence["content_created_at"])
            added = a.timestamp(evidence["project_created_at"])
            if not start < created <= added <= now:
                return "old_imported_or_offline_creation"
            if not evidence.get("content_id"):
                return "missing_content_identity"
            if not a.currently_urgent(freeze(item), self.policy):
                return "initial_event_not_urgent"
            return "qualified"
        except (KeyError, ValueError, TypeError):
            return "missing_creation_metadata"

    def observe(self, snapshot, event_ids, observed_at):
        # Called before the ordinary Journal COMMIT, not from a network callback.
        if not self.db.in_transaction:
            raise ValueError("Audit must share the Journal transaction")
        # The normal tick's timestamp precedes its two network reads. Use the
        # actual generation clock so tasks created during those reads are valid.
        generated_at = max(a.timestamp(observed_at), self.clock()).isoformat()
        for ident in event_ids:
            row = self.db.execute(
                "SELECT payload FROM events WHERE event_id=?", (ident,)
            ).fetchone()
            event = json.loads(row[0])
            if event["kind"] == "added":
                item = event["after"]
                payload = json.dumps(event, sort_keys=True, separators=(",", ":"))
                content = item.get("_display", {}).get("urgent_creation", {}).get("content_id")
                self.db.execute(
                    "INSERT INTO urgent_event_decisions VALUES(?,?,?,?,?,?,?,?)",
                    (
                        ident,
                        event["item_id"],
                        content,
                        self.reason(item, generated_at),
                        generated_at,
                        self.epoch,
                        payload,
                        hashlib.sha256(payload.encode()).hexdigest(),
                    ),
                )
            self.mark(event.get("before"))
            self.mark(event.get("after"))
        for item in snapshot["items"].values():
            self.mark(item)


class EventWorker:
    def __init__(self, worker, base, audit, ledger, policy, gateway, metadata, clock):
        self.worker, self.base, self.audit, self.ledger = worker, base, audit, ledger
        self.policy, self.gateway, self.metadata, self.clock = policy, gateway, metadata, clock

    def stage(self):
        db = self.audit.db
        for row in db.execute(
            "SELECT * FROM urgent_event_decisions WHERE reason='qualified' AND event_id NOT IN (SELECT event_id FROM urgent_event_cancellations) ORDER BY rowid"
        ).fetchall():
            delivery = db.execute(
                "SELECT status FROM deliveries WHERE event_id=?", (row["event_id"],)
            ).fetchone()
            if not delivery or delivery["status"] != "sent":
                continue
            key = hashlib.sha256(
                (self.policy.project_id + "|" + row["content_id"]).encode()
            ).hexdigest()
            self.ledger.db.execute(
                "INSERT OR IGNORE INTO urgent_deliveries VALUES(?,?,?,?,'pending',NULL,?)",
                (key, row["content_id"], row["item_id"], row["event_id"], row["observed_at"]),
            )

    def deliver(self, now):
        counts = {"sent": 0, "unknown": 0, "held": 0, "suppressed": 0}
        for row in self.ledger.db.execute(
            "SELECT * FROM urgent_deliveries WHERE status='pending' ORDER BY rowid LIMIT 50"
        ).fetchall():
            try:
                audit = self.audit.db.execute(
                    "SELECT * FROM urgent_event_decisions WHERE event_id=?", (row["witness_id"],)
                ).fetchone()
                cancelled = self.audit.db.execute(
                    "SELECT 1 FROM urgent_event_cancellations WHERE event_id=?",
                    (row["witness_id"],),
                ).fetchone()
                if audit is None or audit["reason"] != "qualified" or cancelled:
                    self.ledger.db.execute(
                        "UPDATE urgent_deliveries SET status='suppressed' WHERE key=? AND status='pending'",
                        (row["key"],),
                    )
                    counts["suppressed"] += 1
                    continue
                original = self.audit.db.execute(
                    "SELECT payload FROM events WHERE event_id=?", (row["witness_id"],)
                ).fetchone()
                normal = self.audit.db.execute(
                    "SELECT status FROM deliveries WHERE event_id=?", (row["witness_id"],)
                ).fetchone()

                def require(value):
                    return value or (_ for _ in ()).throw(ValueError("Frozen event unverified"))

                require(original is not None and normal is not None and normal["status"] == "sent")
                payload = json.loads(audit["payload"])
                original_value = {
                    k: v for k, v in json.loads(original[0]).items() if k != "source_changes"
                }
                text = json.dumps(original_value, sort_keys=True, separators=(",", ":"))
                require(
                    hashlib.sha256(text.encode()).hexdigest() == audit["payload_sha256"]
                    and text == audit["payload"]
                )
                self.policy.validate_metadata(self.metadata())
                if not self.gateway.verify():
                    counts["held"] += 1
                    continue
                item = freeze(payload["after"])
                require(a.currently_urgent(item, self.policy))
                message = a.render(item, row["key"], self.policy)
                # Include the ordinary durable event in the human-readable audit link.
                message["embeds"][0]["fields"] = [
                    {"name": "Creation event", "value": row["witness_id"][:16]}
                ]
            except Exception:
                counts["held"] += 1
                continue
            if not self.ledger.db.execute(
                "UPDATE urgent_deliveries SET status='unknown',updated_at=? WHERE key=? AND status='pending'",
                (now.isoformat(), row["key"]),
            ).rowcount:
                continue
            try:
                receipt = self.gateway.send(message, row["key"])
                if not isinstance(receipt, str) or not receipt.isdecimal():
                    raise ValueError("Unknown receipt")
                self.ledger.db.execute(
                    "UPDATE urgent_deliveries SET status='sent',message_id=?,updated_at=? WHERE key=? AND status='unknown'",
                    (receipt, now.isoformat(), row["key"]),
                )
                counts["sent"] += 1
            except Exception:
                counts["unknown"] += 1
        return counts

    def tick(self, now, **kwargs):
        result = self.worker.tick(now, **kwargs)
        try:
            self.stage()
            result["urgent_alerts"] = dict(status="ok", mode=MODE, **self.deliver(self.clock()))
        except Exception:
            result["urgent_alerts"] = {
                "status": "held",
                "reason": "event_or_receipt_unverified",
                "sent": 0,
            }
        return result

    def close(self):
        try:
            self.ledger.close()
        finally:
            self.worker.close()


def configure(
    worker,
    config,
    transport,
    state,
    source,
    module,
    token,
    *,
    project_id,
    project_url,
    clock,
    metadata_reader=None,
):
    import urgent_runtime as integration

    value = config["urgent_alerts"]
    require = {"enabled", "mode", "priority_field_id", "urgent_option_id", "issue_field_id"}
    if (
        set(value) != require
        or value["enabled"] is not True
        or value["mode"] != MODE
        or not all(isinstance(value[k], str) and value[k] for k in require - {"enabled"})
    ):
        raise ValueError("Invalid event-based Urgent configuration")
    if (
        Path(__file__).resolve()
        != Path(source).resolve() / "task/projects-change-bot/urgent_events.py"
    ):
        raise ValueError("Unpinned event integration")
    if (
        Path(a.__file__).resolve()
        != Path(source).resolve() / "task/projects-change-bot/urgent_alerts.py"
    ):
        raise ValueError("Unpinned alert module")
    if (
        config.get("projects_channel_id") != getattr(transport, "projects_channel", None)
        or config.get("projects_channel_id") == config["channel_id"]
    ):
        return integration.StatusWorker(worker, "held", "progress_route_unverified")
    base = base_worker(worker)
    if getattr(base.change_gateway, "channel_id", None) != config["projects_channel_id"]:
        return integration.StatusWorker(worker, "held", "progress_route_unverified")
    policy = a.Policy(
        project_id,
        project_url,
        value["priority_field_id"],
        value["urgent_option_id"],
        config["application_id"],
        config["bot_user_id"],
        config["guild_id"],
        config["channel_id"],
        "\u4e00\u822c",
        issue_field_id=value["issue_field_id"],
    )
    reader = module.GitHubReader(token)

    def metadata():
        data = reader.request(
            {
                "query": integration.NATIVE_METADATA,
                "variables": {"project": project_id, "issueField": policy.issue_field_id},
            }
        )
        if data.get("errors"):
            raise ValueError("Incomplete Priority metadata")
        return dict(data["data"]["node"], issue_field=data["data"]["issue_field"])

    metadata = metadata_reader or metadata
    try:
        policy.validate_metadata(metadata())
    except Exception:
        return integration.StatusWorker(worker, "held", "urgent_definition_unverified")
    path = Path(state) / "urgent-alerts.sqlite3"
    if path.is_symlink():
        raise ValueError("Symlink alert ledger")
    ledger = a.Ledger(path)
    gateway = integration.PinnedGateway(policy, transport, ledger)
    try:
        if not gateway.verify():
            ledger.close()
            return integration.StatusWorker(worker, "held", "everyone_permission_unverified")
        audit = Audit(base.journal, policy, clock(), clock=clock)
    except Exception:
        ledger.close()
        return integration.StatusWorker(worker, "held", "event_journal_or_destination_unverified")
    return EventWorker(worker, base, audit, ledger, policy, gateway, metadata, clock)

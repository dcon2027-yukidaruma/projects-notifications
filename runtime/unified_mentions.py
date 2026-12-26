"""One progress-channel change message per document event; no companion transport."""

import hashlib
from html.parser import HTMLParser
import json
import re
from datetime import datetime

CHANNEL = "7000000000000000007"


class Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if tag in ("p", "br", "li", "pre"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden and sum(map(len, self.parts)) < 2000:
            self.parts.append(data[:2000])


def collect_documents(urls, get):
    from mention_adapter import collect_sources

    records = {}

    def capture(path):
        value = get(path)
        for row in value if isinstance(value, list) else [value]:
            if isinstance(row, dict) and row.get("node_id"):
                records[row["node_id"]] = row
        return value

    # Project fields can include other repositories, but source_get is authorized
    # only for op issues. Do not let out-of-scope items stall authorized comments.
    approved_urls = [
        url
        for url in urls
        if re.fullmatch(r"https://github\.com/example-org/example-repo/issues/[1-9][0-9]*", url)
    ]
    docs = collect_sources(approved_urls, capture)  # Same rendered-mention authority.
    for key, doc in docs.items():
        if key.startswith("comment:") and not re.fullmatch(
            re.escape(doc["issue_url"]) + r"#issuecomment-[1-9][0-9]*", doc["url"]
        ):
            raise ValueError("comment_url_identity_mismatch")
        record = records[key.split(":", 1)[1]]
        if record.get("updated_at") != doc["revision"]:
            raise ValueError("source_revision_mismatch")
        parser = Text()
        parser.feed(record["body_html"])
        parser.close()
        doc["preview"] = " ".join("".join(parser.parts).split())[:700]
    return docs


class NoCompanion:
    def __init__(self, old):
        self.github_user = old.github_user
        self.guild_member = old.guild_member

    def deliver(self, *args, **kwargs):
        raise ValueError("legacy_companion_delivery_disabled")


class UnifiedRuntime:
    def __init__(self, legacy):
        self.legacy = legacy
        self.worker = legacy.worker
        self.journal = legacy.journal
        self.source_get = legacy.source_get
        self.delivery = NoCompanion(legacy.delivery)
        legacy.delivery = self.delivery
        legacy.assignment_mode = "inline"
        self.journal.db.execute("""CREATE TABLE IF NOT EXISTS unified_activation(
          id INTEGER PRIMARY KEY CHECK(id=1),version INTEGER NOT NULL,channel_id TEXT NOT NULL,
          observed_at TEXT NOT NULL,project_floor INTEGER NOT NULL,outbox_floor INTEGER NOT NULL,docs_sha256 TEXT NOT NULL)""")
        self.journal.db.execute(
            "CREATE TABLE IF NOT EXISTS document_contexts(legacy_event_id TEXT PRIMARY KEY,payload TEXT NOT NULL)"
        )
        self.worker.journal.db.execute("""CREATE TABLE IF NOT EXISTS document_change_routes(
          legacy_event_id TEXT PRIMARY KEY,source_key TEXT UNIQUE NOT NULL,project_event_id TEXT NOT NULL)""")
        self.worker.before_change_delivery = self.before_delivery

    def unified_valid(self, now):
        try:
            rows = self.journal.db.execute("SELECT * FROM unified_activation").fetchall()
            if len(rows) != 1:
                return False
            row = rows[0]
            at = datetime.fromisoformat(row["observed_at"])
            high = self.worker.journal.db.execute(
                "SELECT COALESCE(MAX(seq),0) FROM events"
            ).fetchone()[0]
            out = self.journal.db.execute(
                "SELECT COALESCE(MAX(seq),0) FROM mention_outbox"
            ).fetchone()[0]
            meta = self.journal.db.execute(
                "SELECT observed_at FROM mention_meta WHERE id=1"
            ).fetchone()[0]
            docs = self.journal.db.execute(
                "SELECT docs FROM mention_baseline WHERE id=1"
            ).fetchone()[0]
            if not re.fullmatch("[a-f0-9]{64}", row["docs_sha256"]):
                return False
            if (
                datetime.fromisoformat(meta) == at
                and hashlib.sha256(docs.encode()).hexdigest() != row["docs_sha256"]
            ):
                return False
            return (
                row["id"] == row["version"] == 1
                and row["channel_id"] == CHANNEL
                and at.tzinfo is not None
                and at <= now
                and 0 <= row["project_floor"] <= high
                and 0 <= row["outbox_floor"] <= out
                and at <= datetime.fromisoformat(meta) <= now
                and self.worker.change_gateway.channel_id == CHANNEL
            )
        except Exception:
            return False

    def unified_baseline_digest_valid(self, meta, docs):
        try:
            row = self.journal.db.execute(
                "SELECT observed_at,docs_sha256 FROM unified_activation WHERE id=1"
            ).fetchone()
            return (
                row is not None
                and datetime.fromisoformat(row[0]) == meta
                and row[1] == hashlib.sha256(docs.encode()).hexdigest()
            )
        except Exception:
            return False

    def event_after_boundary(self, event, now):
        if not self.unified_valid(now):
            return False
        row = self.worker.journal.db.execute(
            "SELECT seq FROM events WHERE event_id=?", (event.get("event_id"),)
        ).fetchone()
        floor = self.journal.db.execute(
            "SELECT project_floor FROM unified_activation WHERE id=1"
        ).fetchone()[0]
        return row is not None and row[0] > floor

    def prepare_baselines(self, now):
        return self.legacy.prepare_baselines(now)

    def close(self):
        self.legacy.close()

    def observe(self, now):
        baseline = json.loads(
            self.worker.journal.db.execute("SELECT snapshot FROM baseline WHERE id=1").fetchone()[0]
        )
        items = {i["url"]: i for i in baseline["items"].values() if i["kind"] == "Issue"}
        oldrow = self.journal.db.execute("SELECT docs FROM mention_baseline WHERE id=1").fetchone()
        old = json.loads(oldrow[0]) if oldrow else {}
        docs = collect_documents(items, self.source_get)
        ids = self.observe_documents(docs, now)
        # Retry after a process interruption using persistent rows, never a memory-only handoff.
        self.route_pending(docs, old, items, now)
        return len(ids)

    def observe_documents(self, docs, now):
        """Commit new comments (including no-mention ones) with their baseline.

        Existing document edits still require newly added explicit mentions, as
        before. A newly visible old Project issue never floods historical comments.
        """
        db = self.journal.db
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT docs FROM mention_baseline WHERE id=1").fetchone()
            old = json.loads(row[0]) if row else {}
            scopes = {v["issue_url"] for v in old.values()}
            meta = db.execute("SELECT observed_at FROM mention_meta WHERE id=1").fetchone()
            ids = []
            if row:
                for key, doc in sorted(docs.items()):
                    if doc["issue_url"] not in scopes and (
                        meta is None
                        or datetime.fromisoformat(doc["created_at"].replace("Z", "+00:00"))
                        <= datetime.fromisoformat(meta[0])
                    ):
                        continue
                    added = sorted(set(doc["mentions"]) - set(old.get(key, {}).get("mentions", [])))
                    if not added and not (key.startswith("comment:") and key not in old):
                        continue
                    seq = db.execute(
                        "SELECT COALESCE(MAX(seq),0)+1 FROM mention_outbox"
                    ).fetchone()[0]
                    source_key = "document:" + key + ":" + doc["revision"] + ":" + str(seq)
                    ident = hashlib.sha256(source_key.encode()).hexdigest()
                    db.execute(
                        "INSERT INTO mention_outbox(source_key,event_id,logins,state,source_url) VALUES(?,?,?,'pending',?)",
                        (source_key, ident, json.dumps(added, separators=(",", ":")), doc["url"]),
                    )
                    source_kind = "comment" if key.startswith("comment:") else "issue"
                    label = (
                        ("コメントを追加" if key not in old else "コメントを更新")
                        if source_kind == "comment"
                        else "Issue本文を更新"
                    )
                    context = {
                        "kind": source_kind,
                        "label": label,
                        "url": doc["url"],
                        "issue_url": doc["issue_url"],
                        "revision": doc["revision"],
                        "before_preview": old.get(key, {}).get("preview"),
                        "after_preview": doc.get("preview", ""),
                        "added_mentions": added,
                    }
                    db.execute(
                        "INSERT INTO document_contexts VALUES(?,?)",
                        (ident, json.dumps(context, sort_keys=True, separators=(",", ":"))),
                    )
                    ids.append(ident)
            db.execute(
                "INSERT OR REPLACE INTO mention_baseline VALUES(1,?)",
                (json.dumps(docs, sort_keys=True, separators=(",", ":")),),
            )
            db.execute("INSERT OR REPLACE INTO mention_meta VALUES(1,?)", (now.isoformat(),))
            db.execute("COMMIT")
            return ids
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def route_pending(self, docs, old, items, now):
        floor = self.journal.db.execute(
            "SELECT outbox_floor FROM unified_activation WHERE id=1"
        ).fetchone()[0]
        rows = self.journal.db.execute(
            "SELECT * FROM mention_outbox WHERE state='pending' AND seq>? AND source_key LIKE 'document:%' ORDER BY seq",
            (floor,),
        ).fetchall()
        by_url = {v["url"]: (k, v) for k, v in docs.items()}
        for row in rows:
            # A completed source route is immutable, including sent or unknown outcomes.
            db = self.worker.journal.db
            existing = db.execute(
                "SELECT project_event_id FROM document_change_routes WHERE legacy_event_id=?",
                (row["event_id"],),
            ).fetchone()
            if existing:
                self.journal.db.execute(
                    "UPDATE mention_outbox SET state='routed' WHERE event_id=? AND state='pending'",
                    (row["event_id"],),
                )
                continue
            entry = by_url.get(row["source_url"])
            if entry is None:
                continue
            key, doc = entry
            prior = old.get(key, {})
            if prior.get("revision") == doc["revision"]:
                prior = {}
            # A pending legacy source must match the captured revision; never retarget a later edit.
            if not row["source_key"].startswith("document:" + key + ":" + doc["revision"] + ":"):
                continue
            item = items.get(doc["issue_url"])
            if item is None:
                continue
            captured = self.journal.db.execute(
                "SELECT payload FROM document_contexts WHERE legacy_event_id=?", (row["event_id"],)
            ).fetchone()
            if captured is None:
                continue  # Unverifiable old rows are held, never guessed or retargeted.
            context = json.loads(captured[0])
            if (
                context["url"] != doc["url"]
                or context["revision"] != doc["revision"]
                or context["added_mentions"] != json.loads(row["logins"])
            ):
                raise ValueError("source_context_mismatch")
            event = {
                "schema_version": 1,
                "project_id": baseline_project(),
                "item_id": item["id"],
                "kind": "source_changed",
                "changed_fields": [],
                "before": item,
                "after": item,
                "source_changes": [context],
            }
            event_id = hashlib.sha256(
                ("progress-document-v1:" + row["event_id"]).encode()
            ).hexdigest()
            payload = json.dumps(event, sort_keys=True, separators=(",", ":"))
            db.execute("BEGIN IMMEDIATE")
            try:
                # Merge same-Issue changes BEFORE the common ledger claims the POST.
                # Old/sent/unknown events are never augmented or delivered again.
                candidate = None
                for prior_event in db.execute(
                    "SELECT e.event_id,e.payload FROM events e JOIN deliveries d USING(event_id) WHERE d.status='pending' AND e.observed_at=? ORDER BY e.seq",
                    (now.isoformat(),),
                ):
                    value = json.loads(prior_event["payload"])
                    if (
                        value.get("item_id") == item["id"]
                        and value.get("kind") != "removed"
                        and len(value.get("source_changes", [])) < 3
                    ):
                        candidate = (prior_event, value)
                        break
                if candidate:
                    prior_event, value = candidate
                    value.setdefault("source_changes", []).append(context)
                    event_id = prior_event["event_id"]
                    db.execute(
                        "UPDATE events SET payload=? WHERE event_id=?",
                        (json.dumps(value, sort_keys=True, separators=(",", ":")), event_id),
                    )
                else:
                    db.execute(
                        "INSERT INTO events(event_id,observed_at,payload) VALUES(?,?,?)",
                        (event_id, now.isoformat(), payload),
                    )
                    db.execute(
                        "INSERT INTO deliveries VALUES(?,'pending',NULL,?)",
                        (event_id, now.isoformat()),
                    )
                db.execute(
                    "INSERT INTO document_change_routes VALUES(?,?,?)",
                    (row["event_id"], row["source_key"], event_id),
                )
                # No weekly epoch assignment: these are document changes, not Project field history.
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            self.journal.db.execute(
                "UPDATE mention_outbox SET state='routed' WHERE event_id=? AND state='pending'",
                (row["event_id"],),
            )

    def before_delivery(self, now, poll):
        from sheet_sync import activation_boundary_valid

        if not activation_boundary_valid(self, now):
            return {"status": "held", "reason": "unified_boundary_unverified"}
        info = {"sources": "not_due", "sent": 0, "unknown": 0, "legacy_delivery_disabled": True}
        if poll == "ok":
            try:
                info.update(sources="ok", source_events=self.observe(now))
            except Exception:
                info["sources"] = "held"
        return info

    def tick(self, now, *, max_deliveries=50):
        result = self.worker.tick(now, max_deliveries=max_deliveries)
        self.legacy.stage_assignments()  # Inline mode only advances the durable cursor.
        result["mentions"] = result.pop("source_ingestion", {"status": "held"})
        return result


def baseline_project():
    return "EXAMPLE_NODE_5"


def prepare_unified_boundary(runtime, now):
    """Explicit nonposting migration under service lock; caller backs up all DBs."""
    if runtime.journal.db.execute("SELECT 1 FROM unified_activation").fetchone():
        if not runtime.unified_valid(now):
            raise ValueError("unified_boundary_inconsistent")
        return {"status": "already_prepared", "posts": 0}
    snapshot = runtime.worker.collector()
    docs = collect_documents(
        [v["url"] for v in snapshot["items"].values() if v["kind"] == "Issue"], runtime.source_get
    )
    runtime.worker.journal.observe(snapshot, now.isoformat())
    project_floor = runtime.worker.journal.db.execute(
        "SELECT COALESCE(MAX(seq),0) FROM events"
    ).fetchone()[0]
    db = runtime.journal.db
    db.execute("BEGIN IMMEDIATE")
    try:
        floor = db.execute("SELECT COALESCE(MAX(seq),0) FROM mention_outbox").fetchone()[0]
        encoded = json.dumps(docs, sort_keys=True, separators=(",", ":"))
        db.execute("INSERT OR REPLACE INTO mention_baseline VALUES(1,?)", (encoded,))
        db.execute("INSERT OR REPLACE INTO mention_meta VALUES(1,?)", (now.isoformat(),))
        db.execute("INSERT OR REPLACE INTO integration_cursor VALUES(1,?)", (project_floor,))
        db.execute(
            "INSERT INTO unified_activation VALUES(1,1,?,?,?,?,?)",
            (
                CHANNEL,
                now.isoformat(),
                project_floor,
                floor,
                hashlib.sha256(encoded.encode()).hexdigest(),
            ),
        )
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return {
        "status": "prepared",
        "project_floor": project_floor,
        "outbox_floor": floor,
        "documents": len(docs),
        "posts": 0,
    }

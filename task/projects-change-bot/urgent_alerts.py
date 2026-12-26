"""Creation-only urgent alerts. Dependency injected; no credentials or live CLI.

Snapshots alone are never treated as evidence of Priority at creation. The owner
must provide a trustworthy creation-time witness; otherwise alerts fail closed.
No real organization, project, person, application or channel identifiers live here.
"""

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

UTC = timezone.utc
ALERT_TEXT = "@everyone"
MENTIONS = {"parse": ["everyone"], "users": [], "roles": [], "replied_user": False}
REQUIRED_PERMISSIONS = (1 << 10) | (1 << 11) | (1 << 14) | (1 << 17)


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Unzoned timestamp")
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class Policy:
    project_id: str
    project_url: str
    priority_field_id: str
    urgent_option_id: str
    application_id: str
    bot_id: str
    guild_id: str
    general_channel_id: str
    general_channel_name: str
    issue_field_id: str | None = None

    def __post_init__(self):
        parsed = urlsplit(self.project_url)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "github.com"
            or parsed.query
            or parsed.fragment
            or not re.fullmatch(r"/orgs/[A-Za-z0-9_.-]+/projects/[1-9][0-9]*", parsed.path)
        ):
            raise ValueError("Invalid Project URL")

    def validate_metadata(self, project):
        if (project.get("id"), project.get("url")) != (self.project_id, self.project_url):
            raise ValueError("Wrong Project")
        connection = project["fields"]
        if connection["pageInfo"]["hasNextPage"]:
            raise ValueError("Incomplete metadata")
        matches = [f for f in connection["nodes"] if f.get("id") == self.priority_field_id]
        if len(matches) != 1:
            raise ValueError("Priority not unique")
        field = matches[0]
        if (
            field.get("__typename") != "ProjectV2SingleSelectField"
            or field.get("name") != "Priority"
        ):
            raise ValueError("Priority definition mismatch")
        definition = field
        if self.issue_field_id is not None:
            definition = project.get("issue_field") or {}
            if (
                definition.get("__typename") != "IssueFieldSingleSelect"
                or definition.get("id") != self.issue_field_id
                or definition.get("name") != "Priority"
            ):
                raise ValueError("Linked Issue Priority definition mismatch")
        options = [o for o in definition.get("options", []) if o.get("name") == "Urgent"]
        if len(options) != 1 or options[0].get("id") != self.urgent_option_id:
            raise ValueError("Urgent option unverified")


@dataclass(frozen=True)
class CreationWitness:
    """Internal trusted-producer contract, not a user or raw webhook input schema.

    The producer must authenticate origin and capture the INITIAL priority in the
    creation transaction/event. API read-time values or equal second-resolution
    timestamps do not establish this fact and MUST NOT construct this object.
    """

    event_id: str
    project_id: str
    item_id: str
    content_id: str
    created_at: str
    priority_field_id: str
    initial_option_id: str
    issue_field_id: str | None = None


def validate_snapshot(snapshot, policy):
    if snapshot.get("project_id") != policy.project_id or not isinstance(
        snapshot.get("items"), dict
    ):
        raise ValueError("Wrong/incomplete snapshot")
    contents = set()
    for ident, item in snapshot["items"].items():
        if (
            ident != item.get("id")
            or not isinstance(item.get("content_id"), str)
            or not item["content_id"]
        ):
            raise ValueError("Item identity missing")
        if item["content_id"] in contents:
            raise ValueError("Duplicate content identity")
        contents.add(item["content_id"])


def currently_urgent(item, policy):
    if item.get("archived") or item.get("state") in ("CLOSED", "MERGED"):
        return False
    fields = item.get("fields", {})
    value = fields.get(policy.priority_field_id)
    if policy.issue_field_id is not None:
        if (
            not isinstance(value, dict)
            or value.get("__typename") != "ProjectV2ItemIssueFieldValue"
            or (value.get("field") or {}).get("id") != policy.priority_field_id
        ):
            return False
        nested = value.get("issueFieldValue") or {}
        return (
            nested.get("__typename") == "IssueFieldSingleSelectValue"
            and (nested.get("field") or {}).get("id") == policy.issue_field_id
            and nested.get("optionId") == policy.urgent_option_id
            and nested.get("name") == "Urgent"
            and nested.get("value") == "Urgent"
        )
    return (
        isinstance(value, dict)
        and value.get("__typename") == "ProjectV2ItemFieldSingleSelectValue"
        and (value.get("field") or {}).get("id") == policy.priority_field_id
        and value.get("optionId") == policy.urgent_option_id
        and value.get("name") == "Urgent"
    )


def safe_title(value):
    value = "".join(c for c in str(value) if ord(c) >= 32).replace("@", "＠")
    value = re.sub(r"([\\`*_~|<>\[\]])", r"\\\1", value)
    return value.encode("utf-16-le")[:440].decode("utf-16-le", errors="ignore")


def render(item, key, policy):
    parsed = urlsplit(item.get("url", ""))
    owner = urlsplit(policy.project_url).path.split("/")[2]
    draft = item.get("kind") == "DraftIssue" and item.get("url") == policy.project_url
    if not draft and (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(
            "/" + re.escape(owner) + r"/[A-Za-z0-9_.-]+/(issues|pull)/[1-9][0-9]*", parsed.path
        )
    ):
        raise ValueError("Unverified Issue link")
    return {
        "content": ALERT_TEXT,
        "allowed_mentions": dict(MENTIONS),
        "embeds": [
            {
                "title": "🚨 緊急のタスクが追加されました",
                "description": safe_title(item["title"]),
                "url": policy.project_url if draft else item["url"],
                "color": 0xE74C3C,
                "footer": {"text": "Urgent · " + key[:16]},
            }
        ],
    }


class Ledger:
    """Separate DB: baseline/seen identities, creation witnesses and POST ownership."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS activation(id INTEGER PRIMARY KEY CHECK(id=1),at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS seen_items(item_id TEXT PRIMARY KEY,content_id TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS seen_content(content_id TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS processed_witnesses(event_id TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS urgent_deliveries(
            key TEXT PRIMARY KEY,content_id TEXT UNIQUE NOT NULL,item_id TEXT NOT NULL,
            witness_id TEXT UNIQUE NOT NULL,status TEXT NOT NULL,message_id TEXT,updated_at TEXT NOT NULL);
        """)

    def observe(self, snapshot, witnesses, policy, now):
        """Atomically consume first observations. Never promote an edit into creation."""
        validate_snapshot(snapshot, policy)
        if now.tzinfo is None:
            raise ValueError("Zoned clock required")
        witnesses = tuple(witnesses)
        by_item = {}
        for witness in witnesses:
            if not isinstance(witness, CreationWitness):
                raise ValueError("Creation witness must come from a trusted producer")
            by_item.setdefault(witness.item_id, []).append(witness)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT at FROM activation WHERE id=1").fetchone()
            if row is None:
                self.db.execute("INSERT INTO activation VALUES(1,?)", (now.isoformat(),))
            for ident, item in snapshot["items"].items():
                seen = self.db.execute(
                    "SELECT 1 FROM seen_items WHERE item_id=?", (ident,)
                ).fetchone()
                known_content = self.db.execute(
                    "SELECT 1 FROM seen_content WHERE content_id=?", (item["content_id"],)
                ).fetchone()
                supplied = by_item.get(ident, [])
                proof = supplied[0] if len(supplied) == 1 else None
                eligible = False
                if row and not seen and not known_content and proof is not None:
                    try:
                        eligible = (
                            proof.project_id == policy.project_id
                            and proof.content_id == item["content_id"]
                            and proof.priority_field_id == policy.priority_field_id
                            and proof.initial_option_id == policy.urgent_option_id
                            and proof.issue_field_id == policy.issue_field_id
                            and timestamp(row[0])
                            < timestamp(proof.created_at)
                            <= now.astimezone(UTC)
                            and timestamp(item["created_at"]) == timestamp(proof.created_at)
                            and currently_urgent(item, policy)
                            and not self.db.execute(
                                "SELECT 1 FROM processed_witnesses WHERE event_id=?",
                                (proof.event_id,),
                            ).fetchone()
                        )
                    except (ValueError, KeyError, TypeError):
                        eligible = False
                if eligible:
                    key = hashlib.sha256(
                        (policy.project_id + "|" + item["content_id"]).encode()
                    ).hexdigest()
                    self.db.execute(
                        "INSERT OR IGNORE INTO urgent_deliveries VALUES(?,?,?,?,'pending',NULL,?)",
                        (key, item["content_id"], ident, proof.event_id, now.isoformat()),
                    )
                self.db.execute(
                    "INSERT OR IGNORE INTO seen_items VALUES(?,?)", (ident, item["content_id"])
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO seen_content VALUES(?)", (item["content_id"],)
                )
            for proof in witnesses:
                self.db.execute(
                    "INSERT OR IGNORE INTO processed_witnesses VALUES(?)", (proof.event_id,)
                )
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def deliver(self, policy, gateway, latest, metadata, now):
        result = {"sent": 0, "unknown": 0, "held": 0, "suppressed": 0}
        for row in self.db.execute(
            "SELECT * FROM urgent_deliveries WHERE status='pending' ORDER BY rowid"
        ).fetchall():
            try:
                if not gateway.verify():
                    result["held"] += 1
                    continue
                policy.validate_metadata(metadata())
                snapshot = latest()
                validate_snapshot(snapshot, policy)
                item = snapshot["items"].get(row["item_id"])
                if (
                    not item
                    or item["content_id"] != row["content_id"]
                    or not currently_urgent(item, policy)
                ):
                    self.db.execute(
                        "UPDATE urgent_deliveries SET status='suppressed' WHERE key=? AND status='pending'",
                        (row["key"],),
                    )
                    result["suppressed"] += 1
                    continue
                payload = render(item, row["key"], policy)
            except Exception:
                result["held"] += 1
                continue
            if not self.db.execute(
                "UPDATE urgent_deliveries SET status='unknown',updated_at=? WHERE key=? AND status='pending'",
                (now.isoformat(), row["key"]),
            ).rowcount:
                continue
            try:
                message_id = gateway.send(payload, row["key"])
                if not isinstance(message_id, str) or not message_id.isdecimal():
                    raise ValueError("Unconfirmed receipt")
                self.db.execute(
                    "UPDATE urgent_deliveries SET status='sent',message_id=?,updated_at=? WHERE key=? AND status='unknown'",
                    (message_id, now.isoformat(), row["key"]),
                )
                result["sent"] += 1
            except Exception:
                result["unknown"] += 1
        return result

    def close(self):
        self.db.close()


class Gateway:
    """Dedicated alert path; other notifications must keep everyone disabled."""

    def __init__(self, policy, request):
        self.policy, self.request, self._verified = policy, request, False

    def verify(self):
        self._verified = False
        p, get = self.policy, self.request
        app, user = get("GET", "/applications/@me"), get("GET", "/users/@me")
        if (
            app.get("id") != p.application_id
            or user.get("id") != p.bot_id
            or user.get("bot") is not True
        ):
            return False
        channel = get("GET", "/channels/" + p.general_channel_id)
        if (
            channel.get("id"),
            channel.get("guild_id"),
            channel.get("name"),
            channel.get("type"),
        ) != (p.general_channel_id, p.guild_id, p.general_channel_name, 0):
            return False
        guild = get("GET", "/guilds/" + p.guild_id)
        member = get("GET", f"/guilds/{p.guild_id}/members/{p.bot_id}")
        if guild.get("id") != p.guild_id or member.get("user", {}).get("id") != p.bot_id:
            return False
        until = member.get("communication_disabled_until")
        if until and timestamp(until) > datetime.now(UTC):
            return False
        roles = get("GET", "/guilds/" + p.guild_id + "/roles")
        ids, permissions = {p.guild_id, *member["roles"]}, 0
        for role in roles:
            if role["id"] in ids:
                permissions |= int(role["permissions"])
        if guild.get("owner_id") == p.bot_id or permissions & 8:
            self._verified = True
            return True
        for kind in ("everyone", "roles", "member"):
            deny = allow = 0
            for overwrite in channel.get("permission_overwrites", []):
                match = (
                    (
                        kind == "everyone"
                        and overwrite["type"] == 0
                        and overwrite["id"] == p.guild_id
                    )
                    or (
                        kind == "roles"
                        and overwrite["type"] == 0
                        and overwrite["id"] in ids - {p.guild_id}
                    )
                    or (kind == "member" and overwrite["type"] == 1 and overwrite["id"] == p.bot_id)
                )
                if match:
                    deny |= int(overwrite["deny"])
                    allow |= int(overwrite["allow"])
            permissions = (permissions & ~deny) | allow
        self._verified = permissions & REQUIRED_PERMISSIONS == REQUIRED_PERMISSIONS
        return self._verified

    def send(self, payload, key):
        if not self._verified:
            raise ValueError("Alert destination not verified")
        self._verified = False
        if (
            payload.get("content") != ALERT_TEXT
            or payload.get("allowed_mentions") != MENTIONS
            or len(payload.get("embeds", [])) != 1
            or payload["embeds"][0].get("footer", {}).get("text") != "Urgent · " + key[:16]
        ):
            raise ValueError("Not a dedicated creation alert")
        result = self.request(
            "POST",
            "/channels/" + self.policy.general_channel_id + "/messages",
            dict(payload, nonce=key[:25], enforce_nonce=True),
        )
        if result.get("channel_id") != self.policy.general_channel_id:
            raise ValueError("Unknown alert destination receipt")
        return result.get("id")

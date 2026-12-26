"""Dependency-injected delivery worker and durable scheduler. No live CLI entry point."""

import hashlib
import json
import sqlite3
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from project_bot import CHANNEL_ID, GUILD_ID, QUERY, DiscordTransport, Journal, stable_collect

UTC = timezone.utc
JST = timezone(timedelta(hours=9))
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
ADMINISTRATOR = 1 << 3


@dataclass(frozen=True, repr=False)
class Settings:
    discord_token: str
    github_token: str
    projects_db: Path
    weekly_db: Path

    @classmethod
    def from_mapping(cls, values):
        # Caller explicitly supplies approved runtime injection; never reads os.environ here.
        names = ("DISCORD_BOT_TOKEN", "GITHUB_READ_TOKEN", "PROJECTS_DB", "WEEKLY_LEDGER_DB")
        if any(not values.get(key) for key in names):
            raise ValueError("Required runtime settings missing")
        projects, weekly = Path(values["PROJECTS_DB"]), Path(values["WEEKLY_LEDGER_DB"])
        if projects.resolve() == weekly.resolve():
            raise ValueError("Ledger paths must be separate")
        return cls(values[names[0]], values[names[1]], projects, weekly)


class GitHubReader:
    """Read-only GraphQL operation; tokens supplied in memory, never inherited from gh."""

    def __init__(self, token, request=None):
        self.token, self.request = token, request or self._request

    def _request(self, payload):
        req = urllib.request.Request(
            "https://api.github.com/graphql",
            method="POST",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
                "User-Agent": "DCONProjectsChangeBot/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as response:
                return json.load(response)
        except Exception:
            raise RuntimeError("GitHub read failed; details suppressed") from None

    def __call__(self, variables):
        return self.request({"query": QUERY, "variables": variables})


def build_worker(
    settings, *, weekly_render, weekly_ledger_type, github_request=None, discord_request=None
):
    """Explicit composition point; no environment discovery, secret persistence, or registration."""
    settings.projects_db.parent.mkdir(parents=True, exist_ok=True)
    settings.weekly_db.parent.mkdir(parents=True, exist_ok=True)
    journal = Journal(settings.projects_db)
    try:
        ledger = weekly_ledger_type(settings.weekly_db)
        reader = GitHubReader(settings.github_token, github_request)
        return Worker(
            journal,
            SharedDiscordGateway(settings.discord_token, discord_request),
            collector=lambda: stable_collect(reader),
            weekly_render=weekly_render,
            weekly_ledger=ledger,
        )
    except BaseException:
        journal.close()
        raise


def iso(now):
    if now.tzinfo is None:
        raise ValueError("Scheduler clock must have timezone")
    return now.astimezone(UTC).isoformat()


def latest_weekly_slot(now):
    iso(now)
    local = now.astimezone(JST)
    slot = (local - timedelta(days=(local.weekday() - 2) % 7)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    return slot if slot <= local else slot - timedelta(days=7)


class SharedDiscordGateway:
    """One verified HTTP adapter shared by both delivery protocols; no credentials on disk."""

    def __init__(
        self,
        token,
        request=None,
        *,
        channel_id=CHANNEL_ID,
        channel_name=None,
        transport=None,
        requires_embeds=False,
    ):
        self.channel_id = channel_id
        self.requires_embeds = requires_embeds
        self.channel_name = channel_name
        self.transport = transport or DiscordTransport(token, request)

    def verify_target(self, guild_id, channel_id):
        if (guild_id, channel_id) != (GUILD_ID, self.channel_id):
            return False
        request = self.transport.request
        channel = request("GET", f"/channels/{self.channel_id}")
        if (channel.get("id"), channel.get("guild_id"), channel.get("type")) != (
            self.channel_id,
            GUILD_ID,
            0,
        ):
            return False
        expected_name = "一般" if self.channel_id == CHANNEL_ID else self.channel_name
        if expected_name is not None and channel.get("name") != expected_name:
            return False
        user = request("GET", "/users/@me")
        if not user.get("bot") or not user.get("id"):
            return False
        guild = request("GET", f"/guilds/{GUILD_ID}")
        if guild.get("id") != GUILD_ID:
            return False
        if guild.get("owner_id") == user["id"]:
            return True
        member = request("GET", f"/guilds/{GUILD_ID}/members/{user['id']}")
        if member.get("user", {}).get("id") != user["id"]:
            return False
        roles = request("GET", f"/guilds/{GUILD_ID}/roles")
        role_ids = set(member["roles"]) | {GUILD_ID}
        permissions = 0
        for role in roles:
            if role["id"] in role_ids:
                permissions |= int(role["permissions"])
        if permissions & ADMINISTRATOR:
            return True
        overwrites = channel.get("permission_overwrites", [])
        for overwrite in overwrites:
            if overwrite["id"] == GUILD_ID and overwrite["type"] == 0:
                permissions = (permissions & ~int(overwrite["deny"])) | int(overwrite["allow"])
        deny, allow = 0, 0
        for overwrite in overwrites:
            if overwrite["type"] == 0 and overwrite["id"] in role_ids - {GUILD_ID}:
                deny |= int(overwrite["deny"])
                allow |= int(overwrite["allow"])
        permissions = (permissions & ~deny) | allow
        for overwrite in overwrites:
            if overwrite["type"] == 1 and overwrite["id"] == user["id"]:
                permissions = (permissions & ~int(overwrite["deny"])) | int(overwrite["allow"])
        if member.get("communication_disabled_until"):
            until = datetime.fromisoformat(
                member["communication_disabled_until"].replace("Z", "+00:00")
            )
            if until > datetime.now(UTC):
                return False
        required = VIEW_CHANNEL | SEND_MESSAGES | ((1 << 14) if self.requires_embeds else 0)
        return permissions & required == required

    def send_payload(self, payload, delivery_key):
        if not self.verify_target(GUILD_ID, self.channel_id):
            raise ValueError("Discord target or permission verification failed")
        if len(payload.get("content", "").encode("utf-16-le")) // 2 > 2000:
            raise ValueError("Discord message too long")
        # Never trust caller-provided mention permissions.
        safe = dict(
            payload,
            allowed_mentions={"parse": [], "users": [], "roles": [], "replied_user": False},
            flags=0 if payload.get("embeds") else 4,
        )
        message_id = self.transport.send(
            safe, hashlib.sha256(delivery_key.encode()).hexdigest()[:25]
        )
        if not isinstance(message_id, str) or not message_id.isdecimal():
            raise ValueError("Discord receipt missing; reconcile before retry")
        return message_id


class ChangeTransport:
    def __init__(self, gateway):
        self.gateway = gateway

    def send(self, payload, nonce):
        return self.gateway.send_payload(payload, "change:" + nonce)

    def prepare_event(self, event, payload):
        prepare = getattr(self.gateway, "prepare_change", None)
        return prepare(event, payload) if prepare is not None else payload


class WeeklyTransport:
    """Implements task-2 weekly_progress.delivery.Transport without modifying that task."""

    def __init__(self, gateway):
        self.gateway = gateway

    def verify_target(self, guild_id, channel_id):
        return self.gateway.verify_target(guild_id, channel_id)

    def send(self, channel_id, content, *, delivery_key, allowed_mentions):
        if channel_id != CHANNEL_ID:
            raise ValueError("Wrong Discord channel")
        return self.gateway.send_payload({"content": content}, "weekly:" + delivery_key)


class Worker:
    """tick is a bounded unit of work; transport and weekly modules are injected."""

    def __init__(self, journal, gateway, *, collector, weekly_render, weekly_ledger):
        # Each component owns its schema; sharing the same file would conflict.
        journal_file = journal.db.execute("PRAGMA database_list").fetchone()[2]
        weekly_file = weekly_ledger.db.execute("PRAGMA database_list").fetchone()[2]
        if (
            journal_file
            and weekly_file
            and Path(journal_file).resolve() == Path(weekly_file).resolve()
        ):
            raise ValueError("Weekly ledger and change journal require separate files")
        self.journal, self.gateway = journal, gateway
        self.change_gateway = gateway
        self.collector, self.weekly_render, self.weekly_ledger = (
            collector,
            weekly_render,
            weekly_ledger,
        )
        journal.db.execute("""CREATE TABLE IF NOT EXISTS scheduler(
            job TEXT PRIMARY KEY, next_run REAL NOT NULL)""")

    def claim_poll(self, now):
        epoch = now.timestamp()
        db = self.journal.db
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT next_run FROM scheduler WHERE job='poll'").fetchone()
            if row and row[0] > epoch:
                db.execute("COMMIT")
                return False
            db.execute("INSERT OR REPLACE INTO scheduler VALUES('poll',?)", (epoch + 300,))
            db.execute("COMMIT")
            return True
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def deliver_pending_changes(self, max_deliveries=50):
        result = {"changes_sent": 0, "changes_unknown": 0}
        # Verification failures before claim leave pending untouched; no POST attempted.
        rows = self.journal.db.execute(
            "SELECT event_id FROM deliveries WHERE status='pending' ORDER BY rowid LIMIT ?",
            (max_deliveries,),
        ).fetchall()
        if rows:
            try:
                verified = self.change_gateway.verify_target(
                    GUILD_ID, getattr(self.change_gateway, "channel_id", CHANNEL_ID)
                )
            except Exception:
                verified = False
            if not verified:
                result["changes_blocked"] = len(rows)
            else:
                for row in rows:
                    try:
                        if self.journal.deliver_once(row[0], ChangeTransport(self.change_gateway)):
                            result["changes_sent"] += 1
                    except Exception:
                        result["changes_unknown"] += 1
        return result

    def tick(self, now, *, max_deliveries=50):
        iso(now)
        if max_deliveries < 1:
            raise ValueError("max_deliveries must be positive")
        result = {"poll": "not_due", "changes_sent": 0, "changes_unknown": 0, "weekly": "not_ready"}
        if self.claim_poll(now):
            try:
                snapshot = self.collector()
                self.journal.observe(snapshot, iso(now))
                result["poll"] = "ok"
            except Exception:
                self.journal.record_gap()
                result["poll"] = "failed"
        before_send = getattr(self, "before_change_delivery", None)
        if callable(before_send):
            result["source_ingestion"] = before_send(now, result["poll"])
        result.update(self.deliver_pending_changes(max_deliveries))
        try:
            history = self.journal.weekly_history()
            summary = self.weekly_render(history, latest_weekly_slot(now))
        except ValueError:
            return result
        try:
            result["weekly"] = self.weekly_ledger.deliver(summary, WeeklyTransport(self.gateway))
        except Exception:
            result["weekly"] = "blocked_or_needs_reconciliation"
        return result

    def close(self):
        self.journal.close()
        self.weekly_ledger.close()


def run(
    worker, stop_event, *, clock=lambda: datetime.now(UTC), interval=30, report=lambda result: None
):
    """Foreground loop only. Caller owns process lifecycle. Never registers a service."""
    if not 1 <= interval <= 60:
        raise ValueError("Loop interval must be 1..60 seconds")
    while not stop_event.is_set():
        report(worker.tick(clock()))
        stop_event.wait(interval)


def mock_demo():
    """No credential reads, subprocesses, network, or persistent files."""
    import json
    import tempfile
    from project_bot import Journal, PROJECT_ID
    from types import SimpleNamespace

    with tempfile.TemporaryDirectory() as tmp:
        journal = Journal(Path(tmp) / "changes.db")
        ledger = SimpleNamespace(
            db=sqlite3.connect(Path(tmp) / "weekly.db"), deliver=lambda *args: "mock_only"
        )
        gateway = SimpleNamespace(verify_target=lambda *args: False)
        worker = Worker(
            journal,
            gateway,
            collector=lambda: {"schema_version": 1, "project_id": PROJECT_ID, "items": {}},
            weekly_render=lambda history, slot: SimpleNamespace(key="demo", content="mock"),
            weekly_ledger=ledger,
        )
        try:
            print(json.dumps(worker.tick(datetime(2026, 11, 4, 3, tzinfo=UTC)), sort_keys=True))
        finally:
            journal.close()
            ledger.db.close()


if __name__ == "__main__":
    mock_demo()

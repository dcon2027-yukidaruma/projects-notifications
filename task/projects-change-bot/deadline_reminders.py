"""Additive Project 3 deadline reminders; no credentials, CLI sends or service setup.

Compose around the existing worker, retaining its five-minute poll owner. Delivery
uses a separate durable ledger and a separately verified reminder destination.
"""

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

PROJECT = "EXAMPLE_NODE_5"
PROJECT_URL = "https://github.com/orgs/example-org/projects/3"
GUILD = "7000000000000000004"
APPLICATION = "7000000000000000006"
TARGET_FIELD = "EXAMPLE_NODE_1"
STATUS_FIELD = "EXAMPLE_NODE_4"
DONE = "60000016"
STATUSES = {"a0000003": "やること", "a0000001": "進行中", DONE: "完了"}
UTC = timezone.utc
JST = timezone(timedelta(hours=9))
NO_MENTIONS = {"parse": [], "users": [], "roles": [], "replied_user": False}
FIELD_QUERY = """query {organization(login:"example-org"){projectV2(number:3){
 id url fields(first:100){pageInfo{hasNextPage} nodes{__typename
 ... on ProjectV2FieldCommon{id name dataType}
 ... on ProjectV2SingleSelectField{options{id name}}}}}}}"""


def aware(now):
    if now.tzinfo is None:
        raise ValueError("Timezone required")
    return now.astimezone(JST)


def validate_fields(project):
    """Call on fresh Project metadata before any eligibility evaluation."""
    if (project.get("id"), project.get("url")) != (PROJECT, PROJECT_URL):
        raise ValueError("Wrong Project")
    connection = project["fields"]
    if connection.get("pageInfo", {}).get("hasNextPage"):
        raise ValueError("Incomplete fields")
    fields = {f["id"]: f for f in connection["nodes"]}
    if len(fields) != len(connection["nodes"]):
        raise ValueError("Duplicate field metadata")
    target, status = fields[TARGET_FIELD], fields[STATUS_FIELD]
    if (target["name"], target.get("dataType")) != ("Target date", "DATE"):
        raise ValueError("Target date definition changed")
    if status["name"] != "Status" or status["__typename"] != "ProjectV2SingleSelectField":
        raise ValueError("Status definition changed")
    options = {v["id"]: v["name"] for v in status["options"]}
    if options != STATUSES or len(options) != len(status["options"]):
        raise ValueError("Status options changed; review required")


def eligible(item):
    if item.get("archived") or item.get("state") in ("CLOSED", "MERGED"):
        return None
    if item.get("kind") not in ("Issue", "PullRequest", "DraftIssue"):
        return None
    fields = item.get("fields", {})
    if not isinstance(fields, dict):
        raise ValueError("Invalid field collection")
    target, status = fields.get(TARGET_FIELD), fields.get(STATUS_FIELD)
    if target is None:
        return None
    if not isinstance(target, dict) or not isinstance(target.get("field"), dict):
        raise ValueError("Invalid Target date structure")
    if (target.get("__typename"), target["field"].get("id")) != (
        "ProjectV2ItemFieldDateValue",
        TARGET_FIELD,
    ):
        raise ValueError("Invalid Target date")
    if not isinstance(target.get("date"), str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}", target["date"]
    ):
        raise ValueError("Invalid date")
    due = date.fromisoformat(target["date"])
    # A missing item value means no Status was selected, not an unknown option.
    # Engine validates the Project's complete Status definition before this call.
    if STATUS_FIELD not in fields:
        return due
    if (
        not isinstance(status, dict)
        or not isinstance(status.get("field"), dict)
        or status.get("__typename") != "ProjectV2ItemFieldSingleSelectValue"
        or status["field"].get("id") != STATUS_FIELD
        or status.get("optionId") not in STATUSES
        or status.get("name") != STATUSES[status["optionId"]]
    ):
        raise ValueError("Unresolved completion status")
    return None if status["optionId"] == DONE else due


def slot_for(due, now):
    """Only today's slot, noon JST. No due-day message or historic catch-up."""
    local = aware(now)
    offset = (local.date() - due).days
    if offset not in (-2, -1) and not (offset >= 1 and (offset - 1) % 7 == 0):
        return None
    slot = datetime.combine(local.date(), time(12), JST)
    return slot if local >= slot else None


def candidates(snapshot, now, activated_at):
    if snapshot.get("schema_version") != 1 or snapshot.get("project_id") != PROJECT:
        raise ValueError("Wrong snapshot")
    result = []
    for ident, item in sorted(snapshot["items"].items()):
        if ident != item.get("id"):
            raise ValueError("Invalid item identity")
        try:
            due = eligible(item)
        except ValueError:
            continue  # Unknown/missing workflow values never authorize a reminder.
        slot = slot_for(due, now) if due else None
        if slot is not None and slot >= aware(activated_at):
            key = hashlib.sha256(f"{PROJECT}|{ident}|{due}|{slot.isoformat()}".encode()).hexdigest()
            result.append(
                {
                    "key": key,
                    "item_id": ident,
                    "due": due.isoformat(),
                    "slot": slot.isoformat(),
                    "item": item,
                }
            )
    return result


def clean(value, limit=230):
    value = "".join(c for c in str(value) if ord(c) >= 32).replace("@", "＠")
    value = re.sub(r"([\\`*_~|<>\[\]])", r"\\\1", value)
    return value.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore")


def render(candidate):
    item, due = candidate["item"], date.fromisoformat(candidate["due"])
    local_day = datetime.fromisoformat(candidate["slot"]).date()
    delta = (due - local_day).days
    label = f"期限まで{delta}日" if delta > 0 else f"期限を{-delta}日超過"
    url = item.get("url", "")
    parsed = urlsplit(url)
    match = re.fullmatch(r"/example-org/([A-Za-z0-9_.-]+)/(issues|pull)/([1-9][0-9]*)", parsed.path)
    valid = (
        parsed.scheme == "https"
        and parsed.netloc == "github.com"
        and not parsed.query
        and not parsed.fragment
        and match
    )
    reference = match[1] + "#" + match[3] if valid else "Project task"
    link = PROJECT_URL
    meta = item.get("_display") or {}
    database_id = str(meta.get("item_database_id", ""))
    if (
        valid
        and match[2] == "issues"
        and re.fullmatch(r"[1-9][0-9]{0,18}", database_id)
        and meta.get("project_url") == PROJECT_URL
        and meta.get("repository") == "example-org/" + match[1]
        and meta.get("issue_number") == int(match[3])
    ):
        link += "?" + urlencode(
            {
                "pane": "issue",
                "itemId": database_id,
                "issue": "example-org|" + match[1] + "|" + match[3],
            }
        )
    description = f"Target date: **{due.isoformat()}**\n{label}\n[Projectsで開く]({link})"
    if valid:
        description += f" · [Issue]({url})"
    return {
        "embeds": [
            {
                "title": clean(f"{reference} · {item['title']}"),
                "url": link,
                "description": description,
                "color": 0xE74C3C if delta < 0 else 0xF39C12,
                "footer": {"text": "期限リマインド · " + candidate["key"][:16]},
            }
        ],
        "allowed_mentions": dict(NO_MENTIONS),
    }


class Ledger:
    def __init__(self, path, *, activated_at):
        aware(activated_at)
        if Path(path).is_symlink():
            raise ValueError("Symlink ledger rejected")
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS reminder_activation(id INTEGER PRIMARY KEY CHECK(id=1),at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS deadline_deliveries(
            key TEXT PRIMARY KEY,item_id TEXT NOT NULL,due TEXT NOT NULL,slot TEXT NOT NULL,
            status TEXT NOT NULL,message_id TEXT,updated_at TEXT NOT NULL);
        """)
        self.db.execute(
            "INSERT OR IGNORE INTO reminder_activation VALUES(1,?)", (activated_at.isoformat(),)
        )
        self.activated_at = datetime.fromisoformat(
            self.db.execute("SELECT at FROM reminder_activation WHERE id=1").fetchone()[0]
        )

    def claim(self, candidate, now):
        # One atomic durable insert is ownership even across processes/connections.
        return bool(
            self.db.execute(
                "INSERT OR IGNORE INTO deadline_deliveries VALUES(?,?,?,?,'unknown',NULL,?)",
                (
                    candidate["key"],
                    candidate["item_id"],
                    candidate["due"],
                    candidate["slot"],
                    now.isoformat(),
                ),
            ).rowcount
        )

    def close(self):
        self.db.close()


@dataclass(frozen=True)
class Destination:
    channel_id: str
    bot_id: str

    def __post_init__(self):
        if not all(
            isinstance(x, str) and re.fullmatch(r"[1-9][0-9]{16,19}", x)
            for x in (self.channel_id, self.bot_id)
        ):
            raise ValueError("Verified channel and bot IDs required")
        if self.channel_id in ("7000000000000000005", "7000000000000000007"):
            raise ValueError("General/progress cannot be the reminder target")


class Gateway:
    """Uses the existing owner's pinned request after explicit route extension.

    No new token reader, fallback HTTP client, or unverified destination discovery.
    """

    def __init__(self, destination, request):
        self.destination, self.request = destination, request
        self._verified = False

    def verify(self):
        self._verified = False
        self._verified = self._verify()
        return self._verified

    def _verify(self):
        d, get = self.destination, self.request
        app = get("GET", "/applications/@me")
        bot = get("GET", "/users/@me")
        if app.get("id") != APPLICATION or bot.get("id") != d.bot_id or bot.get("bot") is not True:
            return False
        channel = get("GET", "/channels/" + d.channel_id)
        if (
            channel.get("id"),
            channel.get("guild_id"),
            channel.get("type"),
            channel.get("name"),
        ) != (d.channel_id, GUILD, 0, "リマインド"):
            return False
        guild = get("GET", "/guilds/" + GUILD)
        member = get("GET", f"/guilds/{GUILD}/members/{d.bot_id}")
        roles = get("GET", "/guilds/" + GUILD + "/roles")
        if guild.get("id") != GUILD or member.get("user", {}).get("id") != d.bot_id:
            return False
        until = member.get("communication_disabled_until")
        if until and datetime.fromisoformat(until.replace("Z", "+00:00")) > datetime.now(UTC):
            return False
        role_ids = {GUILD, *member["roles"]}
        permissions = 0
        for role in roles:
            if role["id"] in role_ids:
                permissions |= int(role["permissions"])
        if guild.get("owner_id") == d.bot_id or permissions & 8:
            return True
        overwrites = channel.get("permission_overwrites", [])
        for scope in ("everyone", "roles", "member"):
            deny = allow = 0
            for entry in overwrites:
                match = (
                    (scope == "everyone" and entry["type"] == 0 and entry["id"] == GUILD)
                    or (
                        scope == "roles"
                        and entry["type"] == 0
                        and entry["id"] in role_ids - {GUILD}
                    )
                    or (scope == "member" and entry["type"] == 1 and entry["id"] == d.bot_id)
                )
                if match:
                    deny |= int(entry["deny"])
                    allow |= int(entry["allow"])
            permissions = (permissions & ~deny) | allow
        required = (1 << 10) | (1 << 11) | (1 << 14)
        return permissions & required == required

    def send(self, payload, key):
        # Engine checks identity/permissions, THEN freshly reads eligibility.
        # Do not place further network reads between that read and the POST.
        if not self._verified:
            raise ValueError("Reminder destination not verified")
        self._verified = False
        safe = dict(payload, allowed_mentions=dict(NO_MENTIONS))
        safe.pop("content", None)
        result = self.request(
            "POST",
            "/channels/" + self.destination.channel_id + "/messages",
            dict(safe, nonce=key[:25], enforce_nonce=True),
        )
        ident = result.get("id")
        if (
            result.get("channel_id") != self.destination.channel_id
            or not isinstance(ident, str)
            or not ident.isdecimal()
        ):
            raise ValueError("Unknown reminder receipt")
        return ident


class Engine:
    def __init__(self, ledger, collector, metadata, gateway, *, clock=lambda: datetime.now(UTC)):
        self.ledger, self.collector, self.metadata, self.gateway = (
            ledger,
            collector,
            metadata,
            gateway,
        )
        self.clock = clock

    def tick(self, now, *, limit=50):
        aware(now)
        result = {"sent": 0, "unknown": 0, "held": 0, "skipped": 0}
        try:
            validate_fields(self.metadata())
            planned = [
                c
                for c in candidates(self.collector(), now, self.ledger.activated_at)
                if self.ledger.db.execute(
                    "SELECT 1 FROM deadline_deliveries WHERE key=?", (c["key"],)
                ).fetchone()
                is None
            ][:limit]
        except Exception:
            return dict(result, status="read_failed")
        for candidate in planned:
            try:
                if not self.gateway.verify():
                    result["held"] += 1
                    continue
                # Destination checks can take time: re-read all eligibility at send boundary.
                validate_fields(self.metadata())
                current_time = self.clock()
                current = {
                    c["key"]: c
                    for c in candidates(self.collector(), current_time, self.ledger.activated_at)
                }
                live = current.get(candidate["key"])
                if live is None:
                    result["skipped"] += 1
                    continue
                payload = render(live)
            except Exception:
                result["held"] += 1
                continue
            if not self.ledger.claim(live, current_time):
                continue
            try:
                receipt = self.gateway.send(payload, live["key"])
                if not isinstance(receipt, str) or not receipt.isdecimal():
                    raise ValueError("Unknown receipt")
                self.ledger.db.execute(
                    "UPDATE deadline_deliveries SET status='sent',message_id=?,updated_at=? WHERE key=? AND status='unknown'",
                    (receipt, self.clock().isoformat(), live["key"]),
                )
                result["sent"] += 1
            except Exception:
                result["unknown"] += 1  # Never retry even HTTP failure or lost success response.
        return dict(result, status="ok")


class ReminderWorker:
    def __init__(self, worker, engine):
        self.worker, self.engine = worker, engine

    def tick(self, now, **kwargs):
        result = self.worker.tick(now, **kwargs)
        # Preserve the original claim_poll owner; no second scheduler or poll reset.
        if result.get("poll") == "ok":
            try:
                result["deadline_reminders"] = self.engine.tick(now)
            except Exception:
                result["deadline_reminders"] = {"status": "held_internal_error"}
        return result

    def close(self):
        try:
            self.engine.ledger.close()
        finally:
            self.worker.close()


def attach(
    worker, path, *, collector, metadata, gateway, activated_at, clock=lambda: datetime.now(UTC)
):
    # Refuse aliases to any existing journal/weekly/mention SQLite connection.
    target = Path(path).resolve()
    current = worker
    seen = set()
    while id(current) not in seen:
        seen.add(id(current))
        for component in ("journal", "weekly_ledger", "outbox"):
            db = getattr(getattr(current, component, None), "db", None)
            if isinstance(db, sqlite3.Connection):
                existing = db.execute("PRAGMA database_list").fetchone()[2]
                if existing and (
                    Path(existing).resolve() == target
                    or (target.exists() and Path(existing).samefile(target))
                ):
                    raise ValueError("Reminder ledger must be separate")
        nested = getattr(current, "worker", None)
        if nested is None:
            break
        current = nested
    ledger = Ledger(path, activated_at=activated_at)
    return ReminderWorker(worker, Engine(ledger, collector, metadata, gateway, clock=clock))

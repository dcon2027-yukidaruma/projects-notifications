"""Project 3 change journal. Python 3.11+, standard library only. CLI never posts."""

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from issue_links import display_metadata
from embed_renderer import render_embed

PROJECT_ID = "EXAMPLE_NODE_5"
PROJECT_URL = "https://github.com/orgs/example-org/projects/3"
GUILD_ID = "7000000000000000004"
CHANNEL_ID = "7000000000000000005"


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


QUERY = """query($cursor:String){organization(login:"example-org"){
 projectV2(number:3){id number title url items(first:100,after:$cursor){totalCount
 pageInfo{hasNextPage endCursor} nodes{id createdAt fullDatabaseId isArchived type
 content{__typename ... on Issue{id createdAt number repository{nameWithOwner} title url state assignees(first:100){nodes{login} pageInfo{hasNextPage}}
 labels(first:100){nodes{name} pageInfo{hasNextPage}} milestone{title dueOn}}
 ... on PullRequest{id createdAt number repository{nameWithOwner} title url state assignees(first:100){nodes{login} pageInfo{hasNextPage}}
 labels(first:100){nodes{name} pageInfo{hasNextPage}} milestone{title dueOn}}
 ... on DraftIssue{id title assignees(first:100){nodes{login} pageInfo{hasNextPage}}}}
 fieldValues(first:100){pageInfo{hasNextPage} nodes{__typename
 ... on ProjectV2ItemFieldTextValue{text field{... on ProjectV2FieldCommon{id name}}}
 ... on ProjectV2ItemFieldNumberValue{number field{... on ProjectV2FieldCommon{id name}}}
 ... on ProjectV2ItemFieldDateValue{date field{... on ProjectV2FieldCommon{id name}}}
 ... on ProjectV2ItemFieldSingleSelectValue{name optionId field{... on ProjectV2FieldCommon{id name}}}
 ... on ProjectV2ItemIssueFieldValue{field{... on ProjectV2FieldCommon{id name}}
 issueFieldValue{__typename ... on IssueFieldSingleSelectValue{id name optionId value field{... on IssueFieldSingleSelect{id name}}}}}
 ... on ProjectV2ItemFieldIterationValue{title iterationId startDate duration field{... on ProjectV2FieldCommon{id name}}}
 }}}}}}}"""


def gh_request(operation):
    payload = json.dumps(operation)
    result = subprocess.run(
        ["gh", "api", "graphql", "--input", "-"],
        input=payload,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=90,
    )
    if result.returncode:
        raise RuntimeError("GitHub read failed; previous baseline retained (details suppressed)")
    data = json.loads(result.stdout)
    if data.get("errors"):
        raise RuntimeError("GraphQL errors; incomplete snapshot rejected")
    return data


def gh_graphql(variables):
    return gh_request({"query": QUERY, "variables": variables})


gh_graphql.request = gh_request


def check_connections(value):
    if isinstance(value, dict):
        if value.get("pageInfo", {}).get("hasNextPage"):
            raise ValueError("Nested connection truncated; snapshot rejected")
        for key, child in value.items():
            if key != "pageInfo":
                check_connections(child)
    elif isinstance(value, list):
        for child in value:
            check_connections(child)


def merge_item(items, project, item):
    check_connections(item)
    content = item["content"]
    if not content or content["__typename"] not in ("Issue", "PullRequest", "DraftIssue"):
        raise ValueError("Inaccessible item content; snapshot rejected")
    item_id = item["id"]
    if item_id in items:
        raise ValueError("Duplicate item across pages")
    fields = {}
    for field in item["fieldValues"]["nodes"]:
        if "field" in field and field.get("__typename") != "ProjectV2ItemIssueFieldValue":
            fields[field["field"]["id"]] = field
    items[item_id] = {
        "id": item_id,
        "title": content["title"],
        "url": content.get("url", PROJECT_URL),
        "kind": content["__typename"],
        "archived": item["isArchived"],
        "state": content.get("state"),
        "milestone": content.get("milestone"),
        "assignees": sorted(x["login"] for x in content["assignees"]["nodes"]),
        "labels": sorted(x["name"] for x in content.get("labels", {"nodes": []})["nodes"]),
        "fields": fields,
    }
    reference = display_metadata(project, item, content)
    if reference is not None:
        items[item_id]["_display"] = reference
    if item.get("createdAt") and content.get("createdAt"):
        items[item_id].setdefault("_display", {})["urgent_creation"] = {
            "content_id": content["id"],
            "content_created_at": content["createdAt"],
            "project_created_at": item["createdAt"],
            "native_fields": {
                f["field"]["id"]: f
                for f in item["fieldValues"]["nodes"]
                if f.get("__typename") == "ProjectV2ItemIssueFieldValue" and "field" in f
            },
        }


def collect(api=gh_graphql):
    """All item pages, reject partial errors, truncation, duplicate IDs, wrong project."""
    cursor, seen_cursors, items, expected = None, set(), {}, None
    while True:
        response = api({"cursor": cursor})
        if response.get("errors"):
            raise ValueError("Partial GraphQL response")
        project = response["data"]["organization"]["projectV2"]
        if project["id"] != PROJECT_ID or project["url"] != PROJECT_URL:
            raise ValueError("Wrong project")
        connection = project["items"]
        total = connection["totalCount"]
        if expected is not None and total != expected:
            raise ValueError("Project changed during pagination")
        expected = total
        for item in connection["nodes"]:
            merge_item(items, project, item)

        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            break
        cursor = page["endCursor"]
        if not cursor or cursor in seen_cursors:
            raise ValueError("Invalid pagination cursor")
        seen_cursors.add(cursor)
    if len(items) != expected:
        raise ValueError("Incomplete item collection")
    if callable(getattr(api, "request", None)):
        from scope_reconcile import get_reverse_items

        for item in get_reverse_items(api.request, QUERY, PROJECT_ID, PROJECT_URL, items):
            merge_item(items, project, item)
    return {"schema_version": 1, "project_id": PROJECT_ID, "items": items}


def stable_collect(api=gh_graphql):
    first, second = collect(api), collect(api)
    if canonical(first) != canonical(second):
        raise ValueError("Project changed between reads; try next polling interval")
    return second


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS baseline(id INTEGER PRIMARY KEY CHECK(id=1), snapshot TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE,
          observed_at TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS deliveries(event_id TEXT PRIMARY KEY, status TEXT NOT NULL,
          message_id TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS coverage(id INTEGER PRIMARY KEY CHECK(id=1),
          started_at TEXT NOT NULL, complete_through TEXT NOT NULL, last_observed_at TEXT NOT NULL,
          gap INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS weekly_observation_epochs(
          id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
          complete_through TEXT NOT NULL, last_observed_at TEXT NOT NULL,
          closed_at TEXT, close_reason TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS one_open_weekly_epoch
          ON weekly_observation_epochs((1)) WHERE closed_at IS NULL;
        CREATE TABLE IF NOT EXISTS weekly_event_epochs(
          event_id TEXT PRIMARY KEY, epoch_id INTEGER, boundary INTEGER NOT NULL CHECK(boundary IN (0,1)));
        """)

    @staticmethod
    def _instant(value):
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("Observation clock requires timezone")
        return result.astimezone(timezone.utc)

    def _observation_epoch(self, now, had_baseline):
        """Called inside the snapshot transaction; never invent coverage across a gap."""
        current = self._instant(now)
        active = self.db.execute(
            "SELECT * FROM weekly_observation_epochs WHERE closed_at IS NULL"
        ).fetchone()
        prior = [
            self._instant(r[0])
            for r in self.db.execute("SELECT last_observed_at FROM weekly_observation_epochs")
        ]
        legacy = self.db.execute("SELECT last_observed_at FROM coverage WHERE id=1").fetchone()
        if legacy:
            prior.append(self._instant(legacy[0]))
        if prior and current < max(prior):
            if active:
                self.db.execute(
                    "UPDATE weekly_observation_epochs SET closed_at=last_observed_at,close_reason='clock_regression' WHERE id=?",
                    (active["id"],),
                )
            return None, True
        if active and (current - self._instant(active["last_observed_at"])).total_seconds() > 900:
            self.db.execute(
                "UPDATE weekly_observation_epochs SET closed_at=last_observed_at,close_reason='observation_gap' WHERE id=?",
                (active["id"],),
            )
            active = None
        if active is None:
            epoch = self.db.execute(
                "INSERT INTO weekly_observation_epochs(started_at,complete_through,last_observed_at) VALUES(?,?,?)",
                (now, now, now),
            ).lastrowid
            return epoch, had_baseline
        self.db.execute(
            "UPDATE weekly_observation_epochs SET complete_through=?,last_observed_at=? WHERE id=?",
            (now, now, active["id"]),
        )
        return active["id"], False

    def observe(self, snapshot, observed_at=None):
        if snapshot.get("schema_version") != 1 or snapshot.get("project_id") != PROJECT_ID:
            raise ValueError("Wrong snapshot schema/project")
        items = snapshot["items"]
        if not isinstance(items, dict) or any(k != v["id"] for k, v in items.items()):
            raise ValueError("Invalid snapshot items")
        now = observed_at or utc_now()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT snapshot FROM baseline WHERE id=1").fetchone()
            epoch_id, boundary = self._observation_epoch(now, row is not None)
            events = []
            if row:
                old = json.loads(row[0])["items"]
                for item_id in sorted(old.keys() | items.keys()):
                    before, after = old.get(item_id), items.get(item_id)

                    # Enrich presentation identities silently. Old baselines have
                    # no _display; adding numeric IDs must never fabricate events.
                    def semantic(value):
                        return (
                            None
                            if value is None
                            else {k: v for k, v in value.items() if k != "_display"}
                        )

                    if semantic(before) == semantic(after):
                        continue
                    kind = "added" if before is None else "removed" if after is None else "changed"
                    changed = sorted(
                        k
                        for k in (before or {}).keys() | (after or {}).keys()
                        if k != "_display"
                        if (before or {}).get(k) != (after or {}).get(k)
                    )
                    payload = {
                        "schema_version": 1,
                        "project_id": PROJECT_ID,
                        "item_id": item_id,
                        "kind": kind,
                        "changed_fields": changed,
                        "before": before,
                        "after": after,
                    }
                    cur = self.db.execute(
                        "INSERT INTO events(observed_at,payload) VALUES(?,?)",
                        (now, canonical(payload)),
                    )
                    event_id = hashlib.sha256(
                        f"{PROJECT_ID}:{cur.lastrowid}:{canonical(payload)}".encode()
                    ).hexdigest()
                    self.db.execute(
                        "UPDATE events SET event_id=? WHERE seq=?", (event_id, cur.lastrowid)
                    )
                    self.db.execute(
                        "INSERT INTO deliveries VALUES(?,'pending',NULL,?)", (event_id, now)
                    )
                    self.db.execute(
                        "INSERT INTO weekly_event_epochs VALUES(?,?,?)",
                        (event_id, epoch_id, int(boundary)),
                    )
                    events.append(event_id)
            self.db.execute("INSERT OR REPLACE INTO baseline VALUES(1,?)", (canonical(snapshot),))
            observer = getattr(self, "new_event_observer", None)
            if observer is not None:
                observer(snapshot, events, now)
            coverage = self.db.execute("SELECT * FROM coverage WHERE id=1").fetchone()
            if coverage is None:
                self.db.execute(
                    "INSERT INTO coverage VALUES(1,?,?,?,?)", (now, now, now, int(row is not None))
                )
            else:
                interval = (
                    datetime.fromisoformat(now.replace("Z", "+00:00"))
                    - datetime.fromisoformat(coverage["last_observed_at"].replace("Z", "+00:00"))
                ).total_seconds()
                gap = coverage["gap"] or interval < 0 or interval > 900
                self.db.execute(
                    "UPDATE coverage SET complete_through=?,last_observed_at=?,gap=? WHERE id=1",
                    (coverage["complete_through"] if gap else now, now, int(gap)),
                )
            self.db.execute("COMMIT")
            return events
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def history(self, after_seq=0, through_seq=None):
        limit = through_seq if through_seq is not None else 9223372036854775807
        return [
            dict(
                json.loads(r["payload"]),
                seq=r["seq"],
                event_id=r["event_id"],
                observed_at=r["observed_at"],
            )
            for r in self.db.execute(
                "SELECT * FROM events WHERE seq>? AND seq<=? ORDER BY seq", (after_seq, limit)
            )
        ]

    def deliver_once(self, event_id, transport):
        """Persist unknown BEFORE transport: concurrent workers/crashes cannot blindly resend."""
        with self.db:
            claimed = self.db.execute(
                "UPDATE deliveries SET status='unknown',updated_at=? WHERE event_id=? AND status='pending'",
                (utc_now(), event_id),
            ).rowcount
        if not claimed:
            return False
        row = self.db.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
        event = dict(json.loads(row["payload"]), event_id=event_id)
        # Any exception, including timeout/HTTP error, deliberately leaves unknown.
        payload = render(event)
        prepare = getattr(transport, "prepare_event", None)
        if prepare is not None:
            payload = prepare(event, payload)
        message_id = transport.send(payload, event_id[:25])
        if not isinstance(message_id, str) or not message_id.isdecimal():
            raise ValueError("Unconfirmed Discord response; delivery remains unknown")
        self.db.execute(
            "UPDATE deliveries SET status='sent',message_id=?,updated_at=? WHERE event_id=?",
            (message_id, utc_now(), event_id),
        )
        return True

    def close(self):
        self.db.close()

    def record_gap(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("UPDATE coverage SET gap=1 WHERE id=1")
            self.db.execute(
                "UPDATE weekly_observation_epochs SET closed_at=last_observed_at,close_reason='poll_failure' WHERE closed_at IS NULL"
            )
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def weekly_history(self):
        """Version 1 wire contract of task-2; never invent historical coverage."""
        self.db.execute("BEGIN")
        try:
            coverage = self.db.execute(
                "SELECT * FROM weekly_observation_epochs WHERE closed_at IS NULL"
            ).fetchone()
            if coverage is None:
                raise ValueError("No complete active observation interval")
            result = {
                "schema_version": 1,
                "project_url": PROJECT_URL,
                "observation_started_at": coverage["started_at"],
                "complete_through": coverage["complete_through"],
                "events": [],
            }
            for event in self.history():
                assignment = self.db.execute(
                    "SELECT epoch_id,boundary FROM weekly_event_epochs WHERE event_id=?",
                    (event["event_id"],),
                ).fetchone()
                if (
                    assignment is None
                    or assignment["boundary"]
                    or assignment["epoch_id"] != coverage["id"]
                ):
                    continue
                if datetime.fromisoformat(
                    event["observed_at"].replace("Z", "+00:00")
                ) > datetime.fromisoformat(coverage["complete_through"].replace("Z", "+00:00")):
                    continue
                before, after = event["before"] or {}, event["after"] or {}
                base = {
                    "occurred_at": event["observed_at"],
                    "item": {"id": event["item_id"], "title": (after or before)["title"]},
                }
                if event["kind"] in ("added", "removed"):
                    result["events"].append(
                        dict(base, event_id=event["event_id"], kind="item_" + event["kind"])
                    )
                    continue
                for key in event["changed_fields"]:
                    if key == "fields":
                        left, right = before.get(key, {}), after.get(key, {})
                        for field_id in sorted(left.keys() | right.keys()):
                            if left.get(field_id) == right.get(field_id):
                                continue
                            value = right.get(field_id) or left[field_id]
                            label = value["field"]["name"]
                            name = {"Status": "status", "Target date": "due_date"}.get(label, label)

                            def scalar(v):
                                if v is None:
                                    return None
                                for prop in ("name", "date", "text", "number", "title"):
                                    if prop in v:
                                        return str(v[prop]) if v[prop] is not None else None
                                return canonical(v)

                            result["events"].append(
                                dict(
                                    base,
                                    event_id=event["event_id"] + ":" + field_id,
                                    kind="field_changed",
                                    field=name,
                                    before=scalar(left.get(field_id)),
                                    after=scalar(right.get(field_id)),
                                )
                            )
                    elif key != "id":

                        def wire(v):
                            return v if v is None or isinstance(v, (str, list)) else canonical(v)

                        result["events"].append(
                            dict(
                                base,
                                event_id=event["event_id"] + ":" + key,
                                kind="field_changed",
                                field=key,
                                before=wire(before.get(key)),
                                after=wire(after.get(key)),
                            )
                        )
            return result
        finally:
            self.db.execute("ROLLBACK")


def render(event):
    return render_embed(event, PROJECT_URL)


class DiscordTransport:
    """Future deployment adapter. Never used by this CLI. Token provided in memory only."""

    def __init__(self, token, request=None):
        self.token = token
        self.request = request or self._request

    def _request(self, method, path, payload=None):
        req = urllib.request.Request(
            "https://discord.com/api/v10" + path,
            method=method,
            data=None if payload is None else json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": "Bot " + self.token,
                "Content-Type": "application/json",
                "User-Agent": "DCONProjectsChangeBot/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                return json.load(response)
        except Exception:
            # Suppress exception chains/response bodies to avoid credential disclosure.
            raise RuntimeError("Discord request failed; delivery requires reconciliation") from None

    def send(self, payload, nonce):
        channel = self.request("GET", f"/channels/{CHANNEL_ID}")
        if (
            channel.get("id") != CHANNEL_ID
            or channel.get("guild_id") != GUILD_ID
            or channel.get("name") != "一般"
            or channel.get("type") != 0
        ):
            raise ValueError("Discord destination identity mismatch; send blocked")
        result = self.request(
            "POST",
            f"/channels/{CHANNEL_ID}/messages",
            dict(payload, nonce=nonce, enforce_nonce=True),
        )
        if result.get("channel_id") != CHANNEL_ID:
            raise ValueError("Discord response destination mismatch; outcome unknown")
        return result.get("id")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="runtime/projects.db")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("poll", help="Read twice with existing gh login, journal only; never posts")
    export = sub.add_parser("export", help="Read-only JSONL history for weekly bot")
    export.add_argument("--after-seq", type=int, default=0)
    export.add_argument("--through-seq", type=int)
    sub.add_parser("preview", help="Preview pending messages; never marks delivered")
    sub.add_parser("weekly-export", help="Version 1 weekly bot JSON, read-only")
    args = parser.parse_args()
    if args.command == "weekly-export":
        journal = Journal.__new__(Journal)
        journal.db = sqlite3.connect(
            Path(args.db).resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None
        )
        journal.db.row_factory = sqlite3.Row
        try:
            print(canonical(journal.weekly_history()))
        finally:
            journal.close()
        return
    if args.command == "export":
        # Read-only connection prevents creating a missing DB or altering schema.
        db = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        limit = args.through_seq if args.through_seq is not None else 9223372036854775807
        for row in db.execute(
            "SELECT * FROM events WHERE seq>? AND seq<=? ORDER BY seq", (args.after_seq, limit)
        ):
            print(
                canonical(
                    dict(
                        json.loads(row["payload"]),
                        seq=row["seq"],
                        event_id=row["event_id"],
                        observed_at=row["observed_at"],
                    )
                )
            )
        db.close()
        return
    try:
        snapshot = stable_collect() if args.command == "poll" else None
    except Exception:
        if Path(args.db).exists():
            journal = Journal(args.db)
            journal.record_gap()
            journal.close()
        raise
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    journal = Journal(args.db)
    try:
        if snapshot is not None:
            print(
                canonical(
                    {"new_events": len(journal.observe(snapshot)), "items": len(snapshot["items"])}
                )
            )
        else:
            for row in journal.db.execute(
                "SELECT e.* FROM events e JOIN deliveries d USING(event_id) WHERE d.status='pending' ORDER BY seq"
            ):
                print(canonical(render(dict(json.loads(row["payload"]), event_id=row["event_id"]))))
    finally:
        journal.close()


if __name__ == "__main__":
    main()

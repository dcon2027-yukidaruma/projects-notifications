"""Opt-in, standalone mention adapter. Not installed in Worker or any live bot."""

import hashlib
import json
import re
import sqlite3
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlencode

from project_bot import CHANNEL_ID, GUILD_ID, PROJECT_URL, canonical
from mention_exclusions import ExclusionPolicy

SHEET_ID = "EXAMPLE_PRIVATE_SHEET"
LOGIN = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?\Z")


class Hold(ValueError):
    """Missing/ambiguous/unverified mapping: no post, operator reconciliation required."""


def normalize_login(value):
    if not isinstance(value, str) or not LOGIN.fullmatch(value.strip()) or "--" in value:
        raise Hold("Invalid GitHub login")
    return value.strip().casefold()


class Directory:
    def __init__(self, rows, *, loaded_at, source_id=SHEET_ID, sheet="Sheet1"):
        if source_id != SHEET_ID or sheet != "Sheet1" or loaded_at.tzinfo is None:
            raise Hold("Wrong mapping source/time")
        if not rows or rows[0].count("GitHub") != 1 or rows[0].count("DiscordのID") != 1:
            raise Hold("Mapping headers missing or ambiguous")
        gh, dc = rows[0].index("GitHub"), rows[0].index("DiscordのID")
        self.loaded_at = loaded_at
        self.entries, self.ambiguous = {}, set()
        reverse = {}
        projection = []
        for row in rows[1:]:
            raw = row[gh] if gh < len(row) else ""
            discord = row[dc] if dc < len(row) else ""
            projection.append([raw, discord])
            valid = (
                isinstance(discord, str)
                and re.fullmatch(r"[0-9]{17,20}", discord)
                and 0 < int(discord) < 2**64
            )
            try:
                login = normalize_login(raw)
            except Hold:
                if valid:
                    reverse.setdefault(discord, []).append(None)
                continue
            # Numeric cells are rejected: a Sheets double may have lost snowflake precision.
            if login in self.entries:
                self.ambiguous.add(login)
            self.entries[login] = discord if valid else None
            if valid:
                reverse.setdefault(discord, []).append(login)
        for logins in reverse.values():
            if len(logins) > 1:
                self.ambiguous.update(x for x in logins if x is not None)
        self.fingerprint = hashlib.sha256(canonical(projection).encode()).hexdigest()

    def resolve(self, logins, now):
        age = now - self.loaded_at
        if age < timedelta(0) or age > timedelta(minutes=10):
            raise Hold("Mapping stale or clock inconsistent")
        result = {}
        for raw in logins:
            login = normalize_login(raw)
            if login in self.ambiguous or not self.entries.get(login):
                raise Hold("Mapping missing, blank, duplicate, or invalid")
            result[login] = self.entries[login]
        return result


class SheetDirectoryReader:
    """Optional read-only loader. Discover headers, then read only the two ID columns."""

    def __init__(self, token, request=None, clock=lambda: datetime.now(timezone.utc)):
        self.token, self.request, self.clock = token, request or self._request, clock

    def _request(self, path):
        req = urllib.request.Request(
            "https://sheets.googleapis.com/v4" + path,
            headers={"Authorization": "Bearer " + self.token},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response)
        except Exception:
            raise Hold("Mapping read failed; do not use stale cached identities") from None

    def __call__(self):
        meta = self.request(f"/spreadsheets/{SHEET_ID}?fields=spreadsheetId,sheets.properties")
        if meta.get("spreadsheetId") != SHEET_ID:
            raise Hold("Wrong spreadsheet")
        sheets = [x["properties"] for x in meta["sheets"] if x["properties"]["sheetId"] == 0]
        if len(sheets) != 1 or sheets[0]["title"] != "Sheet1" or sheets[0].get("hidden", False):
            raise Hold("Mapping sheet identity changed")
        count = sheets[0]["gridProperties"]["rowCount"]
        columns = sheets[0]["gridProperties"]["columnCount"]
        if not 1 <= count <= 5000 or not 1 <= columns <= 52:
            raise Hold("Mapping range exceeds reviewed bound")

        def letter(index):
            result = ""
            while index:
                index, remainder = divmod(index - 1, 26)
                result = chr(65 + remainder) + result
            return result

        header = self.request(f"/spreadsheets/{SHEET_ID}/values/Sheet1!A1:{letter(columns)}1")
        header_rows = header.get("values", [])
        if not header_rows or len(header_rows) != 1:
            raise Hold("Mapping header read incomplete")
        headers = header_rows[0]
        if headers.count("DiscordのID") != 1 or headers.count("GitHub") != 1:
            raise Hold("Mapping header ambiguous")
        dc, gh = letter(headers.index("DiscordのID") + 1), letter(headers.index("GitHub") + 1)
        query = urlencode(
            [
                ("ranges", f"Sheet1!{dc}1:{dc}{count}"),
                ("ranges", f"Sheet1!{gh}1:{gh}{count}"),
                ("valueRenderOption", "FORMATTED_VALUE"),
            ]
        )
        values = self.request(f"/spreadsheets/{SHEET_ID}/values:batchGet?" + query)
        ranges = values.get("valueRanges", [])
        if values.get("spreadsheetId") != SHEET_ID or len(ranges) != 2:
            raise Hold("Mapping columns incomplete")
        discord, github = (x.get("values", []) for x in ranges)
        if not discord or not github or discord[0] != ["DiscordのID"] or github[0] != ["GitHub"]:
            raise Hold("Mapping column headers changed")
        if any(len(row) > 1 for row in discord + github):
            raise Hold("Unexpected mapping cell shape")

        def cell(rows, i):
            return rows[i][0] if i < len(rows) and rows[i] else ""

        rows = [["GitHub", "DiscordのID"]] + [
            [cell(github, i), cell(discord, i)] for i in range(1, max(len(discord), len(github)))
        ]
        return Directory(rows, loaded_at=self.clock())


class MentionHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.users, self.current, self.text = set(), None, ""
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("pre", "code", "blockquote"):
            self.ignored += 1
        if self.ignored:
            return
        attrs = dict(attrs)
        if tag != "a":
            return
        self.current, self.text = None, ""
        if "user-mention" not in attrs.get("class", "").split():
            return
        url = urlsplit(attrs.get("href", ""))
        if url.scheme != "https" or url.netloc != "github.com" or url.query or url.fragment:
            return
        try:
            login = normalize_login(url.path.removeprefix("/"))
        except Hold:
            return
        # Require GitHub's rendered mention attributes, not an arbitrary profile link.
        if (
            attrs.get("data-hovercard-type") == "user"
            and attrs.get("data-hovercard-url", "").casefold() == f"/users/{login}/hovercard"
        ):
            self.current = login

    def handle_data(self, data):
        if self.current and not self.ignored:
            self.text += data

    def handle_endtag(self, tag):
        if tag in ("pre", "code", "blockquote") and self.ignored:
            self.ignored -= 1
        if self.ignored:
            return
        if tag == "a":
            if self.current and self.text.casefold() == "@" + self.current:
                self.users.add(self.current)
            self.current, self.text = None, ""


def explicit_mentions(body_html):
    if not isinstance(body_html, str):
        raise Hold("Rendered HTML unavailable; do not guess from raw body")
    parser = MentionHTML()
    parser.feed(body_html)
    parser.close()
    return sorted(parser.users)


class GitHubRestReader:
    def __init__(self, token, request=None):
        self.token, self.request = token, request

    def __call__(self, path):
        if (
            (not path.startswith("/repos/") and not re.fullmatch(r"/users/[a-zA-Z0-9-]+", path))
            or "://" in path
            or ".." in path
        ):
            raise Hold("Unexpected source path")
        if self.request:
            return self.request(path)
        req = urllib.request.Request(
            "https://api.github.com" + path,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github.full+json",
                "User-Agent": "DCONProjectsMentionAdapter/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response)
        except Exception:
            raise Hold("GitHub source read failed; source baseline unchanged") from None


def issue_path(url):
    match = re.fullmatch(
        r"https://github\.com/(example-org/[A-Za-z0-9_.-]+)/issues/([1-9][0-9]*)", url
    )
    if not match:
        raise Hold("Source outside verified organization issue scope")
    return f"/repos/{match[1]}/issues/{match[2]}"


def collect_sources(issue_urls, get):
    def once():
        docs = {}
        for url in sorted(set(issue_urls)):
            path = issue_path(url)
            issue = get(path)
            if issue.get("html_url") != url or not issue.get("node_id"):
                raise Hold("Issue identity mismatch")
            if "pull_request" in issue:
                raise Hold("PR review comments need a separate collector; scope unresolved")

            def add(record, kind):
                if (
                    not record.get("node_id")
                    or not record.get("updated_at")
                    or not record.get("created_at")
                ):
                    raise Hold("Source identity/revision missing")
                key = kind + ":" + record["node_id"]
                if key in docs:
                    raise Hold("Duplicate source node")
                mentions = explicit_mentions(record.get("body_html"))
                docs[key] = {
                    "revision": record["updated_at"],
                    "mentions": mentions,
                    "url": record["html_url"],
                    "issue_url": url,
                    "created_at": record["created_at"],
                }

            add(issue, "issue")
            comments, seen = [], set()
            if issue.get("comments", 0):
                for page in range(1, 101):
                    batch = get(path + f"/comments?per_page=100&page={page}")
                    if not isinstance(batch, list):
                        raise Hold("Comment response incomplete")
                    for comment in batch:
                        if (
                            comment.get("node_id") in seen
                            or comment.get("issue_url") != "https://api.github.com" + path
                        ):
                            raise Hold("Comment identity mismatch/duplicate")
                        seen.add(comment.get("node_id"))
                        comments.append(comment)
                    if len(batch) < 100:
                        break
                else:
                    raise Hold("Comment pagination limit reached")
            if len(comments) != issue.get("comments"):
                raise Hold("Comment count changed or incomplete")
            for comment in comments:
                add(comment, "comment")
        return docs

    first, second = once(), once()
    if first != second:
        raise Hold("Source changed during collection")
    return second


class MentionJournal:
    """Own DB, own baseline, no live integration; claim before any Discord POST."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""CREATE TABLE IF NOT EXISTS mention_baseline(id INTEGER PRIMARY KEY, docs TEXT);
        CREATE TABLE IF NOT EXISTS mention_meta(id INTEGER PRIMARY KEY, observed_at TEXT);
        CREATE TABLE IF NOT EXISTS mention_outbox(seq INTEGER PRIMARY KEY AUTOINCREMENT,
          source_key TEXT UNIQUE, event_id TEXT UNIQUE, logins TEXT, state TEXT, message_id TEXT, source_url TEXT);""")

    def stage(self, source_key, logins, source_url=None):
        logins = sorted({normalize_login(x) for x in logins})
        if not logins:
            return None
        event_id = hashlib.sha256(source_key.encode()).hexdigest()
        if source_url is not None and (
            not source_url.startswith("https://github.com/example-org/")
            and source_url != PROJECT_URL
        ):
            raise Hold("Unexpected notification source URL")
        self.db.execute(
            "INSERT OR IGNORE INTO mention_outbox(source_key,event_id,logins,state,source_url) VALUES(?,?,?,'pending',?)",
            (source_key, event_id, canonical(logins), source_url),
        )
        row = self.db.execute(
            "SELECT logins,source_url FROM mention_outbox WHERE source_key=?", (source_key,)
        ).fetchone()
        if row["logins"] != canonical(logins) or row["source_url"] != source_url:
            raise Hold("Conflicting replay for mention source event")
        return event_id

    def observe_documents(self, docs, observed_at=None):
        observed_at = observed_at or datetime.now(timezone.utc).isoformat()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT docs FROM mention_baseline WHERE id=1").fetchone()
            old = json.loads(row["docs"]) if row else {}
            meta = self.db.execute("SELECT observed_at FROM mention_meta WHERE id=1").fetchone()
            old_scopes = {doc["issue_url"] for doc in old.values()}
            ids = []
            if row:
                for key, doc in sorted(docs.items()):
                    if doc["issue_url"] not in old_scopes:
                        # Newly added old Project issues must not replay historical mentions.
                        if meta is None or datetime.fromisoformat(
                            doc["created_at"].replace("Z", "+00:00")
                        ) <= datetime.fromisoformat(meta["observed_at"].replace("Z", "+00:00")):
                            continue
                    added = set(doc["mentions"]) - set(old.get(key, {}).get("mentions", []))
                    if added:
                        # Monotonic seq prevents a repeated edit/re-add being lost if revision resolution ties.
                        sequence = self.db.execute(
                            "SELECT COALESCE(MAX(seq),0)+1 FROM mention_outbox"
                        ).fetchone()[0]
                        event = self.stage(
                            f"document:{key}:{doc['revision']}:{sequence}", added, doc["url"]
                        )
                        ids.append(event)
            self.db.execute(
                "INSERT OR REPLACE INTO mention_baseline VALUES(1,?)", (canonical(docs),)
            )
            self.db.execute("INSERT OR REPLACE INTO mention_meta VALUES(1,?)", (observed_at,))
            self.db.execute("COMMIT")
            return ids
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def stage_assignment(self, project_event):
        # Consume durable original event IDs; never infer old assignment history at first baseline.
        before, after = project_event.get("before") or {}, project_event.get("after") or {}
        added = set(after.get("assignees", [])) - set(before.get("assignees", []))
        return self.stage(
            "project-assignment:" + project_event["event_id"], added, (after or before).get("url")
        )

    def close(self):
        self.db.close()


class MentionDelivery:
    """Independent opt-in transport. Existing notifications still suppress all mentions."""

    def __init__(
        self, journal, gateway, directory_loader, github_user, guild_member, exclusion_loader=None
    ):
        self.journal, self.gateway, self.directory_loader = journal, gateway, directory_loader
        self.github_user, self.guild_member = github_user, guild_member
        self.exclusion_loader = exclusion_loader or ExclusionPolicy.load

    def deliver(self, event_id, now):
        row = self.journal.db.execute(
            "SELECT * FROM mention_outbox WHERE event_id=?", (event_id,)
        ).fetchone()
        if not row:
            raise Hold("Unknown event")
        if row["state"] != "pending":
            return (
                "suppressed"
                if row["state"] == "suppressed"
                else "already_sent"
                if row["state"] == "sent"
                else "needs_reconciliation"
            )
        try:
            policy = self.exclusion_loader()
        except Exception:
            raise Hold("Notification exclusion policy unavailable; no post") from None
        directory = self.directory_loader()
        recipients = policy.recipients(
            directory.resolve(policy.logins(json.loads(row["logins"])), now)
        )
        if not recipients:
            self.journal.db.execute(
                "UPDATE mention_outbox SET state='suppressed' WHERE event_id=? AND state='pending'",
                (event_id,),
            )
            return "suppressed"
        if len(recipients) > 50:
            raise Hold("Recipient count exceeds reviewed single-message bound")
        for login, discord_id in recipients.items():
            user = self.github_user(login)
            member = self.guild_member(GUILD_ID, discord_id)
            if (
                normalize_login(user.get("login")) != login
                or not isinstance(user.get("id"), int)
                or str(member.get("user", {}).get("id")) != discord_id
            ):
                raise Hold("GitHub identity or Discord membership mismatch")
        if not self.gateway.verify_target(GUILD_ID, CHANNEL_ID):
            raise Hold("Destination or permission mismatch")
        # Re-read before claim; changed mappings are held rather than silently retargeting.
        refreshed = self.directory_loader()
        if directory.fingerprint != refreshed.fingerprint or recipients != refreshed.resolve(
            recipients, now
        ):
            raise Hold("Mapping changed during verification")
        try:
            refreshed_policy = self.exclusion_loader()
        except Exception:
            raise Hold("Notification exclusion policy unavailable; no post") from None
        if policy.fingerprint != refreshed_policy.fingerprint:
            raise Hold("Notification exclusion policy changed before send")
        if not self.journal.db.execute(
            "UPDATE mention_outbox SET state='unknown' WHERE event_id=? AND state='pending'",
            (event_id,),
        ).rowcount:
            return "needs_reconciliation"
        ids = sorted(set(recipients.values()))
        payload = {
            "content": "GitHub通知対象: "
            + " ".join("<@" + value + ">" for value in ids)
            + "\n"
            + (row["source_url"] or PROJECT_URL)
            + "\n変更ID: "
            + event_id,
            "allowed_mentions": {"parse": [], "users": ids, "roles": [], "replied_user": False},
            "flags": 4,
        }
        # SharedDiscordGateway.send_payload intentionally disables mentions. Use its identity-checking
        # raw transport only here, after the explicit verified allowlist has been constructed.
        message_id = self.gateway.transport.send(payload, event_id[:25])
        if not isinstance(message_id, str) or not message_id.isdecimal():
            raise Hold("Receipt unknown")
        self.journal.db.execute(
            "UPDATE mention_outbox SET state='sent',message_id=? WHERE event_id=?",
            (message_id, event_id),
        )
        return "sent"

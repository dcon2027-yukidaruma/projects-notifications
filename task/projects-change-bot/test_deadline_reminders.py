import copy
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import deadline_reminders as d


def at(day=11, hour=12):
    return datetime(2026, 11, day, hour, tzinfo=d.JST)


def item(ident="item1", due="2026-11-13", status="a0000003"):
    return {
        "id": ident,
        "title": "@everyone task",
        "kind": "Issue",
        "archived": False,
        "state": "OPEN",
        "url": "https://github.com/example-org/example-repo/issues/36",
        "fields": {
            d.TARGET_FIELD: {
                "__typename": "ProjectV2ItemFieldDateValue",
                "date": due,
                "field": {"id": d.TARGET_FIELD, "name": "Target date"},
            },
            d.STATUS_FIELD: {
                "__typename": "ProjectV2ItemFieldSingleSelectValue",
                "optionId": status,
                "name": d.STATUSES[status],
                "field": {"id": d.STATUS_FIELD, "name": "Status"},
            },
        },
        "_display": {
            "project_url": d.PROJECT_URL,
            "repository": "example-org/example-repo",
            "issue_number": 36,
            "item_database_id": "600000010",
        },
    }


def snapshot(*items):
    return {"schema_version": 1, "project_id": d.PROJECT, "items": {i["id"]: i for i in items}}


def metadata():
    return {
        "id": d.PROJECT,
        "url": d.PROJECT_URL,
        "fields": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {"id": d.TARGET_FIELD, "name": "Target date", "dataType": "DATE"},
                {
                    "id": d.STATUS_FIELD,
                    "name": "Status",
                    "__typename": "ProjectV2SingleSelectField",
                    "options": [{"id": k, "name": v} for k, v in d.STATUSES.items()],
                },
            ],
        },
    }


class FakeGateway:
    def __init__(self):
        self.calls = []
        self.verified = True
        self.failure = None

    def verify(self):
        return self.verified

    def send(self, payload, key):
        self.calls.append((payload, key))
        if self.failure:
            raise self.failure
        return "600000002"


class ReminderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "reminders.db"
        self.ledger = d.Ledger(self.path, activated_at=at(hour=10))
        self.data = snapshot(item())
        self.gateway = FakeGateway()
        self.engine = d.Engine(
            self.ledger, lambda: self.data, metadata, self.gateway, clock=lambda: at()
        )

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def test_two_and_one_days_before_no_due_day(self):
        due = datetime.fromisoformat("2026-11-13").date()
        self.assertIsNotNone(d.slot_for(due, at(11)))
        self.assertIsNotNone(d.slot_for(due, at(12)))
        self.assertIsNone(d.slot_for(due, at(13)))
        self.assertIsNone(d.slot_for(due, at(10)))

    def test_overdue_day_one_then_seven_days(self):
        due = datetime.fromisoformat("2026-11-13").date()
        for day in (14, 21, 28):
            self.assertIsNotNone(d.slot_for(due, at(day)))
        for day in (15, 20, 22):
            self.assertIsNone(d.slot_for(due, at(day)))

    def test_noon_jst_and_aware_clock(self):
        due = datetime.fromisoformat("2026-11-13").date()
        self.assertIsNone(d.slot_for(due, at(hour=11)))
        self.assertEqual(d.slot_for(due, at().astimezone(d.UTC)), at())
        with self.assertRaises(ValueError):
            d.slot_for(due, datetime(2026, 11, 11))

    def test_no_initial_backfill(self):
        self.assertEqual(d.candidates(self.data, at(hour=14), at(hour=13)), [])
        self.assertEqual(d.candidates(snapshot(item(due="2026-11-01")), at(), at(hour=10)), [])

    def test_sent_restart_same_slot_no_duplicate(self):
        self.assertEqual(self.engine.tick(at())["sent"], 1)
        self.ledger.close()
        self.ledger = d.Ledger(self.path, activated_at=at(hour=15))
        self.engine.ledger = self.ledger
        self.assertEqual(self.engine.tick(at())["sent"], 0)
        self.assertEqual(len(self.gateway.calls), 1)
        self.assertEqual(self.ledger.activated_at, at(hour=10))

    def test_timeout_http_loss_never_retry(self):
        for error in (
            TimeoutError(),
            RuntimeError("HTTP 500"),
            RuntimeError("success then response lost"),
        ):
            with self.subTest(error=type(error).__name__):
                self.ledger.db.execute("DELETE FROM deadline_deliveries")
                self.gateway.failure = error
                self.assertEqual(self.engine.tick(at())["unknown"], 1)
                self.assertEqual(self.engine.tick(at())["unknown"], 0)
                self.assertEqual(
                    self.ledger.db.execute("SELECT status FROM deadline_deliveries").fetchone()[0],
                    "unknown",
                )

    def test_unconfirmed_receipt_held(self):
        self.gateway.send = lambda *a: None
        self.assertEqual(self.engine.tick(at())["unknown"], 1)

    def test_success_then_receipt_commit_failure_never_retries(self):
        original = self.ledger.db

        class BrokenReceipt:
            def execute(self, sql, args=()):
                if sql.startswith("UPDATE deadline_deliveries"):
                    raise sqlite3.OperationalError("disk error")
                return original.execute(sql, args)

        self.ledger.db = BrokenReceipt()
        try:
            self.assertEqual(self.engine.tick(at())["unknown"], 1)
            self.assertEqual(self.engine.tick(at())["sent"], 0)
            self.assertEqual(len(self.gateway.calls), 1)
            self.assertEqual(
                original.execute("SELECT status FROM deadline_deliveries").fetchone()[0], "unknown"
            )
        finally:
            self.ledger.db = original

    def test_duplicate_metadata_is_rejected(self):
        m = metadata()
        m["fields"]["nodes"].append(m["fields"]["nodes"][0])
        with self.assertRaises(ValueError):
            d.validate_fields(m)

    def test_permission_failure_before_claim_leaves_retryable(self):
        self.gateway.verified = False
        self.assertEqual(self.engine.tick(at())["held"], 1)
        self.assertEqual(
            self.ledger.db.execute("SELECT COUNT(*) FROM deadline_deliveries").fetchone()[0], 0
        )
        self.gateway.verified = True
        self.assertEqual(self.engine.tick(at())["sent"], 1)

    def test_latest_completion_deletion_archive_date_change(self):
        variants = [snapshot(), snapshot(item(status=d.DONE)), snapshot(item(due="2026-11-20"))]
        archived = item()
        archived["archived"] = True
        variants.append(snapshot(archived))
        closed = item()
        closed["state"] = "CLOSED"
        variants.append(snapshot(closed))
        for changed in variants:
            with self.subTest(changed=changed):
                reads = iter([snapshot(item()), changed])
                self.engine.collector = lambda: next(reads)
                self.assertEqual(self.engine.tick(at())["skipped"], 1)
                self.assertEqual(self.gateway.calls, [])

    def test_send_payload_uses_latest_title(self):
        changed = item()
        changed["title"] = "latest title"
        reads = iter([snapshot(item()), snapshot(changed)])
        self.engine.collector = lambda: next(reads)
        self.assertEqual(self.engine.tick(at())["sent"], 1)
        self.assertIn("latest title", self.gateway.calls[0][0]["embeds"][0]["title"])

    def test_reopen_same_slot_and_date_roundtrip_no_duplicate(self):
        self.engine.tick(at())
        self.data = snapshot(item(status=d.DONE))
        self.engine.tick(at())
        self.data = snapshot(item(due="2026-11-20"))
        self.engine.tick(at())
        self.data = snapshot(item())
        self.engine.tick(at())
        self.assertEqual(len(self.gateway.calls), 1)

    def test_reopen_unsent_slot_can_send(self):
        self.data = snapshot(item(status=d.DONE))
        self.engine.tick(at())
        self.data = snapshot(item())
        self.assertEqual(self.engine.tick(at())["sent"], 1)

    def test_read_failures_never_claim(self):
        for attribute in ("collector", "metadata"):
            original = getattr(self.engine, attribute)
            setattr(self.engine, attribute, lambda: (_ for _ in ()).throw(ValueError("read error")))
            self.assertEqual(self.engine.tick(at())["status"], "read_failed")
            setattr(self.engine, attribute, original)
        self.assertEqual(self.gateway.calls, [])

    def test_revalidation_failure_no_claim(self):
        calls = [0]

        def collect():
            calls[0] += 1
            if calls[0] > 1:
                raise ValueError("incomplete read")
            return self.data

        self.engine.collector = collect
        self.assertEqual(self.engine.tick(at())["held"], 1)
        self.assertEqual(self.gateway.calls, [])

    def test_status_unknown_and_malformed_date_hold(self):
        for kind in ("renamed", "unknown_option", "bad_date"):
            value = item()
            if kind == "renamed":
                value["fields"][d.STATUS_FIELD]["name"] = "unknown"
            if kind == "unknown_option":
                value["fields"][d.STATUS_FIELD]["optionId"] = "new-option"
            if kind == "bad_date":
                value["fields"][d.TARGET_FIELD]["date"] = "2026-11-31"
            self.assertEqual(d.candidates(snapshot(value), at(), at(hour=10)), [])

    def test_unset_issue_status_is_incomplete_and_delivered(self):
        self.data["items"]["item1"]["fields"].pop(d.STATUS_FIELD)
        self.assertEqual(self.engine.tick(at())["sent"], 1)
        self.assertEqual(len(self.gateway.calls), 1)

    def test_unset_draft_status_is_incomplete_and_delivered(self):
        value = item()
        value["kind"] = "DraftIssue"
        value["state"] = None
        value["fields"].pop(d.STATUS_FIELD)
        self.data = snapshot(value)
        self.assertEqual(self.engine.tick(at())["sent"], 1)

    def test_malformed_present_status_is_not_unset(self):
        for invalid in (
            None,
            {},
            [],
            "bad",
            {"field": "bad"},
            {
                "__typename": "ProjectV2ItemFieldSingleSelectValue",
                "field": {"id": "wrong"},
                "optionId": "a0000003",
                "name": "やること",
            },
        ):
            value = item()
            value["fields"][d.STATUS_FIELD] = invalid
            self.assertEqual(d.candidates(snapshot(value), at(), at(hour=10)), [])

    def test_unset_status_still_suppresses_closed_archived_and_missing_date(self):
        for kind in ("closed", "merged", "archived", "missing_date"):
            value = item()
            value["fields"].pop(d.STATUS_FIELD)
            if kind == "closed":
                value["state"] = "CLOSED"
            if kind == "merged":
                value["state"] = "MERGED"
            if kind == "archived":
                value["archived"] = True
            if kind == "missing_date":
                value["fields"].pop(d.TARGET_FIELD)
            self.assertEqual(d.candidates(snapshot(value), at(), at(hour=10)), [])

    def test_metadata_changed_or_truncated_blocks(self):
        for kind in ("options", "truncated", "project", "datatype"):
            m = metadata()
            if kind == "options":
                m["fields"]["nodes"][1]["options"].pop()
            if kind == "truncated":
                m["fields"]["pageInfo"]["hasNextPage"] = True
            if kind == "project":
                m["id"] = "wrong"
            if kind == "datatype":
                m["fields"]["nodes"][0]["dataType"] = "TEXT"
            with self.assertRaises(ValueError):
                d.validate_fields(m)

    def test_content_omitted_panel_and_issue_reference(self):
        payload = d.render(d.candidates(self.data, at(), at(hour=10))[0])
        self.assertNotIn("content", payload)
        self.assertEqual(payload["allowed_mentions"], d.NO_MENTIONS)
        embed = payload["embeds"][0]
        self.assertIn("example-repo#36", embed["title"])
        self.assertNotIn("@everyone", embed["title"])
        self.assertIn("pane=issue&itemId=600000010&issue=", embed["url"])

    def test_bad_links_no_arbitrary_url_or_panel(self):
        value = item()
        value["url"] = "https://evil.example/attack"
        c = d.candidates(snapshot(value), at(), at(hour=10))[0]
        self.assertEqual(d.render(c)["embeds"][0]["url"], d.PROJECT_URL)

    def test_draft_without_target_not_eligible(self):
        value = item()
        value["kind"] = "DraftIssue"
        value["state"] = None
        self.assertIsNotNone(d.eligible(value))
        value["fields"].pop(d.TARGET_FIELD)
        self.assertIsNone(d.eligible(value))

    def test_limit_does_not_starve_after_sent_rows(self):
        self.data = snapshot(item("a"), item("b"), item("c"))
        for _ in range(3):
            self.assertEqual(self.engine.tick(at(), limit=1)["sent"], 1)
        self.assertEqual(len(self.gateway.calls), 3)

    def test_midnight_during_revalidation_skips_old_slot(self):
        self.engine.clock = lambda: at(12, 0)
        self.assertEqual(self.engine.tick(at())["skipped"], 1)

    def test_concurrent_claims_and_restart_unknown(self):
        candidate = d.candidates(self.data, at(), at(hour=10))[0]

        def claim(_):
            ledger = d.Ledger(self.path, activated_at=at())
            try:
                return ledger.claim(candidate, at())
            finally:
                ledger.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(claim, range(2))), 1)
        self.assertEqual(self.engine.tick(at())["sent"], 0)

    def test_worker_only_after_successful_original_poll(self):
        for poll, expected in [("ok", True), ("failed", False), ("not_due", False)]:
            base = SimpleNamespace(
                tick=lambda now, **kw: {"poll": poll, "weekly": "sent"}, close=lambda: None
            )
            engine = SimpleNamespace(tick=lambda now: {"sent": 0})
            result = d.ReminderWorker(base, engine).tick(at())
            self.assertEqual("deadline_reminders" in result, expected)
            self.assertEqual(result["weekly"], "sent")

    def test_ledger_alias_existing_is_rejected(self):
        base = SimpleNamespace(journal=SimpleNamespace(db=self.ledger.db))
        with self.assertRaises(ValueError):
            d.attach(
                base,
                self.path,
                collector=lambda: None,
                metadata=metadata,
                gateway=self.gateway,
                activated_at=at(),
            )


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.destination = d.Destination(
            "700000000000000018", d.APPLICATION
        )  # fake destination only
        self.responses = {
            "/applications/@me": {"id": d.APPLICATION},
            "/users/@me": {"id": d.APPLICATION, "bot": True},
            "/channels/" + self.destination.channel_id: {
                "id": self.destination.channel_id,
                "guild_id": d.GUILD,
                "type": 0,
                "name": "リマインド",
                "permission_overwrites": [],
            },
            "/guilds/" + d.GUILD: {"id": d.GUILD},
            f"/guilds/{d.GUILD}/members/{d.APPLICATION}": {
                "user": {"id": d.APPLICATION},
                "roles": [],
            },
            "/guilds/" + d.GUILD + "/roles": [
                {"id": d.GUILD, "permissions": str((1 << 10) | (1 << 11) | (1 << 14))}
            ],
        }
        self.posts = []

        def request(method, path, payload=None):
            if method == "GET":
                return copy.deepcopy(self.responses[path])
            self.posts.append((path, payload))
            return {"id": "12345", "channel_id": self.destination.channel_id}

        self.gateway = d.Gateway(self.destination, request)

    def test_exact_destination_and_no_plain_text_or_mentions(self):
        self.assertTrue(self.gateway.verify())
        self.gateway.send(
            {"content": "@everyone", "allowed_mentions": {"parse": ["everyone"]}, "embeds": [{}]},
            "abc",
        )
        path, body = self.posts[0]
        self.assertEqual(path, "/channels/" + self.destination.channel_id + "/messages")
        self.assertNotIn("content", body)
        self.assertEqual(body["allowed_mentions"], d.NO_MENTIONS)
        self.assertTrue(body["enforce_nonce"])
        with self.assertRaises(ValueError):
            self.gateway.send({"embeds": [{}]}, "second-without-verification")

    def test_wrong_identity_or_destination_fail_before_post(self):
        tests = [
            ("/applications/@me", "id", "other"),
            ("/users/@me", "id", "other"),
            ("/channels/" + self.destination.channel_id, "guild_id", "other"),
            ("/channels/" + self.destination.channel_id, "name", "一般"),
        ]
        for path, field, value in tests:
            old = self.responses[path][field]
            self.responses[path][field] = value
            self.assertFalse(self.gateway.verify())
            self.responses[path][field] = old
        self.assertEqual(self.posts, [])

    def test_embed_permission_and_member_overwrites(self):
        self.responses["/guilds/" + d.GUILD + "/roles"][0]["permissions"] = str(
            (1 << 10) | (1 << 11)
        )
        self.assertFalse(self.gateway.verify())
        self.responses["/channels/" + self.destination.channel_id]["permission_overwrites"] = [
            {"id": d.APPLICATION, "type": 1, "allow": str(1 << 14), "deny": "0"}
        ]
        self.assertTrue(self.gateway.verify())

    def test_reject_existing_routes_and_unverified_id(self):
        for channel in ("", None, "7000000000000000005", "7000000000000000007"):
            with self.assertRaises(ValueError):
                d.Destination(channel, d.APPLICATION)


if __name__ == "__main__":
    unittest.main()

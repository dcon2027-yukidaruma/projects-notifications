import tempfile
import unittest
import sys
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from project_bot import (
    CHANNEL_ID,
    GUILD_ID,
    PROJECT_ID,
    PROJECT_URL,
    DiscordTransport,
    Journal,
    collect,
    render,
    stable_collect,
)


def item(item_id="I1"):
    return {
        "id": item_id,
        "title": "試作 @everyone",
        "url": PROJECT_URL,
        "kind": "Issue",
        "state": "OPEN",
        "archived": False,
        "milestone": None,
        "assignees": ["alice"],
        "labels": [],
        "fields": {
            "F1": {
                "__typename": "ProjectV2ItemFieldDateValue",
                "field": {"id": "F1", "name": "Target date"},
                "date": "2026-11-10",
            }
        },
    }


def snapshot(*items):
    return {"schema_version": 1, "project_id": PROJECT_ID, "items": {x["id"]: x for x in items}}


def page(ids=("I1",), next_cursor=None, total=1):
    nodes = [
        {
            "id": i,
            "isArchived": False,
            "type": "ISSUE",
            "content": {
                "__typename": "Issue",
                "title": "test",
                "url": PROJECT_URL,
                "state": "OPEN",
                "milestone": None,
                "assignees": {"nodes": [{"login": "alice"}], "pageInfo": {"hasNextPage": False}},
                "labels": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            },
            "fieldValues": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        }
        for i in ids
    ]
    return {
        "data": {
            "organization": {
                "projectV2": {
                    "id": PROJECT_ID,
                    "url": PROJECT_URL,
                    "title": "進捗管理",
                    "items": {
                        "totalCount": total,
                        "nodes": nodes,
                        "pageInfo": {
                            "hasNextPage": next_cursor is not None,
                            "endCursor": next_cursor,
                        },
                    },
                }
            }
        }
    }


class BotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "test.db"
        self.j = Journal(self.path)

    def tearDown(self):
        self.j.close()
        self.tmp.cleanup()

    def test_baseline_and_no_change(self):
        self.assertEqual(self.j.observe(snapshot(item())), [])
        self.assertEqual(self.j.observe(snapshot(item())), [])
        self.assertEqual(self.j.history(), [])

    def test_discord_utf16_limit(self):
        self.j.observe(snapshot())
        value = item()
        value["title"] = "😀" * 1000
        value["assignees"] = ["😀" * 2000]
        self.j.observe(snapshot(value))
        payload = render(self.j.history()[0])
        self.assertLessEqual(len(payload.get("content", "").encode("utf-16-le")) // 2, 2000)

    def test_changes_add_remove_and_weekly_cursor(self):
        self.j.observe(snapshot(item()))
        changed = item()
        changed["assignees"] = ["bob"]
        changed["state"] = "CLOSED"
        changed["fields"]["F1"]["date"] = "2026-11-12"
        self.j.observe(snapshot(changed, item("I2")), "2026-11-03T01:00:00Z")
        self.j.observe(snapshot(item("I2")), "2026-11-03T02:00:00Z")
        history = self.j.history()
        self.assertEqual([e["kind"] for e in history], ["changed", "added", "removed"])
        self.assertEqual(history[0]["changed_fields"], ["assignees", "fields", "state"])
        self.assertEqual(len(self.j.history(after_seq=1, through_seq=2)), 1)
        content = render(history[0])
        self.assertIn("2026-11-12", str(content["embeds"]))
        self.assertEqual(content["allowed_mentions"]["parse"], [])
        self.assertNotIn("@everyone", content.get("content", ""))

    def test_reversal_has_distinct_event_ids_and_restart(self):
        self.j.observe(snapshot(item()))
        changed = item()
        changed["state"] = "CLOSED"
        self.j.observe(snapshot(changed))
        self.j.observe(snapshot(item()))
        self.j.observe(snapshot(changed))
        self.assertEqual(len({e["event_id"] for e in self.j.history()}), 3)
        other = Journal(self.path)
        try:
            self.assertEqual(other.observe(snapshot(changed)), [])
        finally:
            other.close()

    def test_sent_once_and_concurrent_worker(self):
        self.j.observe(snapshot())
        event_id = self.j.observe(snapshot(item()))[0]
        other = Journal(self.path)

        class Transport:
            def send(inner, payload, nonce):
                self.assertFalse(other.deliver_once(event_id, inner))
                return "12345"

        try:
            self.assertTrue(self.j.deliver_once(event_id, Transport()))
            self.assertFalse(self.j.deliver_once(event_id, Transport()))
        finally:
            other.close()

    def test_timeout_never_retried_after_restart(self):
        self.j.observe(snapshot())
        event_id = self.j.observe(snapshot(item()))[0]

        class TimeoutTransport:
            def send(self, payload, nonce):
                raise TimeoutError("accepted then response lost")

        with self.assertRaises(TimeoutError):
            self.j.deliver_once(event_id, TimeoutTransport())
        self.j.close()
        self.j = Journal(self.path)
        self.assertFalse(self.j.deliver_once(event_id, TimeoutTransport()))
        self.assertEqual(
            self.j.db.execute("SELECT status FROM deliveries").fetchone()[0], "unknown"
        )

    def test_missing_receipt_unknown(self):
        self.j.observe(snapshot())
        event_id = self.j.observe(snapshot(item()))[0]
        transport = type("T", (), {"send": lambda *args: None})()
        with self.assertRaises(ValueError):
            self.j.deliver_once(event_id, transport)
        self.assertFalse(self.j.deliver_once(event_id, transport))

    def test_transaction_rollback(self):
        self.j.observe(snapshot())
        self.j.db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON deliveries BEGIN SELECT RAISE(ABORT, 'fake disk error'); END"
        )
        with self.assertRaises(Exception):
            self.j.observe(snapshot(item()))
        self.assertEqual(self.j.history(), [])
        self.j.db.execute("DROP TRIGGER fail")
        self.assertEqual(len(self.j.observe(snapshot(item()))), 1)

    def test_pagination(self):
        requests = []

        def api(v):
            requests.append(v["cursor"])
            return page(("I1",), "next", 2) if v["cursor"] is None else page(("I2",), total=2)

        self.assertEqual(len(collect(api)["items"]), 2)
        self.assertEqual(requests, [None, "next"])

    def test_fail_closed_partial_truncation_identity_and_missing_items(self):
        variants = []
        p = page()
        p["errors"] = [{"message": "denied"}]
        variants.append(p)
        p = page()
        p["data"]["organization"]["projectV2"]["id"] = "OTHER"
        variants.append(p)
        p = page(total=2)
        variants.append(p)
        p = page()
        p["data"]["organization"]["projectV2"]["items"]["nodes"][0]["content"] = None
        variants.append(p)
        p = page()
        p["data"]["organization"]["projectV2"]["items"]["nodes"][0]["fieldValues"]["pageInfo"][
            "hasNextPage"
        ] = True
        variants.append(p)
        for variant in variants:
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                collect(lambda _: variant)

    def test_unstable_read_rejected(self):
        values = iter([page(), page(("I2",))])
        with self.assertRaises(ValueError):
            stable_collect(lambda _: next(values))

    def test_target_verification_and_nonce(self):
        calls = []

        def request(method, path, payload=None):
            calls.append((method, path, payload))
            if method == "GET":
                return {"id": CHANNEL_ID, "guild_id": GUILD_ID, "name": "一般", "type": 0}
            return {"id": "123", "channel_id": CHANNEL_ID}

        adapter = DiscordTransport("fake-token", request)
        self.assertEqual(adapter.send({"content": "test"}, "abc"), "123")
        self.assertTrue(calls[1][2]["enforce_nonce"])
        self.assertEqual(calls[1][2]["nonce"], "abc")
        for mismatch in ({"guild_id": "wrong"}, {"id": "wrong"}, {"name": "dot"}, {"type": 1}):
            calls.clear()

            def bad(method, path, payload=None):
                calls.append(method)
                return dict(id=CHANNEL_ID, guild_id=GUILD_ID, name="一般", type=0) | mismatch

            with self.assertRaises(ValueError):
                DiscordTransport("fake", bad).send({}, "a")
            self.assertEqual(calls, ["GET"])

    def test_wrong_snapshot_does_not_replace_baseline(self):
        self.j.observe(snapshot(item()))
        bad = snapshot()
        bad["project_id"] = "other"
        with self.assertRaises(ValueError):
            self.j.observe(bad)
        self.assertEqual(self.j.observe(snapshot(item())), [])

    def test_coverage_start_and_gap_survive_restart(self):
        self.j.observe(snapshot(item()), "2026-11-04T02:50:00Z")
        self.j.observe(snapshot(item()), "2026-11-04T03:00:00Z")
        self.assertEqual(self.j.weekly_history()["complete_through"], "2026-11-04T03:00:00Z")
        self.j.record_gap()
        self.j.close()
        self.j = Journal(self.path)
        self.j.observe(snapshot(), "2026-11-04T03:05:00Z")
        history = self.j.weekly_history()
        self.assertEqual(history["observation_started_at"], "2026-11-04T03:05:00Z")
        self.assertEqual(history["complete_through"], "2026-11-04T03:05:00Z")
        self.assertEqual(
            self.j.db.execute("SELECT complete_through,gap FROM coverage WHERE id=1").fetchone()[:],
            ("2026-11-04T03:00:00Z", 1),
        )
        self.assertEqual(history["events"], [])

    def test_large_poll_gap_freezes_watermark(self):
        self.j.observe(snapshot(), "2026-11-04T02:00:00Z")
        self.j.observe(snapshot(item()), "2026-11-04T03:00:00Z")
        self.assertEqual(self.j.weekly_history()["complete_through"], "2026-11-04T03:00:00Z")
        self.assertEqual(self.j.weekly_history()["events"], [])
        self.assertEqual(
            self.j.db.execute("SELECT complete_through,gap FROM coverage WHERE id=1").fetchone()[:],
            ("2026-11-04T02:00:00Z", 1),
        )

    def test_weekly_cli_and_real_weekly_renderer_integration(self):
        import json

        weekly_path = Path(__file__).resolve().parents[2] / "task-2"
        if not (weekly_path / "weekly_progress" / "core.py").exists():
            self.skipTest("Sibling weekly task unavailable")
        at = datetime.fromisoformat("2026-11-01T15:00:00+00:00")
        end = datetime.fromisoformat("2026-11-04T02:50:00+00:00")
        while at < end:
            self.j.observe(snapshot(item()), at.isoformat())
            at += timedelta(minutes=15)
        self.j.observe(snapshot(item()), "2026-11-04T02:50:00Z")
        changed = item()
        changed["assignees"] = ["bob"]
        changed["fields"]["F1"]["date"] = "2026-11-12"
        changed["fields"]["F2"] = {"field": {"id": "F2", "name": "Status"}, "name": "進行中"}
        self.j.observe(snapshot(changed), "2026-11-04T02:55:00Z")
        self.j.observe(snapshot(changed), "2026-11-04T03:00:00Z")
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("project_bot.py")),
                "--db",
                str(self.path),
                "weekly-export",
            ],
            capture_output=True,
            check=True,
        )
        history = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual(
            {e["field"] for e in history["events"]}, {"assignees", "due_date", "status"}
        )
        old_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(weekly_path))
        try:
            from weekly_progress.core import render as weekly_render, timestamp

            report = weekly_render(history, timestamp("2026-11-04T12:00:00+09:00"))
            self.assertIn("bob", report.content)
            self.assertIn("2026-11-12", report.content)
            self.assertEqual(report.key, "project-3:weekly:2026-11-02")
        finally:
            sys.path.remove(str(weekly_path))
            sys.dont_write_bytecode = old_bytecode


if __name__ == "__main__":
    unittest.main()

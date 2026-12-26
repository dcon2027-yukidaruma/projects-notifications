import copy
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from project_bot import CHANNEL_ID, GUILD_ID, Journal
from test_project_bot import item, snapshot, page
from worker import (
    ChangeTransport,
    Settings,
    SharedDiscordGateway,
    WeeklyTransport,
    Worker,
    build_worker,
    latest_weekly_slot,
    run,
)

WEEKLY_PATH = Path(__file__).resolve().parents[2] / "task-2"
UTC = timezone.utc
NOON = datetime(2026, 11, 4, 3, tzinfo=UTC)


def graph_response(payload):
    if "repository(owner:" in payload["query"]:
        variables = payload["variables"]
        return {
            "data": {
                "repository": {
                    "nameWithOwner": variables["owner"] + "/" + variables["repo"],
                    "issues": {"totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False}},
                }
            }
        }
    return page()


class FakeHTTP:
    def __init__(self):
        self.calls = []
        self.posts = []
        self.failure = None
        self.channel = {
            "id": CHANNEL_ID,
            "guild_id": GUILD_ID,
            "name": "一般",
            "type": 0,
            "permission_overwrites": [],
        }
        self.permissions = str((1 << 10) | (1 << 11))

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path))
        if method == "POST":
            self.posts.append(copy.deepcopy(payload))
            if self.failure:
                raise self.failure
            return {"id": str(1000 + len(self.posts)), "channel_id": CHANNEL_ID}
        if path == f"/channels/{CHANNEL_ID}":
            return copy.deepcopy(self.channel)
        if path == "/users/@me":
            return {"id": "BOT", "bot": True}
        if path == f"/guilds/{GUILD_ID}":
            return {"id": GUILD_ID, "owner_id": "OWNER"}
        if path.endswith("/members/BOT"):
            return {"user": {"id": "BOT"}, "roles": []}
        if path.endswith("/roles"):
            return [{"id": GUILD_ID, "permissions": self.permissions}]
        raise AssertionError(path)


@unittest.skipUnless(
    (WEEKLY_PATH / "weekly_progress" / "delivery.py").exists(), "Weekly task unavailable"
)
class WorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(WEEKLY_PATH))
        from weekly_progress.core import render
        from weekly_progress.delivery import Ledger

        cls.render = staticmethod(render)
        cls.Ledger = Ledger

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(str(WEEKLY_PATH))
        sys.dont_write_bytecode = cls.old_bytecode

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal_path = Path(self.tmp.name) / "changes.db"
        self.ledger_path = Path(self.tmp.name) / "weekly.db"
        self.j = Journal(self.journal_path)
        self.ledger = self.Ledger(self.ledger_path)
        self.http = FakeHTTP()
        self.gateway = SharedDiscordGateway("placeholder-never-used", self.http)
        self.current = snapshot(item())
        self.polls = 0
        self.worker = self.make_worker()

    def collect(self):
        self.polls += 1
        return copy.deepcopy(self.current)

    def make_worker(self, collector=None):
        return Worker(
            self.j,
            self.gateway,
            collector=collector or self.collect,
            weekly_render=self.render,
            weekly_ledger=self.ledger,
        )

    def tearDown(self):
        self.j.close()
        self.ledger.close()
        self.tmp.cleanup()

    def baseline(self):
        start = NOON - timedelta(days=2, hours=12)
        at = start
        while at < NOON - timedelta(minutes=10):
            self.j.observe(copy.deepcopy(self.current), at.isoformat())
            at += timedelta(minutes=15)
        self.worker.tick(NOON - timedelta(minutes=10))
        self.current["items"]["I1"]["assignees"] = ["bob"]

    def test_end_to_end_poll_weekly_send_restart_no_duplicates(self):
        self.baseline()
        r = self.worker.tick(NOON)
        self.assertEqual(r["changes_sent"], 1)
        self.assertEqual(r["weekly"], "sent")
        self.assertEqual(len(self.http.posts), 2)
        self.assertTrue(all(p["allowed_mentions"]["parse"] == [] for p in self.http.posts))
        self.j.close()
        self.ledger.close()
        self.j = Journal(self.journal_path)
        self.ledger = self.Ledger(self.ledger_path)
        self.worker = self.make_worker()
        r = self.worker.tick(NOON + timedelta(seconds=30))
        self.assertEqual(r["poll"], "not_due")
        self.assertEqual(r["weekly"], "already_sent")
        self.assertEqual(len(self.http.posts), 2)

    def test_response_lost_after_server_acceptance_both_consumers(self):
        self.baseline()
        self.http.failure = TimeoutError("server accepted; response lost")
        r = self.worker.tick(NOON)
        self.assertEqual(r["changes_unknown"], 1)
        self.assertEqual(r["weekly"], "blocked_or_needs_reconciliation")
        self.assertEqual(len(self.http.posts), 2)
        self.http.failure = None
        self.j.close()
        self.ledger.close()
        self.j = Journal(self.journal_path)
        self.ledger = self.Ledger(self.ledger_path)
        self.worker = self.make_worker()
        r = self.worker.tick(NOON + timedelta(seconds=30))
        self.assertEqual(r["weekly"], "needs_reconciliation")
        self.assertEqual(len(self.http.posts), 2)
        self.assertEqual(
            self.j.db.execute("SELECT status FROM deliveries").fetchone()[0], "unknown"
        )

    def test_http_429_500_403_conservatively_held(self):
        self.baseline()
        self.http.failure = urllib.error.HTTPError("https://example.invalid", 500, "fake", {}, None)
        r = self.worker.tick(NOON)
        self.assertEqual(r["changes_unknown"], 1)
        for code in (429, 403):
            self.http.failure = urllib.error.HTTPError(
                "https://example.invalid", code, "fake", {}, None
            )
            self.worker.tick(NOON + timedelta(seconds=30))
        self.assertEqual(len(self.http.posts), 2)

    def test_wrong_target_stays_pending_no_posts(self):
        self.baseline()
        self.http.channel["guild_id"] = "WRONG"
        r = self.worker.tick(NOON)
        self.assertEqual(r["changes_blocked"], 1)
        self.assertEqual(self.http.posts, [])
        self.assertEqual(
            self.j.db.execute("SELECT status FROM deliveries").fetchone()[0], "pending"
        )
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 0)

    def test_missing_permission_blocks_before_claim(self):
        self.baseline()
        self.http.permissions = str(1 << 10)
        self.worker.tick(NOON)
        self.assertEqual(self.http.posts, [])
        self.assertEqual(
            self.j.db.execute("SELECT status FROM deliveries").fetchone()[0], "pending"
        )

    def test_channel_overwrite_denies_send(self):
        self.http.channel["permission_overwrites"] = [
            {"id": GUILD_ID, "type": 0, "deny": str(1 << 11), "allow": "0"}
        ]
        self.assertFalse(self.gateway.verify_target(GUILD_ID, CHANNEL_ID))

    def test_success_response_but_receipt_commit_failed(self):
        self.baseline()
        self.j.db.execute(
            "CREATE TRIGGER fail_receipt BEFORE UPDATE OF status ON deliveries WHEN NEW.status='sent' BEGIN SELECT RAISE(ABORT,'disk failure'); END"
        )
        self.worker.tick(NOON)
        self.assertEqual(len(self.http.posts), 2)
        self.assertEqual(
            self.j.db.execute("SELECT status FROM deliveries").fetchone()[0], "unknown"
        )
        self.worker.tick(NOON + timedelta(seconds=30))
        self.assertEqual(len(self.http.posts), 2)

    def test_poll_error_preserves_baseline_and_blocks_weekly(self):
        self.baseline()

        def failure():
            raise RuntimeError("fake GitHub HTTP failure")

        worker = self.make_worker(failure)
        r = worker.tick(NOON)
        self.assertEqual(r["poll"], "failed")
        self.assertEqual(r["weekly"], "not_ready")
        self.assertEqual(self.http.posts, [])
        self.assertEqual(self.j.db.execute("SELECT gap FROM coverage").fetchone()[0], 1)

    def test_weekly_adapter_rejects_other_destination(self):
        with self.assertRaises(ValueError):
            WeeklyTransport(self.gateway).send(
                "OTHER", "hello", delivery_key="x", allowed_mentions={}
            )
        self.assertEqual(self.http.posts, [])

    def test_weekly_text_summary_is_preserved_without_embeds(self):
        summary = "Weekly summary: fixture item changed from planned to done."
        WeeklyTransport(self.gateway).send(
            CHANNEL_ID, summary, delivery_key="fixture-summary", allowed_mentions={}
        )
        self.assertEqual(self.http.posts[-1]["content"], summary)
        self.assertNotIn("embeds", self.http.posts[-1])
        self.assertEqual(self.http.posts[-1]["allowed_mentions"]["users"], [])

    def test_scheduler_due_before_noon_and_delayed_slot(self):
        self.assertEqual(latest_weekly_slot(NOON - timedelta(seconds=1)), NOON - timedelta(days=7))
        self.assertEqual(latest_weekly_slot(NOON + timedelta(minutes=10)), NOON)
        with self.assertRaises(ValueError):
            latest_weekly_slot(datetime(2026, 11, 4))

    def test_stopped_foreground_loop_does_nothing(self):
        stop = threading.Event()
        stop.set()
        run(self.worker, stop)
        self.assertEqual(self.polls, 0)

    def test_injected_settings_full_graphql_pipeline(self):
        values = {
            "DISCORD_BOT_TOKEN": "placeholder-discord",
            "GITHUB_READ_TOKEN": "placeholder-github",
            "PROJECTS_DB": str(Path(self.tmp.name) / "factory-changes.db"),
            "WEEKLY_LEDGER_DB": str(Path(self.tmp.name) / "factory-weekly.db"),
        }
        settings = Settings.from_mapping(values)
        requests = []

        def github(payload):
            requests.append(payload)
            return graph_response(payload)

        worker = build_worker(
            settings,
            weekly_render=self.render,
            weekly_ledger_type=self.Ledger,
            github_request=github,
            discord_request=self.http,
        )
        try:
            result = worker.tick(NOON)
            self.assertEqual(result["poll"], "ok")
            self.assertEqual(result["weekly"], "not_ready")
            self.assertEqual(self.http.posts, [])
            self.assertEqual(len(requests), 4)
            self.assertTrue(all(p["query"].startswith("query(") for p in requests))
            self.assertNotIn("placeholder-discord", repr(settings))
            self.assertNotIn("placeholder-github", repr(settings))
            for event in worker.journal.history():
                self.assertNotIn("placeholder", json.dumps(event))
        finally:
            worker.close()

    def test_missing_settings_and_shared_ledger_rejected(self):
        with self.assertRaises(ValueError):
            Settings.from_mapping({})
        with self.assertRaises(ValueError):
            Settings.from_mapping(
                {
                    "DISCORD_BOT_TOKEN": "fake",
                    "GITHUB_READ_TOKEN": "fake",
                    "PROJECTS_DB": "same.db",
                    "WEEKLY_LEDGER_DB": "same.db",
                }
            )

    def test_each_post_http_error_unknown_without_retry(self):
        for code in (403, 429, 500):
            with self.subTest(code=code):
                journal = Journal(Path(self.tmp.name) / f"http-{code}.db")
                try:
                    journal.observe(snapshot())
                    identity = journal.observe(snapshot(item()))[0]
                    http = FakeHTTP()
                    http.failure = urllib.error.HTTPError(
                        "https://example.invalid", code, "fake", {}, None
                    )
                    transport = ChangeTransport(SharedDiscordGateway("fake", http))
                    with self.assertRaises(urllib.error.HTTPError):
                        journal.deliver_once(identity, transport)
                    self.assertFalse(journal.deliver_once(identity, transport))
                    self.assertEqual(len(http.posts), 1)
                    self.assertEqual(
                        journal.db.execute("SELECT status FROM deliveries").fetchone()[0], "unknown"
                    )
                finally:
                    journal.close()


class HTTPAdapterTests(unittest.TestCase):
    def test_http_error_sanitized_no_token(self):
        gateway = SharedDiscordGateway("secret-placeholder")
        with patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.HTTPError(
                "https://example.invalid", 401, "secret-placeholder", {}, None
            ),
        ):
            with self.assertRaises(RuntimeError) as error:
                gateway.verify_target(GUILD_ID, CHANNEL_ID)
        self.assertNotIn("secret-placeholder", str(error.exception))

    def test_429_and_403_before_request_never_send(self):
        for code in (429, 403, 500):

            def failure(*args):
                raise urllib.error.HTTPError("https://example.invalid", code, "fake", {}, None)

            gateway = SharedDiscordGateway("fake", failure)
            with self.assertRaises(urllib.error.HTTPError):
                gateway.verify_target(GUILD_ID, CHANNEL_ID)


if __name__ == "__main__":
    unittest.main()

from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from peer_support import PEER, FakeHTTP, project_bot, snapshot, worker
from weekly_progress.core import CHANNEL, render, timestamp
from weekly_progress.delivery import Ledger
from weekly_progress.integration import export_history, preflight
from weekly_progress.startup import (
    WeeklyConfig,
    GuardedRenderer,
    attach_weekly_guard,
    future_slot,
    window_reason,
)

ROOT = Path(__file__).resolve().parents[1]
NOON = timestamp("2026-11-04T12:00:00+09:00")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads((ROOT / "deploy/weekly.disabled.json").read_text(encoding="utf-8"))

    def test_example_is_disabled_and_schedule_fixed(self):
        self.assertFalse(WeeklyConfig.from_mapping(self.raw).enabled)

    def test_invalid_destination_schedule_unknown_or_secret_keys_rejected(self):
        for key, value in [
            ("channel_id", "OTHER"),
            ("timezone", "UTC"),
            ("hour", 3),
            ("weekday", "Monday"),
            ("enabled", "false"),
            ("max_delay_seconds", 301),
            ("DISCORD_BOT_TOKEN", "placeholder"),
        ]:
            with self.subTest(key=key):
                bad = dict(self.raw, **{key: value})
                with self.assertRaises(ValueError):
                    WeeklyConfig.from_mapping(bad)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.j = project_bot.Journal(Path(self.tmp.name) / "projects.db")
        self.path = Path(self.tmp.name) / "weekly.db"
        self.ledger = Ledger(self.path)
        self.http = FakeHTTP()
        self.transport = worker.WeeklyTransport(
            worker.SharedDiscordGateway("synthetic-not-a-token", self.http)
        )
        self.now = NOON - timedelta(minutes=10)

    def tearDown(self):
        self.j.close()
        self.ledger.close()
        self.tmp.cleanup()

    def history(self):
        at = (NOON - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
        while at < NOON - timedelta(minutes=10):
            self.j.observe(snapshot(), at.isoformat())
            at += timedelta(minutes=15)
        self.j.observe(snapshot(), (NOON - timedelta(minutes=10)).isoformat())
        self.j.observe(snapshot(True), (NOON - timedelta(minutes=5)).isoformat())
        self.j.observe(snapshot(True), NOON.isoformat())
        return self.j.weekly_history()

    def guard(self, enabled=True):
        return GuardedRenderer(
            render, self.ledger.db, WeeklyConfig(enabled), clock=lambda: self.now
        )

    def test_real_export_cli_matches_fixture_and_contract(self):
        expected = self.history()
        actual = export_history(PEER, Path(self.tmp.name) / "projects.db")
        self.assertEqual(actual, expected)
        fixture = json.loads(
            (ROOT / "fixtures/journal-weekly-export.json").read_text(encoding="utf-8")
        )
        self.assertEqual(actual, fixture)
        text = render(actual, NOON).content
        for label in (
            "状態：Todo → In progress",
            "期限：2026-11-06 → 2026-11-10",
            "担当：未設定 → fixture-bob",
            "変更：3件",
        ):
            self.assertIn(label, text)

    def test_missing_database_is_not_created(self):
        path = Path(self.tmp.name) / "absent.db"
        with self.assertRaises(ValueError):
            export_history(PEER, path)
        self.assertFalse(path.exists())

    def test_export_cannot_write_journal(self):
        self.history()
        before = self.j.db.total_changes
        actual = export_history(PEER, Path(self.tmp.name) / "projects.db")
        self.assertEqual(self.j.db.total_changes, before)
        self.assertEqual(len(actual["events"]), 3)
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.ledger.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)

    def test_dry_run_disabled_no_arm_or_http(self):
        report = preflight(self.history(), WeeklyConfig(), NOON)
        self.assertEqual(report["status"], "disabled")
        self.assertFalse(report["live_ready"])
        self.assertFalse(report["armed"])
        self.assertEqual(report["posts"], 0)
        self.assertEqual(self.http.calls, [])
        self.assertIsNone(
            self.ledger.db.execute(
                "SELECT name FROM sqlite_master WHERE name='weekly_activation'"
            ).fetchone()
        )

    def test_cli_dry_run_uses_actual_readonly_export(self):
        self.history()
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "weekly_progress.integration",
                "--config",
                str(ROOT / "deploy/weekly.disabled.json"),
                "--projects-source",
                str(PEER),
                "--db",
                str(Path(self.tmp.name) / "projects.db"),
                "--now",
                NOON.isoformat(),
            ],
            capture_output=True,
            check=True,
        )
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "disabled")
        self.assertIn("変更：3件", report["preview"])
        self.assertEqual(report["posts"], 0)

    def test_gap_and_incomplete_history_held(self):
        self.j.observe(snapshot(), (NOON - timedelta(minutes=10)).isoformat())
        self.j.record_gap()
        self.j.observe(snapshot(True), NOON.isoformat())
        history = self.j.weekly_history()
        self.assertEqual(history["events"], [])
        report = preflight(history, WeeklyConfig(), NOON)
        self.assertEqual(report["status"], "history_held")
        guard = self.guard()
        self.now = NOON
        with self.assertRaisesRegex(ValueError, "Monday"):
            guard(history, NOON)
        self.assertEqual(self.http.posts, [])

    def test_disabled_guard_never_arms(self):
        guard = self.guard(False)
        self.now = NOON
        with self.assertRaisesRegex(ValueError, "disabled"):
            guard(self.history(), NOON)
        self.assertIsNone(
            self.ledger.db.execute(
                "SELECT name FROM sqlite_master WHERE name='weekly_activation'"
            ).fetchone()
        )

    def test_first_start_after_deadline_cannot_send_old_week(self):
        self.now = NOON + timedelta(seconds=1)
        guard = self.guard()
        with self.assertRaisesRegex(ValueError, "not_armed"):
            guard(self.history(), NOON)
        self.assertEqual(guard.first_slot, NOON + timedelta(days=7))
        self.assertEqual(self.http.posts, [])

    def test_exact_deadline_initial_start_also_waits_for_next_week(self):
        self.now = NOON
        self.assertEqual(self.guard().first_slot, NOON + timedelta(days=7))

    def test_monday_start_rejects_previous_week(self):
        self.now = NOON - timedelta(days=2)
        guard = self.guard()
        with self.assertRaisesRegex(ValueError, "not_armed"):
            guard(self.history(), NOON - timedelta(days=7))

    def test_missed_schedule_not_replayed_on_late_restart(self):
        self.guard()
        self.ledger.close()
        self.ledger = Ledger(self.path)
        self.now = NOON + timedelta(minutes=6)
        guard = self.guard()
        with self.assertRaisesRegex(ValueError, "outside_delivery_window"):
            guard(self.history(), NOON)
        self.now = NOON + timedelta(days=4)
        with self.assertRaises(ValueError):
            guard(self.history(), NOON)
        self.assertEqual(self.http.posts, [])

    def test_next_week_and_restart_no_duplicate(self):
        # First process starts too late this week; next week is eligible even after restart.
        self.now = NOON + timedelta(seconds=1)
        self.guard()
        history = self.history()
        next_slot = NOON + timedelta(days=7)
        history["complete_through"] = next_slot.isoformat()
        self.now = next_slot
        guard = self.guard()
        summary = guard(history, next_slot)
        self.assertEqual(self.ledger.deliver(summary, self.transport), "sent")
        self.ledger.close()
        self.ledger = Ledger(self.path)
        self.now += timedelta(seconds=30)
        summary = self.guard()(history, next_slot)
        self.assertEqual(self.ledger.deliver(summary, self.transport), "already_sent")
        self.assertEqual(len(self.http.posts), 1)

    def test_shared_transport_suppresses_mentions_and_reverifies(self):
        self.guard()
        self.now = NOON
        summary = self.guard()(self.history(), NOON)
        self.assertEqual(self.ledger.deliver(summary, self.transport), "sent")
        payload = self.http.posts[0]
        self.assertEqual(
            payload["allowed_mentions"],
            {"parse": [], "users": [], "roles": [], "replied_user": False},
        )
        self.assertTrue(payload["enforce_nonce"])
        self.assertEqual(payload["flags"], 4)
        self.assertGreaterEqual(self.http.calls.count(("GET", "/channels/" + CHANNEL)), 3)

    def test_wrong_guild_channel_name_type_bot_or_permissions_blocks_before_claim(self):
        summary = render(self.history(), NOON)
        for key, value in [("guild_id", "OTHER"), ("id", "OTHER"), ("name", "other"), ("type", 5)]:
            with self.subTest(key=key):
                original = self.http.channel[key]
                self.http.channel[key] = value
                with self.assertRaises(ValueError):
                    self.ledger.deliver(summary, self.transport)
                self.http.channel[key] = original
        self.http.is_bot = False
        with self.assertRaises(ValueError):
            self.ledger.deliver(summary, self.transport)
        self.http.is_bot = True
        self.http.permissions = str(1 << 10)
        with self.assertRaises(ValueError):
            self.ledger.deliver(summary, self.transport)
        self.assertEqual(self.http.posts, [])
        self.assertEqual(self.ledger.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)

    def test_shared_transport_ignores_unsafe_caller_mentions(self):
        self.transport.send(
            CHANNEL, "fixture", delivery_key="test", allowed_mentions={"parse": ["everyone"]}
        )
        self.assertEqual(self.http.posts[0]["allowed_mentions"]["parse"], [])
        with self.assertRaises(ValueError):
            self.transport.send("OTHER", "fixture", delivery_key="test", allowed_mentions={})

    def test_lost_receipt_unknown_no_retry_after_restart(self):
        self.guard()
        self.now = NOON
        history = self.history()
        summary = self.guard()(history, NOON)
        self.http.failure = TimeoutError("mock accepted but receipt lost")
        with self.assertRaises(TimeoutError):
            self.ledger.deliver(summary, self.transport)
        self.ledger.close()
        self.ledger = Ledger(self.path)
        self.http.failure = None
        self.now += timedelta(seconds=30)
        self.assertEqual(
            self.ledger.deliver(self.guard()(history, NOON), self.transport), "needs_reconciliation"
        )
        self.assertEqual(len(self.http.posts), 1)

    def test_wrong_receipt_destination_is_uncertain(self):
        self.http.response_channel = "OTHER"
        summary = render(self.history(), NOON)
        with self.assertRaises(ValueError):
            self.ledger.deliver(summary, self.transport)
        self.assertEqual(self.ledger.deliver(summary, self.transport), "needs_reconciliation")
        self.assertEqual(len(self.http.posts), 1)

    def test_weekly_receipt_commit_failure_not_retried(self):
        self.ledger.db.execute(
            "CREATE TRIGGER fail_receipt BEFORE UPDATE OF state ON deliveries WHEN NEW.state='sent' BEGIN SELECT RAISE(ABORT,'fixture disk failure'); END"
        )
        summary = render(self.history(), NOON)
        with self.assertRaises(sqlite3.DatabaseError):
            self.ledger.deliver(summary, self.transport)
        self.assertEqual(self.ledger.deliver(summary, self.transport), "needs_reconciliation")
        self.assertEqual(len(self.http.posts), 1)

    def test_attach_to_existing_shared_worker_without_replacing_monitor(self):
        existing = worker.Worker(
            self.j,
            worker.SharedDiscordGateway("synthetic", self.http),
            collector=lambda: snapshot(),
            weekly_render=render,
            weekly_ledger=self.ledger,
        )
        collector = existing.collector
        self.assertIs(
            attach_weekly_guard(existing, WeeklyConfig(), clock=lambda: self.now), existing
        )
        self.assertIs(existing.collector, collector)
        self.assertEqual(existing.tick(NOON)["weekly"], "not_ready")
        self.assertEqual(self.http.posts, [])
        with self.assertRaises(ValueError):
            attach_weekly_guard(existing, WeeklyConfig())

    def test_existing_worker_with_guard_full_tick_and_restart(self):
        self.history()

        def build():
            existing = worker.Worker(
                self.j,
                worker.SharedDiscordGateway("synthetic", self.http),
                collector=lambda: snapshot(True),
                weekly_render=render,
                weekly_ledger=self.ledger,
            )
            return attach_weekly_guard(existing, WeeklyConfig(True), clock=lambda: self.now)

        existing = build()
        self.now = NOON
        result = existing.tick(self.now)
        self.assertEqual(result["weekly"], "sent")
        self.assertEqual(result["changes_sent"], 1)
        self.assertEqual(len(self.http.posts), 2)
        self.ledger.close()
        self.ledger = Ledger(self.path)
        self.now += timedelta(seconds=30)
        existing = build()
        self.assertEqual(existing.tick(self.now)["weekly"], "already_sent")
        self.assertEqual(len(self.http.posts), 2)

    def test_existing_worker_first_tick_after_deadline_does_not_send_weekly(self):
        self.j.observe(snapshot(), (NOON - timedelta(minutes=5)).isoformat())
        self.now = NOON + timedelta(seconds=30)
        existing = worker.Worker(
            self.j,
            worker.SharedDiscordGateway("synthetic", self.http),
            collector=lambda: snapshot(),
            weekly_render=render,
            weekly_ledger=self.ledger,
        )
        attach_weekly_guard(existing, WeeklyConfig(True), clock=lambda: self.now)
        self.assertEqual(existing.tick(self.now)["weekly"], "not_ready")
        self.assertEqual(self.http.posts, [])

    def test_clock_and_history_from_future_rejected(self):
        self.guard()
        self.now = NOON
        history = self.history()
        history["complete_through"] = (NOON + timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "future"):
            self.guard()(history, NOON)
        self.assertEqual(preflight(history, WeeklyConfig(), NOON)["status"], "history_held")
        with self.assertRaises(ValueError):
            future_slot(NOON.replace(tzinfo=None))

    def test_grace_boundaries_and_week_boundary(self):
        self.assertIsNone(window_reason(NOON + timedelta(seconds=300), NOON, NOON))
        self.assertEqual(
            window_reason(NOON + timedelta(seconds=301), NOON, NOON), "outside_delivery_window"
        )
        self.assertEqual(window_reason(NOON + timedelta(days=7), NOON, NOON), "not_current_slot")


if __name__ == "__main__":
    unittest.main()

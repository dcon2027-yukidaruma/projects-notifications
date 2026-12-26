import copy
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from datetime import datetime, timedelta, timezone
from project_bot import Journal
from test_project_bot import item, snapshot

UTC = timezone.utc
MONDAY = datetime(2026, 11, 9, tzinfo=timezone(timedelta(hours=9)))


def iso(value):
    return value.isoformat()


class ObservationEpochTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "project.sqlite3"
        self.j = Journal(self.path)
        self.addCleanup(lambda: self.j.close())
        self.value = item()

    def observe(self, at, value=None):
        return self.j.observe(snapshot(value or self.value), iso(at))

    def epochs(self):
        return [
            dict(r)
            for r in self.j.db.execute("SELECT * FROM weekly_observation_epochs ORDER BY id")
        ]

    def restart(self):
        self.j.close()
        self.j = Journal(self.path)

    def test_restart_continues_interval_without_rearming_or_duplicate_events(self):
        self.observe(MONDAY)
        self.observe(MONDAY + timedelta(minutes=5))
        self.restart()
        self.observe(MONDAY + timedelta(minutes=10))
        self.assertEqual(len(self.epochs()), 1)
        self.assertEqual(self.j.history(), [])
        self.assertEqual(self.j.weekly_history()["observation_started_at"], iso(MONDAY))

    def test_gap_boundary_diff_is_normal_notification_but_not_weekly_history(self):
        self.observe(MONDAY)
        changed = copy.deepcopy(self.value)
        changed["title"] = "boundary"
        events = self.observe(MONDAY + timedelta(minutes=16), changed)
        self.assertEqual(len(events), 1)
        self.assertEqual(
            self.j.db.execute("SELECT status FROM deliveries").fetchone()[0], "pending"
        )
        self.assertEqual(self.j.weekly_history()["events"], [])
        self.assertEqual(self.epochs()[0]["close_reason"], "observation_gap")
        next_value = copy.deepcopy(changed)
        next_value["state"] = "CLOSED"
        self.observe(MONDAY + timedelta(minutes=21), next_value)
        self.assertEqual(len(self.j.weekly_history()["events"]), 1)

    def test_exact_15_minutes_continues_and_15_minutes_plus_second_splits(self):
        self.observe(MONDAY)
        self.observe(MONDAY + timedelta(minutes=15))
        self.assertEqual(len(self.epochs()), 1)
        self.observe(MONDAY + timedelta(minutes=30, seconds=1))
        self.assertEqual(len(self.epochs()), 2)

    def test_poll_failure_closes_interval_until_a_new_actual_snapshot(self):
        self.observe(MONDAY)
        self.j.record_gap()
        self.restart()
        with self.assertRaises(ValueError):
            self.j.weekly_history()
        self.observe(MONDAY + timedelta(minutes=5))
        self.assertEqual(len(self.epochs()), 2)
        self.assertEqual(self.epochs()[0]["close_reason"], "poll_failure")
        self.assertEqual(self.j.db.execute("SELECT gap FROM coverage").fetchone()[0], 1)

    def test_clock_regression_never_creates_false_overlapping_coverage(self):
        self.observe(MONDAY)
        self.observe(MONDAY + timedelta(minutes=5))
        self.observe(MONDAY + timedelta(minutes=4))
        with self.assertRaises(ValueError):
            self.j.weekly_history()
        self.observe(MONDAY + timedelta(minutes=3))
        self.assertEqual(len(self.epochs()), 1)
        self.observe(MONDAY + timedelta(minutes=6))
        self.assertEqual(len(self.epochs()), 2)
        self.assertEqual(
            self.j.weekly_history()["observation_started_at"], iso(MONDAY + timedelta(minutes=6))
        )

    def test_legacy_migration_keeps_gap_history_and_sent_unknown_pending(self):
        self.observe(MONDAY)
        for minute in [1, 2, 3]:
            value = copy.deepcopy(self.value)
            value["title"] = str(minute)
            self.observe(MONDAY + timedelta(minutes=minute), value)
        rows = self.j.db.execute("SELECT event_id FROM deliveries ORDER BY rowid").fetchall()
        for row, status in zip(rows, ["sent", "unknown", "pending"]):
            self.j.db.execute(
                "UPDATE deliveries SET status=?,message_id=? WHERE event_id=?",
                (status, "fixture-" + status, row[0]),
            )
        self.j.record_gap()
        before_events = [tuple(r) for r in self.j.db.execute("SELECT * FROM events")]
        before_deliveries = [tuple(r) for r in self.j.db.execute("SELECT * FROM deliveries")]
        legacy = tuple(
            self.j.db.execute("SELECT started_at,complete_through,gap FROM coverage").fetchone()
        )
        self.j.db.execute("DROP TABLE weekly_event_epochs")
        self.j.db.execute("DROP TABLE weekly_observation_epochs")
        self.restart()
        self.assertEqual(self.epochs(), [])
        with self.assertRaises(ValueError):
            self.j.weekly_history()
        resumed = copy.deepcopy(self.value)
        resumed["title"] = "3"
        self.observe(MONDAY + timedelta(minutes=10), resumed)
        self.assertEqual(
            [tuple(r) for r in self.j.db.execute("SELECT * FROM events")], before_events
        )
        self.assertEqual(
            [tuple(r) for r in self.j.db.execute("SELECT * FROM deliveries")], before_deliveries
        )
        self.assertEqual(
            tuple(
                self.j.db.execute("SELECT started_at,complete_through,gap FROM coverage").fetchone()
            ),
            legacy,
        )
        self.assertEqual(self.j.weekly_history()["events"], [])
        self.restart()
        self.observe(MONDAY + timedelta(minutes=11), resumed)
        self.assertEqual(len(self.epochs()), 1)

    def test_boundary_write_failure_rolls_back_snapshot_epoch_and_mapping(self):
        self.observe(MONDAY)
        before = self.epochs()
        self.j.db.execute(
            "CREATE TRIGGER failure BEFORE INSERT ON deliveries BEGIN SELECT RAISE(ABORT,'fixture'); END"
        )
        changed = copy.deepcopy(self.value)
        changed["title"] = "change"
        with self.assertRaises(Exception):
            self.observe(MONDAY + timedelta(minutes=20), changed)
        self.assertEqual(self.epochs(), before)
        self.assertEqual(self.j.history(), [])

    def continuous_week(self, start):
        end = MONDAY + timedelta(days=2, hours=12)
        at = start
        while at <= end:
            self.observe(at)
            at += timedelta(minutes=15)
        if self.epochs()[-1]["complete_through"] != iso(end):
            self.observe(end)
        return end

    def renderer(self):
        import sys

        weekly = Path(__file__).resolve().parents[2] / "task-2"
        if str(weekly) not in sys.path:
            sys.path.insert(0, str(weekly))
        from weekly_progress.core import render

        return render

    def test_whole_monday_to_wednesday_window_is_accepted(self):
        end = self.continuous_week(MONDAY)
        summary = self.renderer()(self.j.weekly_history(), end)
        self.assertTrue(summary.key)
        self.assertNotIn("@everyone", summary.content)

    def test_epoch_start_after_monday_boundary_is_rejected(self):
        end = self.continuous_week(MONDAY + timedelta(seconds=1))
        with self.assertRaises(ValueError):
            self.renderer()(self.j.weekly_history(), end)

    def test_watermark_one_second_before_deadline_does_not_claim_complete_week(self):
        end = MONDAY + timedelta(days=2, hours=12)
        at = MONDAY
        while at < end:
            self.observe(at)
            at += timedelta(minutes=15)
        self.observe(end - timedelta(seconds=1))
        with self.assertRaises(ValueError):
            self.renderer()(self.j.weekly_history(), end)

    def test_backup_integrity_and_restoration_preserve_legacy_rows(self):
        self.observe(MONDAY)
        self.j.record_gap()
        backup = Path(self.temp.name) / "backup.sqlite3"
        with closing(sqlite3.connect(backup)) as destination:
            self.j.db.backup(destination)
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT gap FROM coverage").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT count(*) FROM weekly_observation_epochs").fetchone()[0], 1
            )
        self.observe(MONDAY + timedelta(minutes=5))
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM weekly_observation_epochs").fetchone()[0], 1
            )


if __name__ == "__main__":
    unittest.main()

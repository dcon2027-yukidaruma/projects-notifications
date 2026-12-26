import copy
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from weekly_progress.core import latest_due, render, timestamp, Summary
from weekly_progress.delivery import Ledger

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "history.json"
SLOT = timestamp("2026-11-04T12:00:00+09:00")


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.h = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def test_changes_and_coverage(self):
        text = render(self.h, SLOT).content
        for expected in [
            "変更：3件",
            "状態：Todo → In progress",
            "期限：未設定 → 2026-11-06",
            "担当：未設定 → fixture-user",
            "2026/11/02 00:00",
            "2026/11/04 12:00",
        ]:
            self.assertIn(expected, text)

    def test_cli_utf8_on_windows(self):
        result = subprocess.run(
            [sys.executable, "-m", "weekly_progress", str(FIXTURE), "--slot", SLOT.isoformat()],
            capture_output=True,
            check=True,
        )
        self.assertIn("変更：3件", result.stdout.decode("utf-8"))

    def test_baseline_is_not_change(self):
        self.h["events"] = self.h["events"][:1]
        self.assertIn("観測範囲内の変更はありません", render(self.h, SLOT).content)

    def test_no_changes_with_full_coverage(self):
        self.h["observation_started_at"] = "2026-10-01T00:00:00Z"
        self.h["events"] = []
        text = render(self.h, SLOT).content
        self.assertIn("変更はありません", text)
        self.assertNotIn("開始前", text)

    def test_week_edges_and_slot_cutoff(self):
        self.h["observation_started_at"] = "2026-10-01T00:00:00Z"
        self.h["complete_through"] = "2026-11-05T00:00:00+09:00"
        base = self.h["events"][1]
        times = [
            "2026-11-01T23:59:59+09:00",
            "2026-11-02T00:00:00+09:00",
            "2026-11-04T12:00:00+09:00",
            "2026-11-04T12:00:01+09:00",
        ]
        self.h["events"] = [dict(base, event_id=str(i), occurred_at=t) for i, t in enumerate(times)]
        text = render(self.h, SLOT).content
        self.assertIn("変更：2件", text)
        self.assertNotIn("11/01", text)

    def test_duplicate_and_order(self):
        expected = render(self.h, SLOT)
        self.h["events"] = list(reversed(self.h["events"])) + [self.h["events"][1]]
        self.assertEqual(expected, render(self.h, SLOT))

    def test_conflicting_duplicate_rejected(self):
        other = copy.deepcopy(self.h["events"][1])
        other["after"] = "Done"
        self.h["events"].append(other)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            render(self.h, SLOT)

    def test_incomplete_history_does_not_claim_no_changes(self):
        self.h["complete_through"] = "2026-11-04T11:59:59+09:00"
        with self.assertRaisesRegex(ValueError, "watermark"):
            render(self.h, SLOT)

    def test_started_after_slot_is_not_empty_week(self):
        self.h["observation_started_at"] = "2026-11-05T00:00:00+09:00"
        self.h["complete_through"] = "2026-11-06T00:00:00+09:00"
        with self.assertRaises(ValueError):
            render(self.h, SLOT)

    def test_naive_and_wrong_slot_rejected(self):
        with self.assertRaises(ValueError):
            timestamp("2026-11-04T12:00:00")
        with self.assertRaises(ValueError):
            render(self.h, SLOT + timedelta(minutes=1))

    def test_scheduler_year_boundary_and_utc(self):
        self.assertEqual(
            latest_due(timestamp("2027-01-01T00:00:00Z")).isoformat(), "2026-12-30T12:00:00+09:00"
        )
        self.assertEqual(latest_due(timestamp("2026-11-04T03:00:00Z")), SLOT)
        self.assertEqual(latest_due(SLOT - timedelta(seconds=1)), SLOT - timedelta(days=7))

    def test_mentions_and_length(self):
        self.h["events"][1]["item"]["title"] = "@everyone\n`test`"
        self.assertNotIn("@everyone", render(self.h, SLOT).content)
        base = self.h["events"][1]
        self.h["events"] = [dict(base, event_id=str(i)) for i in range(200)]
        text = render(self.h, SLOT).content
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 1900)
        self.assertIn("200件", text)


class FakeTransport:
    def __init__(self, valid=True, fail=False):
        self.valid, self.fail, self.calls, self.verifications = valid, fail, [], 0

    def verify_target(self, guild_id, channel_id):
        self.verifications += 1
        return self.valid and (guild_id, channel_id) == (
            "7000000000000000004",
            "7000000000000000005",
        )

    def send(self, channel_id, content, **kwargs):
        self.calls.append((channel_id, content, kwargs))
        if self.fail:
            raise TimeoutError("receipt lost after possible send")
        return "fake-message-1"


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "ledger.sqlite3")
        self.ledger = Ledger(self.path)
        self.summary = Summary("project-3:weekly:2026-11-02", "fixture summary")

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def test_restart_duplicate_suppressed(self):
        fake = FakeTransport()
        self.assertEqual(self.ledger.deliver(self.summary, fake), "sent")
        self.ledger.close()
        self.ledger = Ledger(self.path)
        self.assertEqual(self.ledger.deliver(self.summary, fake), "already_sent")
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.verifications, 2)
        self.assertEqual(fake.calls[0][2]["allowed_mentions"], {"parse": []})

    def test_receipt_lost_remains_uncertain_after_restart(self):
        fake = FakeTransport(fail=True)
        with self.assertRaises(TimeoutError):
            self.ledger.deliver(self.summary, fake)
        self.ledger.close()
        self.ledger = Ledger(self.path)
        self.assertEqual(self.ledger.deliver(self.summary, fake), "needs_reconciliation")
        self.assertEqual(len(fake.calls), 1)

    def test_crash_before_send_is_not_blindly_retried(self):
        self.ledger.db.execute(
            "INSERT INTO deliveries VALUES (?, ?, ?, ?, NULL)",
            (self.summary.key, "digest", self.summary.content, "inflight"),
        )
        fake = FakeTransport()
        self.assertEqual(self.ledger.deliver(self.summary, fake), "needs_reconciliation")
        self.assertEqual(fake.calls, [])

    def test_wrong_target_does_not_claim_or_send(self):
        fake = FakeTransport(valid=False)
        with self.assertRaises(ValueError):
            self.ledger.deliver(self.summary, fake)
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.ledger.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)

    def test_two_workers_and_updated_summary_same_week(self):
        other = Ledger(self.path)
        fake = FakeTransport()
        try:
            self.assertEqual(self.ledger.deliver(self.summary, fake), "sent")
            changed = Summary(self.summary.key, "recomputed later")
            self.assertEqual(other.deliver(changed, fake), "already_sent")
        finally:
            other.close()
        self.assertEqual(len(fake.calls), 1)

    def test_next_week_can_send(self):
        fake = FakeTransport()
        self.ledger.deliver(self.summary, fake)
        self.ledger.deliver(Summary("project-3:weekly:2026-11-09", "next week"), fake)
        self.assertEqual(len(fake.calls), 2)

    def test_simultaneous_workers_only_one_attempt(self):
        barrier = Barrier(2)
        fake = FakeTransport()

        def worker():
            ledger = Ledger(self.path)
            try:
                barrier.wait(timeout=5)
                return ledger.deliver(self.summary, fake)
            finally:
                ledger.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            results = [f.result(timeout=10) for f in futures]
        self.assertEqual(results.count("sent"), 1)
        self.assertEqual(len(fake.calls), 1)
        self.assertTrue(set(results) <= {"sent", "already_sent", "needs_reconciliation"})


if __name__ == "__main__":
    unittest.main()

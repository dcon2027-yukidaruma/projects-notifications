import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.parse

import sheet_sync as sync

SOURCE_ROOT = Path(
    os.environ.get(
        "DCON_TEST_SOURCE_ROOT",
        Path(__file__).resolve().parent.parent / "dcon-weekly-recovery-candidate/source",
    )
)
SOURCE = SOURCE_ROOT / "task/projects-change-bot"
sys.path.insert(0, str(SOURCE))
import directory_provider as provider  # noqa: E402 - imports follow explicit pinned-source path setup
from test_directory_provider import DirectoryProviderTests  # noqa: E402 - imports follow explicit pinned-source path setup
from mention_adapter import Hold  # noqa: E402 - imports follow explicit pinned-source path setup

NOW = datetime(2026, 11, 5, 13, tzinfo=timezone.utc)


class ReaderTests(unittest.TestCase):
    def reader(self, callback=None):
        self.calls = []

        def request(url, **kw):
            self.calls.append((url, kw))
            return (
                callback(url, **kw)
                if callback
                else {"access_token": "fixture-token", "token_type": "Bearer", "expires_in": 3600}
            )

        return sync.SheetReader(
            "a" * 40,
            Path("unused"),
            request=request,
            signer=lambda data: b"signature",
            clock=lambda: NOW,
        )

    def test_jwt_fixed_identity_readonly_scope_no_delegated_subject(self):
        reader = self.reader()
        self.assertEqual(reader.token(), "fixture-token")
        url, args = self.calls[0]
        self.assertEqual(url, sync.TOKEN_URL)
        form = urllib.parse.parse_qs(args["data"].decode())
        parts = form["assertion"][0].split(".")

        def decode(value):
            return json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))

        self.assertEqual(decode(parts[0]), {"alg": "RS256", "typ": "JWT", "kid": "a" * 40})
        self.assertEqual(
            decode(parts[1]),
            {
                "iss": sync.ACCOUNT,
                "scope": sync.SCOPE,
                "aud": sync.TOKEN_URL,
                "iat": int(NOW.timestamp()),
                "exp": int(NOW.timestamp()) + 3600,
            },
        )
        self.assertEqual(form["grant_type"], ["urn:ietf:params:oauth:grant-type:jwt-bearer"])

    def test_token_cached_only_in_memory_until_expiry_margin(self):
        r = self.reader()
        r.token()
        r.token()
        self.assertEqual(len(self.calls), 1)
        r.clock = lambda: NOW + timedelta(seconds=3540)
        r.token()
        self.assertEqual(len(self.calls), 2)

    def test_invalid_key_ids_fail_before_signing_or_network(self):
        for key in ["", "a" * 39, "z" * 40, "a" * 40 + "\n", None]:
            with self.assertRaises(sync.SyncHeld):
                sync.SheetReader(key, Path("unused"))

    def test_invalid_token_responses_rejected(self):
        for value in [
            {},
            {"access_token": "x", "token_type": "Bearer", "expires_in": True},
            {"access_token": "x", "token_type": "other", "expires_in": 3600},
            {"access_token": "x", "token_type": "Bearer", "expires_in": 3601},
        ]:
            with self.assertRaises(sync.SyncHeld):
                self.reader(lambda *a, **kw: value).token()

    def test_metadata_and_values_fixed_source_minimal_fields(self):
        r = self.reader()
        r.metadata()
        r.range("Sheet1", "M1:M1000")
        self.assertTrue(self.calls[1][0].startswith(sync.API + "?fields="))
        self.assertIn("spreadsheetId", urllib.parse.unquote(self.calls[1][0]))
        self.assertTrue(self.calls[2][0].startswith(sync.API + "/values/Sheet1%21M1%3AM1000?"))
        self.assertIn("fields=range%2Cvalues", self.calls[2][0])

    def test_other_sheet_arbitrary_ranges_rejected(self):
        r = self.reader()
        for sheet, cells in [
            ("Other", "A1:A2"),
            ("Sheet1", "A:A"),
            ("Sheet1", "A1:A100000"),
            ("Sheet1", "A1:A2?url=evil"),
            ("Sheet1", "A1:A2\n"),
        ]:
            with self.assertRaises(sync.SyncHeld):
                r.range(sheet, cells)
        self.assertEqual(self.calls, [])

    def test_network_endpoint_restrictions(self):
        for url in [
            "https://evil.test",
            sync.API + "evil?fields=x",
            sync.API + "/other",
            sync.TOKEN_URL + "/evil",
        ]:
            with self.assertRaises(sync.SyncHeld):
                sync.request_json(url, token="fixture")

    def test_response_error_details_suppressed(self):
        with patch.object(
            sync.urllib.request, "build_opener", side_effect=RuntimeError("fixture-secret")
        ):
            with self.assertRaisesRegex(sync.SyncHeld, "^google_read_failed$"):
                sync.request_json(sync.API + "?fields=x", token="fixture")

    def test_redirects_not_followed(self):
        self.assertIsNone(
            sync.NoRedirect().redirect_request(None, None, 302, None, None, "https://evil.test")
        )


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.fixture = DirectoryProviderTests()
        self.fixture.setUp()
        self.now, self.mono, self.writes = NOW, 1, []
        self.reader = SimpleNamespace(metadata=self.fixture.metadata, range=self.fixture.read)
        self.sync = sync.Synchronizer(
            self.reader,
            provider,
            Path("unused"),
            clock=lambda: self.now,
            monotonic=lambda: self.mono,
            writer=lambda path, payload: self.writes.append(payload),
        )

    def test_success_reads_only_headers_and_two_columns_preserves_actual_start(self):
        result = self.sync.tick()
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["loaded_at"], NOW.isoformat())
        self.assertEqual(
            self.fixture.calls,
            [("Sheet1", "A1:Z1"), ("Sheet1", "D1:D1000"), ("Sheet1", "B1:B1000")],
        )
        self.assertEqual(
            set(json.loads(self.writes[0])), {"source_id", "sheet", "loaded_at", "rows"}
        )

    def test_five_minute_cadence_not_loop_or_restart_dependent(self):
        self.sync.tick()
        self.mono = 300
        self.assertEqual(self.sync.tick()["status"], "not_due")
        self.mono = 301
        self.now += timedelta(minutes=5)
        self.assertEqual(self.sync.tick()["status"], "updated")
        self.assertEqual(len(self.writes), 2)

    def test_failure_does_not_refresh_snapshot_or_timestamp_and_waits(self):
        self.sync.tick()
        old = self.writes[:]
        self.mono = 301
        self.now += timedelta(minutes=5)
        self.reader.metadata = lambda: (_ for _ in ()).throw(RuntimeError("fixture-secret"))
        self.assertEqual(self.sync.tick(), {"status": "held"})
        self.assertEqual(self.writes, old)
        self.mono = 302
        self.assertEqual(self.sync.tick(), {"status": "not_due"})

    def test_wrong_source_never_overwrites(self):
        self.reader.metadata = lambda: {"spreadsheetId": "wrong"}
        self.assertEqual(self.sync.tick()["status"], "held")
        self.assertEqual(self.writes, [])

    def test_stale_snapshot_holds_after_ten_minutes(self):
        self.sync.tick()
        payload = self.writes[0]
        import hashlib

        with self.assertRaises(Hold):
            provider.verify_snapshot(
                payload, hashlib.sha256(payload).hexdigest(), NOW + timedelta(minutes=10, seconds=1)
            )

    def test_write_failure_suppressed_without_pretending_success(self):
        self.sync.writer = lambda *a: (_ for _ in ()).throw(OSError("fixture-secret"))
        self.assertEqual(self.sync.tick(), {"status": "held"})

    def test_post_replace_durability_uncertain_is_not_precommit_held(self):
        self.sync.writer = lambda *a: (_ for _ in ()).throw(sync.SnapshotDurabilityUncertain(True))
        result = self.sync.tick()
        self.assertEqual(result["status"], "durability_uncertain")
        self.assertTrue(result["replacement_present"])
        self.assertEqual(result["loaded_at"], NOW.isoformat())
        self.assertEqual(len(result["sha256"]), 64)

    def test_post_replace_unverified_result_does_not_claim_current_payload(self):
        self.sync.writer = lambda *a: (_ for _ in ()).throw(sync.SnapshotDurabilityUncertain(False))
        self.assertEqual(
            self.sync.tick(),
            {
                "status": "durability_uncertain",
                "replacement_present": False,
                "loaded_at": None,
                "sha256": None,
            },
        )

    def test_sync_wrapper_keeps_normal_worker_running_on_sync_failure(self):
        worker = SimpleNamespace(
            tick=lambda now, **kw: {"poll": "ok", "weekly": "preserved"}, close=lambda: None
        )
        self.reader.metadata = lambda: (_ for _ in ()).throw(RuntimeError())
        result = sync.SyncedWorker(worker, self.sync).tick(NOW)
        self.assertEqual(
            result, {"poll": "ok", "weekly": "preserved", "sheet_sync": {"status": "held"}}
        )

    def test_tick_uses_post_sync_clock_for_fresh_directory(self):
        seen = []
        worker = SimpleNamespace(tick=lambda now, **kw: seen.append(now) or {}, close=lambda: None)
        after = NOW + timedelta(seconds=20)
        sync.SyncedWorker(worker, self.sync, clock=lambda: after).tick(NOW)
        self.assertEqual(seen, [after])


class LauncherSyncTests(unittest.TestCase):
    def test_default_disabled_does_not_read_key_or_contact_google(self):
        import entrypoint

        with patch.object(sync, "validate_key", side_effect=AssertionError("must not read")):
            self.assertIsNone(entrypoint.configure_sheet_sync({}, SOURCE_ROOT))

    def test_explicit_candidate_uses_pinned_source_without_authenticating(self):
        import entrypoint

        with patch.object(sync, "validate_key", side_effect=AssertionError("must not read")):
            candidate = entrypoint.configure_sheet_sync(
                {"sheet_sync": {"enabled": True, "key_id": "a" * 40}}, SOURCE_ROOT
            )
        self.assertEqual(candidate.reader.key_id, "a" * 40)
        self.assertEqual(candidate.next_due, 0)

    def test_configuration_rejects_extra_scope_or_bad_key(self):
        import entrypoint

        for options in [
            {"enabled": True, "key_id": "a" * 40, "scope": "broad"},
            {"enabled": True},
            {"enabled": 1, "key_id": "a" * 40},
        ]:
            with self.assertRaises(entrypoint.Blocked):
                entrypoint.configure_sheet_sync({"sheet_sync": options}, SOURCE_ROOT)

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX private modes")
    def test_atomic_snapshot_modes_cleanup_and_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            os.chmod(parent, 0o700)
            path = parent / "snapshot.json"
            sync.atomic_snapshot(path, b"first")
            self.assertEqual(path.read_bytes(), b"first")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with patch.object(sync.os, "replace", side_effect=OSError()):
                with self.assertRaises(OSError):
                    sync.atomic_snapshot(path, b"second")
            self.assertEqual(path.read_bytes(), b"first")
            self.assertEqual(list(parent.iterdir()), [path])
            path.unlink()
            path.symlink_to(parent / "elsewhere")
            with self.assertRaises(sync.SyncHeld):
                sync.atomic_snapshot(path, b"third")

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX directory fsync")
    def test_replace_followed_by_directory_fsync_failure_preserves_verified_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            os.chmod(parent, 0o700)
            path = parent / "snapshot.json"
            sync.atomic_snapshot(path, b"old")
            original = os.fsync
            calls = []

            def fsync(fd):
                calls.append(fd)
                if len(calls) == 2:
                    raise OSError("fixture directory fsync failed")
                return original(fd)

            with patch.object(sync.os, "fsync", side_effect=fsync):
                with self.assertRaises(sync.SnapshotDurabilityUncertain) as caught:
                    sync.atomic_snapshot(path, b"new")
            self.assertTrue(caught.exception.present)
            self.assertEqual(path.read_bytes(), b"new")
            self.assertEqual(list(parent.iterdir()), [path])

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX file fsync")
    def test_pre_replace_file_fsync_failure_leaves_old_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            os.chmod(parent, 0o700)
            path = parent / "snapshot.json"
            sync.atomic_snapshot(path, b"old")
            with patch.object(sync.os, "fsync", side_effect=OSError("fixture")):
                with self.assertRaises(OSError):
                    sync.atomic_snapshot(path, b"new")
            self.assertEqual(path.read_bytes(), b"old")
            self.assertEqual(list(parent.iterdir()), [path])


class ActivationBoundaryTests(unittest.TestCase):
    def setUp(self):
        from project_bot import Journal
        from mention_adapter import MentionJournal
        from test_project_bot import item, snapshot

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.project = Journal(root / "project.sqlite3")
        self.addCleanup(self.project.close)
        self.mentions = MentionJournal(root / "mention.sqlite3")
        self.addCleanup(self.mentions.close)
        self.old = snapshot(item())
        self.project.observe(self.old, (NOW - timedelta(minutes=5)).isoformat())
        import copy

        self.fresh = copy.deepcopy(self.old)
        next(iter(self.fresh["items"].values()))["title"] = "current title"
        self.db = self.mentions.db
        self.db.execute(
            "CREATE TABLE integration_cursor(id INTEGER PRIMARY KEY, project_seq INTEGER)"
        )
        self.db.execute("INSERT INTO integration_cursor VALUES(1,0)")
        self.db.execute("INSERT INTO mention_baseline VALUES(1,'{}')")
        self.db.execute(
            "INSERT INTO mention_meta VALUES(1,?)", ((NOW - timedelta(hours=1)).isoformat(),)
        )
        self.reads = []

        def collector():
            self.reads.append("read")
            return self.fresh

        self.runtime = SimpleNamespace(
            journal=self.mentions,
            worker=SimpleNamespace(journal=self.project, collector=collector),
            source_get=lambda path: None,
        )
        self.collect = lambda urls, get: {"current": {"fixture": "verified-rendered-doc"}}

    def test_real_baseline_and_cursor_without_historical_mention_delivery(self):
        result = sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.assertEqual(result["status"], "prepared")
        self.assertEqual(result["posts"], 0)
        self.assertGreater(result["project_seq"], 0)
        self.assertEqual(
            self.db.execute("SELECT project_seq FROM integration_cursor").fetchone()[0],
            result["project_seq"],
        )
        self.assertEqual(self.db.execute("SELECT count(*) FROM mention_outbox").fetchone()[0], 0)
        self.assertEqual(
            json.loads(self.db.execute("SELECT docs FROM mention_baseline").fetchone()[0]),
            self.collect(None, None),
        )
        self.assertGreater(self.project.db.execute("SELECT count(*) FROM events").fetchone()[0], 0)

    def test_sent_unknown_receipts_preserved_and_restart_does_not_reset_boundary(self):
        for state in ["sent", "unknown"]:
            event = self.mentions.stage("fixture-" + state, ["fixture-user"])
            self.db.execute(
                "UPDATE mention_outbox SET state=?,message_id=? WHERE event_id=?",
                (state, "123", event),
            )
        before = [tuple(row) for row in self.db.execute("SELECT * FROM mention_outbox")]
        sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.assertEqual(
            sync.prepare_activation_boundary(
                self.runtime, NOW + timedelta(minutes=1), collect_sources=self.collect
            ),
            {"status": "already_prepared", "posts": 0},
        )
        self.assertEqual(self.reads, ["read"])
        self.assertEqual(
            [tuple(row) for row in self.db.execute("SELECT * FROM mention_outbox")], before
        )

    def test_old_pending_requires_reconciliation_before_any_source_read(self):
        self.mentions.stage("old-pending", ["fixture-user"])
        with self.assertRaisesRegex(sync.SyncHeld, "old_pending"):
            sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.assertEqual(self.reads, [])
        self.assertEqual(self.db.execute("SELECT docs FROM mention_baseline").fetchone()[0], "{}")

    def test_wrong_project_is_held(self):
        self.fresh["project_id"] = "wrong"
        with self.assertRaisesRegex(sync.SyncHeld, "project_mismatch"):
            sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.assertEqual(self.db.execute("SELECT docs FROM mention_baseline").fetchone()[0], "{}")

    def test_boundary_transaction_rolls_back_without_deleting_receipts(self):
        sync.create_activation_schema(self.db)
        self.db.execute(
            "CREATE TRIGGER reject_boundary BEFORE INSERT ON mention_activation_boundary BEGIN SELECT RAISE(ABORT,'fixture'); END"
        )
        with self.assertRaises(Exception):
            sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.assertEqual(self.db.execute("SELECT docs FROM mention_baseline").fetchone()[0], "{}")
        self.assertEqual(
            self.db.execute("SELECT project_seq FROM integration_cursor").fetchone()[0], 0
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM mention_activation_boundary").fetchone()[0], 0
        )

    def test_missing_boundary_skips_mention_runtime_but_keeps_normal_and_weekly_tick(self):
        calls = []
        self.runtime.worker.tick = lambda now, **kw: (
            calls.append("normal_weekly") or {"poll": "ok", "weekly": "preserved"}
        )
        self.runtime.tick = lambda *a, **kw: self.fail("mentions must not run")
        guard = sync.ActivationGuard(self.runtime, clock=lambda: NOW)
        self.assertEqual(guard.prepare_baselines(NOW)["status"], "held")
        self.assertEqual(
            guard.tick(NOW),
            {
                "poll": "ok",
                "weekly": "preserved",
                "mentions": {"status": "held", "reason": "activation_boundary_unverified"},
            },
        )
        self.assertEqual(calls, ["normal_weekly"])
        self.assertEqual(self.db.execute("SELECT docs FROM mention_baseline").fetchone()[0], "{}")

    def test_valid_restart_keeps_boundary_pending_and_runs_mentions(self):
        sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.mentions.stage("real-new-pending", ["fixture-user"])
        boundary = tuple(self.db.execute("SELECT * FROM mention_activation_boundary").fetchone())
        outbox = [tuple(row) for row in self.db.execute("SELECT * FROM mention_outbox")]
        self.runtime.tick = lambda now, **kw: {"poll": "ok", "mentions": "new_work_allowed"}
        for _ in range(2):
            guard = sync.ActivationGuard(self.runtime, clock=lambda: NOW + timedelta(seconds=1))
            self.assertEqual(guard.prepare_baselines(NOW)["status"], "verified_existing")
            self.assertEqual(guard.tick(NOW)["mentions"], "new_work_allowed")
        self.assertEqual(
            tuple(self.db.execute("SELECT * FROM mention_activation_boundary").fetchone()), boundary
        )
        self.assertEqual(
            [tuple(row) for row in self.db.execute("SELECT * FROM mention_outbox")], outbox
        )
        self.assertEqual(self.reads, ["read"])

    def test_inconsistent_boundary_fields_rejected_without_reinitializing(self):
        sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        original = tuple(self.db.execute("SELECT * FROM mention_activation_boundary").fetchone())
        for field, value in [
            ("version", 2),
            ("project_id", "wrong"),
            ("observed_at", (NOW + timedelta(days=1)).isoformat()),
            ("project_seq", 999),
            ("docs_sha256", "invalid"),
            ("outbox_seq", 999),
        ]:
            self.db.execute("UPDATE mention_activation_boundary SET " + field + "=?", (value,))
            self.assertFalse(sync.activation_boundary_valid(self.runtime, NOW))
            with self.assertRaisesRegex(sync.SyncHeld, "inconsistent"):
                sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
            self.db.execute("DELETE FROM mention_activation_boundary")
            self.db.execute(
                "INSERT INTO mention_activation_boundary VALUES(?,?,?,?,?,?,?)", original
            )
        self.assertEqual(self.reads, ["read"])

    def test_normal_baseline_and_cursor_progress_after_boundary_is_valid(self):
        sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.db.execute("UPDATE mention_baseline SET docs='{}'")
        self.db.execute(
            "UPDATE mention_meta SET observed_at=?", ((NOW + timedelta(seconds=1)).isoformat(),)
        )
        self.assertTrue(sync.activation_boundary_valid(self.runtime, NOW + timedelta(seconds=2)))

    def test_unadvanced_baseline_digest_mismatch_and_cursor_rewind_rejected(self):
        sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.db.execute("UPDATE mention_baseline SET docs='{}'")
        self.assertFalse(sync.activation_boundary_valid(self.runtime, NOW))
        self.db.execute(
            "UPDATE mention_meta SET observed_at=?", ((NOW + timedelta(seconds=1)).isoformat(),)
        )
        self.db.execute("UPDATE integration_cursor SET project_seq=0")
        self.assertFalse(sync.activation_boundary_valid(self.runtime, NOW + timedelta(seconds=2)))

    def test_old_receipt_changed_back_to_pending_cannot_bypass_guard(self):
        event = self.mentions.stage("old-unknown", ["fixture-user"])
        self.db.execute("UPDATE mention_outbox SET state='unknown'")
        sync.prepare_activation_boundary(self.runtime, NOW, collect_sources=self.collect)
        self.db.execute("UPDATE mention_outbox SET state='pending' WHERE event_id=?", (event,))
        self.assertFalse(sync.activation_boundary_valid(self.runtime, NOW))


if __name__ == "__main__":
    unittest.main()

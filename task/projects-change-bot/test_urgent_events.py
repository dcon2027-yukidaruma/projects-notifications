import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock
import project_bot as p
import urgent_alerts as a
import urgent_events as e
from test_project_bot import item, snapshot, page

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
POLICY = a.Policy(
    p.PROJECT_ID,
    p.PROJECT_URL,
    "native-wrapper",
    "urgent-option",
    "app",
    "bot",
    p.GUILD_ID,
    p.CHANNEL_ID,
    "general",
    issue_field_id="native-field",
)


def task(urgent=True, ident="new", number=1, created=2, added=3):
    value = item(ident)
    owner = p.PROJECT_URL.split("/")[4]
    value.update(
        url="https://github.com/" + owner + "/example-repo/issues/" + str(number),
        kind="Issue",
        archived=False,
        state="OPEN",
    )
    value.setdefault("_display", {})["urgent_creation"] = {
        "content_id": "content-" + str(number),
        "content_created_at": (NOW + timedelta(seconds=created)).isoformat(),
        "project_created_at": (NOW + timedelta(seconds=added)).isoformat(),
        "native_fields": {
            "native-wrapper": {
                "__typename": "ProjectV2ItemIssueFieldValue",
                "field": {"id": "native-wrapper"},
                "issueFieldValue": {
                    "__typename": "IssueFieldSingleSelectValue",
                    "field": {"id": "native-field"},
                    "name": "Urgent" if urgent else "Medium",
                    "value": "Urgent" if urgent else "Medium",
                    "optionId": "urgent-option" if urgent else "medium-option",
                },
            }
        },
    }
    return value


def metadata():
    return {
        "id": p.PROJECT_ID,
        "url": p.PROJECT_URL,
        "fields": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "id": "native-wrapper",
                    "name": "Priority",
                    "__typename": "ProjectV2SingleSelectField",
                    "options": [],
                }
            ],
        },
        "issue_field": {
            "__typename": "IssueFieldSingleSelect",
            "id": "native-field",
            "name": "Priority",
            "options": [{"id": "urgent-option", "name": "Urgent"}],
        },
    }


class Events(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = p.Journal(Path(self.tmp.name) / "projects.db")
        self.addCleanup(self.journal.close)
        self.ledger = a.Ledger(Path(self.tmp.name) / "urgent.db")
        self.addCleanup(self.ledger.close)
        self.journal.observe(snapshot(), NOW.isoformat())
        self.audit = e.Audit(self.journal, POLICY, NOW)
        self.gateway = SimpleNamespace(
            verify=Mock(return_value=True), send=Mock(return_value="123456")
        )
        self.base = SimpleNamespace(
            journal=self.journal,
            collector=lambda: snapshot(),
            change_gateway=SimpleNamespace(channel_id="progress-fixture"),
            tick=lambda *args, **kw: {"poll": "ok"},
            close=lambda: None,
        )
        self.worker = e.EventWorker(
            self.base,
            self.base,
            self.audit,
            self.ledger,
            POLICY,
            self.gateway,
            metadata,
            lambda: NOW + timedelta(seconds=20),
        )

    def observe(self, *items, seconds=10):
        return self.journal.observe(
            snapshot(*items), (NOW + timedelta(seconds=seconds)).isoformat()
        )

    def progress_sent(self, event):
        self.journal.db.execute(
            "UPDATE deliveries SET status='sent',message_id='999' WHERE event_id=?", (event,)
        )

    def count(self):
        return self.ledger.db.execute("SELECT COUNT(*) FROM urgent_deliveries").fetchone()[0]

    def decision(self):
        return self.journal.db.execute(
            "SELECT * FROM urgent_event_decisions ORDER BY rowid DESC"
        ).fetchone()

    def test_same_added_event_snapshot_decision_and_one_delivery(self):
        event = self.observe(task())[0]
        self.assertEqual(self.decision()["event_id"], event)
        self.assertEqual(self.decision()["reason"], "qualified")
        self.worker.stage()
        self.assertEqual(self.count(), 0)
        self.progress_sent(event)
        self.assertEqual(self.worker.tick(NOW)["urgent_alerts"]["sent"], 1)
        self.assertEqual(self.worker.tick(NOW)["urgent_alerts"]["sent"], 0)
        self.gateway.send.assert_called_once()

    def test_nine_second_input_before_event_is_creation_semantics(self):
        event = self.observe(task(created=1, added=2), seconds=12)[0]
        self.progress_sent(event)
        self.assertEqual(self.worker.tick(NOW)["urgent_alerts"]["sent"], 1)

    def test_task_created_during_network_reads_uses_generation_clock(self):
        self.audit.clock = lambda: NOW + timedelta(seconds=20)
        self.observe(task(created=12, added=13), seconds=10)
        self.assertEqual(self.decision()["reason"], "qualified")
        self.assertEqual(self.decision()["observed_at"], (NOW + timedelta(seconds=20)).isoformat())

    def test_nonurgent_first_event_later_upgrade_never_alerts(self):
        first = self.observe(task(False))[0]
        self.progress_sent(first)
        self.observe(task(True), seconds=20)
        self.worker.tick(NOW)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.decision()["reason"], "initial_event_not_urgent")

    def test_other_edits_after_nonurgent_do_not_create_second_decision(self):
        first = self.observe(task(False))[0]
        self.progress_sent(first)
        updated = task(True)
        updated["title"] = "later edit"
        events = self.observe(updated, seconds=20)
        self.assertEqual(len(events), 1)
        self.worker.tick(NOW)
        self.assertEqual(self.count(), 0)
        self.assertEqual(
            self.journal.db.execute("SELECT COUNT(*) FROM urgent_event_decisions").fetchone()[0], 1
        )

    def test_initial_baseline_creates_no_decisions(self):
        self.journal.new_event_observer = None
        self.journal.db.execute("DELETE FROM baseline")
        self.journal.db.execute("DELETE FROM coverage")
        self.journal.new_event_observer = self.audit.observe
        self.observe(task())
        self.assertIsNone(self.decision())
        self.worker.tick(NOW)
        self.assertEqual(self.count(), 0)

    def test_older_import_is_suppressed(self):
        self.observe(task(created=-1000))
        self.assertEqual(self.decision()["reason"], "old_imported_or_offline_creation")

    def test_created_before_previous_successful_poll_is_import(self):
        self.observe(seconds=5)
        self.observe(task(created=2, added=7), seconds=10)
        self.assertEqual(self.decision()["reason"], "old_imported_or_offline_creation")

    def test_long_poll_gap_establishes_no_alert_boundary(self):
        self.observe(task(created=1000, added=1001), seconds=1002)
        self.assertEqual(self.decision()["reason"], "poll_gap_baseline")

    def test_remove_readd_different_item_id_same_content_suppressed(self):
        first = self.observe(task())[0]
        self.progress_sent(first)
        self.worker.tick(NOW)
        self.observe(seconds=15)
        self.observe(task(ident="readded"), seconds=20)
        self.worker.tick(NOW)
        self.assertEqual(self.decision()["reason"], "seen_content")
        self.gateway.send.assert_called_once()

    def test_previously_seen_nonurgent_readd_as_urgent_suppressed(self):
        self.observe(task(False))
        self.observe(seconds=15)
        self.observe(task(ident="again"), seconds=20)
        self.assertEqual(self.decision()["reason"], "seen_content")

    def test_unknown_progress_delivery_does_not_send_general(self):
        event = self.observe(task())[0]
        self.journal.db.execute("UPDATE deliveries SET status='unknown' WHERE event_id=?", (event,))
        self.worker.tick(NOW)
        self.assertEqual(self.count(), 0)
        self.gateway.send.assert_not_called()

    def test_unknown_everyone_receipt_not_retried(self):
        event = self.observe(task())[0]
        self.progress_sent(event)
        self.gateway.send.side_effect = TimeoutError()
        self.assertEqual(self.worker.tick(NOW)["urgent_alerts"]["unknown"], 1)
        self.gateway.send.side_effect = None
        self.worker.tick(NOW)
        self.gateway.send.assert_called_once()

    def test_payload_frozen_even_if_later_priority_or_title_changes(self):
        event = self.observe(task())[0]
        later = task(False)
        later["title"] = "changed later"
        self.observe(later, seconds=20)
        self.progress_sent(event)
        self.assertEqual(self.worker.tick(NOW)["urgent_alerts"]["sent"], 1)
        self.assertNotIn(
            "changed later", self.gateway.send.call_args.args[0]["embeds"][0]["description"]
        )

    def test_audit_failure_rolls_back_ordinary_event_and_baseline(self):
        self.journal.db.execute(
            "CREATE TRIGGER fake_fail BEFORE INSERT ON urgent_event_decisions BEGIN SELECT RAISE(ABORT,'fake'); END"
        )
        with self.assertRaises(Exception):
            self.observe(task())
        self.assertEqual(self.journal.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        self.assertEqual(
            json.loads(self.journal.db.execute("SELECT snapshot FROM baseline").fetchone()[0])[
                "items"
            ],
            {},
        )

    def test_disable_cancels_qualified_not_yet_dispatched(self):
        event = self.observe(task())[0]
        self.progress_sent(event)
        e.disable(self.base)
        self.worker.tick(NOW)
        self.assertEqual(self.decision()["reason"], "qualified")
        self.assertEqual(self.count(), 0)
        self.assertIsNone(self.journal.new_event_observer)

    def test_restart_preserves_qualified_event_and_delivery_dedupe(self):
        event = self.observe(task())[0]
        self.progress_sent(event)
        self.worker.tick(NOW)
        self.journal.new_event_observer = None
        e.Audit(self.journal, POLICY, NOW + timedelta(seconds=30))
        self.worker.tick(NOW)
        self.gateway.send.assert_called_once()

    def test_restart_between_atomic_event_commit_and_outbox_stage_recovers_once(self):
        event = self.observe(task())[0]
        self.assertEqual(self.count(), 0)
        self.journal.new_event_observer = None
        e.Audit(self.journal, POLICY, NOW + timedelta(seconds=30))
        self.progress_sent(event)
        self.assertEqual(self.worker.tick(NOW)["urgent_alerts"]["sent"], 1)
        self.worker.tick(NOW)
        self.gateway.send.assert_called_once()

    def test_disable_cancels_pending_ledger_without_mutating_creation_audit(self):
        event = self.observe(task())[0]
        self.progress_sent(event)
        self.worker.stage()
        e.disable(self.base)
        self.assertEqual(self.worker.deliver(NOW)["suppressed"], 1)
        self.assertEqual(self.decision()["reason"], "qualified")
        self.gateway.send.assert_not_called()

    def test_restart_cutoff_suppresses_issue_created_while_stopped(self):
        self.journal.new_event_observer = None
        e.Audit(self.journal, POLICY, NOW + timedelta(seconds=30))
        self.observe(task(created=20, added=35), seconds=40)
        self.assertEqual(self.decision()["reason"], "old_imported_or_offline_creation")

    def test_wrong_native_field_is_not_urgent(self):
        value = task()
        value["_display"]["urgent_creation"]["native_fields"]["native-wrapper"]["issueFieldValue"][
            "field"
        ]["id"] = "other"
        self.observe(value)
        self.assertEqual(self.decision()["reason"], "initial_event_not_urgent")

    def test_mutated_original_event_payload_holds_before_post(self):
        event = self.observe(task())[0]
        self.progress_sent(event)
        self.worker.stage()
        self.journal.db.execute("UPDATE events SET payload='{}' WHERE event_id=?", (event,))
        self.assertEqual(self.worker.deliver(NOW)["held"], 1)
        self.gateway.send.assert_not_called()

    def test_existing_unified_comment_enrichment_preserves_creation_binding(self):
        event = self.observe(task())[0]
        original = json.loads(
            self.journal.db.execute(
                "SELECT payload FROM events WHERE event_id=?", (event,)
            ).fetchone()[0]
        )
        original["source_changes"] = [{"kind": "comment", "label": "fixture additional comment"}]
        self.journal.db.execute(
            "UPDATE events SET payload=? WHERE event_id=?", (json.dumps(original), event)
        )
        self.progress_sent(event)
        self.assertEqual(self.worker.tick(NOW)["urgent_alerts"]["sent"], 1)

    def test_native_collector_capture_does_not_fabricate_normal_changes(self):
        data = page()
        raw = data["data"]["organization"]["projectV2"]["items"]["nodes"][0]
        raw.update(createdAt=(NOW + timedelta(seconds=3)).isoformat())
        raw["content"]["createdAt"] = (NOW + timedelta(seconds=2)).isoformat()
        raw["content"]["id"] = "content-collector"
        native = task()["_display"]["urgent_creation"]["native_fields"]["native-wrapper"]
        raw["fieldValues"]["nodes"].append(native)
        first = p.collect(lambda variables: copy.deepcopy(data))
        self.journal.new_event_observer = None
        self.journal.observe(first, NOW.isoformat())
        native["issueFieldValue"]["optionId"] = "normal"
        second = p.collect(lambda variables: copy.deepcopy(data))
        self.assertNotIn("native-wrapper", first["items"][raw["id"]]["fields"])
        self.assertEqual(
            self.journal.observe(second, (NOW + timedelta(seconds=10)).isoformat()), []
        )

    def configured(self, permissions=True, wrong_route=False):
        import urgent_runtime as integration
        from test_urgent_runtime import Transport, APP

        transport = Transport()
        transport.projects_channel = "progress-fixture"
        if not permissions:
            # Instance special methods are resolved on the class; use a subclass.
            class NoEveryone(Transport):
                def __call__(self, method, path, payload=None):
                    result = super().__call__(method, path, payload)
                    return (
                        [
                            {
                                "id": p.GUILD_ID,
                                "permissions": str(a.REQUIRED_PERMISSIONS & ~(1 << 17)),
                            }
                        ]
                        if path.endswith("/roles")
                        else result
                    )

            transport = NoEveryone()
            transport.projects_channel = "progress-fixture"
        config = {
            "application_id": APP,
            "bot_user_id": APP,
            "guild_id": p.GUILD_ID,
            "channel_id": p.CHANNEL_ID,
            "projects_channel_id": "wrong" if wrong_route else "progress-fixture",
            "urgent_alerts": {
                "enabled": True,
                "mode": e.MODE,
                "priority_field_id": "native-wrapper",
                "urgent_option_id": "urgent-option",
                "issue_field_id": "native-field",
            },
        }
        self.journal.new_event_observer = None
        wrapped = integration.configure(
            self.base,
            config,
            transport,
            Path(self.tmp.name),
            Path(e.__file__).resolve().parents[2],
            SimpleNamespace(GitHubReader=lambda token: object()),
            "fake",
            project_id=p.PROJECT_ID,
            project_url=p.PROJECT_URL,
            clock=lambda: NOW,
            metadata_reader=metadata,
        )
        return wrapped, transport

    def test_event_mode_arms_with_existing_source_and_no_external_producer(self):
        wrapped, transport = self.configured()
        try:
            self.assertIsInstance(wrapped, e.EventWorker)
            event = self.observe(task())[0]
            self.progress_sent(event)
            self.assertEqual(wrapped.tick(NOW)["urgent_alerts"]["sent"], 1)
            self.assertEqual(len(transport.posts), 1)
            self.assertEqual(transport.posts[0]["content"], "@everyone")
        finally:
            wrapped.close()

    def test_missing_effective_everyone_permission_holds_without_event_hook(self):
        wrapped, transport = self.configured(permissions=False)
        self.assertEqual(
            wrapped.tick(NOW)["urgent_alerts"]["reason"], "everyone_permission_unverified"
        )
        self.assertIsNone(self.journal.new_event_observer)
        self.assertEqual(transport.posts, [])

    def test_wrong_progress_destination_cannot_arm(self):
        wrapped, transport = self.configured(wrong_route=True)
        self.assertEqual(wrapped.tick(NOW)["urgent_alerts"]["reason"], "progress_route_unverified")
        self.assertIsNone(self.journal.new_event_observer)

    def test_discovers_base_through_real_wrapper_shapes_including_activation_runtime(self):
        unified = SimpleNamespace(worker=self.base, journal=SimpleNamespace(db=self.journal.db))
        guarded = SimpleNamespace(runtime=unified)
        synced = SimpleNamespace(worker=guarded)
        reminders = SimpleNamespace(worker=synced)
        self.assertIs(e.base_worker(reminders), self.base)

    def test_wrapper_cycle_is_rejected(self):
        wrapper = SimpleNamespace()
        wrapper.runtime = wrapper
        with self.assertRaises(ValueError):
            e.base_worker(wrapper)

    def test_readonly_event_preflight_ready_without_post_or_db_write(self):
        from test_urgent_runtime import Transport, APP

        transport = Transport()
        transport.projects_channel = "progress-fixture"
        config = {
            "application_id": APP,
            "bot_user_id": APP,
            "guild_id": p.GUILD_ID,
            "channel_id": p.CHANNEL_ID,
            "projects_channel_id": "progress-fixture",
            "urgent_alerts": {
                "enabled": True,
                "mode": e.MODE,
                "priority_field_id": "native-wrapper",
                "urgent_option_id": "urgent-option",
                "issue_field_id": "native-field",
            },
        }
        meta = metadata()
        reader = SimpleNamespace(
            request=lambda payload: {
                "data": {
                    "node": {k: v for k, v in meta.items() if k != "issue_field"},
                    "issue_field": meta["issue_field"],
                }
            }
        )
        before = self.journal.db.total_changes
        result = e.verify_configuration(
            config,
            transport,
            Path(e.__file__).resolve().parents[2],
            SimpleNamespace(GitHubReader=lambda token: reader),
            "fake",
            project_id=p.PROJECT_ID,
            project_url=p.PROJECT_URL,
        )
        self.assertTrue(result["ready"])
        self.assertEqual(result["posts"], result["ledger_writes"])
        self.assertEqual(transport.posts, [])
        self.assertEqual(self.journal.db.total_changes, before)
        self.assertFalse(transport.guard("a" * 64))


if __name__ == "__main__":
    unittest.main()

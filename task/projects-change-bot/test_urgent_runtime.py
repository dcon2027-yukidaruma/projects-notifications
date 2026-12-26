import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import urgent_alerts as a
import urgent_runtime as r
from project_bot import PROJECT_ID, PROJECT_URL, GUILD_ID, CHANNEL_ID

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT.parent.parent
NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
APP = "700000000000000035"


def metadata():
    return {
        "id": PROJECT_ID,
        "url": PROJECT_URL,
        "fields": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "__typename": "ProjectV2SingleSelectField",
                    "id": "fixture-priority",
                    "name": "Priority",
                    "options": [{"id": "fixture-urgent", "name": "Urgent"}],
                }
            ],
        },
    }


class Transport:
    bot_id = APP

    def __init__(self):
        self.guard = None
        self.posts = []
        self.fail = False

    def bind_urgent_guard(self, guard):
        self.guard = guard

    def __call__(self, method, path, payload=None):
        if method != "GET":
            raise AssertionError("Unscoped POST")
        return {
            "/applications/@me": {"id": APP},
            "/users/@me": {"id": APP, "bot": True},
            "/channels/" + CHANNEL_ID: {
                "id": CHANNEL_ID,
                "guild_id": GUILD_ID,
                "name": "一般",
                "type": 0,
            },
            "/guilds/" + GUILD_ID: {"id": GUILD_ID},
            f"/guilds/{GUILD_ID}/members/{APP}": {"user": {"id": APP}, "roles": []},
            "/guilds/" + GUILD_ID + "/roles": [
                {"id": GUILD_ID, "permissions": str(a.REQUIRED_PERMISSIONS)}
            ],
        }[path]

    def send_urgent_alert(self, payload, key):
        if not self.guard or not self.guard(key):
            raise ValueError("Not authorized")
        self.posts.append(payload)
        if self.fail:
            raise TimeoutError("fake response loss")
        return {"id": "123456", "channel_id": CHANNEL_ID}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.base = SimpleNamespace(
            tick=lambda now, **kw: {"poll": "ok", "changes_sent": 7}, close=Mock()
        )
        self.transport = Transport()
        self.current = {"project_id": PROJECT_ID, "items": {}}
        self.proofs = []
        self.now = NOW
        self.config = {
            "application_id": APP,
            "bot_user_id": APP,
            "guild_id": GUILD_ID,
            "channel_id": CHANNEL_ID,
            "urgent_alerts": {
                "enabled": True,
                "priority_field_id": "fixture-priority",
                "urgent_option_id": "fixture-urgent",
            },
        }
        self.module = SimpleNamespace(GitHubReader=lambda token: object())

    def build(self, **extra):
        return r.configure(
            self.base,
            self.config,
            self.transport,
            self.state,
            SOURCE,
            self.module,
            "fake-only",
            snapshot_reader=lambda: copy.deepcopy(self.current),
            metadata_reader=metadata,
            project_id=PROJECT_ID,
            project_url=PROJECT_URL,
            clock=lambda: self.now,
            **extra,
        )

    def add(self, urgent=True):
        item = {
            "id": "new-item",
            "content_id": "new-content",
            "created_at": (NOW + timedelta(seconds=1)).isoformat(),
            "kind": "Issue",
            "state": "OPEN",
            "archived": False,
            "title": "fixture @everyone",
            "url": PROJECT_URL.replace("/orgs/", "/").split("/projects/")[0]
            + "/example-repo/issues/1",
            "fields": {
                "fixture-priority": {
                    "__typename": "ProjectV2ItemFieldSingleSelectValue",
                    "field": {"id": "fixture-priority"},
                    "optionId": "fixture-urgent" if urgent else "normal",
                    "name": "Urgent" if urgent else "Normal",
                }
            },
        }
        self.current["items"] = {item["id"]: item}
        self.proofs = [
            a.CreationWitness(
                "fixture-event",
                PROJECT_ID,
                item["id"],
                item["content_id"],
                item["created_at"],
                "fixture-priority",
                "fixture-urgent",
            )
        ]
        self.now = NOW + timedelta(seconds=2)

    def test_disabled_creates_no_state_or_network(self):
        self.config["urgent_alerts"] = {"enabled": False}
        wrapped = self.build()
        self.assertEqual(wrapped.tick(NOW)["urgent_alerts"]["status"], "disabled")
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertIsNone(self.transport.guard)

    def test_enabled_json_alone_cannot_arm_without_producer(self):
        self.add()
        wrapped = self.build()
        out = wrapped.tick(NOW)
        self.assertEqual(out["urgent_alerts"]["reason"], "creation_source_unavailable")
        self.assertEqual(out["changes_sent"], 7)
        self.assertEqual(self.transport.posts, [])
        self.assertFalse((self.state / "urgent-alerts.sqlite3").exists())

    def test_invalid_flag_cannot_inject_producer_from_json(self):
        self.config["urgent_alerts"]["creation_source"] = "trusted"
        with self.assertRaises(ValueError):
            self.build()

    def test_mock_producer_initial_baseline_new_creation_one_alert(self):
        producer = SimpleNamespace(collect=lambda snapshot, now: self.proofs)
        wrapped = self.build(creation_source=producer)
        try:
            self.assertEqual(wrapped.tick(NOW)["urgent_alerts"]["sent"], 0)
            self.add()
            self.assertEqual(wrapped.tick(self.now)["urgent_alerts"]["sent"], 1)
            self.assertEqual(wrapped.tick(self.now)["urgent_alerts"]["sent"], 0)
            self.assertEqual(len(self.transport.posts), 1)
        finally:
            wrapped.close()
        self.base.close.assert_called_once()

    def test_initial_existing_urgent_does_not_alert(self):
        self.add()
        wrapped = self.build(creation_source=SimpleNamespace(collect=lambda *args: self.proofs))
        try:
            self.assertEqual(wrapped.tick(self.now)["urgent_alerts"]["sent"], 0)
        finally:
            wrapped.close()

    def test_after_creation_priority_edit_never_alerts(self):
        wrapped = self.build(creation_source=SimpleNamespace(collect=lambda *args: self.proofs))
        try:
            wrapped.tick(NOW)
            self.add(False)
            wrapped.tick(self.now)
            self.add(True)
            self.assertEqual(wrapped.tick(self.now)["urgent_alerts"]["sent"], 0)
            self.assertEqual(self.transport.posts, [])
        finally:
            wrapped.close()

    def test_timeout_is_durable_unknown_without_second_post(self):
        wrapped = self.build(creation_source=SimpleNamespace(collect=lambda *args: self.proofs))
        try:
            wrapped.tick(NOW)
            self.add()
            self.transport.fail = True
            self.assertEqual(wrapped.tick(self.now)["urgent_alerts"]["unknown"], 1)
            self.transport.fail = False
            wrapped.tick(self.now)
            self.assertEqual(len(self.transport.posts), 1)
            self.assertEqual(
                wrapped.ledger.db.execute("SELECT status FROM urgent_deliveries").fetchone()[0],
                "unknown",
            )
        finally:
            wrapped.close()

    def test_poll_not_due_uses_original_scheduler(self):
        self.base.tick = lambda now, **kw: {"poll": "not_due"}
        wrapped = self.build(
            creation_source=SimpleNamespace(collect=Mock(side_effect=AssertionError("producer")))
        )
        try:
            self.assertEqual(wrapped.tick(NOW)["urgent_alerts"]["status"], "not_due")
        finally:
            wrapped.close()

    def test_native_config_without_producer_stays_held_and_no_db(self):
        self.config["urgent_alerts"]["issue_field_id"] = "fixture-issue-field"
        wrapped = self.build()
        self.assertEqual(
            wrapped.tick(NOW)["urgent_alerts"]["reason"], "creation_source_unavailable"
        )
        self.assertFalse((self.state / "urgent-alerts.sqlite3").exists())

    def page(self):
        return {
            "data": {
                "node": {
                    "id": PROJECT_ID,
                    "url": PROJECT_URL,
                    "items": {
                        "totalCount": 1,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            {
                                "id": "item",
                                "createdAt": NOW.isoformat(),
                                "isArchived": False,
                                "content": {
                                    "__typename": "Issue",
                                    "id": "content",
                                    "title": "fixture",
                                    "url": PROJECT_URL,
                                    "state": "OPEN",
                                },
                                "fieldValues": {
                                    "pageInfo": {"hasNextPage": False},
                                    "nodes": [
                                        {
                                            "__typename": "ProjectV2ItemIssueFieldValue",
                                            "field": {"id": "fixture-priority"},
                                            "issueFieldValue": {
                                                "__typename": "IssueFieldSingleSelectValue",
                                                "name": "Urgent",
                                                "value": "Urgent",
                                                "optionId": "fixture-urgent",
                                                "field": {"id": "fixture-issue-field"},
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                    },
                }
            }
        }

    def test_real_collector_shape_preserves_native_value_but_does_not_create_proof(self):
        policy = a.Policy(
            PROJECT_ID,
            PROJECT_URL,
            "fixture-priority",
            "fixture-urgent",
            APP,
            APP,
            GUILD_ID,
            CHANNEL_ID,
            "一般",
            issue_field_id="fixture-issue-field",
        )
        reader = SimpleNamespace(request=lambda payload: self.page())
        out = r.stable_snapshot(reader, policy)
        self.assertTrue(a.currently_urgent(out["items"]["item"], policy))
        self.assertNotIn("witness", out)
        self.assertNotIn("initial_priority", out["items"]["item"])

    def test_collector_rejects_partial_and_truncated_scope(self):
        policy = a.Policy(
            PROJECT_ID,
            PROJECT_URL,
            "fixture-priority",
            "fixture-urgent",
            APP,
            APP,
            GUILD_ID,
            CHANNEL_ID,
            "一般",
        )
        for kind in ("partial", "nested", "incomplete"):
            value = self.page()
            if kind == "partial":
                value["errors"] = [{"message": "fake"}]
            if kind == "nested":
                value["data"]["node"]["items"]["nodes"][0]["fieldValues"]["pageInfo"][
                    "hasNextPage"
                ] = True
            if kind == "incomplete":
                value["data"]["node"]["items"]["totalCount"] = 2
            with self.assertRaises(ValueError):
                r.read_snapshot(SimpleNamespace(request=lambda payload: value), policy)


if __name__ == "__main__":
    unittest.main()

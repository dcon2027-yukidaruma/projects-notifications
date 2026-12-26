import copy
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import urgent_alerts as u

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
POLICY = u.Policy(
    "test-project",
    "https://github.com/orgs/example-org/projects/3",
    "test-priority",
    "test-urgent",
    "test-app",
    "test-bot",
    "test-guild",
    "test-general",
    "general",
)


def task(ident="item", content="issue", urgent=True):
    return {
        "id": ident,
        "content_id": content,
        "created_at": (NOW + timedelta(seconds=1)).isoformat(),
        "title": "@everyone [untrusted title]",
        "url": "https://github.com/example-org/example-repo/issues/1",
        "archived": False,
        "state": "OPEN",
        "fields": {
            POLICY.priority_field_id: {
                "__typename": "ProjectV2ItemFieldSingleSelectValue",
                "field": {"id": POLICY.priority_field_id},
                "optionId": POLICY.urgent_option_id if urgent else "normal",
                "name": "Urgent" if urgent else "Normal",
            }
        },
    }


def snapshot(*items):
    return {"project_id": POLICY.project_id, "items": {item["id"]: item for item in items}}


def witness(item=None, **changes):
    item = item or task()
    result = u.CreationWitness(
        "creation-event",
        POLICY.project_id,
        item["id"],
        item["content_id"],
        item["created_at"],
        POLICY.priority_field_id,
        POLICY.urgent_option_id,
    )
    return replace(result, **changes)


def metadata():
    return {
        "id": POLICY.project_id,
        "url": POLICY.project_url,
        "fields": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "id": POLICY.priority_field_id,
                    "name": "Priority",
                    "__typename": "ProjectV2SingleSelectField",
                    "options": [{"id": POLICY.urgent_option_id, "name": "Urgent"}],
                }
            ],
        },
    }


class FakeDiscord:
    def __init__(self):
        self.posts = []
        self.error = None
        self.wrong_receipt = False
        self.data = {
            "/applications/@me": {"id": POLICY.application_id},
            "/users/@me": {"id": POLICY.bot_id, "bot": True},
            "/channels/" + POLICY.general_channel_id: {
                "id": POLICY.general_channel_id,
                "guild_id": POLICY.guild_id,
                "name": POLICY.general_channel_name,
                "type": 0,
                "permission_overwrites": [],
            },
            "/guilds/" + POLICY.guild_id: {"id": POLICY.guild_id},
            f"/guilds/{POLICY.guild_id}/members/{POLICY.bot_id}": {
                "user": {"id": POLICY.bot_id},
                "roles": [],
            },
            "/guilds/" + POLICY.guild_id + "/roles": [
                {"id": POLICY.guild_id, "permissions": str(u.REQUIRED_PERMISSIONS)}
            ],
        }

    def __call__(self, method, path, payload=None):
        if method == "GET":
            return copy.deepcopy(self.data[path])
        self.posts.append((path, payload))
        if self.error:
            raise self.error
        return {
            "id": "123456",
            "channel_id": "wrong" if self.wrong_receipt else POLICY.general_channel_id,
        }


class Alerts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "alerts.db"
        self.ledger = u.Ledger(self.path)
        self.discord = FakeDiscord()
        self.gateway = u.Gateway(POLICY, self.discord)
        self.ledger.observe(snapshot(), [], POLICY, NOW)
        self.current = snapshot(task())

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def ingest(self, proof=None, data=None):
        self.ledger.observe(
            data or self.current, [proof or witness()], POLICY, NOW + timedelta(seconds=2)
        )

    def deliver(self, latest=None, meta=None):
        return self.ledger.deliver(
            POLICY,
            self.gateway,
            latest or (lambda: self.current),
            meta or metadata,
            NOW + timedelta(seconds=3),
        )

    def test_creation_urgent_only_one_general_everyone_alert(self):
        self.ingest()
        self.assertEqual(self.deliver()["sent"], 1)
        self.assertEqual(self.deliver()["sent"], 0)
        self.assertEqual(len(self.discord.posts), 1)
        path, payload = self.discord.posts[0]
        self.assertEqual(path, "/channels/test-general/messages")
        self.assertEqual(payload["content"], "@everyone")
        self.assertEqual(payload["allowed_mentions"], u.MENTIONS)
        self.assertTrue(payload["enforce_nonce"])
        self.assertNotIn("@everyone", payload["embeds"][0]["description"])

    def test_initial_sync_never_alerts_even_with_creation_witness(self):
        other = u.Ledger(Path(self.tmp.name) / "initial.db")
        try:
            other.observe(self.current, [witness()], POLICY, NOW + timedelta(seconds=2))
            self.assertEqual(
                other.db.execute("SELECT COUNT(*) FROM urgent_deliveries").fetchone()[0], 0
            )
        finally:
            other.close()

    def test_no_witness_no_guess_from_current_priority(self):
        self.ledger.observe(self.current, [], POLICY, NOW + timedelta(seconds=2))
        self.assertEqual(self.deliver()["sent"], 0)

    def test_later_priority_change_is_not_creation(self):
        initial = snapshot(task(urgent=False))
        self.ledger.observe(initial, [], POLICY, NOW + timedelta(seconds=2))
        self.ingest()
        self.assertEqual(self.deliver()["sent"], 0)

    def test_nonurgent_initial_witness_cannot_be_promoted(self):
        self.ingest(witness(initial_option_id="normal"))
        self.assertEqual(self.deliver()["sent"], 0)

    def test_removal_and_readdition_same_content_never_realert(self):
        self.ingest()
        self.deliver()
        self.ledger.observe(snapshot(), [], POLICY, NOW + timedelta(seconds=3))
        value = task("replacement-item")
        value["created_at"] = (NOW + timedelta(seconds=4)).isoformat()
        self.ledger.observe(
            snapshot(value),
            [witness(value, event_id="new-creation")],
            POLICY,
            NOW + timedelta(seconds=5),
        )
        self.current = snapshot(value)
        self.assertEqual(self.deliver()["sent"], 0)
        self.assertEqual(len(self.discord.posts), 1)

    def test_baselined_content_readded_with_new_item_suppressed(self):
        self.ledger.observe(snapshot(task()), [], POLICY, NOW + timedelta(seconds=2))
        value = task("another-item")
        self.current = snapshot(value)
        self.ingest(witness(value))
        self.assertEqual(self.deliver()["sent"], 0)

    def test_restart_retains_boundary_and_receipts(self):
        self.ingest()
        self.deliver()
        self.ledger.close()
        self.ledger = u.Ledger(self.path)
        self.ingest()
        self.assertEqual(self.deliver()["sent"], 0)
        self.assertEqual(len(self.discord.posts), 1)

    def test_timeout_success_then_response_lost_never_resend(self):
        self.ingest()
        self.discord.error = TimeoutError("simulated response loss")
        self.assertEqual(self.deliver()["unknown"], 1)
        self.discord.error = None
        self.assertEqual(self.deliver()["sent"], 0)
        self.assertEqual(len(self.discord.posts), 1)

    def test_wrong_receipt_stays_unknown(self):
        self.ingest()
        self.discord.wrong_receipt = True
        self.assertEqual(self.deliver()["unknown"], 1)
        self.assertEqual(self.deliver()["sent"], 0)

    def test_missing_everyone_permission_blocks_without_claim(self):
        self.ingest()
        self.discord.data["/guilds/test-guild/roles"][0]["permissions"] = str(
            u.REQUIRED_PERMISSIONS & ~(1 << 17)
        )
        self.assertEqual(self.deliver()["held"], 1)
        self.assertEqual(self.discord.posts, [])
        self.assertEqual(
            self.ledger.db.execute("SELECT status FROM urgent_deliveries").fetchone()[0], "pending"
        )

    def test_wrong_bot_guild_channel_or_app_blocks(self):
        self.ingest()
        for path, field in [
            ("/applications/@me", "id"),
            ("/users/@me", "id"),
            ("/channels/test-general", "guild_id"),
            ("/channels/test-general", "name"),
        ]:
            original = self.discord.data[path][field]
            self.discord.data[path][field] = "wrong"
            self.assertEqual(self.deliver()["held"], 1)
            self.discord.data[path][field] = original
        self.assertEqual(self.discord.posts, [])

    def test_no_urgent_definition_blocks(self):
        self.ingest()
        m = metadata()
        m["fields"]["nodes"][0]["options"] = []
        self.assertEqual(self.deliver(meta=lambda: m)["held"], 1)
        self.assertEqual(self.discord.posts, [])

    def test_unknown_or_duplicate_urgent_options_block(self):
        self.ingest()
        for kind in ("unknown_id", "duplicate"):
            m = metadata()
            if kind == "unknown_id":
                m["fields"]["nodes"][0]["options"][0]["id"] = "changed"
            else:
                m["fields"]["nodes"][0]["options"] *= 2
            self.assertEqual(self.deliver(meta=lambda: m)["held"], 1)

    def test_deleted_archived_closed_or_priority_changed_before_send(self):
        for kind in ("deleted", "archived", "closed", "priority"):
            with self.subTest(kind=kind):
                self.ledger.db.execute("DELETE FROM urgent_deliveries")
                self.ledger.db.execute("DELETE FROM seen_content")
                self.ledger.db.execute("DELETE FROM seen_items")
                self.ledger.db.execute("DELETE FROM processed_witnesses")
                self.ingest()
                changed = task()
                if kind == "archived":
                    changed["archived"] = True
                if kind == "closed":
                    changed["state"] = "CLOSED"
                if kind == "priority":
                    changed = task(urgent=False)
                latest = snapshot() if kind == "deleted" else snapshot(changed)
                self.assertEqual(self.deliver(latest=lambda: latest)["suppressed"], 1)
        self.assertEqual(self.discord.posts, [])

    def test_late_missing_proof_never_backfills(self):
        self.ledger.observe(self.current, [], POLICY, NOW + timedelta(seconds=2))
        self.ingest()
        self.assertEqual(self.deliver()["sent"], 0)

    def test_historical_future_wrong_project_or_content_proof_suppressed(self):
        for changes in (
            {"created_at": (NOW - timedelta(seconds=1)).isoformat()},
            {"created_at": (NOW + timedelta(days=1)).isoformat()},
            {"project_id": "other"},
            {"content_id": "other"},
            {"priority_field_id": "other"},
        ):
            self.ledger.db.execute("DELETE FROM seen_items")
            self.ledger.db.execute("DELETE FROM seen_content")
            self.ledger.db.execute("DELETE FROM processed_witnesses")
            self.ingest(witness(**changes))
            self.assertEqual(self.deliver()["sent"], 0)

    def test_plain_external_dictionary_not_trusted_creation(self):
        with self.assertRaises(ValueError):
            self.ledger.observe(self.current, [{"initial_option_id": "test-urgent"}], POLICY, NOW)

    def test_read_failure_no_claim_no_post(self):
        self.ingest()
        self.assertEqual(
            self.deliver(latest=lambda: (_ for _ in ()).throw(RuntimeError("read failure")))[
                "held"
            ],
            1,
        )
        self.assertEqual(self.discord.posts, [])

    def test_unsafe_link_never_transmitted(self):
        self.ingest()
        self.current["items"]["item"]["url"] = "https://evil.example/attack"
        self.assertEqual(self.deliver()["held"], 1)
        self.assertEqual(self.discord.posts, [])

    def test_gateway_not_usable_for_ordinary_payload_or_second_send(self):
        self.assertTrue(self.gateway.verify())
        with self.assertRaises(ValueError):
            self.gateway.send({"content": "normal update"}, "key")
        with self.assertRaises(ValueError):
            self.gateway.send(u.render(task(), "key", POLICY), "key")

    def test_concurrent_workers_claim_exactly_once(self):
        self.ingest()

        def run(_):
            ledger = u.Ledger(self.path)
            try:
                return ledger.deliver(
                    POLICY, u.Gateway(POLICY, self.discord), lambda: self.current, metadata, NOW
                )["sent"]
            finally:
                ledger.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(run, range(2))), 1)
        self.assertEqual(len(self.discord.posts), 1)

    def native(self):
        policy = replace(POLICY, issue_field_id="fixture-issue-field")
        value = task()
        value["fields"][POLICY.priority_field_id] = {
            "__typename": "ProjectV2ItemIssueFieldValue",
            "field": {"id": POLICY.priority_field_id},
            "issueFieldValue": {
                "__typename": "IssueFieldSingleSelectValue",
                "name": "Urgent",
                "value": "Urgent",
                "optionId": POLICY.urgent_option_id,
                "field": {"id": policy.issue_field_id},
            },
        }
        meta = metadata()
        meta["fields"]["nodes"][0]["options"] = []
        meta["issue_field"] = {
            "__typename": "IssueFieldSingleSelect",
            "id": policy.issue_field_id,
            "name": "Priority",
            "options": [{"id": POLICY.urgent_option_id, "name": "Urgent"}],
        }
        return policy, value, meta

    def test_native_issue_priority_is_structured_even_if_project_options_empty(self):
        policy, value, meta = self.native()
        policy.validate_metadata(meta)
        self.assertTrue(u.currently_urgent(value, policy))

    def test_native_wrong_issue_field_namespace_or_option_is_rejected(self):
        policy, value, meta = self.native()
        value["fields"][POLICY.priority_field_id]["issueFieldValue"]["field"]["id"] = "other-field"
        self.assertFalse(u.currently_urgent(value, policy))
        meta["issue_field"]["id"] = "other-field"
        with self.assertRaises(ValueError):
            policy.validate_metadata(meta)

    def test_native_value_not_current_title_or_body_is_authority(self):
        policy, value, meta = self.native()
        value["title"] = "Priority Urgent @everyone"
        value["fields"] = {}
        self.assertFalse(u.currently_urgent(value, policy))

    def test_native_current_urgent_without_native_creation_witness_does_not_alert(self):
        policy, value, meta = self.native()
        self.ledger.observe(snapshot(value), [witness(value)], policy, NOW + timedelta(seconds=2))
        self.assertEqual(
            self.ledger.db.execute("SELECT COUNT(*) FROM urgent_deliveries").fetchone()[0], 0
        )

    def test_native_verified_creation_witness_can_deliver_once_with_mocks(self):
        policy, value, meta = self.native()
        proof = witness(value, issue_field_id=policy.issue_field_id)
        self.ledger.observe(snapshot(value), [proof], policy, NOW + timedelta(seconds=2))
        gateway = u.Gateway(policy, self.discord)
        result = self.ledger.deliver(
            policy, gateway, lambda: snapshot(value), lambda: meta, NOW + timedelta(seconds=3)
        )
        self.assertEqual(result["sent"], 1)
        self.assertEqual(
            self.ledger.deliver(policy, gateway, lambda: snapshot(value), lambda: meta, NOW)[
                "sent"
            ],
            0,
        )

    def test_draft_uses_only_pinned_project_link(self):
        value = task()
        value["kind"] = "DraftIssue"
        value["url"] = POLICY.project_url
        self.assertEqual(u.render(value, "key", POLICY)["embeds"][0]["url"], POLICY.project_url)


if __name__ == "__main__":
    unittest.main()

"""Production CLI, real components, private files and fake remote APIs."""

import os
from pathlib import Path
import tempfile
import unittest
from datetime import timedelta
from types import SimpleNamespace
from tests.support import World, Clock


@unittest.skipIf(
    os.name == "nt", "Full POSIX private-file/lock behavior runs on the GitHub-hosted Linux job"
)
class ServiceEntry(unittest.TestCase):
    driver = "e2e"

    def world(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return World(Path(temporary.name))

    def test_new_urgent_progress_then_everyone_once_restart_safe(self):
        world = self.world()
        self.assertEqual(
            world.run([lambda w: w.add(2, True), lambda w: None], self.driver), 0, world.output
        )
        urgent = [
            (path, payload)
            for path, payload in world.posts
            if payload.get("content") == "@everyone"
        ]
        self.assertEqual(len(urgent), 1, world.output)
        self.assertEqual(urgent[0][0], "/channels/" + world.app.CHANNEL + "/messages")
        self.assertEqual(
            urgent[0][1]["allowed_mentions"],
            {"parse": ["everyone"], "users": [], "roles": [], "replied_user": False},
        )

    def test_first_nonurgent_then_upgrade_does_not_ping(self):
        world = self.world()

        def upgrade(w):
            value = w.items[2]["fieldValues"]["nodes"][-1]["issueFieldValue"]
            value.update(optionId=w.urgent, name="Urgent", value="Urgent")

        self.assertEqual(
            world.run([lambda w: w.add(2, False), upgrade], self.driver), 0, world.output
        )
        self.assertFalse(
            any(payload.get("content") == "@everyone" for path, payload in world.posts)
        )

    def test_remove_readd_or_old_import_never_becomes_creation(self):
        world = self.world()

        def remove(w):
            w.items.pop(2)

        def readd(w):
            w.add(2, True)
            w.items[2]["id"] = "READDED_ITEM"

        self.assertEqual(
            world.run(
                [lambda w: w.add(2, True), remove, readd, lambda w: w.add(3, True, old=True)],
                self.driver,
            ),
            0,
            world.output,
        )
        self.assertEqual(
            sum(payload.get("content") == "@everyone" for path, payload in world.posts), 1
        )

    def test_unknown_normal_receipt_is_not_retried_or_followed_by_everyone(self):
        world = self.world()

        def lose(w):
            w.fault = "response_lost"
            w.add(2, True)

        def recover(w):
            w.fault = None

        self.assertEqual(world.run([lose, recover], self.driver), 0, world.output)
        self.assertFalse(
            any(payload.get("content") == "@everyone" for path, payload in world.posts)
        )
        self.assertEqual(
            sum(
                path == "/channels/" + world.app.PROJECTS_CHANNEL + "/messages"
                for path, payload in world.posts
            ),
            1,
        )

    def test_partial_or_wrong_project_preserves_existing_state(self):
        for fault in ("partial", "wrong_project", "count"):
            with self.subTest(fault=fault):
                world = self.world()

                def fail(w):
                    w.fault = fault
                    w.add(2, True)

                def recover(w):
                    w.fault = None

                self.assertEqual(world.run([fail, recover], self.driver), 0, world.output)
                self.assertIn('"poll": "failed"', world.output)

    def test_assignment_and_body_mentions_obey_exclusions(self):
        world = self.world()

        def assign(w):
            w.items[1]["content"]["assignees"]["nodes"] = [
                {"login": "alice"},
                {"login": "blocked-user"},
            ]

        self.assertEqual(world.run([assign], self.driver), 0, world.output)
        messages = [
            payload
            for path, payload in world.posts
            if path == "/channels/" + world.app.PROJECTS_CHANNEL + "/messages"
        ]
        self.assertTrue(messages, world.output)
        self.assertTrue(
            any(world.user in payload["allowed_mentions"]["users"] for payload in messages),
            world.output,
        )
        self.assertFalse(
            any(world.blocked in payload["allowed_mentions"]["users"] for payload in messages)
        )

    def test_deadline_reminder_at_noon_uses_only_reminder_channel(self):
        world = self.world()
        self.assertEqual(world.run([lambda w: None, lambda w: None], self.driver), 0, world.output)
        reminders = [
            payload
            for path, payload in world.posts
            if path == "/channels/" + world.reminder + "/messages"
        ]
        self.assertEqual(len(reminders), 1, world.output)
        self.assertEqual(
            reminders[0]["allowed_mentions"],
            {"parse": [], "users": [], "roles": [], "replied_user": False},
        )

    def test_gateway_online_session_and_heartbeat_close_with_service(self):
        # Both categories use the actual process entry point for the thread contract.
        world = self.world()
        world.presence_enabled = True
        self.assertEqual(world.run([lambda w: None]), 0, world.output)
        self.assertTrue(world.gateway_finished.is_set(), world.output)
        self.assertIn('"event": "ready"', world.output)
        self.assertIn('"event": "stopped"', world.output)

    def test_gateway_authentication_failure_is_reported_without_message_spam(self):
        world = self.world()
        world.presence_enabled = True
        world.gateway_mode = "fatal"
        self.assertEqual(world.run([lambda w: None]), 0, world.output)
        self.assertIn("gateway_close_4004", world.output)
        self.assertFalse(world.posts)

    def test_body_and_comment_changes_merge_into_one_progress_message_with_safe_mentions(self):
        world = self.world()

        def change(w):
            def link(login):
                return (
                    '<a class="user-mention" href="https://github.com/'
                    + login
                    + '" data-hovercard-type="user" data-hovercard-url="/users/'
                    + login
                    + '/hovercard">@'
                    + login
                    + "</a>"
                )

            html = (
                "<p>Review "
                + link("alice")
                + " "
                + link("blocked-user")
                + "</p><code>@everyone</code><script>hidden</script>"
            )
            w.documents[1].update(
                body_html=html,
                body="Review",
                body_text="Review",
                updated_at=Clock.value.isoformat(),
                comments=1,
            )
            w.comments[1] = [
                {
                    "node_id": "COMMENT_1",
                    "html_url": w.documents[1]["html_url"] + "#issuecomment-123",
                    "issue_url": "https://api.github.com/repos/test-org/test-repo/issues/1",
                    "created_at": Clock.value.isoformat(),
                    "updated_at": Clock.value.isoformat(),
                    "body_html": html,
                    "body": "Review",
                    "body_text": "Review",
                }
            ]
            w.items[1]["content"]["assignees"]["nodes"] = [{"login": "alice"}]

        self.assertEqual(world.run([change, lambda w: None], self.driver), 0, world.output)
        progress = [
            p
            for path, p in world.posts
            if path == "/channels/" + world.app.PROJECTS_CHANNEL + "/messages"
        ]
        self.assertEqual(len(progress), 1, world.output)
        self.assertEqual(progress[0]["allowed_mentions"]["users"], [world.user])
        self.assertEqual(progress[0]["allowed_mentions"]["parse"], [])
        self.assertNotIn(world.blocked, progress[0]["allowed_mentions"]["users"])

    def test_incomplete_nested_snapshots_and_unavailable_sources_recover_without_spam(self):
        for fault in ("null_content", "nested_truncated", "duplicate_item", "source_unavailable"):
            with self.subTest(fault=fault):
                world = self.world()

                def fail(w):
                    w.fault = fault
                    w.add(2, False)

                def recover(w):
                    w.fault = None

                self.assertEqual(world.run([fail, recover], self.driver), 0, world.output)
                self.assertFalse(any(p.get("content") == "@everyone" for path, p in world.posts))
                self.assertLessEqual(
                    sum(
                        path == "/channels/" + world.app.PROJECTS_CHANNEL + "/messages"
                        for path, p in world.posts
                    ),
                    1,
                )

    def test_sheet_sync_failure_keeps_original_timestamp_then_holds_stale_mentions(self):
        for fault in ("sheet_unavailable", "sheet_bad_headers"):
            with self.subTest(fault=fault):
                world = self.world()

                def fail(w):
                    w.fault = fault
                    Clock.value += timedelta(minutes=11)
                    w.items[1]["content"]["assignees"]["nodes"] = [{"login": "alice"}]

                self.assertEqual(world.run([fail], self.driver), 0, world.output)
                self.assertIn('"status": "held"', world.output)
                self.assertFalse(any(p["allowed_mentions"].get("users") for path, p in world.posts))

    def test_wrong_discord_receipt_is_durable_unknown_and_never_repeated(self):
        world = self.world()

        def wrong(w):
            w.fault = "wrong_receipt"
            w.add(2, True)

        def recovered(w):
            w.fault = None

        self.assertEqual(world.run([wrong, recovered], self.driver), 0, world.output)
        self.assertFalse(any(p.get("content") == "@everyone" for path, p in world.posts))
        self.assertEqual(
            sum(
                path == "/channels/" + world.app.PROJECTS_CHANNEL + "/messages"
                for path, p in world.posts
            ),
            1,
        )

    def test_continuous_week_preserves_coverage_and_delivers_one_weekly_slot(self):
        world = self.world()
        # Advance through a full real scheduler week rather than falsifying the
        # activation watermark or setting a historical slot as freshly observed.
        actions = [lambda w: None for _ in range(2018)]
        self.assertEqual(world.run(actions, self.driver), 0, world.output[-4000:])
        weekly = [
            p for path, p in world.posts if path == "/channels/" + world.app.CHANNEL + "/messages"
        ]
        self.assertEqual(len(weekly), 1, world.output[-4000:])
        self.assertFalse(any(p.get("content") == "@everyone" for path, p in world.posts))

    def test_field_and_content_kinds_render_without_unverified_mentions(self):
        world = self.world()

        def modify(w):
            content = w.items[1]["content"]
            content.update(
                title="Task @everyone [review]",
                state="CLOSED",
                milestone={"title": "Milestone", "dueOn": "2030-01-10T00:00:00Z"},
            )
            content["labels"]["nodes"] = [{"name": "blocked"}]
            fields = w.items[1]["fieldValues"]["nodes"]
            fields.extend(
                [
                    {
                        "__typename": "ProjectV2ItemFieldTextValue",
                        "field": {"id": "FIELD_TEXT", "name": "Notes"},
                        "text": "@everyone test",
                    },
                    {
                        "__typename": "ProjectV2ItemFieldNumberValue",
                        "field": {"id": "FIELD_NUMBER", "name": "Estimate"},
                        "number": 3,
                    },
                    {
                        "__typename": "ProjectV2ItemFieldIterationValue",
                        "field": {"id": "FIELD_ITERATION", "name": "Iteration"},
                        "title": "Sprint",
                        "iterationId": "ITERATION_A",
                        "startDate": "2030-01-01",
                        "duration": 7,
                    },
                ]
            )
            w.add(2, False)
            w.items[2]["content"]["__typename"] = "PullRequest"
            w.items[2]["content"]["url"] = w.items[2]["content"]["url"].replace(
                "/issues/", "/pull/"
            )
            w.add(3, False)
            w.items[3]["content"] = {
                "__typename": "DraftIssue",
                "id": "DRAFT_3",
                "title": "Draft",
                "assignees": {"nodes": [], "pageInfo": {"hasNextPage": False}},
            }

        def archive(w):
            w.items[2]["isArchived"] = True
            w.items.pop(3)

        self.assertEqual(world.run([modify, archive], self.driver), 0, world.output)
        self.assertTrue(world.posts, world.output)
        self.assertTrue(all(p["allowed_mentions"]["parse"] == [] for path, p in world.posts))

    def test_completed_changed_and_invalid_deadlines_do_not_send(self):
        for status in ("complete", "archived", "missing", "invalid", "changed"):
            with self.subTest(status=status):
                world = self.world()

                def change(w):
                    if status == "complete":
                        w.items[1]["content"]["state"] = "CLOSED"
                    elif status == "archived":
                        w.items[1]["isArchived"] = True
                    elif status == "missing":
                        w.items[1]["fieldValues"]["nodes"].pop(1)
                    else:
                        w.items[1]["fieldValues"]["nodes"][1]["date"] = (
                            "invalid" if status == "invalid" else "2030-02-04"
                        )

                self.assertEqual(world.run([change, lambda w: None], self.driver), 0, world.output)
                self.assertFalse(
                    any(
                        path == "/channels/" + world.reminder + "/messages"
                        for path, p in world.posts
                    )
                )

    def test_retained_witness_mode_requires_authenticated_creation_source(self):
        world = self.world()
        world.urgent_mode = "witness"
        self.assertEqual(world.run([lambda w: w.add(2, True)]), 0, world.output)
        self.assertIn("creation_source_unavailable", world.output)
        self.assertFalse(any(p.get("content") == "@everyone" for path, p in world.posts))

    def test_retained_witness_mode_full_entrypoint_consumes_initial_proof_once(self):
        world = self.world()
        world.urgent_mode = "witness"
        world.creation_source = SimpleNamespace(
            collect=lambda snapshot, now: [
                world.urgent_alerts.CreationWitness(**record)
                for record in world.creation_records.values()
            ]
        )
        self.assertEqual(world.run([lambda w: w.add(2, True), lambda w: None]), 0, world.output)
        self.assertEqual(
            sum(p.get("content") == "@everyone" for path, p in world.posts), 1, world.output
        )

    def test_retained_witness_mode_rejects_untyped_or_unverifiable_proof(self):
        world = self.world()
        world.urgent_mode = "witness"
        world.creation_source = SimpleNamespace(
            collect=lambda snapshot, now: [{"untrusted": "event"}]
        )
        self.assertEqual(world.run([lambda w: w.add(2, True)]), 0, world.output)
        self.assertIn("creation_read_unverified", world.output)
        self.assertFalse(any(p.get("content") == "@everyone" for path, p in world.posts))

    def test_retained_witness_unknown_receipt_is_not_resent(self):
        world = self.world()
        world.urgent_mode = "witness"
        world.creation_source = SimpleNamespace(
            collect=lambda snapshot, now: [
                world.urgent_alerts.CreationWitness(**record)
                for record in world.creation_records.values()
            ]
        )

        def lost(w):
            w.fault = "response_lost"
            w.add(2, True)

        def recover(w):
            w.fault = None

        self.assertEqual(world.run([lost, recover]), 0, world.output)
        self.assertEqual(
            sum(p.get("content") == "@everyone" for path, p in world.posts), 1, world.output
        )
        self.assertIn('"unknown": 1', world.output)

    def test_urgent_missing_everyone_permission_keeps_ordinary_notifications(self):
        world = self.world()
        world.fault = "no_everyone"
        self.assertEqual(world.run([lambda w: w.add(2, True)], self.driver), 0, world.output)
        self.assertFalse(any(p.get("content") == "@everyone" for path, p in world.posts))
        self.assertTrue(
            any(
                path == "/channels/" + world.app.PROJECTS_CHANNEL + "/messages"
                for path, p in world.posts
            )
        )

    def test_member_permission_override_restores_only_verified_channel_rights(self):
        world = self.world()

        def rights(w):
            required = w.urgent_alerts.REQUIRED_PERMISSIONS
            w.overwrites = [
                {"id": w.app.GUILD, "type": 0, "deny": str(required), "allow": "0"},
                {"id": w.app.APPLICATION, "type": 1, "deny": "0", "allow": str(required)},
            ]
            w.add(2, True)

        self.assertEqual(world.run([rights], self.driver), 0, world.output)
        self.assertEqual(
            sum(p.get("content") == "@everyone" for path, p in world.posts), 1, world.output
        )

    def test_invalid_private_binding_fails_before_any_remote_call(self):
        world = self.world()
        # Establish a legitimate preexisting VM fixture before testing startup.
        world.run([], driver="integration")
        import json
        from tests.support import save

        path = world.private / "bindings.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        token = next(k for k, v in value["replacements"].items() if v == world.app.APPLICATION)
        value["replacements"][token] = "not-a-discord-id"
        save(path, value)
        count = len(world.calls)
        self.assertEqual(world.launch(), 2, world.output)
        self.assertIn("private_release_configuration_invalid", world.output)
        self.assertEqual(len(world.calls), count)

    def test_reverse_scope_restores_old_items_without_urgent_and_detects_later_new_item(self):
        world = self.world()

        def rediscover(w):
            w.scope_pages = True
            for n in range(10, 18):
                w.add(n, True, old=True)
                w.hidden_items.add(n)
            w.items[17]["isArchived"] = True

        def indexed(w):
            w.hidden_items.clear()

        def fresh(w):
            w.add(20, True)
            w.hidden_items.add(20)

        self.assertEqual(world.run([rediscover, indexed, fresh], self.driver), 0, world.output)
        urgent = [p for path, p in world.posts if p.get("content") == "@everyone"]
        self.assertEqual(len(urgent), 1, world.output)
        self.assertIn("Task 20", urgent[0]["embeds"][0]["description"])
        progress = [
            p
            for path, p in world.posts
            if path == "/channels/" + world.app.PROJECTS_CHANNEL + "/messages"
        ]
        self.assertEqual(len(progress), 9, world.output)
        self.assertTrue(any("nodes(ids:$ids)" in query for query in world.graph_queries))

    def test_reverse_scope_partial_or_wrong_direct_identity_keeps_baseline_until_recovery(self):
        for fault in ("reverse_partial", "direct_wrong_project"):
            with self.subTest(fault=fault):
                world = self.world()

                def fail(w):
                    w.add(2, True, old=True)
                    w.hidden_items.add(2)
                    w.fault = fault

                def recover(w):
                    w.fault = None

                self.assertEqual(world.run([fail, recover], self.driver), 0, world.output)
                self.assertIn('"poll": "failed"', world.output)
                self.assertFalse(any(p.get("content") == "@everyone" for path, p in world.posts))
                self.assertEqual(
                    sum(
                        path == "/channels/" + world.app.PROJECTS_CHANNEL + "/messages"
                        for path, p in world.posts
                    ),
                    1,
                )

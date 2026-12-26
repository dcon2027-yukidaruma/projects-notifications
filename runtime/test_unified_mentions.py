import copy
from datetime import timedelta
import unittest

import entrypoint as app
import sheet_sync
import unified_mentions as unified
import test_inline_assignments as fixtures
from test_mention_adapter import mention, API_PATH, URL


class UnifiedTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.InlineCompositionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.r = self.fixture.runtime
        self.f = self.fixture.f
        self.issue_html = ""
        self.comments = []
        self.revision = "2026-11-04T03:00:00Z"
        original = self.r.source_get

        def source(path):
            if path == API_PATH:
                return {
                    "node_id": "I1",
                    "html_url": URL,
                    "created_at": "2026-11-01T00:00:00Z",
                    "updated_at": self.revision,
                    "body_html": self.issue_html,
                    "comments": len(self.comments),
                }
            if path.startswith(API_PATH + "/comments?"):
                return copy.deepcopy(self.comments)
            return original(path)

        self.r.source_get = source
        self.r.legacy.source_get = source

    def activate(self):
        self.fixture.activate()

    def tick(self):
        self.fixture.now += timedelta(minutes=5)
        return sheet_sync.ActivationGuard(self.r, clock=lambda: self.fixture.now).tick(
            self.fixture.now
        )

    def add_comment(self, users=None, number=7, body="New comment context"):
        self.comments.append(
            {
                "node_id": "fixture-comment-" + str(number),
                "html_url": URL + "#issuecomment-" + str(number),
                "issue_url": "https://api.github.com" + API_PATH,
                "created_at": "2026-11-04T03:01:00Z",
                "updated_at": "2026-11-04T03:01:00Z",
                "body_html": body + " " + "".join(mention(x) for x in users or [fixtures.ALICE]),
            }
        )

    def assert_one_progress_embed(self, users):
        self.assertEqual(len(self.f.http.posts), 1)
        p = self.f.http.posts[0]
        self.assertTrue(p["embeds"])
        self.assertEqual(
            p["allowed_mentions"], {"parse": [], "users": users, "roles": [], "replied_user": False}
        )
        if users:
            self.assertEqual(p["content"], " ".join("<@" + x + ">" for x in users))
        else:
            self.assertNotIn("content", p)
        self.assertEqual(
            [path for method, path in self.fixture.paths if method == "POST"],
            ["/channels/" + app.PROJECTS_CHANNEL + "/messages"],
        )

    def test_mixed_project_scopes_preserve_op_comment_delivery(self):
        self.activate()
        other = copy.deepcopy(self.f.current["items"]["I1"])
        other.update(
            id="I2",
            url="https://github.com/example-org/yukimiru_hardware/issues/12",
            title="Other repository",
        )
        self.f.current["items"]["I2"] = other
        self.add_comment()
        result = self.tick()
        self.assertEqual(result["mentions"]["sources"], "ok")
        self.assertEqual(result["mentions"]["source_events"], 1)
        self.assertTrue(any("#issuecomment-7" in str(p["embeds"]) for p in self.f.http.posts))
        self.assertTrue(any("Other repository" in str(p["embeds"]) for p in self.f.http.posts))
        count = len(self.f.http.posts)
        self.tick()
        self.assertEqual(len(self.f.http.posts), count)

    def test_collector_excludes_unapproved_issue_urls(self):
        self.add_comment()
        docs = unified.collect_documents(
            [URL, "https://github.com/example-org/yukimiru_hardware/issues/13"], self.r.source_get
        )
        self.assertEqual(len(docs), 2)
        self.assertTrue(all(doc["issue_url"] == URL for doc in docs.values()))

    def test_new_comment_without_project_diff_is_one_embed_and_ping(self):
        self.activate()
        self.add_comment()
        result = self.tick()
        self.assert_one_progress_embed([fixtures.ONE])
        self.assertEqual(result["changes_sent"], 1)
        self.assertIn("New comment context", str(self.f.http.posts[0]["embeds"]))
        self.assertIn("#issuecomment-7", str(self.f.http.posts[0]["embeds"]))
        self.assertEqual(
            self.r.worker.journal.db.execute(
                "SELECT kind FROM (SELECT json_extract(payload,'$.kind') kind FROM events)"
            ).fetchall()[0][0],
            "source_changed",
        )
        self.assertEqual(
            self.r.journal.db.execute("SELECT state FROM mention_outbox").fetchone()[0], "routed"
        )

    def test_issue_body_edit_with_new_mention_has_context_in_same_message(self):
        self.activate()
        self.issue_html = "<p>Updated body context " + mention(fixtures.ALICE) + "</p>"
        self.revision = "2026-11-04T03:01:00Z"
        self.tick()
        self.assert_one_progress_embed([fixtures.ONE])
        self.assertIn("Updated body context", str(self.f.http.posts[0]["embeds"]))

    def test_comment_edit_adds_only_new_recipient_and_retains_before_after(self):
        self.add_comment([fixtures.BOB], body="Previous comment")
        self.activate()
        self.comments[0].update(
            body_html="Updated comment " + mention(fixtures.BOB) + mention(fixtures.ALICE),
            updated_at="2026-11-04T03:02:00Z",
        )
        self.tick()
        self.assert_one_progress_embed([fixtures.ONE])
        s = str(self.f.http.posts[0]["embeds"])
        self.assertIn("Previous comment", s)
        self.assertIn("Updated comment", s)

    def test_same_document_or_restart_has_no_second_message(self):
        self.activate()
        self.add_comment()
        self.tick()
        self.tick()
        self.assert_one_progress_embed([fixtures.ONE])
        again = unified.prepare_unified_boundary(self.r, self.fixture.now)
        self.assertEqual(again["status"], "already_prepared")
        self.tick()
        self.assert_one_progress_embed([fixtures.ONE])

    def test_excluded_comment_target_has_readable_embed_without_ping(self):
        self.activate()
        self.add_comment([fixtures.BOB])
        self.tick()
        self.assert_one_progress_embed([])

    def test_code_quote_plain_at_and_profile_link_are_not_authorized_mentions(self):
        self.activate()
        self.comments.append(
            {
                "node_id": "quoted",
                "html_url": URL + "#issuecomment-8",
                "issue_url": "https://api.github.com" + API_PATH,
                "created_at": "2026-11-04T03:01:00Z",
                "updated_at": "2026-11-04T03:01:00Z",
                "body_html": "@"
                + fixtures.ALICE
                + "<code>"
                + mention(fixtures.ALICE)
                + "</code><blockquote>"
                + mention(fixtures.ALICE)
                + "</blockquote>",
            }
        )
        self.tick()
        self.assert_one_progress_embed([])

    def test_unknown_result_never_retries_or_posts_plain_fallback(self):
        self.activate()
        self.add_comment()
        self.f.http.failure = TimeoutError("fixture")
        self.tick()
        self.assertEqual(len(self.f.http.posts), 1)
        self.assertEqual(
            self.r.worker.journal.db.execute("SELECT status FROM deliveries").fetchone()[0],
            "unknown",
        )
        self.f.http.failure = None
        self.tick()
        self.assertEqual(len(self.f.http.posts), 1)

    def test_interrupted_route_ack_reconciles_to_existing_receipt_without_resend(self):
        self.activate()
        self.add_comment()
        self.tick()
        self.r.journal.db.execute("UPDATE mention_outbox SET state='pending' WHERE state='routed'")
        self.tick()
        self.assert_one_progress_embed([fixtures.ONE])
        self.assertEqual(
            self.r.journal.db.execute("SELECT state FROM mention_outbox").fetchone()[0], "routed"
        )

    def test_unified_migration_preserves_old_sent_unknown_and_pending_without_replay(self):
        from mention_adapter import collect_sources

        sheet_sync.prepare_activation_boundary(
            self.r.legacy, self.fixture.now, collect_sources=collect_sources
        )
        for state in ["sent", "unknown", "pending"]:
            ident = self.r.journal.stage("old-" + state, [fixtures.ALICE], URL)
            self.r.journal.db.execute(
                "UPDATE mention_outbox SET state=?,message_id=? WHERE event_id=?",
                (state, "123" if state == "sent" else None, ident),
            )
        before = [tuple(row) for row in self.r.journal.db.execute("SELECT * FROM mention_outbox")]
        unified.prepare_unified_boundary(self.r, self.fixture.now)
        self.tick()
        self.assertEqual(
            [tuple(row) for row in self.r.journal.db.execute("SELECT * FROM mention_outbox")],
            before,
        )
        self.assertEqual(self.f.http.posts, [])

    def test_old_config_flag_and_legacy_delivery_cannot_restore_general_companion(self):
        self.activate()
        ident = self.r.journal.stage("legacy-new", [fixtures.ALICE], URL)
        with self.assertRaisesRegex(ValueError, "legacy_companion"):
            self.r.delivery.deliver(ident, self.fixture.now)
        with self.assertRaisesRegex(ValueError, "legacy_companion"):
            self.r.legacy.delivery.deliver(ident, self.fixture.now)
        with self.assertRaises(app.Blocked):
            self.f.transport(
                "POST",
                "/channels/" + app.CHANNEL + "/messages",
                {
                    "content": "<@" + fixtures.ONE + ">",
                    "allowed_mentions": {"parse": [], "users": [fixtures.ONE], "roles": []},
                },
            )
        self.assertEqual(self.f.http.posts, [])

    def test_missing_unified_boundary_does_not_enable_assignment_or_document_pings(self):
        from mention_adapter import collect_sources

        sheet_sync.prepare_activation_boundary(
            self.r.legacy, self.fixture.now, collect_sources=collect_sources
        )
        self.f.current["items"]["I1"]["assignees"] = [fixtures.ALICE]
        self.add_comment()
        self.tick()
        self.assert_one_progress_embed([])

    def test_two_documents_each_get_one_contextual_message_and_no_general_posts(self):
        self.activate()
        self.add_comment(number=7)
        self.add_comment(number=8)
        self.tick()
        self.assertEqual(len(self.f.http.posts), 1)
        self.assertTrue(
            all(
                p.get("embeds") and p.get("content") == "<@" + fixtures.ONE + ">"
                for p in self.f.http.posts
            )
        )
        self.assertTrue(
            all(
                path == "/channels/" + app.PROJECTS_CHANNEL + "/messages"
                for method, path in self.fixture.paths
                if method == "POST"
            )
        )

    def test_project_change_assignment_and_comment_are_one_combined_post(self):
        self.activate()
        self.add_comment()
        self.f.current["items"]["I1"].update(assignees=[fixtures.ALICE], title="Changed title")
        result = self.tick()
        self.assert_one_progress_embed([fixtures.ONE])
        self.assertEqual(result["changes_sent"], 1)
        self.assertIn("Changed title", str(self.f.http.posts[0]["embeds"]))
        self.assertIn("New comment context", str(self.f.http.posts[0]["embeds"]))

    def test_bad_comment_identity_holds_sources_but_normal_changes_continue(self):
        self.activate()
        self.add_comment()
        self.comments[0]["html_url"] = "https://outside.test/7"
        self.f.current["items"]["I1"]["title"] = "Real title change"
        result = self.tick()
        self.assertEqual(result["mentions"]["sources"], "held")
        self.assert_one_progress_embed([])

    def test_failed_or_missing_html_never_guesses_from_raw_body(self):
        self.activate()
        self.add_comment()
        self.comments[0].pop("body_html")
        self.comments[0]["body"] = "@" + fixtures.ALICE
        self.tick()
        self.assertEqual(self.f.http.posts, [])

    def test_changed_mapping_and_stale_snapshot_keep_plain_source_embed(self):
        self.activate()
        self.add_comment()
        self.f.rows = [self.f.rows[0], self.f.rows[2]]
        self.tick()
        self.assert_one_progress_embed([])

    def test_source_events_do_not_change_weekly_project_history(self):
        self.activate()
        self.add_comment()
        self.tick()
        self.assertEqual(self.r.worker.journal.weekly_history()["events"], [])

    def test_source_stale_or_duplicate_mapping_never_pings(self):
        self.activate()
        self.add_comment()
        self.f.rows.append([fixtures.ALICE, fixtures.THREE])
        self.tick()
        self.assert_one_progress_embed([])

    def test_source_older_than_freshness_window_never_pings(self):
        self.activate()
        self.add_comment()
        self.fixture.now += timedelta(minutes=11)
        self.r.tick(self.fixture.now)
        self.assert_one_progress_embed([])

    def test_new_source_uses_reloaded_mapping_without_restart(self):
        self.activate()
        self.add_comment()
        self.tick()
        self.f.rows[1][1] = fixtures.THREE
        self.add_comment(number=8)
        self.tick()
        self.assertEqual(
            [p["allowed_mentions"]["users"] for p in self.f.http.posts],
            [[fixtures.ONE], [fixtures.THREE]],
        )
        self.assertEqual(
            [p["content"] for p in self.f.http.posts],
            ["<@" + fixtures.ONE + ">", "<@" + fixtures.THREE + ">"],
        )

    def test_source_unverified_member_keeps_plain_embed(self):
        self.activate()
        self.add_comment()
        original = self.f.transport._request
        self.f.transport._request = lambda method, path, payload=None: (
            {"user": {"id": fixtures.THREE}}
            if path.endswith("/members/" + fixtures.ONE)
            else original(method, path, payload)
        )
        self.tick()
        self.assert_one_progress_embed([])

    def test_changed_unified_destination_refuses_all_pings(self):
        self.activate()
        self.r.journal.db.execute("UPDATE unified_activation SET channel_id=?", (app.CHANNEL,))
        self.f.current["items"]["I1"]["assignees"] = [fixtures.ALICE]
        self.add_comment()
        self.tick()
        self.assert_one_progress_embed([])

    def test_metadata_only_upgrade_without_new_mentions_has_no_source_delivery(self):
        self.activate()
        self.issue_html = "<p>Edited without any explicit mention</p>"
        self.revision = "2026-11-04T03:02:00Z"
        self.tick()
        self.assertEqual(self.f.http.posts, [])
        self.assertEqual(
            self.r.worker.journal.db.execute(
                "SELECT count(*) FROM document_change_routes"
            ).fetchone()[0],
            0,
        )

    def test_new_plain_comment_notifies_once_without_content(self):
        self.activate()
        self.add_comment()
        self.comments[0]["body_html"] = "<p>Plain new comment without a ping.</p>"
        self.tick()
        self.assert_one_progress_embed([])
        self.assertIn("Plain new comment", str(self.f.http.posts[0]["embeds"]))
        self.tick()
        self.assert_one_progress_embed([])

    def test_existing_plain_comments_are_baselined_and_not_backfilled(self):
        self.add_comment()
        self.comments[0]["body_html"] = "Historical plain comment"
        self.activate()
        self.tick()
        self.assertEqual(self.f.http.posts, [])

    def test_plain_edit_of_existing_comment_is_not_a_new_comment(self):
        self.add_comment()
        self.comments[0]["body_html"] = "Old plain"
        self.activate()
        self.comments[0].update(body_html="Edited plain", updated_at="2026-11-04T03:02:00Z")
        self.tick()
        self.assertEqual(self.f.http.posts, [])

    def test_many_comments_split_into_bounded_contextual_posts_without_loss(self):
        self.activate()
        for i in range(7, 14):
            self.add_comment(number=i, body="Comment " + str(i))
        self.tick()
        self.assertEqual(len(self.f.http.posts), 3)
        for i in range(7, 14):
            self.assertIn("#issuecomment-" + str(i), str(self.f.http.posts))
        self.assertEqual(
            self.r.worker.journal.db.execute(
                "SELECT count(*) FROM document_change_routes"
            ).fetchone()[0],
            7,
        )
        self.tick()
        self.assertEqual(len(self.f.http.posts), 3)

    def test_multiple_valid_mentions_share_one_embed_and_exact_users(self):
        from mention_exclusions import ExclusionPolicy

        self.f.policy = ExclusionPolicy()
        self.activate()
        self.add_comment([fixtures.ALICE, fixtures.BOB, fixtures.ALICE])
        self.tick()
        self.assert_one_progress_embed([fixtures.ONE, fixtures.TWO])

    def test_source_rate_limit_or_permission_error_holds_without_post(self):
        self.activate()
        self.add_comment()
        self.r.source_get = lambda path: (_ for _ in ()).throw(ValueError("fixture-403-or-429"))
        result = self.tick()
        self.assertEqual(result["mentions"]["sources"], "held")
        self.assertEqual(self.f.http.posts, [])


if __name__ == "__main__":
    unittest.main()

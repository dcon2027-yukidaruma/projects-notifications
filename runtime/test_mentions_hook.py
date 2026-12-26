import copy
import io
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import entrypoint as app

SOURCE = Path(__file__).resolve().parent / "source-releases" / app.REVISION
if not SOURCE.exists():
    import os

    SOURCE = Path(os.environ["DCON_TEST_SOURCE_ROOT"])
sys.dont_write_bytecode = True
sys.path[:0] = [str(SOURCE / "task/projects-change-bot"), str(SOURCE / "task-2")]
from mention_adapter import Directory  # noqa: E402 - imports follow explicit pinned-source path setup
from mention_exclusions import ExclusionPolicy  # noqa: E402 - imports follow explicit pinned-source path setup
from project_bot import Journal  # noqa: E402 - imports follow explicit pinned-source path setup
from test_mention_adapter import ALICE, BOB, NOW, URL, API_PATH  # noqa: E402 - imports follow explicit pinned-source path setup
from test_mention_runtime import PinHTTP  # noqa: E402 - imports follow explicit pinned-source path setup
from test_project_bot import item, snapshot  # noqa: E402 - imports follow explicit pinned-source path setup
from weekly_progress.core import render  # noqa: E402 - imports follow explicit pinned-source path setup
from weekly_progress.delivery import Ledger  # noqa: E402 - imports follow explicit pinned-source path setup
from worker import Worker, SharedDiscordGateway  # noqa: E402 - imports follow explicit pinned-source path setup


class MentionHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.http = PinHTTP()
        self.calls = []

        def request(method, path, payload=None):
            self.calls.append((method, path))
            return self.http(method, path, payload)

        self.transport = app.PinnedDiscord("fixture", app.APPLICATION, True, request=request)
        self.transport.verify_identity()
        value = item()
        value.update(assignees=[], url=URL)
        self.current = snapshot(value)
        self.base = Worker(
            Journal(self.state / "projects.sqlite3"),
            SharedDiscordGateway("fixture", self.transport),
            collector=lambda: copy.deepcopy(self.current),
            weekly_render=render,
            weekly_ledger=Ledger(self.state / "weekly.sqlite3"),
        )
        self.active = self.base
        self.addCleanup(lambda: self.active.close())
        self.rows = [
            ["GitHub", "DiscordのID"],
            [ALICE, "700000000000000001"],
            [BOB, "700000000000000009"],
        ]
        self.policy = ExclusionPolicy([BOB], ["700000000000000009"])
        self.loaded_at = NOW
        self.github_calls = []

    def github(self, path):
        self.github_calls.append(path)
        if path == API_PATH:
            return {
                "node_id": "I1",
                "html_url": URL,
                "created_at": "2026-11-01T00:00:00Z",
                "updated_at": "2026-11-04T03:00:00Z",
                "body_html": "",
                "comments": 0,
            }
        if path.startswith("/users/"):
            return {"login": path.rsplit("/", 1)[-1], "id": 123}
        raise AssertionError(path)

    def compose(self):
        app.configure_weekly(self.base, {}, SOURCE)
        self.active = app.configure_mentions(
            self.base,
            {"mentions": {"enabled": True}},
            SOURCE,
            "fixture",
            self.transport,
            self.state,
            directory_provider=lambda: Directory(self.rows, loaded_at=self.loaded_at),
            exclusion_provider=lambda: self.policy,
            github_request=self.github,
            clock=lambda: NOW,
        )
        return self.active

    def test_disabled_does_not_bind_recipient_access(self):
        self.assertIs(
            app.configure_mentions(self.base, {}, SOURCE, "fixture", self.transport, self.state),
            self.base,
        )
        with self.assertRaises(app.Blocked):
            self.transport.recipient_member(app.GUILD, "700000000000000001")

    def test_real_composition_baselines_then_new_assignment_preserves_exclusion(self):
        runtime = self.compose()
        runtime.prepare_baselines(NOW - timedelta(minutes=10))
        self.current["items"]["I1"]["assignees"] = [ALICE, BOB]
        result = runtime.tick(NOW)
        self.assertEqual(result["mentions"]["status"], "held")
        self.assertEqual(len(self.http.posts), 1)
        self.assertEqual(self.http.posts[0]["allowed_mentions"]["users"], [])
        self.assertFalse(any("700000000000000009" in path for _, path in self.calls))

    def test_general_transport_stays_pinned_recipient_route_requires_current_mapping(self):
        self.compose()
        with self.assertRaises(app.Blocked):
            self.transport("GET", "/guilds/" + app.GUILD + "/members/700000000000000001")
        self.assertEqual(
            self.transport.recipient_member(app.GUILD, "700000000000000001")["user"]["id"],
            "700000000000000001",
        )
        count = len(self.calls)
        for guild, user in [
            (app.GUILD, "700000000000000009"),
            ("other", "700000000000000001"),
            (app.GUILD, "700000000000000011"),
            (app.GUILD, "../users"),
        ]:
            with self.subTest(guild=guild, user=user), self.assertRaises(app.Blocked):
                self.transport.recipient_member(guild, user)
        self.assertEqual(len(self.calls), count)

    def test_stale_directory_and_changed_exclusion_hold_before_member_get(self):
        self.compose()
        before = len(self.calls)
        self.loaded_at = NOW - timedelta(minutes=11)
        with self.assertRaises(app.Blocked):
            self.transport.recipient_member(app.GUILD, "700000000000000001")
        self.loaded_at = NOW
        self.policy = ExclusionPolicy([ALICE, BOB], ["700000000000000001", "700000000000000009"])
        with self.assertRaises(app.Blocked):
            self.transport.recipient_member(app.GUILD, "700000000000000001")
        self.assertEqual(len(self.calls), before)

    def test_source_get_cannot_expand_to_another_repository(self):
        runtime = self.compose()
        with self.assertRaises(app.Blocked):
            runtime.source_get("/repos/another/private/issues/1")
        self.assertEqual(self.github_calls, [])

    def test_default_github_transport_uses_fixed_origin_no_redirect_and_bounded_read(self):
        self.active = app.configure_mentions(
            self.base,
            {"mentions": {"enabled": True}},
            SOURCE,
            "fixture",
            self.transport,
            self.state,
            directory_provider=lambda: Directory(self.rows, loaded_at=NOW),
            exclusion_provider=lambda: self.policy,
            clock=lambda: NOW,
        )
        with patch.object(app.urllib.request, "build_opener") as factory:
            factory.return_value.open.return_value = io.BytesIO(b"{}")
            self.assertEqual(self.active.source_get(API_PATH), {})
            factory.assert_called_once_with(app.NoRedirect)
            request = factory.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.github.com" + API_PATH)
            self.assertEqual(request.get_method(), "GET")

    def test_unrelated_blank_row_does_not_block_verified_recipient(self):
        self.rows.append(["fixture-blank", ""])
        self.compose()
        self.assertEqual(
            self.transport.recipient_member(app.GUILD, "700000000000000001")["user"]["id"],
            "700000000000000001",
        )
        with self.assertRaises(app.Blocked):
            self.transport.recipient_member(app.GUILD, "700000000000000011")

    def test_full_api_empty_body_is_normalized_in_actual_pinned_source_reader(self):
        self.active = app.configure_mentions(
            self.base,
            {"mentions": {"enabled": True}},
            SOURCE,
            "fixture",
            self.transport,
            self.state,
            directory_provider=lambda: Directory(self.rows, loaded_at=NOW),
            exclusion_provider=lambda: self.policy,
            clock=lambda: NOW,
        )
        with patch.object(app.urllib.request, "build_opener") as factory:
            factory.return_value.open.return_value = io.BytesIO(
                b'{"body":null,"body_html":null,"body_text":null}'
            )
            self.assertEqual(self.active.source_get(API_PATH)["body_html"], "")
            request = factory.return_value.open.call_args.args[0]
            self.assertEqual(request.get_header("Accept"), "application/vnd.github.full+json")

    def test_hot_mapping_changes_delivery_and_member_guard_without_restart(self):
        runtime = self.compose()
        self.transport.recipient_member(app.GUILD, "700000000000000001")
        self.rows[1][1] = "700000000000000011"
        with self.assertRaises(app.Blocked):
            self.transport.recipient_member(app.GUILD, "700000000000000001")
        event = runtime.journal.stage("hot-new-mapping", [ALICE])
        with self.assertRaisesRegex(ValueError, "legacy_companion"):
            runtime.delivery.deliver(event, NOW)
        self.assertEqual(
            self.transport.recipient_member(app.GUILD, "700000000000000011")["user"]["id"],
            "700000000000000011",
        )
        self.assertIn(("GET", "/guilds/" + app.GUILD + "/members/700000000000000011"), self.calls)

    def test_hot_deleted_mapping_holds_pending_before_post(self):
        runtime = self.compose()
        event = runtime.journal.stage("hot-deleted", [ALICE])
        self.rows = [self.rows[0], self.rows[2]]
        with self.assertRaises(Exception):
            runtime.delivery.deliver(event, NOW)
        self.assertEqual(self.http.posts, [])
        self.assertEqual(
            runtime.journal.db.execute(
                "SELECT state FROM mention_outbox WHERE event_id=?", (event,)
            ).fetchone()[0],
            "pending",
        )

    def test_hot_duplicate_and_blank_mapping_hold_pending(self):
        runtime = self.compose()
        event = runtime.journal.stage("hot-invalid", [ALICE])
        original = copy.deepcopy(self.rows)
        for rows in [
            original + [[ALICE, "700000000000000011"]],
            [original[0], [ALICE, ""], original[2]],
        ]:
            self.rows = rows
            with self.assertRaises(Exception):
                runtime.delivery.deliver(event, NOW)
        self.assertEqual(self.http.posts, [])

    def test_hot_exclusion_overrides_new_mapping(self):
        runtime = self.compose()
        event = runtime.journal.stage("hot-excluded", [ALICE])
        self.rows[1][1] = "700000000000000011"
        self.policy = ExclusionPolicy([ALICE, BOB], ["700000000000000011", "700000000000000009"])
        with self.assertRaisesRegex(ValueError, "legacy_companion"):
            runtime.delivery.deliver(event, NOW)
        self.assertEqual(self.http.posts, [])
        self.assertFalse(any("700000000000000011" in path for _, path in self.calls))

    def test_hot_unverified_member_is_rejected_before_claim(self):
        runtime = self.compose()
        event = runtime.journal.stage("hot-nonmember", [ALICE])
        self.rows[1][1] = "700000000000000011"
        original = self.transport._request
        self.transport._request = lambda method, path, payload=None: (
            {"user": {"id": "700000000000000012"}}
            if path.endswith("/700000000000000011")
            else original(method, path, payload)
        )
        with self.assertRaises(app.Blocked):
            self.transport.recipient_member(app.GUILD, "700000000000000011")
        self.assertEqual(self.http.posts, [])
        self.assertEqual(
            runtime.journal.db.execute(
                "SELECT state FROM mention_outbox WHERE event_id=?", (event,)
            ).fetchone()[0],
            "pending",
        )

    @unittest.skipUnless(hasattr(__import__("os"), "getuid"), "POSIX private snapshot")
    def test_actual_private_snapshot_reloaded_after_atomic_replacement(self):
        import json
        import os
        from sheet_sync import atomic_snapshot

        private = self.state / ".config/dcon-projects"
        private.mkdir(parents=True, mode=0o700)
        os.chmod(private, 0o700)
        path = private / "mention-directory.json"

        def write(loaded):
            atomic_snapshot(
                path,
                json.dumps(
                    {
                        "source_id": "EXAMPLE_PRIVATE_SHEET",
                        "sheet": "Sheet1",
                        "loaded_at": loaded.isoformat(),
                        "rows": self.rows,
                    }
                ).encode(),
            )

        write(NOW - timedelta(minutes=1))
        with patch.object(Path, "home", return_value=self.state):
            self.active = app.configure_mentions(
                self.base,
                {"mentions": {"enabled": True}},
                SOURCE,
                "fixture",
                self.transport,
                self.state,
                exclusion_provider=lambda: self.policy,
                github_request=self.github,
                clock=lambda: NOW,
            )
        self.transport.recipient_member(app.GUILD, "700000000000000001")
        self.rows[1][1] = "700000000000000011"
        write(NOW)
        event = self.active.journal.stage("atomic-hot-reload", [ALICE])
        with self.assertRaisesRegex(ValueError, "legacy_companion"):
            self.active.delivery.deliver(event, NOW)
        self.assertEqual(
            self.transport.recipient_member(app.GUILD, "700000000000000011")["user"]["id"],
            "700000000000000011",
        )
        write(NOW - timedelta(minutes=11))
        with self.assertRaises(app.Blocked):
            self.transport.recipient_member(app.GUILD, "700000000000000011")


if __name__ == "__main__":
    unittest.main()

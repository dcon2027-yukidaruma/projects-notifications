import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(os.environ.get("DCON_TEST_SOURCE_ROOT", Path(__file__).resolve().parent / "source"))
sys.path[:0] = [str(ROOT / "task/projects-change-bot"), str(ROOT / "task-2")]
import entrypoint as app  # noqa: E402 - imports follow explicit pinned-source path setup
import projects_route as route  # noqa: E402 - imports follow explicit pinned-source path setup
from worker import SharedDiscordGateway, Worker, WeeklyTransport  # noqa: E402 - imports follow explicit pinned-source path setup
from project_bot import Journal  # noqa: E402 - imports follow explicit pinned-source path setup
from test_worker import FakeHTTP  # noqa: E402 - imports follow explicit pinned-source path setup
from test_project_bot import item, snapshot  # noqa: E402 - imports follow explicit pinned-source path setup

NOW = datetime(2026, 11, 6, 0, tzinfo=timezone.utc)


class HTTP(FakeHTTP):
    def __init__(self):
        super().__init__()
        self.permissions = str((1 << 10) | (1 << 11) | (1 << 14))
        self.new_guild = route.GUILD
        self.new_type = 0
        self.routes = []
        self.new_permissions = True

    def __call__(self, method, path, payload=None):
        if path == "/channels/" + route.NEW_CHANNEL:
            return {
                "id": route.NEW_CHANNEL,
                "guild_id": self.new_guild,
                "type": self.new_type,
                "name": "verified-new-channel",
                "permission_overwrites": []
                if self.new_permissions
                else [
                    {"id": route.GUILD, "type": 0, "deny": str((1 << 10) | (1 << 11)), "allow": "0"}
                ],
            }
        if method == "POST":
            self.routes.append((path, copy.deepcopy(payload)))
            if path == "/channels/" + route.NEW_CHANNEL + "/messages":
                self.posts.append(copy.deepcopy(payload))
                if self.failure:
                    raise self.failure
                return {"id": "700000000000000036", "channel_id": route.NEW_CHANNEL}
        return super().__call__(method, path, payload)


class ProjectsRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.http = HTTP()
        self.gateway = SharedDiscordGateway("fixture", self.http)
        self.journal = Journal(Path(self.temp.name) / "project.sqlite3")
        self.addCleanup(self.journal.close)
        self.value = snapshot(item())
        import sqlite3

        self.weekly = SimpleNamespace(db=sqlite3.connect(":memory:"), close=lambda: None)
        self.addCleanup(self.weekly.db.close)
        self.worker = Worker(
            self.journal,
            self.gateway,
            collector=lambda: copy.deepcopy(self.value),
            weekly_render=lambda *a: (_ for _ in ()).throw(ValueError()),
            weekly_ledger=self.weekly,
        )

    def configure(self):
        import worker

        route.configure(
            self.worker, {"projects_channel_id": route.NEW_CHANNEL}, worker, "fixture", self.http
        )

    def test_only_projects_moves_weekly_remains_original_and_no_mentions(self):
        self.configure()
        self.worker.tick(NOW)
        self.value["items"]["I1"]["title"] = "new title"
        result = self.worker.tick(NOW + timedelta(minutes=5))
        self.assertEqual(result["changes_sent"], 1)
        self.assertEqual(self.http.routes[0][0], "/channels/" + route.NEW_CHANNEL + "/messages")
        self.assertEqual(
            self.http.routes[0][1]["allowed_mentions"],
            {"parse": [], "users": [], "roles": [], "replied_user": False},
        )
        self.assertTrue(self.http.routes[0][1]["embeds"])
        self.assertEqual(self.http.routes[0][1]["flags"], 0)
        WeeklyTransport(self.gateway).send(
            route.OLD_CHANNEL, "weekly fixture", delivery_key="week1", allowed_mentions={}
        )
        self.assertEqual(self.http.routes[-1][0], "/channels/" + route.OLD_CHANNEL + "/messages")
        self.assertEqual(self.http.routes[-1][1]["flags"], 4)
        self.assertNotIn("embeds", self.http.routes[-1][1])
        self.assertIs(self.worker.gateway, self.gateway)

    def test_no_authorized_route_change_keeps_old_gateway(self):
        import worker

        route.configure(self.worker, {}, worker, "fixture", self.http)
        self.assertIs(self.worker.change_gateway, self.gateway)

    def test_other_destinations_rejected(self):
        import worker

        with self.assertRaises(ValueError):
            route.configure(
                self.worker,
                {"projects_channel_id": "700000000000000003"},
                worker,
                "fixture",
                self.http,
            )
        with self.assertRaises(app.Blocked):
            app.PinnedDiscord("fixture", None, True, projects_channel="700000000000000003")

    def test_new_target_identity_and_permissions_must_pass(self):
        self.configure()
        gateway = self.worker.change_gateway
        self.assertTrue(gateway.verify_target(route.GUILD, route.NEW_CHANNEL))
        for attr, value in [("new_guild", "other"), ("new_type", 1), ("new_permissions", False)]:
            old = getattr(self.http, attr)
            setattr(self.http, attr, value)
            self.assertFalse(gateway.verify_target(route.GUILD, route.NEW_CHANNEL))
            setattr(self.http, attr, old)
        self.assertFalse(gateway.verify_target(route.GUILD, route.OLD_CHANNEL))

    def test_no_permissions_keeps_normal_pending_and_weekly_gateway(self):
        self.configure()
        self.worker.tick(NOW)
        self.value["items"]["I1"]["title"] = "new title"
        self.http.new_permissions = False
        result = self.worker.tick(NOW + timedelta(minutes=5))
        self.assertEqual(result["changes_blocked"], 1)
        self.assertEqual(
            self.journal.db.execute("SELECT status FROM deliveries").fetchone()[0], "pending"
        )
        self.assertEqual(self.http.routes, [])
        self.assertTrue(self.gateway.verify_target(route.GUILD, route.OLD_CHANNEL))

    def test_existing_sent_event_not_resent_after_change_or_restart(self):
        self.worker.tick(NOW)
        self.value["items"]["I1"]["title"] = "change"
        self.worker.tick(NOW + timedelta(minutes=5))
        before = [tuple(row) for row in self.journal.db.execute("SELECT * FROM deliveries")]
        self.configure()
        self.worker.tick(NOW + timedelta(minutes=5, seconds=30))
        self.assertEqual(len(self.http.routes), 1)
        self.assertEqual(
            [tuple(row) for row in self.journal.db.execute("SELECT * FROM deliveries")], before
        )

    def test_unknown_outcome_stays_unknown_not_retried(self):
        self.configure()
        self.worker.tick(NOW)
        self.value["items"]["I1"]["title"] = "change"
        self.http.failure = TimeoutError("fixture")
        self.worker.tick(NOW + timedelta(minutes=5))
        self.assertEqual(
            self.journal.db.execute("SELECT status FROM deliveries").fetchone()[0], "unknown"
        )
        self.http.failure = None
        self.worker.tick(NOW + timedelta(minutes=5, seconds=30))
        self.assertEqual(len(self.http.routes), 1)

    def test_pinned_http_extra_route_is_opt_in_and_exact(self):
        default = app.PinnedDiscord("fixture", None, True, request=self.http)
        with self.assertRaises(app.Blocked):
            default("GET", "/channels/" + route.NEW_CHANNEL)
        active = app.PinnedDiscord(
            "fixture", None, True, request=self.http, projects_channel=route.NEW_CHANNEL
        )
        self.assertEqual(active("GET", "/channels/" + route.NEW_CHANNEL)["id"], route.NEW_CHANNEL)
        with self.assertRaises(app.Blocked):
            active("GET", "/channels/700000000000000003")


if __name__ == "__main__":
    unittest.main()

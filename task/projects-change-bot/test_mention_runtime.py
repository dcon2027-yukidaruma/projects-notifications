import copy
import contextlib
import importlib.util
import json
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from datetime import timedelta
from pathlib import Path

from mention_adapter import Directory, Hold
from mention_exclusions import ExclusionPolicy
from mention_runtime import attach_mentions
from project_bot import CHANNEL_ID, GUILD_ID, Journal
from test_mention_adapter import ALICE, BOB, NOW, URL, API_PATH, mention
from test_project_bot import item, snapshot, page
from test_worker import FakeHTTP, WEEKLY_PATH
import worker as worker_module
from worker import Worker, SharedDiscordGateway

LAUNCHER = Path(__file__).resolve().parents[2] / "runtime/entrypoint.py"
APP_ID = "7000000000000000006"


class PinHTTP(FakeHTTP):
    def __call__(self, method, path, payload=None):
        if method == "GET":
            if path == "/applications/@me":
                return {"id": APP_ID}
            if path == "/users/@me":
                return {"id": APP_ID, "bot": True}
            if "/members/" in path:
                return {"user": {"id": path.rsplit("/", 1)[-1]}, "roles": []}
        return super().__call__(method, path, payload)


@unittest.skipUnless(
    (WEEKLY_PATH / "weekly_progress/delivery.py").exists(), "Weekly package absent"
)
class MentionRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(WEEKLY_PATH))
        from weekly_progress.core import render
        from weekly_progress.delivery import Ledger

        cls.render, cls.Ledger = staticmethod(render), Ledger

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(str(WEEKLY_PATH))
        sys.dont_write_bytecode = cls.old_bytecode

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base_path = Path(self.tmp.name)
        self.http = FakeHTTP()
        self.value = item()
        self.value.update(assignees=[], url=URL)
        self.current = snapshot(self.value)
        self.source_users = []
        self.source_fail = False
        self.rows = [
            ["GitHub", "DiscordのID"],
            [ALICE, "700000000000000001"],
            [BOB, "700000000000000009"],
        ]
        self.policy = ExclusionPolicy([BOB], ["700000000000000009"])
        self.runtime = self.create_runtime()

    def source_get(self, path):
        if self.source_fail:
            raise Hold("fake source failure")
        if path == API_PATH:
            return {
                "node_id": "I1",
                "html_url": URL,
                "created_at": "2026-11-01T00:00:00Z",
                "updated_at": "2026-11-04T03:00:00Z",
                "body_html": "".join(mention(x) for x in self.source_users),
                "comments": 0,
            }
        if path.startswith("/users/"):
            return {"login": path.rsplit("/", 1)[-1], "id": 123}
        raise AssertionError(path)

    def create_runtime(self, request=None, member=None):
        journal = Journal(self.base_path / "projects.db")
        ledger = self.Ledger(self.base_path / "weekly.db")
        base = Worker(
            journal,
            SharedDiscordGateway("fake", request or self.http),
            collector=lambda: copy.deepcopy(self.current),
            weekly_render=self.render,
            weekly_ledger=ledger,
        )
        return attach_mentions(
            base,
            self.base_path / "mentions.db",
            source_get=self.source_get,
            directory_loader=lambda: Directory(self.rows, loaded_at=NOW),
            github_user=lambda login: self.source_get("/users/" + login),
            guild_member=member or (lambda guild, user: {"user": {"id": user}}),
            exclusion_loader=lambda: self.policy,
        )

    def tearDown(self):
        self.runtime.close()
        self.tmp.cleanup()

    def test_initial_baseline_no_historical_mentions_or_assignments(self):
        self.current["items"]["I1"]["assignees"] = [ALICE, BOB]
        self.source_users = [ALICE, BOB]
        result = self.runtime.tick(NOW - timedelta(minutes=10))
        self.assertEqual(result["mentions"]["sent"], 0)
        self.assertEqual(self.http.posts, [])

    def test_nonposting_baseline_preparation_never_calls_discord_or_resets_state(self):
        self.current["items"]["I1"]["assignees"] = [ALICE, BOB]
        self.source_users = [ALICE, BOB]
        self.assertEqual(
            self.runtime.prepare_baselines(NOW),
            {"project_created": True, "mentions_created": True, "posts": 0},
        )
        self.assertEqual(self.http.calls, [])
        self.assertEqual(self.runtime.worker.journal.history(), [])
        self.assertEqual(
            self.runtime.journal.db.execute("SELECT COUNT(*) FROM mention_outbox").fetchone()[0], 0
        )
        self.source_fail = True
        self.assertEqual(
            self.runtime.prepare_baselines(NOW),
            {"project_created": False, "mentions_created": False, "posts": 0},
        )

    def test_assignments_and_body_change_flow_preserve_exclusion(self):
        self.runtime.tick(NOW - timedelta(minutes=10))
        self.current["items"]["I1"]["assignees"] = [ALICE, BOB]
        self.source_users = [ALICE, BOB]
        result = self.runtime.tick(NOW)
        self.assertEqual(result["mentions"]["sent"], 2)
        mention_posts = [p for p in self.http.posts if p["allowed_mentions"]["users"]]
        self.assertEqual(len(mention_posts), 2)
        self.assertTrue(
            all(p["allowed_mentions"]["users"] == ["700000000000000001"] for p in mention_posts)
        )
        count = len(self.http.posts)
        self.runtime.close()
        self.runtime = self.create_runtime()
        self.runtime.tick(NOW + timedelta(seconds=30))
        self.assertEqual(len(self.http.posts), count)

    def test_activating_against_existing_history_skips_old_assignment_events(self):
        base = self.runtime.worker
        base.journal.observe(snapshot(), "2026-11-04T02:30:00Z")
        old = item()
        old["assignees"] = [ALICE]
        base.journal.observe(snapshot(old), "2026-11-04T02:35:00Z")
        self.runtime.close()
        # Model first installation with a new mention DB, while retaining existing change DB.
        (self.base_path / "mentions.db").unlink()
        self.runtime = self.create_runtime()
        self.assertEqual(self.runtime.stage_assignments(), 0)
        self.assertEqual(
            self.runtime.journal.db.execute("SELECT COUNT(*) FROM mention_outbox").fetchone()[0], 0
        )

    def test_source_failure_does_not_advance_mention_baseline_then_recovers(self):
        self.runtime.tick(NOW - timedelta(minutes=10))
        self.source_users = [ALICE]
        self.source_fail = True
        result = self.runtime.tick(NOW - timedelta(minutes=5))
        self.assertEqual(result["mentions"]["sources"], "held")
        self.source_fail = False
        result = self.runtime.tick(NOW)
        self.assertEqual(result["mentions"]["sent"], 1)

    def test_missing_policy_holds_without_claiming_mention_send(self):
        self.runtime.tick(NOW - timedelta(minutes=10))
        self.current["items"]["I1"]["assignees"] = [ALICE]

        def missing():
            raise FileNotFoundError()

        self.runtime.delivery.exclusion_loader = missing
        result = self.runtime.tick(NOW)
        self.assertEqual(result["mentions"]["held"], 1)
        self.assertEqual(
            self.runtime.journal.db.execute("SELECT state FROM mention_outbox").fetchone()[0],
            "pending",
        )

    def test_assignment_staging_transaction_rolls_back_cursor_on_error(self):
        self.runtime.tick(NOW - timedelta(minutes=10))
        self.runtime.worker.journal.observe(snapshot(item()), NOW.isoformat())
        cursor = self.runtime.journal.db.execute(
            "SELECT project_seq FROM integration_cursor"
        ).fetchone()[0]
        self.runtime.journal.db.execute(
            "CREATE TRIGGER fail_stage BEFORE INSERT ON mention_outbox BEGIN SELECT RAISE(ABORT,'fake'); END"
        )
        with self.assertRaises(Exception):
            self.runtime.stage_assignments()
        self.assertEqual(
            self.runtime.journal.db.execute(
                "SELECT project_seq FROM integration_cursor"
            ).fetchone()[0],
            cursor,
        )

    def test_rejects_shared_db_before_adding_tables(self):
        for db in ("projects.db", "weekly.db"):
            with self.subTest(db=db), self.assertRaises(Hold):
                attach_mentions(
                    self.runtime.worker,
                    self.base_path / db,
                    source_get=self.source_get,
                    directory_loader=lambda: None,
                    github_user=lambda name: None,
                    guild_member=lambda *a: None,
                )
        self.assertIsNone(
            self.runtime.worker.journal.db.execute(
                "SELECT name FROM sqlite_master WHERE name='mention_outbox'"
            ).fetchone()
        )

    def test_unknown_receipt_persists_across_wrapper_restart(self):
        self.runtime.tick(NOW - timedelta(minutes=10))
        self.source_users = [ALICE]
        self.http.failure = TimeoutError("fake response lost")
        result = self.runtime.tick(NOW)
        self.assertEqual(result["mentions"]["unknown"], 1)
        count = len(self.http.posts)
        self.runtime.close()
        self.http.failure = None
        self.runtime = self.create_runtime()
        self.runtime.tick(NOW + timedelta(seconds=30))
        self.assertEqual(len(self.http.posts), count)

    @unittest.skipUnless(LAUNCHER.exists(), "VM launcher source unavailable")
    def test_current_pinned_launcher_base_delivery_works_recipient_lookup_explicitly_blocked(self):
        spec = importlib.util.spec_from_file_location("fixture_dcon_launcher", LAUNCHER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        http = PinHTTP()
        pinned = module.PinnedDiscord("fake", APP_ID, True, request=http)
        pinned.verify_identity()
        self.assertTrue(SharedDiscordGateway("fake", pinned).verify_target(GUILD_ID, CHANNEL_ID))
        self.runtime.close()
        self.runtime = self.create_runtime(
            request=pinned,
            member=lambda guild, user: pinned("GET", f"/guilds/{guild}/members/{user}"),
        )
        self.runtime.tick(NOW - timedelta(minutes=10))
        self.current["items"]["I1"]["assignees"] = [ALICE]
        result = self.runtime.tick(NOW)
        self.assertEqual(result["changes_sent"], 1)
        self.assertEqual(result["mentions"]["held"], 1)
        self.assertFalse(any(p["allowed_mentions"]["users"] for p in http.posts))
        with self.assertRaises(module.Blocked):
            pinned("GET", f"/guilds/{GUILD_ID}/members/700000000000000001")

    @unittest.skipUnless(LAUNCHER.exists(), "VM launcher source unavailable")
    def test_actual_launcher_rejects_legacy_general_companion_and_preserves_change_with_fake_io(
        self,
    ):
        spec = importlib.util.spec_from_file_location("fixture_composed_launcher", LAUNCHER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original = module.PinnedDiscord

        class RecipientAwareFixture(original):
            # Proposed owner-side extension: exact verified recipient only, same fixed guild.
            def __call__(inner, method, path, payload=None):
                if method == "GET" and path == f"/guilds/{GUILD_ID}/members/700000000000000001":
                    return inner._request(method, path, payload)
                return super().__call__(method, path, payload)

        http = PinHTTP()
        config = self.base_path / "fixture-launcher.json"
        config.write_text(
            json.dumps(
                {
                    "source_revision": module.REVISION,
                    "application_id": APP_ID,
                    "guild_id": GUILD_ID,
                    "channel_id": CHANNEL_ID,
                    "bot_user_id": APP_ID,
                    "enabled": True,
                    "targets_verified": True,
                    "weekly": {
                        "schema_version": 1,
                        "project_url": "https://github.com/orgs/example-org/projects/3",
                        "guild_id": GUILD_ID,
                        "channel_id": CHANNEL_ID,
                        "timezone": "Asia/Tokyo",
                        "weekday": "Wednesday",
                        "hour": 12,
                        "minute": 0,
                        "enabled": False,
                        "max_delay_seconds": 300,
                    },
                }
            ),
            encoding="utf-8",
        )
        reports = []

        def build(settings, **kwargs):
            base = worker_module.build_worker(
                settings, github_request=lambda payload: page(), **kwargs
            )
            return attach_mentions(
                base,
                self.base_path / "launcher-mentions.db",
                source_get=self.source_get,
                directory_loader=lambda: Directory(self.rows, loaded_at=NOW),
                github_user=lambda login: {"login": login, "id": 1},
                guild_member=lambda guild, user: kwargs["discord_request"](
                    "GET", f"/guilds/{guild}/members/{user}"
                ),
                exclusion_loader=lambda: self.policy,
            )

        def once(composed, stop, **kwargs):
            reports.append(composed.tick(NOW - timedelta(minutes=10)))
            composed.worker.collector = lambda: snapshot(dict(self.value, assignees=[ALICE, BOB]))
            reports.append(composed.tick(NOW))
            stop.set()

        proxy = SimpleNamespace(
            SharedDiscordGateway=SharedDiscordGateway,
            Settings=worker_module.Settings,
            build_worker=build,
            run=once,
        )

        @contextlib.contextmanager
        def fake_lock(state):
            yield

        import threading

        with (
            patch.object(module, "PinnedDiscord", RecipientAwareFixture),
            patch.object(Path, "home", return_value=self.base_path),
            patch.object(module, "emit"),
        ):
            code = module.main(
                ["--config", str(config), "--run"],
                env={"GITHUB_READ_TOKEN": "fake", "DISCORD_BOT_TOKEN": "fake"},
                loader=lambda root: (
                    proxy,
                    SimpleNamespace(render=self.render),
                    SimpleNamespace(Ledger=self.Ledger),
                ),
                lock=fake_lock,
                discord_request=http,
                stop=threading.Event(),
                install_signals=False,
                urgent_setup=lambda worker, *args, **kwargs: worker,
            )
        self.assertEqual(code, 0)
        self.assertEqual(reports[0]["mentions"]["sent"], 0)
        self.assertEqual(reports[1]["changes_sent"], 1)
        self.assertEqual(reports[1]["mentions"]["sent"], 0)
        self.assertEqual(reports[1]["mentions"]["unknown"], 1)
        self.assertFalse(any(p["allowed_mentions"]["users"] for p in http.posts))


if __name__ == "__main__":
    unittest.main()

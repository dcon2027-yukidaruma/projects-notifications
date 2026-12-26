import json
from datetime import datetime, timezone
import unittest
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
import entrypoint as app
import test_entrypoint as fixtures


class UrgentEntryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.EntryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.config.update(enabled=True, targets_verified=True, bot_user_id="424242")
        self.fixture.worker.tick = lambda now, **kw: {
            "poll": "ok",
            "changes_sent": 2,
            "weekly": "not_ready",
        }

    def invoke_tick(self):
        results = []
        self.fixture.module.run.side_effect = lambda worker, *args, **kwargs: results.append(
            worker.tick(datetime.now(timezone.utc))
        )
        code, out = self.fixture.invoke(
            "--run",
            env={"GITHUB_READ_TOKEN": "fixture", "DISCORD_BOT_TOKEN": "fixture"},
            discord_request=self.fixture.request,
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(len(results), 1)
        return results[0]

    def test_real_main_composes_disabled_alerts_and_keeps_normal_tick(self):
        result = self.invoke_tick()
        self.assertEqual(result["changes_sent"], 2)
        self.assertEqual(result["urgent_alerts"]["status"], "disabled")
        self.assertTrue(all(method == "GET" for method, _ in self.fixture.calls))

    def test_real_main_json_enable_without_producer_holds_everyone(self):
        self.fixture.config["urgent_alerts"] = {
            "enabled": True,
            "priority_field_id": "fixture-priority",
            "urgent_option_id": "fixture-urgent",
        }
        result = self.invoke_tick()
        self.assertEqual(result["urgent_alerts"]["reason"], "creation_source_unavailable")
        self.assertEqual(result["changes_sent"], 2)
        self.assertTrue(all(method == "GET" for method, _ in self.fixture.calls))

    def transport(self, allow=True):
        value = app.PinnedDiscord("fake", None, allow, self.fixture.request)
        value.verify_identity()
        return value

    def payload(self, key):
        return {
            "content": "@everyone",
            "allowed_mentions": {
                "parse": ["everyone"],
                "users": [],
                "roles": [],
                "replied_user": False,
            },
            "embeds": [{"footer": {"text": "Urgent · " + key[:16]}}],
            "nonce": key[:25],
            "enforce_nonce": True,
        }

    def test_general_post_cannot_gain_everyone_even_when_alert_guard_bound(self):
        transport = self.transport()
        transport.bind_urgent_guard(lambda key: True)
        before = len(self.fixture.calls)
        with self.assertRaises(app.Blocked):
            transport("POST", "/channels/" + app.CHANNEL + "/messages", self.payload("a" * 64))
        self.assertEqual(len(self.fixture.calls), before)

    def test_special_post_needs_guard_and_readonly_mode_always_blocks(self):
        for allowed in (True, False):
            transport = self.transport(allowed)
            before = len(self.fixture.calls)
            with self.assertRaises(app.Blocked):
                transport.send_urgent_alert(self.payload("a" * 64), "a" * 64)
            self.assertEqual(len(self.fixture.calls), before)
            if not allowed:
                transport.bind_urgent_guard(lambda key: True)
                with self.assertRaises(app.Blocked):
                    transport.send_urgent_alert(self.payload("a" * 64), "a" * 64)

    def test_special_post_rejects_borrowed_nonce_footer_or_mentions(self):
        transport = self.transport()
        transport.bind_urgent_guard(lambda key: True)
        before = len(self.fixture.calls)
        for kind in ("nonce", "footer", "mentions", "content"):
            payload = self.payload("a" * 64)
            if kind == "nonce":
                payload["nonce"] = "other"
            if kind == "footer":
                payload["embeds"][0]["footer"]["text"] = "Urgent · other"
            if kind == "mentions":
                payload["allowed_mentions"]["roles"] = ["unapproved"]
            if kind == "content":
                payload["content"] = "@everyone @here"
            with self.assertRaises(app.Blocked):
                transport.send_urgent_alert(payload, "a" * 64)
        self.assertEqual(len(self.fixture.calls), before)

    def test_only_owned_key_can_reach_exact_general_post(self):
        key = "a" * 64
        transport = self.transport()
        transport.bind_urgent_guard(lambda candidate: candidate == key)
        with self.assertRaises(app.Blocked):
            transport.send_urgent_alert(self.payload("b" * 64), "b" * 64)
        before = len(self.fixture.calls)
        transport.send_urgent_alert(self.payload(key), key)
        self.assertEqual(
            self.fixture.calls[before:], [("POST", "/channels/" + app.CHANNEL + "/messages")]
        )

    def test_offline_entrypoint_declares_urgent_not_armed_without_credentials(self):
        self.fixture.config.update(enabled=False, targets_verified=False)
        code, out = self.fixture.invoke(env=fixtures.NoSecrets())
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out)["urgent_alerts_armed"])

    def test_actual_main_active_event_pipeline_normal_progress_then_one_general(self):
        import project_bot as p
        import worker as core
        import urgent_alerts as alerts
        import test_urgent_events as event_fixtures
        from datetime import timedelta

        now = event_fixtures.NOW
        current = []
        posts = []
        reports = []
        self.fixture.config.update(
            projects_channel_id=app.PROJECTS_CHANNEL,
            urgent_alerts={
                "enabled": True,
                "mode": "new_task_event",
                "priority_field_id": "native-wrapper",
                "urgent_option_id": "urgent-option",
                "issue_field_id": "native-field",
            },
        )
        meta = event_fixtures.metadata()

        def request(method, path, payload=None):
            if method == "POST":
                posts.append((path, payload))
                return {"id": str(1000 + len(posts)), "channel_id": path.split("/")[2]}
            if path == "/applications/@me":
                return {"id": app.APPLICATION}
            if path == "/users/@me":
                return {"id": "424242", "bot": True}
            if path.startswith("/channels/"):
                ident = path.split("/")[2]
                return {
                    "id": ident,
                    "guild_id": app.GUILD,
                    "type": 0,
                    "name": "\u4e00\u822c" if ident == app.CHANNEL else "progress",
                    "permission_overwrites": [],
                }
            if path.endswith("/roles"):
                return [{"id": app.GUILD, "permissions": str(alerts.REQUIRED_PERMISSIONS)}]
            if "/members/" in path:
                return {"user": {"id": "424242"}, "roles": []}
            return {"id": app.GUILD}

        def build(settings, **kwargs):
            settings.projects_db.parent.mkdir(parents=True, exist_ok=True)
            journal = p.Journal(settings.projects_db)
            connection = sqlite3.connect(settings.weekly_db)

            def no_weekly(*args):
                raise ValueError("fake weekly not due")

            return core.Worker(
                journal,
                core.SharedDiscordGateway("fake", kwargs["discord_request"]),
                collector=lambda: event_fixtures.snapshot(*current),
                weekly_render=no_weekly,
                weekly_ledger=SimpleNamespace(db=connection, close=connection.close),
            )

        def run(worker, stop, **kwargs):
            reports.append(worker.tick(now))
            current.append(event_fixtures.task())
            reports.append(worker.tick(now + timedelta(seconds=300)))
            reports.append(worker.tick(now + timedelta(seconds=330)))

        reader = SimpleNamespace(
            request=lambda payload: {
                "data": {
                    "node": {k: v for k, v in meta.items() if k != "issue_field"},
                    "issue_field": meta["issue_field"],
                }
            }
        )
        self.fixture.modules = (core, SimpleNamespace(render=None), SimpleNamespace(Ledger=None))
        self.fixture.module = core
        source = Path(p.__file__).resolve().parents[2]
        with (
            patch.object(core, "build_worker", side_effect=build),
            patch.object(core, "run", side_effect=run),
            patch.object(core, "GitHubReader", return_value=reader),
            patch.object(Path, "home", return_value=Path(self.fixture.tmp.name)),
        ):
            code, out = self.fixture.invoke(
                "--run",
                "--source-root",
                str(source),
                env={"GITHUB_READ_TOKEN": "fake", "DISCORD_BOT_TOKEN": "fake"},
                discord_request=request,
                urgent_setup=lambda *args, **kwargs: app.configure_urgent(
                    *args, clock=lambda: now, **kwargs
                ),
            )
        self.assertEqual(code, 0, out)
        self.assertEqual(
            [path for path, payload in posts],
            [
                "/channels/" + app.PROJECTS_CHANNEL + "/messages",
                "/channels/" + app.CHANNEL + "/messages",
            ],
        )
        self.assertEqual(posts[0][1]["allowed_mentions"]["parse"], [])
        self.assertEqual(posts[1][1]["content"], "@everyone")
        self.assertEqual(reports[1]["urgent_alerts"]["sent"], 1)
        self.assertEqual(reports[2]["urgent_alerts"]["sent"], 0)


if __name__ == "__main__":
    unittest.main()

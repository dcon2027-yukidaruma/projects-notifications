import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import entrypoint as app


class NoSecrets:
    def get(self, key):
        raise AssertionError("Offline/blocked mode read credentials")


class EntryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"
        self.config = dict(
            enabled=False,
            targets_verified=False,
            source_revision=app.REVISION,
            application_id=app.APPLICATION,
            bot_user_id=None,
            guild_id=app.GUILD,
            channel_id=app.CHANNEL,
        )
        self.worker = SimpleNamespace(close=Mock())
        self.module = SimpleNamespace(
            SharedDiscordGateway=lambda *a: SimpleNamespace(verify_target=lambda *a: True),
            Settings=SimpleNamespace(from_mapping=lambda d: d),
            build_worker=Mock(return_value=self.worker),
            run=Mock(),
            stable_collect=lambda *a: {"project_id": app.PROJECT, "items": {"fixture": {}}},
            GitHubReader=lambda *a: object(),
        )
        self.modules = (self.module, SimpleNamespace(render=Mock()), SimpleNamespace(Ledger=Mock()))
        self.weekly_setup = Mock()
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def request(self, method, path, payload=None):
        self.calls.append((method, path))
        if path == "/applications/@me":
            return {"id": app.APPLICATION}
        return {"id": "424242", "bot": True}

    def invoke(self, *args, **kwargs):
        self.path.write_text(json.dumps(self.config), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = app.main(
                ["--config", str(self.path), *args],
                loader=lambda _: self.modules,
                lock=lambda _: contextlib.nullcontext(),
                install_signals=False,
                weekly_setup=self.weekly_setup,
                **kwargs,
            )
        return code, out.getvalue()

    def test_offline_mode_never_reads_credentials_or_connects(self):
        code, out = self.invoke(
            env=NoSecrets(), discord_request=Mock(side_effect=AssertionError("network"))
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["live_connections"], 0)
        self.module.build_worker.assert_not_called()

    def test_disabled_run_stops_before_credentials(self):
        code, out = self.invoke("--run", env=NoSecrets())
        self.assertEqual(code, 2)
        self.assertIn("activation_or_identity_not_verified", out)
        self.module.build_worker.assert_not_called()

    def test_readonly_verification_never_builds_or_posts(self):
        code, out = self.invoke(
            "--verify-connection",
            env={"GITHUB_READ_TOKEN": "offline-fixture", "DISCORD_BOT_TOKEN": "offline-fixture"},
            discord_request=self.request,
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["posts"], 0)
        self.assertTrue(all(method == "GET" for method, _ in self.calls))
        self.module.build_worker.assert_not_called()

    def test_other_application_rejected_before_worker(self):
        code, out = self.invoke(
            "--verify-connection",
            env={"GITHUB_READ_TOKEN": "fixture", "DISCORD_BOT_TOKEN": "fixture"},
            discord_request=lambda *a: {"id": "wrong-app", "bot": True},
        )
        self.assertEqual(code, 2)
        self.assertIn("discord_application_mismatch", out)
        self.module.build_worker.assert_not_called()

    def test_unexpected_failure_is_redacted_and_worker_closed(self):
        self.config.update(enabled=True, targets_verified=True, bot_user_id="424242")
        canary = "OFFLINE_ONLY_SENSITIVE_CANARY"
        self.module.run.side_effect = RuntimeError(canary)
        code, out = self.invoke(
            "--run",
            env={"GITHUB_READ_TOKEN": canary, "DISCORD_BOT_TOKEN": canary},
            discord_request=self.request,
        )
        self.assertEqual(code, 1)
        self.assertNotIn(canary, out)
        self.assertNotIn("Traceback", out)
        self.worker.close.assert_called_once()

    def test_readonly_transport_and_wrong_channel_block_before_request(self):
        transport = app.PinnedDiscord("fixture", None, False, self.request)
        transport.verify_identity()
        before = len(self.calls)
        with self.assertRaises(app.Blocked):
            transport("POST", "/channels/" + app.CHANNEL + "/messages", {"content": "fixture"})
        with self.assertRaises(app.Blocked):
            transport("GET", "/channels/unapproved")
        self.assertEqual(len(self.calls), before)

    def test_changed_source_file_rejected_before_import(self):
        root = Path(self.tmp.name)
        file = root / "fixture.py"
        file.write_text("original", encoding="utf-8")
        manifest = {"fixture.py": hashlib.sha256(file.read_bytes()).hexdigest()}
        revision = hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        (root / "MANIFEST.sha256.json").write_text(json.dumps(manifest), encoding="utf-8")
        file.write_text("modified", encoding="utf-8")
        with patch.object(app, "REVISION", revision):
            with self.assertRaisesRegex(app.Blocked, "source_file_mismatch"):
                app.load_modules(root)

    def test_weekly_guard_is_installed_before_the_single_shared_run(self):
        self.config.update(enabled=True, targets_verified=True, bot_user_id="424242")
        order = []
        self.weekly_setup.side_effect = lambda *args: order.append("guard")
        self.module.run.side_effect = lambda *args, **kwargs: order.append("run")
        code, out = self.invoke(
            "--run",
            env={"GITHUB_READ_TOKEN": "fixture", "DISCORD_BOT_TOKEN": "fixture"},
            discord_request=self.request,
        )
        self.assertEqual(code, 0)
        self.assertEqual(order, ["guard", "run"])
        self.module.build_worker.assert_called_once()
        self.module.run.assert_called_once()
        self.worker.close.assert_called_once()

    def test_guard_failure_closes_worker_without_starting_or_posting(self):
        self.config.update(enabled=True, targets_verified=True, bot_user_id="424242")
        self.weekly_setup.side_effect = ValueError("weekly_invalid")
        code, out = self.invoke(
            "--run",
            env={"GITHUB_READ_TOKEN": "fixture", "DISCORD_BOT_TOKEN": "fixture"},
            discord_request=self.request,
        )
        self.assertEqual(code, 1)
        self.module.run.assert_not_called()
        self.worker.close.assert_called_once()
        self.assertTrue(all(method == "GET" for method, _ in self.calls))

    def test_verify_and_offline_modes_do_not_arm_weekly(self):
        code, out = self.invoke(env=NoSecrets())
        self.assertEqual(code, 0)
        code, out = self.invoke(
            "--verify-connection",
            env={"GITHUB_READ_TOKEN": "fixture", "DISCORD_BOT_TOKEN": "fixture"},
            discord_request=self.request,
        )
        self.assertEqual(code, 0)
        self.weekly_setup.assert_not_called()

    def test_true_config_without_boundary_holds_mentions_and_runs_normal_worker(self):
        self.config.update(
            enabled=True, targets_verified=True, bot_user_id="424242", mentions={"enabled": True}
        )
        order = []
        self.weekly_setup.side_effect = lambda *args: order.append("weekly")

        def mentions(*args, **kwargs):
            order.append("mentions")
            return self.worker

        self.worker.prepare_baselines = Mock(
            side_effect=lambda now: order.append("baseline") or {"posts": 0}
        )
        self.module.run.side_effect = lambda *args, **kwargs: order.append("run")
        code, out = self.invoke(
            "--run",
            env={"GITHUB_READ_TOKEN": "fixture", "DISCORD_BOT_TOKEN": "fixture"},
            discord_request=self.request,
            mention_setup=mentions,
        )
        self.assertEqual(code, 0)
        self.assertEqual(order, ["weekly", "mentions", "run"])
        self.worker.prepare_baselines.assert_not_called()
        self.assertIn("activation_boundary_unverified", out)
        self.assertTrue(all(method == "GET" for method, _ in self.calls))


if __name__ == "__main__":
    unittest.main()

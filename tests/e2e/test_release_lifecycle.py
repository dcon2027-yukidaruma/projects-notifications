"""Public pull command through full app releases, real disk/SQLite and OS fakes.

Only remote GitHub, attestation verifier and systemd are simulated. Application
verification and each post-deployment poll actually run the production launcher.
"""

import contextlib
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from ci.build_release import build
from deploy import agent, release
from tests.support import ROOT, World, Clock, save


@unittest.skipIf(os.name == "nt", "POSIX locks and symlink lifecycle run on hosted Linux")
class ReleaseLifecycle(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.world = World(self.temp / "home")
        self.world.run([], driver="integration")
        self.host = release.Host(self.world.home)
        self.dep = release.Deployment(self.host)
        self.dep.base.mkdir(parents=True, mode=0o700)
        seedzip = self.temp / "seed.zip"
        info = build(ROOT, seedzip, "0" * 40)
        seed, _ = release.extract(seedzip, self.dep.base / "git-releases", info["sha256"])
        release.point(self.dep.base / "current", seed / "runtime")
        release.point(self.dep.base / "source-current", seed)
        self.archives = {}
        second_source = self.temp / "code-b"
        shutil.copytree(seed, second_source)
        entry = second_source / "runtime/entrypoint.py"
        entry.write_bytes(entry.read_bytes() + b"\nBUILD_SERIAL = 'release-b'\n")
        runtime = release.read(second_source / "runtime/MANIFEST.sha256.json")
        runtime["entrypoint.py"] = release.digest(entry.read_bytes())
        save(second_source / "runtime/MANIFEST.sha256.json", runtime)
        for char in "ab":
            archive = self.temp / (char + ".zip")
            build(ROOT if char == "a" else second_source, archive, char * 40)
            self.archives[char * 40] = archive.read_bytes()
        self.commit = "a" * 40
        self.repo = "example-org/projects-notifications"
        self.commands = []
        self.journal = ""
        self.fail_verify = False
        self.fail_attestation = False
        self.fail_poll = False
        self.real_execute = subprocess.run

    def fetch(self, url):
        if url.endswith("/commits/main"):
            result = {"sha": self.commit}
        elif "/actions/" in url:
            result = {
                "workflow_runs": [
                    {
                        "head_sha": self.commit,
                        "head_branch": "main",
                        "event": "push",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            }
        elif "/releases/tags/" in url:
            result = {
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": name,
                        "browser_download_url": "https://github.com/"
                        + self.repo
                        + "/releases/download/deploy-"
                        + self.commit
                        + "/"
                        + name,
                    }
                    for name in ("projects-notifications.zip", "provenance.jsonl")
                ],
            }
        elif url.endswith(".zip"):
            return self.archives[self.commit]
        elif url.endswith(".jsonl"):
            return b"fake-attestation-boundary"
        else:
            raise AssertionError("unexpected release URL")
        return json.dumps(result).encode()

    def execute(self, args, **kwargs):
        self.commands.append(args)
        text = ""
        code = 0
        if args[0] == "gh":
            assert args[args.index("--source-digest") + 1] == self.commit
            assert args[args.index("--source-ref") + 1] == "refs/heads/main"
            assert "--deny-self-hosted-runners" in args
            code = int(self.fail_attestation)
        elif args[0] == "systemd-run":
            self.world.root = Path(args[args.index("--release-root") + 1])
            config = Path(args[args.index("--config") + 1])
            code = self.world.launch(verify=True, config_path=config)
            text = self.world.output
            if self.fail_verify:
                text = "unrelated zero-exit output"
        elif args[0] == "systemctl":
            if "start" in args:
                Clock.value += timedelta(seconds=300)
                self.world.root = (self.dep.base / "source-current").resolve()
                code = self.world.run([], initialize=False, arrange=False)
                self.journal = self.world.output
                if self.fail_poll:
                    # An explicit held result must cause rollback, never wait 7 minutes.
                    lines = [json.loads(x) for x in self.journal.splitlines() if x.startswith("{")]
                    for event in lines:
                        if event.get("status") == "tick":
                            event["urgent_alerts"] = {"status": "held"}
                    self.journal = "\n".join(json.dumps(x) for x in lines)
                    self.fail_poll = False
        elif args[0] == "journalctl":
            text = self.journal
        elif args[0] == "openssl":
            return self.real_execute(args, **kwargs)
        else:
            raise AssertionError("unexpected OS command " + args[0])
        return SimpleNamespace(returncode=code, stdout=text.encode(), stderr=b"")

    def pull(self):
        output = io.StringIO()
        # Host.command retains its real checks, private logs, locks and timeouts.
        with (
            patch.object(release.subprocess, "run", side_effect=self.execute),
            contextlib.redirect_stdout(output),
        ):
            code = agent.main(
                ["--repository", self.repo], host=self.host, fetch=self.fetch, execute=self.execute
            )
        self.output = output.getvalue()
        return code

    def test_two_consecutive_main_releases_then_rollback_keep_receipts_and_bindings(self):
        private = (self.world.private / "bindings.json").read_bytes()
        exclusions = (self.world.private / "mention-exclusions.json").read_bytes()
        self.assertEqual(self.pull(), 0, self.output)
        self.assertEqual(release.read(self.dep.base / "deployed.json")["commit"], self.commit)
        self.assertEqual(self.pull(), 0, self.output)
        self.assertIn("already_current", self.output)
        self.commit = "b" * 40
        self.assertEqual(self.pull(), 0, self.output)
        checkpoint = release.read(self.dep.base / "deployed.json")
        self.assertEqual(self.world.app.BUILD_SERIAL, "release-b")
        db = self.world.state / "projects.sqlite3"
        with contextlib.closing(sqlite3.connect(db)) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS preservation_probe(receipt TEXT)")
            connection.execute("INSERT INTO preservation_probe VALUES('unknown-must-survive')")
            connection.commit()
        with patch.object(release.subprocess, "run", side_effect=self.execute):
            self.dep.rollback(Path(checkpoint["operation"]))
        self.assertEqual((self.dep.base / "source-current").resolve().name, "a" * 40)
        self.assertFalse(hasattr(self.world.app, "BUILD_SERIAL"))
        with contextlib.closing(sqlite3.connect(db)) as connection:
            self.assertEqual(
                connection.execute("SELECT receipt FROM preservation_probe").fetchall(),
                [("unknown-must-survive",)],
            )
        self.assertEqual((self.world.private / "bindings.json").read_bytes(), private)
        self.assertEqual((self.world.private / "mention-exclusions.json").read_bytes(), exclusions)
        self.assertEqual(self.pull(), 2, self.output)
        self.assertIn("deployment_paused_after_rollback", self.output)
        self.assertEqual(len(self.world.posts), 1)
        self.assertEqual(self.world.posts[0][0], "/channels/" + self.world.reminder + "/messages")

    def test_unverified_attestation_never_stops_service(self):
        self.fail_attestation = True
        self.assertEqual(self.pull(), 2, self.output)
        self.assertIn("github_build_attestation_unverified", self.output)
        self.assertFalse(any("stop" in command for command in self.commands))

    def test_zero_exit_without_nonposting_receipt_never_stops_service(self):
        self.fail_verify = True
        self.assertEqual(self.pull(), 2, self.output)
        self.assertIn("nonposting_connection_check_unverified", self.output)
        self.assertFalse(any("stop" in command for command in self.commands))

    def test_failed_poll_rolls_back_without_repeating_failed_release(self):
        before = self.dep.snapshot()
        self.fail_poll = True
        self.assertEqual(self.pull(), 2, self.output)
        self.assertEqual(self.dep.snapshot(), before)
        stops = sum("stop" in c for c in self.commands)
        self.assertEqual(self.pull(), 2, self.output)
        self.assertIn("failed_release_requires_operator_review", self.output)
        self.assertEqual(sum("stop" in c for c in self.commands), stops)

    def test_manual_config_or_source_edit_is_preserved_and_blocks_next_pull(self):
        self.assertEqual(self.pull(), 0, self.output)
        config = release.read(self.world.private / "config.json")
        config["operator_note"] = "retain"
        save(self.world.private / "config.json", config)
        self.commit = "b" * 40
        self.assertEqual(self.pull(), 2, self.output)
        self.assertIn("unmanaged_live_change", self.output)
        self.assertEqual(
            release.read(self.world.private / "config.json")["operator_note"], "retain"
        )

"""Real child-process nonposting operator commands with an offline gh boundary."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from tests.support import ROOT, World


@unittest.skipIf(os.name == "nt", "Executable API boundary fixture runs on Linux")
class OperatorClis(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.world = World(self.home / "fixture")
        self.world.run([], driver="integration")
        self.graphfile = self.home / "response.json"
        bindir = self.home / "bin"
        bindir.mkdir()
        stub = bindir / "gh"
        stub.write_text(
            '#!/usr/bin/env python3\nimport os,sys,json\nfrom pathlib import Path\np=json.load(sys.stdin)\ns=json.loads(Path(os.environ["FAKE_GRAPHQL_RESPONSE"]).read_text())\nif "repository(owner:" in p["query"] and not s.get("errors"):\n s={"data":{"repository":{"nameWithOwner":p["variables"]["owner"]+"/"+p["variables"]["repo"],"issues":{"totalCount":0,"nodes":[],"pageInfo":{"hasNextPage":False}}}}}\nprint(json.dumps(s))\n',
            encoding="utf-8",
        )
        stub.chmod(0o700)
        self.env = dict(
            os.environ,
            PATH=str(bindir) + os.pathsep + os.environ["PATH"],
            FAKE_GRAPHQL_RESPONSE=str(self.graphfile),
            PYTHONPATH=os.pathsep.join(
                str(ROOT / p) for p in ("", "runtime", "task/projects-change-bot", "task-2")
            ),
        )
        self.db = self.home / "projects.sqlite3"

    def graph(self):
        text = json.dumps(self.world.graph(""))
        for placeholder, actual in sorted(
            self.world.bindings.items(), key=lambda x: len(x[1]), reverse=True
        ):
            text = text.replace(actual, placeholder)
        self.graphfile.write_text(text, encoding="utf-8")

    def command(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-B", *map(str, args)],
            env=self.env,
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return result.stdout

    def project(self, *args, expected=0):
        return self.command(
            ROOT / "task/projects-change-bot/project_bot.py",
            "--db",
            self.db,
            *args,
            expected=expected,
        )

    def test_poll_preview_export_and_weekly_export_preserve_readonly_receipts(self):
        self.graph()
        self.assertEqual(json.loads(self.project("poll"))["new_events"], 0)
        self.world.add(2, False)
        self.graph()
        self.assertEqual(json.loads(self.project("poll"))["new_events"], 1)
        before = self.db.read_bytes()
        preview = self.project("preview")
        self.assertIn("embeds", preview)
        exported = self.project("export", "--after-seq", "0", "--through-seq", "1")
        self.assertEqual(len(exported.splitlines()), 1)
        history = json.loads(self.project("weekly-export"))
        self.assertEqual(history["schema_version"], 1)
        self.assertEqual(self.db.read_bytes(), before)

    def test_partial_gh_response_records_gap_without_new_events(self):
        self.graph()
        self.project("poll")
        self.graphfile.write_text(
            json.dumps({"errors": [{"message": "fake read failure"}]}), encoding="utf-8"
        )
        self.project("poll", expected=1)
        self.assertEqual(self.project("export"), "")

    def test_weekly_preview_and_readonly_preflight_complete_and_incomplete_history(self):
        fixture = ROOT / "task-2/fixtures/history.json"
        preview = self.command(
            "-m", "weekly_progress", fixture, "--slot", "2026-11-04T12:00:00+09:00"
        )
        self.assertIn("https://github.com/orgs/example-org/projects/3", preview)
        config = ROOT / "task-2/deploy/weekly.disabled.json"
        result = json.loads(
            self.command(
                "-m",
                "weekly_progress.integration",
                "--config",
                config,
                "--history-export",
                fixture,
                "--now",
                "2026-11-04T12:00:00+09:00",
            )
        )
        self.assertFalse(result["armed"])
        self.assertEqual(result["posts"], 0)
        invalid = self.home / "incomplete.json"
        data = json.loads(fixture.read_text(encoding="utf-8"))
        data["complete_through"] = "2026-11-03T00:00:00+09:00"
        invalid.write_text(json.dumps(data), encoding="utf-8")
        report = json.loads(
            self.command(
                "-m",
                "weekly_progress.integration",
                "--config",
                config,
                "--history-export",
                invalid,
                "--now",
                "2026-11-04T12:00:00+09:00",
                expected=2,
            )
        )
        self.assertEqual(report["status"], "history_held")

    def test_weekly_preflight_reads_existing_journal_without_arming(self):
        self.graph()
        self.project("poll")
        result = json.loads(
            self.command(
                "-m",
                "weekly_progress.integration",
                "--config",
                ROOT / "task-2/deploy/weekly.disabled.json",
                "--db",
                self.db,
                "--projects-source",
                ROOT / "task/projects-change-bot",
                expected=2,
            )
        )
        self.assertFalse(result["live_ready"])
        self.assertEqual(result["posts"], 0)

    def test_offline_runtime_check_and_mock_worker_never_use_auth(self):
        result = json.loads(
            self.command(
                ROOT / "runtime/entrypoint.py",
                "--config",
                ROOT / "runtime/config.example.json",
                "--source-root",
                ROOT,
                "--check",
            )
        )
        self.assertEqual(result["live_connections"], 0)
        self.assertEqual(result["posts"], 0)
        result = json.loads(self.command(ROOT / "task/projects-change-bot/worker.py"))
        self.assertEqual(result["changes_sent"], 0)

import contextlib
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from ci.build_release import build
from deploy import agent
from deploy import release as r


class Host:
    def __init__(self, home):
        self.home = home
        self.links = {}
        self.calls = []
        self.fail = False

    @contextlib.contextmanager
    def deployment_lock(self, base):
        self.calls.append("outer-lock")
        yield

    @contextlib.contextmanager
    def lock(self, state):
        self.calls.append("state-lock")
        yield

    def command(self, args, record=None):
        self.calls.append(tuple(args))
        return ""

    def service(self, action):
        self.calls.append(action)

    def pointer(self, path):
        return self.links[path]

    def swap(self, path, target):
        self.links[path] = target

    def verify_connection(self, root, config, private, operation):
        self.calls.append("verify-no-post")
        if r.read(config)["source_revision"] != r.verify(root)["source_revision"]:
            raise AssertionError("wrong config")

    def poll(self, *args):
        if self.fail:
            raise r.Blocked("fake poll failure")


def tiny(root, commit):
    root.mkdir(parents=True)
    (root / "runtime").mkdir()
    (root / "app.py").write_text("VERSION = '" + commit[0] + "'\n")
    (root / "runtime/entrypoint.py").write_text("VERSION = '" + commit[0] + "'\n")
    source = {"app.py": r.digest((root / "app.py").read_bytes())}
    runtime = {"entrypoint.py": r.digest((root / "runtime/entrypoint.py").read_bytes())}
    (root / "MANIFEST.sha256.json").write_bytes(r.json_bytes(source))
    (root / "runtime/MANIFEST.sha256.json").write_bytes(r.json_bytes(runtime))


class Releases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.host = Host(self.root)
        self.dep = r.Deployment(self.host)
        self.dep.base = self.root / "r"
        self.dep.private = self.root / "p"
        self.dep.state = self.root / "s"
        self.dep.dropin = self.root / "d.conf"
        self.dep.base.mkdir()
        self.dep.private.mkdir()
        self.dep.state.mkdir()
        old = self.dep.base / "old"
        tiny(old, "0" * 40)
        self.host.links = {
            self.dep.base / "current": old / "runtime",
            self.dep.base / "source-current": old,
        }
        self.config = {
            "source_revision": r.digest(
                json.dumps(
                    r.read(old / "MANIFEST.sha256.json"), sort_keys=True, separators=(",", ":")
                ).encode()
            ),
            "weekly": {"enabled": True},
            "mentions": {"enabled": True},
            "channel_id": "kept-private-channel",
        }
        (self.dep.private / "config.json").write_bytes(r.json_bytes(self.config))
        (self.dep.private / "bindings.json").write_bytes(b"private-values-kept")
        self.db = self.dep.state / "projects.sqlite3"
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE receipts(value)")
            db.execute("INSERT INTO receipts VALUES('original')")
            db.commit()

    def candidate(self, char):
        source = self.root / ("source-" + char)
        tiny(source, char * 40)
        archive = self.root / (char + ".zip")
        info = build(source, archive, char * 40)
        extracted, manifest = r.extract(archive, self.dep.base / "git-releases", info["sha256"])
        return extracted, manifest, archive, info

    def test_two_consecutive_sha_releases_then_rollback_preserve_private_data(self):
        first, ma, _, _ = self.candidate("a")
        second, mb, _, _ = self.candidate("b")
        ra, opa = self.dep.deploy(first)
        rb, opb = self.dep.deploy(second)
        self.assertEqual(ra["commit"], "a" * 40)
        self.assertEqual(rb["commit"], "b" * 40)
        self.assertEqual(self.host.pointer(self.dep.base / "current"), second / "runtime")
        self.assertEqual(r.read(self.dep.private / "config.json")["weekly"], self.config["weekly"])
        self.assertEqual((self.dep.private / "bindings.json").read_bytes(), b"private-values-kept")
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("INSERT INTO receipts VALUES('new-unknown')")
            db.commit()
        self.dep.rollback(opb)
        self.assertEqual(self.host.pointer(self.dep.base / "current"), first / "runtime")
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(
                db.execute("SELECT value FROM receipts").fetchall(),
                [("original",), ("new-unknown",)],
            )
        self.assertTrue(r.read(self.dep.base / "deployed.json")["paused"])

    def test_reproducible_build_same_commit_and_commit_conflict(self):
        candidate, manifest, archive, info = self.candidate("a")
        other = self.root / "same.zip"
        again = build(self.root / "source-a", other, "a" * 40)
        self.assertEqual(archive.read_bytes(), other.read_bytes())
        self.assertEqual(info, again)
        self.assertEqual(
            r.extract(archive, self.dep.base / "git-releases", info["sha256"])[0], candidate
        )

    def test_failed_poll_restores_code_and_config(self):
        before = self.dep.snapshot()
        release, _, _, _ = self.candidate("a")
        self.host.fail = True
        with self.assertRaises(r.Blocked):
            self.dep.deploy(release)
        self.assertEqual(self.dep.snapshot(), before)

    def test_manual_edits_block_repeat_deployment(self):
        first, _, _, _ = self.candidate("a")
        self.dep.deploy(first)
        config = r.read(self.dep.private / "config.json")
        config["manual"] = True
        (self.dep.private / "config.json").write_bytes(r.json_bytes(config))
        second, _, _, _ = self.candidate("b")
        with self.assertRaises(r.Blocked):
            self.dep.deploy(second)

    def test_modified_release_archive_or_path_is_blocked(self):
        release, manifest, archive, info = self.candidate("a")
        with self.assertRaises(r.Blocked):
            r.extract(archive, self.dep.base / "git-releases", "0" * 64)
        (release / "app.py").write_bytes(b"tampered")
        with self.assertRaises(r.Blocked):
            r.verify(release)

    def test_old_config_cannot_overwrite_a_later_release(self):
        a, _, _, _ = self.candidate("a")
        _, opa = self.dep.deploy(a)
        b, _, _, _ = self.candidate("b")
        self.dep.deploy(b)
        with self.assertRaises(r.Blocked):
            self.dep.rollback(opa)

    def test_activation_profile_is_explicit_and_other_settings_remain(self):
        release, _, _, _ = self.candidate("a")
        profile = {
            "enabled": True,
            "mode": "new_task_event",
            "priority_field_id": "wrapper",
            "issue_field_id": "field",
            "urgent_option_id": "urgent",
        }
        self.dep.deploy(release, profile)
        self.assertEqual(r.read(self.dep.private / "config.json")["urgent_alerts"], profile)

    def fetcher(self, archive, commit):
        gate = AgentGate()
        gate.setUp()
        gate.commit = commit
        gate.run["head_sha"] = commit

        def fetch(url):
            if url.endswith(".zip"):
                return archive.read_bytes()
            if url.endswith(".jsonl"):
                return b"fake-public-attestation"
            return gate.fetch(url)

        return gate.repo, fetch

    def test_agent_attests_exact_main_source_and_deploys_then_does_not_repeat(self):
        candidate, manifest, archive, info = self.candidate("a")
        repo, fetch = self.fetcher(archive, "a" * 40)
        commands = []

        def execute(args, **kwargs):
            commands.append(args)
            return SimpleNamespace(returncode=0)

        with patch.object(agent, "Deployment", return_value=self.dep):
            self.assertEqual(agent.sync(repo, self.host, fetch, execute)["status"], "verified")
            self.assertEqual(
                agent.sync(repo, self.host, fetch, execute)["status"], "already_current"
            )
        self.assertEqual(len(commands), 1)
        self.assertIn("--deny-self-hosted-runners", commands[0])
        self.assertEqual(commands[0][commands[0].index("--source-digest") + 1], "a" * 40)

    def test_agent_unverified_build_never_reaches_service_or_extraction(self):
        _, _, archive, _ = self.candidate("a")
        repo, fetch = self.fetcher(archive, "a" * 40)
        with patch.object(agent, "Deployment", return_value=self.dep), self.assertRaises(r.Blocked):
            agent.sync(
                repo, self.host, fetch, lambda *args, **kwargs: SimpleNamespace(returncode=1)
            )
        self.assertNotIn("stop", self.host.calls)

    def test_failed_release_is_held_and_manual_rollback_pauses_cd(self):
        _, _, archive, _ = self.candidate("a")
        repo, fetch = self.fetcher(archive, "a" * 40)
        self.host.fail = True
        with patch.object(agent, "Deployment", return_value=self.dep):
            with self.assertRaises(r.Blocked):
                agent.sync(
                    repo, self.host, fetch, lambda *args, **kwargs: SimpleNamespace(returncode=0)
                )
            count = self.host.calls.count("stop")
            with self.assertRaises(r.Blocked):
                agent.sync(
                    repo, self.host, fetch, lambda *args, **kwargs: SimpleNamespace(returncode=0)
                )
            self.assertEqual(count, self.host.calls.count("stop"))
            r.atomic(self.dep.base / "deployed.json", r.json_bytes({"paused": True}))
            with self.assertRaises(r.Blocked):
                agent.sync(repo, self.host, fetch)


class HostBoundary(unittest.TestCase):
    def test_command_and_service_fail_closed_and_capture_log(self):
        with tempfile.TemporaryDirectory() as directory:
            host = r.Host(Path(directory))
            log = Path(directory) / "output.txt"
            with patch.object(
                r.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=b"ok", stderr=b""),
            ) as run:
                self.assertEqual(host.command(["fake"], log), "ok")
                self.assertEqual(log.read_bytes(), b"ok")
                host.service("is-active")
                self.assertEqual(
                    run.call_args.args[0], ["systemctl", "--user", "is-active", r.SERVICE]
                )
            with patch.object(
                r.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=1, stdout=b"", stderr=b"private details"),
            ):
                with self.assertRaises(r.Blocked):
                    host.command(["fake"])

    def test_poll_requires_running_revision_success_and_nonheld_urgent(self):
        host = r.Host()
        text = (
            "noise\n"
            + json.dumps({"status": "running", "source_revision": "wanted"})
            + "\n"
            + json.dumps({"status": "tick", "poll": "ok", "urgent_alerts": {"status": "ok"}})
        )
        with patch.object(host, "service"), patch.object(host, "command", return_value=text):
            host.poll("now", "wanted", 1)
        text = text.replace('"status": "ok"', '"status": "held"')
        with (
            patch.object(host, "service"),
            patch.object(host, "command", return_value=text),
            self.assertRaises(r.Blocked),
        ):
            host.poll("now", "wanted", 1)

    def test_verify_connection_only_uses_existing_envfile_and_readonly_entrypoint(self):
        host = r.Host()
        output = json.dumps(
            {"status": "connections_verified", "posts": 0, "urgent_alerts_armed": False}
        )
        with (
            patch.object(host, "command", return_value=output) as command,
            patch.object(r, "read", return_value={}),
        ):
            host.verify_connection(
                Path("release"), Path("config"), Path("private"), Path("operation")
            )
            args = command.call_args.args[0]
            self.assertIn("--verify-connection", args)
            self.assertNotIn("--run", args)
            self.assertIn("--property=EnvironmentFile=" + str(Path("private/runtime.env")), args)


class AgentGate(unittest.TestCase):
    def setUp(self):
        self.commit = "a" * 40
        self.urls = []
        self.repo = "example-org/projects-notifications"
        self.run = {
            "head_sha": self.commit,
            "head_branch": "main",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
        }

    def fetch(self, url):
        self.urls.append(url)
        if url.endswith("/commits/main"):
            return json.dumps({"sha": self.commit}).encode()
        if "/actions/" in url:
            return json.dumps({"workflow_runs": [self.run]}).encode()
        return json.dumps(
            {
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": n,
                        "browser_download_url": "https://github.com/"
                        + self.repo
                        + "/releases/download/deploy-"
                        + self.commit
                        + "/"
                        + n,
                    }
                    for n in ("projects-notifications.zip", "provenance.jsonl")
                ],
            }
        ).encode()

    def test_verified_push_main_only_and_no_repeat_network(self):
        commit, assets = agent.latest(self.repo, self.fetch)
        self.assertEqual(commit, self.commit)
        self.assertEqual(len(assets), 2)
        self.urls = []
        self.assertEqual(agent.latest(self.repo, self.fetch, self.commit), (self.commit, {}))
        self.assertEqual(len(self.urls), 1)

    def test_pr_wrong_sha_incomplete_or_failed_ci_not_deployable(self):
        for key, value in (
            ("event", "pull_request"),
            ("head_sha", "b" * 40),
            ("head_branch", "feature"),
            ("status", "in_progress"),
            ("conclusion", "failure"),
        ):
            with self.subTest(key=key):
                old = dict(self.run)
                self.run[key] = value
                with self.assertRaises(r.Blocked):
                    agent.latest(self.repo, self.fetch)
                self.run = old

    def test_invalid_repo_and_commit_rejected(self):
        with self.assertRaises(r.Blocked):
            agent.latest("https://attacker/other", self.fetch)
        self.commit = "not-a-sha"
        with self.assertRaises(r.Blocked):
            agent.latest(self.repo, self.fetch)

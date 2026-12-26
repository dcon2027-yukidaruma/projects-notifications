"""Existing operator deploy/rollback CLI against full immutable app artifacts.

The account lookup, subprocess and service bus are external boundaries. The
rollout, extraction, manifests, SQLite backups, locks and receipts run unchanged.
The nested validation command is simulated, never borrowed into coverage.
"""

import contextlib
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile
from deploy import urgent_deploy as operator
from tests.support import ROOT, World, Clock, save


@unittest.skipIf(os.name == "nt", "POSIX existing operator workflow runs on Linux")
class ManualRollout(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.world = World(self.temp / "home")
        self.world.run([], driver="integration")
        self.base = self.world.home / ".local/share/dcon-projects-runtime"
        self.base.mkdir(mode=0o700, parents=True)
        self.host = operator.Host.__new__(operator.Host)
        self.host.home = self.world.home
        self.host.uid, self.host.gid = os.getuid(), os.getgid()
        self.host.prefix = []
        self.host.account = SimpleNamespace(pw_name="fixture-owner")
        self.host.own(self.world.private)
        self.host.own(self.world.state)
        (self.world.state / "run.lock").touch(mode=0o600)
        (self.world.private / "runtime.env").write_bytes(b"fake-service-env-only\n")
        (self.world.private / "runtime.env").chmod(0o600)
        self.source_manifest = json.loads((ROOT / "MANIFEST.sha256.json").read_text())
        self.runtime_manifest = json.loads((ROOT / "runtime/MANIFEST.sha256.json").read_text())
        self.source_rev = operator.sha(operator.canonical(self.source_manifest))
        self.runtime_rev = operator.sha(operator.canonical(self.runtime_manifest))
        self.seed = self.base / "source-releases" / self.source_rev
        self.seed.mkdir(mode=0o700, parents=True)
        # Full app snapshot; runtime is also present for the private production launcher.
        for prefix, manifest in (("", self.source_manifest), ("runtime/", self.runtime_manifest)):
            for name in manifest:
                target = self.seed / (prefix + name)
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                target.write_bytes((ROOT / (prefix + name)).read_bytes())
                target.chmod(0o600)
        shutil.copyfile(ROOT / "MANIFEST.sha256.json", self.seed / "MANIFEST.sha256.json")
        shutil.copyfile(
            ROOT / "runtime/MANIFEST.sha256.json", self.seed / "runtime/MANIFEST.sha256.json"
        )
        live_runtime = self.base / "releases" / self.runtime_rev
        live_runtime.parent.mkdir(parents=True, mode=0o700)
        shutil.copytree(self.seed / "runtime", live_runtime)
        (self.base / "source-current").symlink_to(self.seed, target_is_directory=True)
        (self.base / "current").symlink_to(live_runtime, target_is_directory=True)
        config = json.loads((self.world.private / "config.json").read_text())
        config["urgent_alerts"] = {"enabled": False}
        save(self.world.private / "config.json", config)
        self.config_before = (self.world.private / "config.json").read_bytes()
        # Runtime B differs in an actual, harmless deployed diagnostic constant.
        candidate_runtime = self.temp / "candidate-runtime"
        shutil.copytree(live_runtime, candidate_runtime)
        entry = candidate_runtime / "entrypoint.py"
        entry.write_bytes(entry.read_bytes() + b"\nBUILD_SERIAL = 'maintenance-b'\n")
        self.next_manifest = dict(
            self.runtime_manifest, **{"entrypoint.py": operator.sha(entry.read_bytes())}
        )
        self.next_runtime = operator.sha(operator.canonical(self.next_manifest))
        save(candidate_runtime / "MANIFEST.sha256.json", self.next_manifest)
        self.plan = {
            "base_source": self.source_rev,
            "base_runtime": self.runtime_rev,
            "source_revision": self.source_rev,
            "runtime_revision": self.next_runtime,
            "urgent_enabled": False,
        }
        self.archive = self.temp / "operator.zip"
        with zipfile.ZipFile(self.archive, "w") as bundle:
            bundle.writestr("plan.json", json.dumps(self.plan))
            for prefix, root in (
                ("source-releases/" + self.source_rev + "/", self.seed),
                ("releases/" + self.next_runtime + "/", candidate_runtime),
            ):
                for path in root.rglob("*"):
                    if path.is_file():
                        bundle.write(path, prefix + path.relative_to(root).as_posix())
        self.sha = operator.sha(self.archive.read_bytes())
        self.commands = []
        self.journal = ""
        self.fail_poll = False
        self.real_execute = subprocess.run

    def execute(self, args, **kwargs):
        self.commands.append(args)
        if args[0] == "runuser":
            args = args[args.index("--") + 1 :]
        while args[0] == "env":
            args = args[1:]
            while args and "=" in args[0]:
                args = args[1:]
        text = ""
        if args[0] == "systemctl":
            if "ExecStart" in args:
                text = (
                    str(self.base / "current/entrypoint.py")
                    + " --config "
                    + str(self.world.private / "config.json")
                    + " --run"
                )
            elif "EnvironmentFiles" in args:
                text = str(self.world.private / "runtime.env")
            elif "start" in args:
                Clock.value += timedelta(seconds=300)
                self.world.root = self.execution_view((self.base / "current").resolve())
                code = self.world.run([], initialize=False, arrange=False)
                assert code == 0, self.world.output
                self.journal = self.world.output
        elif args[0] == "systemd-run":
            config = Path(args[args.index("--config") + 1])
            entry = next(Path(a) for a in args if str(a).endswith("/entrypoint.py"))
            self.world.root = self.execution_view(entry.parent)
            code = self.world.launch(verify=True, config_path=config)
            assert code == 0, self.world.output
            text = self.world.output
        elif args[0] == "journalctl":
            text = self.journal
            if self.fail_poll:
                self.fail_poll = False
                raise operator.Held("simulated_poll_failure")
        elif args[0] == "openssl":
            return self.real_execute(args, **kwargs)
        elif args[0] == "/usr/bin/python3":
            # A fake OS validation runner, not unit execution inside E2E coverage.
            text = "independent validation job succeeded"
        else:
            raise AssertionError("unexpected operator command")
        return SimpleNamespace(returncode=0, stdout=text.encode(), stderr=b"")

    def execution_view(self, runtime):
        # The legacy layout has separate runtime/source roots. Compose the exact
        # two immutable inputs for the public launcher's VM-private binding step.
        view = self.temp / ("execution-" + runtime.name)
        if not view.exists():
            shutil.copytree(self.seed, view)
            shutil.copytree(runtime, view / "runtime", dirs_exist_ok=True)
        return view

    def invoke(self, action, *extra, automatic_owner=False):
        import pwd

        output = io.StringIO()
        args = [action] if automatic_owner else [action, "--user", "fixture-owner"]
        if action != "rollback":
            args += ["--archive", str(self.archive), "--sha256", self.sha]
        real_host = operator.Host
        real_exists = Path.exists
        account = SimpleNamespace(
            pw_name="fixture-owner",
            pw_dir=str(self.world.home),
            pw_uid=os.getuid(),
            pw_gid=os.getgid(),
        )

        def factory(user):
            real_host.__init__(self.host, user)
            return self.host

        def exists(path):
            return (
                True
                if str(path) == "/run/user/" + str(account.pw_uid) + "/bus"
                else real_exists(path)
            )

        with (
            patch.object(operator, "Host", side_effect=factory),
            patch.object(operator.os, "geteuid", return_value=0),
            patch.object(pwd, "getpwnam", return_value=account),
            patch.object(pwd, "getpwall", return_value=[account]),
            patch.object(Path, "exists", exists),
            patch.object(operator.subprocess, "run", side_effect=self.execute),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            code = operator.main(args + list(extra))
        self.output = output.getvalue()
        return code

    def test_operator_resolves_the_single_existing_service_owner_without_auth_creation(self):
        self.assertEqual(self.invoke("stage", automatic_owner=True), 0, self.output)
        self.assertFalse(any("stop" in c for c in self.commands))

    def test_operator_stage_deploy_rollback_preserves_private_config_and_db(self):
        self.assertEqual(self.invoke("stage"), 0, self.output)
        self.assertFalse(any("stop" in c for c in self.commands))
        self.assertEqual(self.invoke("deploy"), 0, self.output)
        receipt = json.loads(self.output.splitlines()[-1])
        operation = Path(receipt["operation"])
        self.assertEqual((self.base / "current").resolve().name, self.next_runtime)
        self.assertEqual(operator.read_json(operation / "receipt.json")["status"], "verified")
        self.assertTrue((operation / "sqlite-backups/projects.sqlite3").is_file())
        self.assertEqual(self.invoke("rollback", "--operation", str(operation)), 0, self.output)
        self.assertEqual((self.base / "current").resolve().name, self.runtime_rev)
        self.assertEqual((self.world.private / "config.json").read_bytes(), self.config_before)
        self.assertLessEqual(len(self.world.posts), 1)
        self.assertTrue(
            all(
                path == "/channels/" + self.world.reminder + "/messages"
                for path, p in self.world.posts
            )
        )

    def test_operator_failed_poll_restores_config_and_code(self):
        self.fail_poll = True
        self.assertEqual(self.invoke("deploy"), 2, self.output)
        self.assertIn("simulated_poll_failure", self.output)
        self.assertEqual((self.base / "current").resolve().name, self.runtime_rev)
        self.assertEqual((self.world.private / "config.json").read_bytes(), self.config_before)

    def test_operator_corrupt_archive_is_held_before_service_stop(self):
        self.sha = "0" * 64
        self.assertEqual(self.invoke("deploy"), 2, self.output)
        self.assertIn("archive_hash_mismatch", self.output)
        self.assertFalse(any("stop" in c for c in self.commands))

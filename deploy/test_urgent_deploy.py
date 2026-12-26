import contextlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import urgent_deploy as d


@contextlib.contextmanager
def database(path):
    connection = sqlite3.connect(path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def release(parent, files):
    manifest = {n: d.sha(data) for n, data in files.items()}
    revision = d.sha(d.canonical(manifest))
    root = parent / revision
    root.mkdir(parents=True)
    for name, data in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (root / "MANIFEST.sha256.json").write_text(json.dumps(manifest))
    return root, revision


class FakeHost:
    def __init__(self, home):
        self.home = home
        self.calls = []
        self.failure = None
        self.after_poll = None
        self.links = {}

    def pointer(self, path):
        return self.links[Path(path)]

    def swap(self, path, target):
        self.links[Path(path)] = Path(target)

    def ctl(self, *args):
        self.calls.append(args)

    def verify_service(self, *args):
        pass

    def check_private(self, *args):
        pass

    def own(self, *args):
        pass

    @contextlib.contextmanager
    def lock(self, path):
        self.calls.append(("lock",))
        yield

    def verify_connection(self, *args):
        self.calls.append(("verify",))
        if self.failure == "verify":
            raise d.Held("fake_verify_failure")

    def wait_poll(self, *args, **kwargs):
        if self.after_poll:
            self.after_poll()
        if self.failure == "poll":
            raise d.Held("fake_poll_failure")

    def command(self, args, **kwargs):
        return "fake tests passed"


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.root = Path(self.tmp.name).resolve()
        self.host = FakeHost(self.root)
        self.roll = d.Rollout(self.host)
        self.roll.base = self.root / "r"
        self.roll.private = self.root / "p"
        self.roll.state = self.root / "s"
        self.roll.private.mkdir(parents=True)
        self.roll.state.mkdir(parents=True)
        (self.roll.private / "runtime.env").write_bytes(b"untouched-placeholder")
        self.old_source, bs = release(
            self.roll.base / "source-releases", {"source.py": b"old source"}
        )
        self.old_runtime, br = release(
            self.roll.base / "releases", {"entrypoint.py": b"old runtime"}
        )
        self.host.links = {
            self.roll.base / "current": self.old_runtime,
            self.roll.base / "source-current": self.old_source,
        }
        self.stage = self.root / "stage"
        self.source, ns = release(self.stage / "source-releases", {"source.py": b"new source"})
        self.runtime, nr = release(self.stage / "releases", {"entrypoint.py": b"new runtime"})
        self.plan = {
            "base_source": bs,
            "base_runtime": br,
            "source_revision": ns,
            "runtime_revision": nr,
            "urgent_enabled": False,
            "creation_producer_available": False,
        }
        (self.stage / "plan.json").write_text(json.dumps(self.plan))
        self.config = {
            "source_revision": bs,
            "bot_user_id": "fake",
            "weekly": {"enabled": True},
            "mentions": {"enabled": True},
            "sheet_sync": {"enabled": True},
            "deadline_reminders": {"enabled": True},
        }
        (self.roll.private / "config.json").write_text(json.dumps(self.config))
        self.operation = self.roll.base / "operations" / "fixture"
        self.operation.mkdir(parents=True)
        self.db = self.roll.state / "projects.sqlite3"
        with database(self.db) as c:
            c.execute("create table receipts(id integer)")
            c.execute("insert into receipts values(1)")
        self.roll.tests = lambda *args: None

    def tearDown(self):
        self.tmp.cleanup()

    def test_metadata_and_config_preserved(self):
        result = self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertEqual(result["status"], "verified")
        config = d.read_json(self.roll.private / "config.json")
        self.assertEqual(
            {k: v for k, v in config.items() if k not in ("source_revision", "urgent_alerts")},
            {k: v for k, v in self.config.items() if k != "source_revision"},
        )
        self.assertEqual(config["urgent_alerts"], {"enabled": False})
        self.assertEqual((self.roll.private / "runtime.env").read_bytes(), b"untouched-placeholder")

    def test_database_backup_and_no_reset(self):
        self.roll.deploy(self.stage, self.plan, self.operation, 1)
        with database(self.operation / "sqlite-backups/projects.sqlite3") as c:
            self.assertEqual(c.execute("select * from receipts").fetchall(), [(1,)])
        with database(self.db) as c:
            self.assertEqual(c.execute("select * from receipts").fetchall(), [(1,)])

    def test_verify_failure_never_stops_or_switches(self):
        self.host.failure = "verify"
        with self.assertRaises(d.Held):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertEqual(self.host.pointer(self.roll.base / "current"), self.old_runtime)
        self.assertNotIn(("stop", d.SERVICE), self.host.calls)

    def test_poll_failure_restores_code_config_not_newer_receipts(self):
        self.host.failure = "poll"

        def delivery():
            with database(self.db) as c:
                c.execute("insert into receipts values(2)")

        self.host.after_poll = delivery
        with self.assertRaises(d.Held):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertEqual(self.host.pointer(self.roll.base / "current"), self.old_runtime)
        self.assertEqual(d.read_json(self.roll.private / "config.json"), self.config)
        with database(self.db) as c:
            self.assertEqual(c.execute("select * from receipts").fetchall(), [(1,), (2,)])

    def test_explicit_rollback_preserves_receipts(self):
        self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.roll.rollback(self.operation)
        self.assertEqual(self.host.pointer(self.roll.base / "current"), self.old_runtime)
        self.assertEqual(d.read_json(self.operation / "receipt.json")["status"], "rolled_back")

    def test_rollback_rejects_later_config_edits(self):
        self.roll.deploy(self.stage, self.plan, self.operation, 1)
        path = self.roll.private / "config.json"
        value = d.read_json(path)
        value["later_edit"] = True
        path.write_text(json.dumps(value))
        with self.assertRaises(d.Held):
            self.roll.rollback(self.operation)
        self.assertTrue(d.read_json(path)["later_edit"])

    def test_interrupted_partial_switch_receipt_can_rollback(self):
        self.roll.deploy(self.stage, self.plan, self.operation, 1)
        receipt = d.read_json(self.operation / "receipt.json")
        receipt["status"] = "backed_up"
        self.roll.save(self.operation, receipt)
        self.host.swap(self.roll.base / "current", self.old_runtime)
        self.roll.rollback(self.operation)
        self.assertEqual(self.host.pointer(self.roll.base / "source-current"), self.old_source)
        self.assertEqual(d.read_json(self.roll.private / "config.json"), self.config)

    def test_interrupted_prepared_receipt_restarts_unchanged_base(self):
        self.roll.deploy(self.stage, self.plan, self.operation, 1)
        receipt = d.read_json(self.operation / "receipt.json")
        receipt["status"] = "prepared"
        self.roll.restore(self.operation, receipt)
        self.roll.save(self.operation, receipt)
        (self.operation / "config.before.json").unlink()
        self.roll.rollback(self.operation)
        self.assertEqual(self.host.pointer(self.roll.base / "current"), self.old_runtime)
        self.assertEqual(d.read_json(self.operation / "receipt.json")["status"], "rolled_back")

    def test_base_mismatch_fails_before_stop(self):
        self.plan["base_runtime"] = "0" * 64
        with self.assertRaises(d.Held):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertNotIn(("stop", d.SERVICE), self.host.calls)

    def test_partial_switch_failure_restores_both_pointers(self):
        original = self.host.swap
        count = 0

        def swap(path, target):
            nonlocal count
            count += 1
            if count == 2:
                raise d.Held("fake_second_pointer_failure")
            original(path, target)

        with patch.object(self.host, "swap", side_effect=swap), self.assertRaises(d.Held):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertEqual(self.host.pointer(self.roll.base / "current"), self.old_runtime)
        self.assertEqual(self.host.pointer(self.roll.base / "source-current"), self.old_source)
        self.assertEqual(d.read_json(self.roll.private / "config.json"), self.config)

    def test_repeated_deploy_rejected_before_second_stop(self):
        self.roll.deploy(self.stage, self.plan, self.operation, 1)
        count = self.host.calls.count(("stop", d.SERVICE))
        with self.assertRaises(d.Held):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertEqual(self.host.calls.count(("stop", d.SERVICE)), count)

    def test_lock_contention_never_switches_and_restarts_original(self):
        @contextlib.contextmanager
        def busy(path):
            raise d.Held("fake_lock_busy")
            yield

        self.host.lock = busy
        with self.assertRaises(d.Held):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertEqual(self.host.pointer(self.roll.base / "current"), self.old_runtime)
        self.assertEqual(self.host.calls[-1], ("start", d.SERVICE))

    def test_manifest_tamper_fails_before_stop(self):
        (self.old_runtime / "entrypoint.py").write_bytes(b"changed")
        with self.assertRaises(d.Held):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertNotIn(("stop", d.SERVICE), self.host.calls)

    def test_existing_active_urgent_rejected(self):
        with self.assertRaises(d.Held):
            d.merge_config({"urgent_alerts": {"enabled": True}}, "x")

    def test_explicit_event_profile_preserves_other_config(self):
        profile = {
            "enabled": True,
            "mode": "new_task_event",
            "priority_field_id": "wrapper",
            "urgent_option_id": "urgent",
            "issue_field_id": "field",
        }
        merged = d.merge_config(self.config, "new", profile)
        self.assertEqual(merged["urgent_alerts"], profile)
        self.assertEqual(merged["sheet_sync"], self.config["sheet_sync"])

    def test_event_profile_missing_mode_or_native_definition_rejected(self):
        for profile in (
            {"enabled": True},
            {
                "enabled": True,
                "mode": "new_task_event",
                "priority_field_id": "wrapper",
                "urgent_option_id": "urgent",
            },
        ):
            with self.assertRaises(d.Held):
                d.merge_config(self.config, "new", profile)

    def test_candidate_tamper_fails(self):
        (self.runtime / "entrypoint.py").write_bytes(b"bad")
        with self.assertRaises(d.Held):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertNotIn(("stop", d.SERVICE), self.host.calls)

    def test_service_only_target_and_lock_before_replace(self):
        original = self.host.swap

        def replace(*args):
            self.assertIn(("stop", d.SERVICE), self.host.calls)
            self.assertIn(("lock",), self.host.calls)
            return original(*args)

        with patch.object(self.host, "swap", side_effect=replace):
            self.roll.deploy(self.stage, self.plan, self.operation, 1)
        self.assertTrue(
            all(
                c[-1] == d.SERVICE
                for c in self.host.calls
                if c[0] in ("start", "stop", "is-active")
            )
        )

    def archive(self, names=None):
        path = self.root / "package.zip"
        with zipfile.ZipFile(path, "w") as z:
            for f in self.stage.rglob("*"):
                if f.is_file():
                    z.write(f, f.relative_to(self.stage).as_posix())
            for name in names or []:
                z.writestr(name, "bad")
        return path

    def test_extract_verified_pair(self):
        path = self.archive()
        self.assertEqual(
            d.extract(path, self.root / "unpacked", d.sha(path.read_bytes())), self.plan
        )

    def test_extract_wrong_hash(self):
        path = self.archive()
        with self.assertRaises(d.Held):
            d.extract(path, self.root / "unpacked", "0" * 64)
        self.assertFalse((self.root / "unpacked").exists())

    def test_extract_traversal_rejected(self):
        path = self.archive(["../outside"])
        with self.assertRaises(d.Held):
            d.extract(path, self.root / "unpacked", d.sha(path.read_bytes()))
        self.assertFalse((self.root / "outside").exists())

    def test_manifest_traversal_rejected(self):
        malicious = {"../escape": d.sha(b"bad")}
        revision = d.sha(d.canonical(malicious))
        root = self.root / "malicious"
        root.mkdir()
        (root / "MANIFEST.sha256.json").write_text(json.dumps(malicious))
        with self.assertRaises(d.Held):
            d.verify_release(root, revision)

    @unittest.skipIf(
        os.name == "nt", "POSIX symlink operation; Windows fixture uses injected pointer backend"
    )
    def test_native_atomic_pointer_replacement(self):
        pointer = self.root / "native-pointer"
        pointer.symlink_to(self.old_runtime, target_is_directory=True)
        d.replace_link(pointer, self.runtime)
        self.assertEqual(pointer.resolve(), self.runtime)


if __name__ == "__main__":
    unittest.main()

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.dont_write_bytecode = True
import entrypoint  # noqa: E402 - imports follow explicit pinned-source path setup

WEEKLY = (
    Path(
        os.environ.get(
            "DCON_TEST_SOURCE_ROOT",
            Path(__file__).resolve().parent / "source-releases" / entrypoint.REVISION,
        )
    )
    / "task-2"
)
sys.path.insert(0, str(WEEKLY))
from weekly_progress.startup import GuardedRenderer  # noqa: E402 - imports follow explicit pinned-source path setup
import entrypoint  # noqa: E402 - imports follow explicit pinned-source path setup


class RealWeeklyHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name)
        config = self.source / "task-2/deploy/weekly.disabled.json"
        config.parent.mkdir(parents=True)
        self.values = json.loads(
            (WEEKLY / "deploy/weekly.disabled.json").read_text(encoding="utf-8")
        )
        config.write_text(json.dumps(self.values), encoding="utf-8")
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.worker = SimpleNamespace(
            weekly_render=lambda *args: "fixture", weekly_ledger=SimpleNamespace(db=self.db)
        )

    def test_default_disabled_source_attaches_real_guard_without_activation(self):
        entrypoint.configure_weekly(self.worker, {}, self.source)
        self.assertIsInstance(self.worker.weekly_render, GuardedRenderer)
        self.assertIsNone(self.worker.weekly_render.first_slot)
        with self.assertRaisesRegex(ValueError, "weekly_disabled"):
            self.worker.weekly_render({}, None)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name='weekly_activation'"
            ).fetchone()[0],
            0,
        )

    def test_explicit_activation_uses_existing_ledger_and_survives_restart(self):
        values = self.values | {"enabled": True}
        entrypoint.configure_weekly(self.worker, {"weekly": values}, self.source)
        first = self.worker.weekly_render.first_slot
        self.assertEqual(
            self.db.execute("SELECT first_slot FROM weekly_activation").fetchone()[0],
            first.isoformat(),
        )
        restarted = SimpleNamespace(
            weekly_render=lambda *args: "fixture", weekly_ledger=SimpleNamespace(db=self.db)
        )
        entrypoint.configure_weekly(restarted, {"weekly": values}, self.source)
        self.assertEqual(restarted.weekly_render.first_slot, first)

    def test_unexpected_destination_is_rejected_before_guard_attachment(self):
        renderer = self.worker.weekly_render
        with self.assertRaises(ValueError):
            entrypoint.configure_weekly(
                self.worker, {"weekly": self.values | {"channel_id": "unexpected"}}, self.source
            )
        self.assertIs(self.worker.weekly_render, renderer)

    def test_optional_mention_wrapper_guards_its_existing_inner_worker(self):
        wrapper = SimpleNamespace(worker=self.worker)
        entrypoint.configure_weekly(wrapper, {}, self.source)
        self.assertIsInstance(self.worker.weekly_render, GuardedRenderer)
        self.assertFalse(hasattr(wrapper, "weekly_render"))


if __name__ == "__main__":
    unittest.main()

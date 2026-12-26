import json
import unittest
from datetime import timedelta
from pathlib import Path

from directory_provider import (
    capture_snapshot,
    verify_snapshot,
    VerifiedSnapshotProvider,
    verified_recipient_ids,
)
from mention_adapter import Hold, SHEET_ID
from mention_exclusions import ExclusionPolicy
from test_mention_adapter import ALICE, BOB, NOW


class DirectoryProviderTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.headers = ["name", "DiscordのID", "other", "GitHub"]
        self.github = [["GitHub"], [ALICE], [BOB], ["fixture-teacher"]]
        self.discord = [["DiscordのID"], ["700000000000000001"], ["700000000000000009"], []]

    def metadata(self):
        return {
            "spreadsheetId": SHEET_ID,
            "sheets": [
                {
                    "properties": {
                        "sheetId": 0,
                        "title": "Sheet1",
                        "gridProperties": {"rowCount": 1000, "columnCount": 26},
                    }
                }
            ],
        }

    def read(self, sheet, cell_range):
        self.calls.append((sheet, cell_range))
        values = {"A1:Z1": [self.headers], "B1:B1000": self.discord, "D1:D1000": self.github}[
            cell_range
        ]
        return {"range": sheet + "!" + cell_range, "values": values}

    def artifact(self):
        return capture_snapshot(self.metadata, self.read, clock=lambda: NOW)

    def test_capture_only_id_columns_bound_source_actual_read_timestamp_and_hash(self):
        artifact = self.artifact()
        value = json.loads(artifact.payload)
        self.assertEqual(
            self.calls, [("Sheet1", "A1:Z1"), ("Sheet1", "D1:D1000"), ("Sheet1", "B1:B1000")]
        )
        self.assertEqual(set(value), {"source_id", "sheet", "loaded_at", "rows"})
        self.assertEqual(value["loaded_at"], NOW.isoformat())
        self.assertEqual(
            verify_snapshot(artifact.payload, artifact.sha256, NOW).resolve([ALICE], NOW),
            {ALICE: "700000000000000001"},
        )

    def test_reopening_does_not_refresh_time_and_stale_snapshot_held(self):
        artifact = self.artifact()
        provider = VerifiedSnapshotProvider(
            Path("/fixture/snapshot.json"),
            lambda path: json.loads(artifact.payload),
            artifact.sha256,
            clock=lambda: NOW + timedelta(minutes=11),
        )
        with self.assertRaises(Hold):
            provider()
        self.assertEqual(json.loads(artifact.payload)["loaded_at"], NOW.isoformat())

    def test_tampered_content_and_wrong_digest_hold(self):
        artifact = self.artifact()
        with self.assertRaises(Hold):
            verify_snapshot(artifact.payload + b" ", artifact.sha256, NOW)
        with self.assertRaises(Hold):
            verify_snapshot(artifact.payload, "0" * 64, NOW)

    def test_valid_nonposting_provider_uses_private_reader(self):
        artifact = self.artifact()
        paths = []

        def private(path):
            paths.append(path)
            return json.loads(artifact.payload)

        p = Path("/fixture/mention-directory.json")
        provider = VerifiedSnapshotProvider(p, private, artifact.sha256, clock=lambda: NOW)
        self.assertEqual(provider().resolve([ALICE], NOW), {ALICE: "700000000000000001"})
        self.assertEqual(paths, [p])

    def test_blank_teacher_does_not_block_other_guard_ids_but_event_still_holds(self):
        artifact = self.artifact()
        d = verify_snapshot(artifact.payload, artifact.sha256, NOW)
        # Current owner-side approved_recipients expression blocks on the unrelated blank.
        with self.assertRaises(Hold):
            d.resolve(ExclusionPolicy([BOB]).logins(tuple(d.entries)), NOW)
        self.assertEqual(
            verified_recipient_ids(d, ExclusionPolicy([BOB]), NOW),
            frozenset(["700000000000000001"]),
        )
        with self.assertRaises(Hold):
            d.resolve(["fixture-teacher"], NOW)

    def test_both_persistent_exclusions_survive_fresh_snapshot(self):
        self.github.insert(3, ["fixture-second-excluded"])
        self.discord.insert(3, ["700000000000000011"])
        artifact = self.artifact()
        d = verify_snapshot(artifact.payload, artifact.sha256, NOW)
        policy = ExclusionPolicy(
            [BOB, "fixture-second-excluded"], ["700000000000000009", "700000000000000011"]
        )
        self.assertEqual(verified_recipient_ids(d, policy, NOW), frozenset(["700000000000000001"]))

    def test_duplicates_preserved_and_not_approved(self):
        self.github.append([ALICE.upper()])
        self.discord.append(["700000000000000012"])
        artifact = self.artifact()
        d = verify_snapshot(artifact.payload, artifact.sha256, NOW)
        self.assertIn(ALICE, d.ambiguous)
        self.assertEqual(verified_recipient_ids(d, ExclusionPolicy([BOB]), NOW), frozenset())

    def test_wrong_sheet_or_range_no_artifact(self):
        metadata = self.metadata()
        metadata["spreadsheetId"] = "other"
        with self.assertRaises(Hold):
            capture_snapshot(lambda: metadata, self.read, clock=lambda: NOW)
        with self.assertRaises(Hold):
            capture_snapshot(
                self.metadata,
                lambda *args: {"range": "Other!A1:Z1", "values": [self.headers]},
                clock=lambda: NOW,
            )

    def test_source_read_failure_or_headers_changed_no_artifact(self):
        def failure(*args):
            raise Hold("source read failed")

        with self.assertRaises(Hold):
            capture_snapshot(self.metadata, failure, clock=lambda: NOW)
        self.github[0] = ["Other"]
        with self.assertRaises(Hold):
            self.artifact()

    def test_clock_regression_or_long_read_no_freshness_fabrication(self):
        for end in (NOW - timedelta(seconds=1), NOW + timedelta(minutes=11)):
            values = iter([NOW, end])
            with self.subTest(end=end), self.assertRaises(Hold):
                capture_snapshot(self.metadata, self.read, clock=lambda: next(values))


if __name__ == "__main__":
    unittest.main()

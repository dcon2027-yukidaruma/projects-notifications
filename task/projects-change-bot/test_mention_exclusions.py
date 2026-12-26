"""Offline regression tests; all transport and identities are fixtures."""

import copy
import unittest
import json
from pathlib import Path
from unittest.mock import patch
from mention_adapter import Directory, Hold, MentionDelivery, MentionJournal
from mention_exclusions import ExclusionPolicy
import test_mention_adapter as fixtures
from test_mention_adapter import ALICE, BOB, NOW


class ExclusionTests(unittest.TestCase):
    setUp = fixtures.MentionTests.setUp
    tearDown = fixtures.MentionTests.tearDown

    def delivery(self, policy, loader=None):
        return MentionDelivery(
            self.j,
            self.gateway,
            loader or self.loader,
            self.github,
            self.member,
            exclusion_loader=lambda: policy,
        )

    def test_excluded_github_after_fresh_directory_sync_keeps_other_recipient(self):
        event = self.j.stage("mixed", [ALICE, BOB])
        rows = copy.deepcopy(self.rows)

        def loader():
            return Directory(rows, loaded_at=NOW)

        self.assertEqual(self.delivery(ExclusionPolicy([BOB]), loader).deliver(event, NOW), "sent")
        payload = self.http.posts[0]
        self.assertEqual(payload["allowed_mentions"]["users"], ["700000000000000001"])
        self.assertNotIn("<@700000000000000009>", payload["content"])

    def test_excluded_discord_survives_github_rename_and_resync(self):
        rows = copy.deepcopy(self.rows)
        rows[2][0] = "fixture-renamed"
        event = self.j.stage("renamed", [ALICE, "fixture-renamed"])

        def loader():
            return Directory(copy.deepcopy(rows), loaded_at=NOW)

        self.assertEqual(
            self.delivery(ExclusionPolicy(discord_user_ids=["700000000000000009"]), loader).deliver(
                event, NOW
            ),
            "sent",
        )
        self.assertEqual(self.http.posts[0]["allowed_mentions"]["users"], ["700000000000000001"])

    def test_excluded_only_suppressed_persistently_without_post(self):
        event = self.j.stage("excluded", [BOB])
        delivery = self.delivery(ExclusionPolicy([BOB]))
        self.assertEqual(delivery.deliver(event, NOW), "suppressed")
        self.j.close()
        self.j = MentionJournal(self.path)
        self.assertEqual(self.delivery(ExclusionPolicy([BOB])).deliver(event, NOW), "suppressed")
        self.assertEqual(self.http.posts, [])

    def test_policy_missing_holds_without_post(self):
        event = self.j.stage("missing", [ALICE])

        def missing():
            raise FileNotFoundError()

        delivery = MentionDelivery(
            self.j, self.gateway, self.loader, self.github, self.member, exclusion_loader=missing
        )
        with self.assertRaises(Hold):
            delivery.deliver(event, NOW)
        self.assertEqual(self.http.posts, [])

    def test_policy_change_during_verification_holds(self):
        event = self.j.stage("changed", [ALICE, BOB])
        policies = iter([ExclusionPolicy(), ExclusionPolicy([BOB])])
        delivery = MentionDelivery(
            self.j,
            self.gateway,
            self.loader,
            self.github,
            self.member,
            exclusion_loader=lambda: next(policies),
        )
        with self.assertRaises(Hold):
            delivery.deliver(event, NOW)
        self.assertEqual(self.http.posts, [])

    def test_excluded_github_cannot_reenter_with_changed_discord(self):
        rows = copy.deepcopy(self.rows)
        rows[2][1] = "700000000000000011"
        event = self.j.stage("changed-discord", [ALICE, BOB])
        self.delivery(
            ExclusionPolicy([BOB], ["700000000000000009"]), lambda: Directory(rows, loaded_at=NOW)
        ).deliver(event, NOW)
        self.assertEqual(self.http.posts[0]["allowed_mentions"]["users"], ["700000000000000001"])

    def test_saved_policy_is_loaded_on_each_delivery_after_restart(self):
        home = Path(self.tmp.name)
        config = home / ".config/dcon-projects/mention-exclusions.json"
        config.parent.mkdir(parents=True)
        config.write_text(
            json.dumps(
                {"version": 1, "github_logins": [BOB], "discord_user_ids": ["700000000000000009"]}
            )
        )
        event = self.j.stage("persisted", [ALICE, BOB])
        self.j.close()
        self.j = MentionJournal(self.path)
        with patch.object(Path, "home", return_value=home):
            delivery = MentionDelivery(self.j, self.gateway, self.loader, self.github, self.member)
            self.assertEqual(delivery.deliver(event, NOW), "sent")
        self.assertEqual(self.http.posts[0]["allowed_mentions"]["users"], ["700000000000000001"])


if __name__ == "__main__":
    unittest.main()

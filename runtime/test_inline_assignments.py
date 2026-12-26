import copy
from datetime import timedelta
import hashlib
from types import SimpleNamespace
import unittest

import entrypoint as app
import inline_assignments as inline
import sheet_sync
import test_mentions_hook as hooks
from mention_adapter import Directory, collect_sources
from mention_exclusions import ExclusionPolicy

NOW, ALICE, BOB = hooks.NOW, hooks.ALICE, hooks.BOB
ONE = "700000000000000001"
TWO = "700000000000000009"
THREE = "700000000000000011"


class BaseGateway:
    def __init__(self):
        self.channel_id = app.PROJECTS_CHANNEL
        self.posts = []
        self.failure = None
        self.verify_hook = lambda: True
        self.transport = SimpleNamespace(send=self.send)

    def verify_target(self, *args):
        return self.verify_hook()

    def send(self, payload, nonce):
        self.posts.append(copy.deepcopy(payload))
        if self.failure:
            raise self.failure
        return "700000000000000036"

    def send_payload(self, payload, key):
        if not self.verify_target():
            raise ValueError("destination")
        return self.send(
            dict(
                payload,
                allowed_mentions={"parse": [], "users": [], "roles": [], "replied_user": False},
            ),
            hashlib.sha256(key.encode()).hexdigest()[:25],
        )


class InlineUnitTests(unittest.TestCase):
    def setUp(self):
        self.base = BaseGateway()
        f = hooks.MentionHookTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.rows = copy.deepcopy(f.rows)
        self.policy = ExclusionPolicy()
        self.loaded = NOW
        self.members = []
        self.boundary = True
        self.member_ok = True

        def member(guild, ident):
            self.members.append(ident)
            return {"user": {"id": ident if self.member_ok else THREE}}

        self.member = member
        self.gateway = inline.InlineAssignmentsGateway(
            self.base,
            directory=lambda: Directory(self.rows, loaded_at=self.loaded),
            policy=lambda: self.policy,
            github_user=lambda login: {"login": login, "id": 123},
            guild_member=self.member,
            boundary=lambda event: self.boundary,
            clock=lambda: NOW,
        )
        self.event = {
            "event_id": "a" * 64,
            "before": {"assignees": [ALICE]},
            "after": {"assignees": [BOB]},
        }
        self.payload = {
            "content": "担当変更",
            "embeds": [{"title": "fixture"}],
            "allowed_mentions": {"parse": ["everyone"], "users": [THREE], "roles": [THREE]},
        }

    def send(self, event=None, payload=None):
        e = event or self.event
        p = copy.deepcopy(payload or self.payload)
        self.gateway.prepare_change(e, p)
        return self.gateway.send_payload(p, "change:" + e["event_id"][:25])

    def no_ping(self):
        self.assertEqual(self.base.posts[-1]["allowed_mentions"]["users"], [])

    def test_new_assignee_pings_in_content_embeds_unchanged(self):
        self.event["before"]["assignees"] = []
        self.send()
        p = self.base.posts[0]
        self.assertEqual(p["content"], "<@" + TWO + ">")
        self.assertNotIn("<@" + ONE + ">", p["content"])
        self.assertEqual(
            p["allowed_mentions"], {"parse": [], "users": [TWO], "roles": [], "replied_user": False}
        )
        self.assertEqual(p["embeds"], self.payload["embeds"])
        self.assertEqual(p["flags"], 0)

    def test_contentless_embed_can_gain_only_verified_mentions(self):
        self.event["before"]["assignees"] = []
        p = copy.deepcopy(self.payload)
        p.pop("content")
        self.send(payload=p)
        self.assertEqual(self.base.posts[-1]["content"], "<@" + TWO + ">")
        self.assertEqual(self.base.posts[-1]["embeds"], p["embeds"])

    def test_no_recipient_contentless_embed_stays_contentless(self):
        self.boundary = False
        p = copy.deepcopy(self.payload)
        p.pop("content")
        self.send(payload=p)
        self.assertNotIn("content", self.base.posts[-1])
        self.no_ping()

    def test_mixed_case_github_login_matches_lowercase_directory(self):
        self.event["after"]["assignees"] = [BOB.upper()]
        self.event["before"]["assignees"] = [ALICE.upper()]
        looked_up = []
        self.gateway.github_user = lambda login: (
            looked_up.append(login) or {"login": login.upper(), "id": 123}
        )
        self.send()
        self.assertEqual(self.base.posts[0]["allowed_mentions"]["users"], [ONE, TWO])
        self.assertEqual(set(looked_up), {ALICE.casefold(), BOB.casefold()})

    def test_no_preparation_or_changed_payload_cannot_authorize_caller_mentions(self):
        self.gateway.send_payload(self.payload, "change:any")
        self.no_ping()
        self.gateway.prepare_change(self.event, self.payload)
        changed = dict(self.payload, content="different")
        self.gateway.send_payload(changed, "change:" + "a" * 25)
        self.no_ping()

    def test_permit_single_use_and_bound_to_original_event_nonce(self):
        self.gateway.prepare_change(self.event, self.payload)
        self.gateway.send_payload(self.payload, "change:" + "b" * 25)
        self.no_ping()
        self.gateway.send_payload(self.payload, "change:" + "a" * 25)
        self.no_ping()

    def test_missing_activation_boundary_has_no_identity_reads(self):
        self.boundary = False
        self.send()
        self.no_ping()
        self.assertEqual(self.members, [])

    def test_unchanged_assignee_does_not_ping(self):
        for after in [[ALICE], [ALICE.upper()]]:
            self.send(dict(self.event, after={"assignees": after}))
            self.no_ping()
        self.assertEqual(self.members, [])

    def test_excluded_login_and_excluded_id_win_over_mapping(self):
        self.event["before"]["assignees"] = []
        for policy in [ExclusionPolicy([BOB]), ExclusionPolicy([], [TWO])]:
            self.policy = policy
            self.send()
            self.no_ping()
        self.assertEqual(self.members, [])

    def test_stale_blank_duplicate_or_missing_mapping_no_ping_normal_notice_continues(self):
        self.event["before"]["assignees"] = []
        original = copy.deepcopy(self.rows)
        for bad in [
            original + [original[2]],
            [original[0], original[1], [BOB, ""]],
            [original[0], original[1]],
        ]:
            self.rows = bad
            self.send()
            self.no_ping()
        self.rows = original
        self.loaded = NOW - timedelta(minutes=11)
        self.send()
        self.no_ping()
        self.assertEqual(len(self.base.posts), 4)

    def test_member_or_github_identity_not_verified_no_ping(self):
        self.member_ok = False
        self.send()
        self.no_ping()
        self.member_ok = True
        self.gateway.github_user = lambda login: {"login": "other", "id": 123}
        self.send()
        self.no_ping()
        self.gateway.github_user = lambda login: {"login": login, "id": True}
        self.send()
        self.no_ping()

    def test_mapping_change_during_verification_is_not_silently_retargeted(self):
        self.event["before"]["assignees"] = []
        self.gateway.prepare_change(self.event, self.payload)
        self.rows[2][1] = THREE
        self.gateway.send_payload(self.payload, "change:" + "a" * 25)
        self.no_ping()
        self.send()
        self.assertEqual(self.base.posts[-1]["allowed_mentions"]["users"], [THREE])

    def test_exclusion_change_during_destination_check_blocks_ping(self):
        self.event["before"]["assignees"] = []

        def verify():
            self.policy = ExclusionPolicy([BOB])
            return True

        self.base.verify_hook = verify
        self.send()
        self.no_ping()

    def test_unknown_post_does_not_fall_back_to_second_plain_post(self):
        self.base.failure = TimeoutError("fixture")
        with self.assertRaises(TimeoutError):
            self.send()
        self.assertEqual(len(self.base.posts), 1)

    def test_remapped_excluded_id_cannot_reenter_by_different_login(self):
        self.event["before"]["assignees"] = []
        self.policy = ExclusionPolicy([], [THREE])
        self.rows[2][1] = THREE
        self.send()
        self.no_ping()

    def test_changed_assignee_sets_include_removals_but_not_continuing_users(self):
        self.rows += [["fixture-third", THREE], ["fixture-fourth", "700000000000000012"]]
        cases = [
            ([], [ALICE, BOB], [ONE, TWO]),
            ([ALICE, BOB], [], [ONE, TWO]),
            ([ALICE, BOB], [BOB, "fixture-third"], [ONE, THREE]),
            (
                [ALICE, BOB],
                ["fixture-third", "fixture-fourth"],
                [ONE, TWO, THREE, "700000000000000012"],
            ),
            ([ALICE, BOB], [BOB, ALICE], []),
            ([ALICE.upper(), BOB], [ALICE, BOB.upper()], []),
        ]
        for before, after, expected in cases:
            with self.subTest(before=before, after=after):
                self.send(
                    dict(self.event, before={"assignees": before}, after={"assignees": after})
                )
                p = self.base.posts[-1]
                self.assertEqual(p["allowed_mentions"]["users"], sorted(expected))
                self.assertEqual(p["embeds"], self.payload["embeds"])
                self.assertEqual(self.base.channel_id, app.PROJECTS_CHANNEL)
                if expected:
                    self.assertEqual(
                        p["content"], " ".join("<@" + v + ">" for v in sorted(expected))
                    )

    def test_removed_mapping_is_validated_and_exclusions_still_win(self):
        self.policy = ExclusionPolicy([BOB], [])
        self.send(dict(self.event, before={"assignees": [ALICE, BOB]}, after={"assignees": []}))
        self.assertEqual(self.base.posts[-1]["allowed_mentions"]["users"], [ONE])

    def test_changed_unknown_login_fails_closed_for_entire_ping(self):
        self.send(
            dict(
                self.event,
                before={"assignees": ["fixture-unregistered"]},
                after={"assignees": [ALICE]},
            )
        )
        self.no_ping()

    def test_two_logins_sharing_discord_id_are_ambiguous_not_double_pinged(self):
        self.rows.append(["fixture-alias", ONE])
        self.send(
            dict(self.event, before={"assignees": [ALICE]}, after={"assignees": ["fixture-alias"]})
        )
        self.no_ping()

    def test_invalid_id_on_removed_user_fails_closed(self):
        self.rows[1][1] = "not-a-snowflake"
        self.send(dict(self.event, before={"assignees": [ALICE]}, after={"assignees": []}))
        self.no_ping()

    def test_removed_member_must_still_pass_live_membership_check(self):
        self.member_ok = False
        self.send(dict(self.event, before={"assignees": [ALICE]}, after={"assignees": []}))
        self.no_ping()


class InlineCompositionTests(unittest.TestCase):
    def setUp(self):
        self.f = hooks.MentionHookTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.now = NOW
        self.paths = []
        original = self.f.transport._request
        self.f.transport.projects_channel = app.PROJECTS_CHANNEL

        def request(method, path, payload=None):
            self.paths.append((method, path))
            if path == "/channels/" + app.PROJECTS_CHANNEL:
                return {
                    "id": app.PROJECTS_CHANNEL,
                    "guild_id": app.GUILD,
                    "type": 0,
                    "name": "fixture-progress",
                    "permission_overwrites": [],
                }
            if path.endswith("/roles"):
                roles = original(method, path, payload)
                return [
                    dict(role, permissions=str(int(role["permissions"]) | (1 << 14)))
                    for role in roles
                ]
            if method == "POST" and path == "/channels/" + app.PROJECTS_CHANNEL + "/messages":
                self.f.http.posts.append(copy.deepcopy(payload))
                if self.f.http.failure:
                    raise self.f.http.failure
                return {
                    "id": str(700000000000000036 + len(self.f.http.posts)),
                    "channel_id": app.PROJECTS_CHANNEL,
                }
            return original(method, path, payload)

        self.f.transport._request = request
        import worker
        import projects_route

        projects_route.configure(
            self.f.base,
            {"projects_channel_id": app.PROJECTS_CHANNEL},
            worker,
            "fixture",
            self.f.transport,
        )
        app.configure_weekly(self.f.base, {}, hooks.SOURCE)
        self.runtime = app.configure_mentions(
            self.f.base,
            {"mentions": {"enabled": True, "assignment_mode": "inline"}},
            hooks.SOURCE,
            "fixture",
            self.f.transport,
            self.f.state,
            directory_provider=lambda: Directory(self.f.rows, loaded_at=NOW),
            exclusion_provider=lambda: self.f.policy,
            github_request=self.f.github,
            clock=lambda: self.now,
        )
        self.f.active = self.runtime

    def activate(self):
        sheet_sync.prepare_activation_boundary(
            self.runtime.legacy, self.now, collect_sources=collect_sources
        )
        from unified_mentions import prepare_unified_boundary

        prepare_unified_boundary(self.runtime, self.now)

    def test_real_normal_assignment_post_pings_once_without_companion(self):
        self.activate()
        self.f.current["items"]["I1"]["assignees"] = [ALICE]
        self.now += timedelta(minutes=5)
        result = sheet_sync.ActivationGuard(self.runtime, clock=lambda: self.now).tick(self.now)
        self.assertEqual(result["changes_sent"], 1)
        self.assertEqual(len(self.f.http.posts), 1)
        p = self.f.http.posts[0]
        self.assertEqual(p["allowed_mentions"]["users"], [ONE])
        self.assertIn("<@" + ONE + ">", p["content"])
        self.assertTrue(p["embeds"])
        self.assertEqual(
            self.runtime.journal.db.execute(
                "SELECT count(*) FROM mention_outbox WHERE source_key LIKE 'project-assignment:%'"
            ).fetchone()[0],
            0,
        )

    def test_missing_boundary_cannot_be_bypassed_by_true_config_or_normal_fallback(self):
        self.runtime.prepare_baselines(NOW - timedelta(minutes=5))
        self.f.current["items"]["I1"]["assignees"] = [ALICE]
        result = sheet_sync.ActivationGuard(self.runtime, clock=lambda: self.now).tick(self.now)
        self.assertEqual(result["mentions"]["status"], "held")
        self.assertEqual(self.f.http.posts[0]["allowed_mentions"]["users"], [])

    def test_real_unassignment_same_progress_message_and_no_replay(self):
        self.f.current["items"]["I1"]["assignees"] = [ALICE]
        self.activate()
        self.f.current["items"]["I1"]["assignees"] = []
        self.now += timedelta(minutes=5)
        self.runtime.tick(self.now)
        p = self.f.http.posts[0]
        self.assertEqual(p["allowed_mentions"]["users"], [ONE])
        self.assertEqual(p["content"], "<@" + ONE + ">")
        self.assertTrue(p["embeds"])
        self.assertEqual(
            [path for method, path in self.paths if method == "POST"],
            ["/channels/" + app.PROJECTS_CHANNEL + "/messages"],
        )
        self.runtime.tick(self.now + timedelta(seconds=30))
        self.assertEqual(len(self.f.http.posts), 1)

    def test_pre_activation_pending_normal_event_never_gets_historical_ping(self):
        self.f.base.journal.observe(copy.deepcopy(self.f.current), NOW.isoformat())
        self.f.current["items"]["I1"]["assignees"] = [ALICE]
        self.f.base.journal.observe(copy.deepcopy(self.f.current), NOW.isoformat())
        self.activate()
        self.runtime.tick(NOW)
        self.assertEqual(self.f.http.posts[0]["allowed_mentions"]["users"], [])
        self.runtime.tick(NOW + timedelta(seconds=30))
        self.assertEqual(len(self.f.http.posts), 1)

    def test_unknown_inline_delivery_not_resent_or_replaced_by_companion(self):
        self.activate()
        self.f.current["items"]["I1"]["assignees"] = [ALICE]
        self.now += timedelta(minutes=5)
        self.f.http.failure = TimeoutError("fixture")
        result = self.runtime.tick(self.now)
        self.assertEqual(result["changes_unknown"], 1)
        self.assertEqual(len(self.f.http.posts), 1)
        self.f.http.failure = None
        self.runtime.tick(self.now + timedelta(seconds=30))
        self.assertEqual(len(self.f.http.posts), 1)
        self.assertEqual(
            self.f.base.journal.db.execute("SELECT status FROM deliveries").fetchone()[0], "unknown"
        )

    def test_legacy_assignment_pending_retained_without_starving_comment(self):
        self.activate()
        for i in range(60):
            self.runtime.journal.stage("project-assignment:legacy-" + str(i), [ALICE])
        comment = self.runtime.journal.stage("comment:verified-new", [ALICE])
        self.runtime.tick(NOW)
        self.assertEqual(
            self.runtime.journal.db.execute(
                "SELECT count(*) FROM mention_outbox WHERE state='pending'"
            ).fetchone()[0],
            61,
        )
        self.assertEqual(
            self.runtime.journal.db.execute(
                "SELECT state FROM mention_outbox WHERE event_id=?", (comment,)
            ).fetchone()[0],
            "pending",
        )
        self.assertEqual(len(self.f.http.posts), 0)

    def test_excluded_assignee_keeps_normal_notice_without_ping(self):
        self.activate()
        self.f.current["items"]["I1"]["assignees"] = [BOB]
        self.now += timedelta(minutes=5)
        self.runtime.tick(self.now)
        self.assertEqual(self.f.http.posts[0]["allowed_mentions"]["users"], [])
        self.assertEqual(len(self.f.http.posts), 1)


if __name__ == "__main__":
    unittest.main()

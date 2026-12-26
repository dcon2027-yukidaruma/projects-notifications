import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mention_adapter import (
    Directory,
    Hold,
    MentionDelivery,
    MentionJournal,
    SHEET_ID,
    SheetDirectoryReader,
    collect_sources,
    explicit_mentions,
)
from mention_exclusions import ExclusionPolicy
from test_project_bot import item
from test_worker import FakeHTTP
from worker import SharedDiscordGateway

NOW = datetime(2026, 11, 4, 3, tzinfo=timezone.utc)
URL = "https://github.com/example-org/example-repo/issues/1"
API_PATH = "/repos/example-org/example-repo/issues/1"
ALICE = "fixture-alice"
BOB = "fixture-bob"


def mention(login):
    return f'<a class="user-mention notranslate" data-hovercard-type="user" data-hovercard-url="/users/{login}/hovercard" href="https://github.com/{login}">@{login}</a>'


def document(
    users,
    key="issue:I1",
    revision="2026-11-04T03:00:00Z",
    created="2026-11-01T00:00:00Z",
    issue_url=URL,
):
    return {
        key: {
            "revision": revision,
            "created_at": created,
            "mentions": users,
            "url": issue_url,
            "issue_url": issue_url,
        }
    }


class MentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "mentions.db"
        self.j = MentionJournal(self.path)
        self.rows = json.loads(
            (Path(__file__).parent / "fixtures" / "mention_directory.json").read_text(
                encoding="utf-8"
            )
        )["rows"]
        self.http = FakeHTTP()
        self.gateway = SharedDiscordGateway("fake", self.http)
        self.loader = lambda: Directory(self.rows, loaded_at=NOW)
        self.github = lambda login: {"login": login.upper(), "id": 1234}
        self.member = lambda guild, discord: {"user": {"id": discord}}

    def tearDown(self):
        self.j.close()
        self.tmp.cleanup()

    def delivery(self, loader=None, github=None, member=None):
        return MentionDelivery(
            self.j,
            self.gateway,
            loader or self.loader,
            github or self.github,
            member or self.member,
            exclusion_loader=lambda: ExclusionPolicy(),
        )

    def test_mapping_unique_casefold_and_blank_mentor_held(self):
        directory = self.loader()
        self.assertEqual(directory.resolve([ALICE.upper()], NOW), {ALICE: "700000000000000001"})
        for login in ("fixture-mentor", "absent", "@everyone", "org/team"):
            with self.subTest(login=login), self.assertRaises(Hold):
                directory.resolve([login], NOW)

    def test_duplicate_github_even_same_id_and_duplicate_discord_held(self):
        variants = [
            self.rows + [[ALICE.upper(), "700000000000000001"]],
            self.rows + [["fixture-third", "700000000000000001"]],
            self.rows + [["", "700000000000000001"]],
        ]
        for rows in variants:
            with self.subTest(rows=rows), self.assertRaises(Hold):
                Directory(rows, loaded_at=NOW).resolve([ALICE], NOW)

    def test_invalid_or_numeric_discord_cells_held(self):
        for value in (
            700000000000000001,
            1.111111111111e17,
            "1.111e17",
            "123",
            "70000000000000000008",
            " 700000000000000001",
        ):
            rows = copy.deepcopy(self.rows)
            rows[1][1] = value
            with self.subTest(value=value), self.assertRaises(Hold):
                Directory(rows, loaded_at=NOW).resolve([ALICE], NOW)

    def test_stale_wrong_source_headers_held(self):
        with self.assertRaises(Hold):
            self.loader().resolve([ALICE], NOW + timedelta(minutes=11))
        with self.assertRaises(Hold):
            Directory(self.rows, loaded_at=NOW, source_id="other")
        with self.assertRaises(Hold):
            Directory([["GitHub", "GitHub"]], loaded_at=NOW)

    def test_rendered_mentions_only_skip_code_quotes_email_team_and_forgery(self):
        html = mention(ALICE) + mention(ALICE.upper())
        html += "<pre><code>" + mention(BOB) + "</code></pre>"
        html += "<blockquote>" + mention(BOB) + "</blockquote>"
        html += (
            'a@example.com @fixture-bob <a href="https://github.com/fixture-bob">@fixture-bob</a>'
        )
        html += mention(BOB).replace("user-mention", "team-mention")
        html += mention(BOB).replace("https://github.com/", "https://evil.invalid/")
        self.assertEqual(explicit_mentions(html), [ALICE])
        with self.assertRaises(Hold):
            explicit_mentions(None)

    def test_first_baseline_and_replay_do_not_notify(self):
        docs = document([ALICE])
        self.assertEqual(self.j.observe_documents(docs), [])
        self.assertEqual(self.j.observe_documents(docs), [])
        self.assertEqual(self.j.db.execute("SELECT COUNT(*) FROM mention_outbox").fetchone()[0], 0)

    def test_edited_body_adds_only_new_mention_removal_readd_distinct(self):
        self.j.observe_documents(document([ALICE]))
        ids = self.j.observe_documents(document([ALICE, BOB]))
        self.assertEqual(len(ids), 1)
        row = self.j.db.execute("SELECT logins FROM mention_outbox").fetchone()
        self.assertEqual(json.loads(row[0]), [BOB])
        self.assertEqual(self.j.observe_documents(document([ALICE, BOB])), [])
        self.j.observe_documents(document([ALICE]))
        second = self.j.observe_documents(document([ALICE, BOB]))
        self.assertNotEqual(ids, second)

    def test_new_comment_mention_existing_issue_and_old_joined_issue_baseline(self):
        self.j.observe_documents(document([]), "2026-11-04T02:00:00Z")
        docs = document([]) | document([ALICE], key="comment:C1")
        self.assertEqual(len(self.j.observe_documents(docs)), 1)
        docs |= document([BOB], key="issue:I2", issue_url=URL + "2")
        self.assertEqual(self.j.observe_documents(docs), [])

    def test_assignment_add_only_no_removed_mentions_and_replay(self):
        before, after = item(), item()
        before["assignees"] = [ALICE]
        after["assignees"] = [BOB]
        event = {"event_id": "fixture-event", "before": before, "after": after}
        identity = self.j.stage_assignment(event)
        self.assertEqual(self.j.stage_assignment(event), identity)
        self.assertEqual(
            json.loads(self.j.db.execute("SELECT logins FROM mention_outbox").fetchone()[0]), [BOB]
        )
        self.assertIsNone(
            self.j.stage_assignment({"event_id": "remove", "before": after, "after": None})
        )

    def test_verified_allowlist_only_and_restart_no_resend(self):
        identity = self.j.stage("fixture-source", [ALICE, BOB, ALICE], URL)
        self.assertEqual(self.delivery().deliver(identity, NOW), "sent")
        payload = self.http.posts[0]
        self.assertEqual(
            payload["allowed_mentions"],
            {
                "parse": [],
                "users": ["700000000000000001", "700000000000000009"],
                "roles": [],
                "replied_user": False,
            },
        )
        self.assertIn("<@700000000000000001>", payload["content"])
        self.assertIn(URL, payload["content"])
        self.j.close()
        self.j = MentionJournal(self.path)
        self.assertEqual(self.delivery().deliver(identity, NOW), "already_sent")
        self.assertEqual(len(self.http.posts), 1)

    def test_any_unresolved_recipient_holds_whole_event(self):
        identity = self.j.stage("fixture-source", [ALICE, "fixture-mentor"])
        with self.assertRaises(Hold):
            self.delivery().deliver(identity, NOW)
        self.assertEqual(self.http.posts, [])
        self.assertEqual(
            self.j.db.execute("SELECT state FROM mention_outbox").fetchone()[0], "pending"
        )

    def test_github_discord_identity_and_target_mismatch_hold(self):
        identity = self.j.stage("fixture-source", [ALICE])
        for delivery in (
            self.delivery(github=lambda login: {"login": BOB, "id": 1}),
            self.delivery(member=lambda guild, discord: {"user": {"id": "WRONG"}}),
        ):
            with self.assertRaises(Hold):
                delivery.deliver(identity, NOW)
        self.http.channel["id"] = "WRONG"
        with self.assertRaises(Hold):
            self.delivery().deliver(identity, NOW)
        self.assertEqual(self.http.posts, [])

    def test_mapping_change_between_checks_holds(self):
        identity = self.j.stage("fixture-source", [ALICE])
        other = copy.deepcopy(self.rows)
        other[1][1] = "700000000000000011"
        directories = iter([self.loader(), Directory(other, loaded_at=NOW)])
        with self.assertRaises(Hold):
            self.delivery(loader=lambda: next(directories)).deliver(identity, NOW)
        self.assertEqual(self.http.posts, [])

    def test_timeout_unknown_never_retried(self):
        identity = self.j.stage("fixture-source", [ALICE])
        self.http.failure = TimeoutError("accepted but reply lost")
        with self.assertRaises(TimeoutError):
            self.delivery().deliver(identity, NOW)
        self.http.failure = None
        self.j.close()
        self.j = MentionJournal(self.path)
        self.assertEqual(self.delivery().deliver(identity, NOW), "needs_reconciliation")
        self.assertEqual(len(self.http.posts), 1)

    def test_conflicting_replay_held(self):
        self.j.stage("same", [ALICE])
        with self.assertRaises(Hold):
            self.j.stage("same", [BOB])


class SourceTests(unittest.TestCase):
    def issue(self):
        return {
            "node_id": "I1",
            "html_url": URL,
            "created_at": "2026-11-01T00:00:00Z",
            "updated_at": "2026-11-04T03:00:00Z",
            "body_html": mention(ALICE),
            "comments": 1,
        }

    def comment(self, identity="C1"):
        return {
            "node_id": identity,
            "html_url": URL + "#issuecomment-1",
            "issue_url": "https://api.github.com" + API_PATH,
            "created_at": "2026-11-04T02:00:00Z",
            "updated_at": "2026-11-04T03:00:00Z",
            "body_html": mention(BOB),
        }

    def test_complete_stable_issue_and_comment_sources(self):
        calls = []

        def get(path):
            calls.append(path)
            return self.issue() if path == API_PATH else [self.comment()]

        docs = collect_sources([URL], get)
        self.assertEqual(docs["issue:I1"]["mentions"], [ALICE])
        self.assertEqual(docs["comment:C1"]["mentions"], [BOB])
        self.assertEqual(len(calls), 4)

    def test_partial_count_wrong_identity_missing_html_and_pr_hold(self):
        for mode in ("count", "identity", "html", "pr"):
            issue = self.issue()
            if mode == "count":
                issue["comments"] = 2
            if mode == "identity":
                issue["html_url"] = URL + "2"
            if mode == "html":
                issue.pop("body_html")
            if mode == "pr":
                issue["pull_request"] = {}
            with self.subTest(mode=mode), self.assertRaises(Hold):
                collect_sources([URL], lambda path: issue if path == API_PATH else [self.comment()])

    def test_comment_pagination_duplicate_and_source_scope(self):
        issue = self.issue()
        issue["comments"] = 101

        def get(path):
            if path == API_PATH:
                return issue
            if path.endswith("page=1"):
                return [self.comment("C" + str(i)) for i in range(100)]
            return [self.comment("C100")]

        self.assertEqual(len(collect_sources([URL], get)), 102)
        with self.assertRaises(Hold):
            collect_sources(["https://github.com/other/repo/issues/1"], get)
        with self.assertRaises(Hold):
            collect_sources(
                [URL], lambda path: issue if path == API_PATH else [self.comment()] * 100
            )

    def test_sheet_loader_reads_only_verified_columns(self):
        paths = []

        def request(path):
            paths.append(path)
            if "/values/Sheet1!" in path:
                return {"values": [["name", "DiscordのID", "other", "GitHub"]]}
            if "values:batchGet" not in path:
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
            return {
                "spreadsheetId": SHEET_ID,
                "valueRanges": [
                    {"values": [["DiscordのID"], ["700000000000000001"]]},
                    {"values": [["GitHub"], [ALICE]]},
                ],
            }

        directory = SheetDirectoryReader("placeholder", request, lambda: NOW)()
        self.assertEqual(directory.resolve([ALICE], NOW), {ALICE: "700000000000000001"})
        self.assertIn("B1%3AB1000", paths[2])
        self.assertIn("D1%3AD1000", paths[2])


if __name__ == "__main__":
    unittest.main()

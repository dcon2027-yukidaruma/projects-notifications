"""Synthetic complete and partial forward/reverse GraphQL contracts."""

import copy
import unittest
from unittest.mock import patch
import project_bot as bot
import scope_reconcile as scope
from test_project_bot import page


class Graph:
    def __init__(self, fault=None):
        self.fault = fault
        self.calls = []
        self.identity = {"id": bot.PROJECT_ID, "url": bot.PROJECT_URL}
        self.raw = {}
        for n in range(1, 4):
            value = copy.deepcopy(page()["data"]["organization"]["projectV2"]["items"]["nodes"][0])
            value.update(
                id="ITEM_" + str(n),
                project=self.identity,
                createdAt="2030-01-01T00:00:01Z",
                fullDatabaseId=str(100000 + n),
            )
            value["content"].update(
                id="ISSUE_" + str(n),
                url="https://github.com/example-org/example-repo/issues/" + str(100 + n),
                createdAt="2030-01-01T00:00:00Z",
            )
            value["isArchived"] = n == 3
            self.raw[value["id"]] = value

    def __call__(self, variables):
        result = page()
        result["data"]["organization"]["projectV2"]["items"]["nodes"] = [
            copy.deepcopy(self.raw["ITEM_1"])
        ]
        return result

    def member(self, n):
        return {"id": "ITEM_" + str(n), "isArchived": n == 3, "project": self.identity}

    def issue(self, n):
        return {
            "id": "ISSUE_" + str(n),
            "url": self.raw["ITEM_" + str(n)]["content"]["url"],
            "projectItems": {
                "totalCount": 2,
                "nodes": [
                    {
                        "id": "OTHER_" + str(n),
                        "isArchived": False,
                        "project": {
                            "id": "OTHER_PROJECT",
                            "url": "https://github.com/orgs/example-org/projects/9",
                        },
                    }
                ],
                "pageInfo": {"hasNextPage": True, "endCursor": "member-1"},
            },
        }

    def request(self, operation):
        query, variables = operation["query"], operation["variables"]
        self.calls.append(operation)
        if self.fault == "partial":
            return {"errors": [{"message": "fake partial"}], "data": {}}
        if "repository(owner:" in query:
            n = int(variables["cursor"] or 0) + 1
            node = self.issue(n)
            if self.fault == "bad_issue_url":
                node["url"] = "https://github.com/another-org/example-repo/issues/1"
            conn = {
                "totalCount": 3,
                "nodes": [node],
                "pageInfo": {"hasNextPage": n < 3, "endCursor": str(n)},
            }
            if self.fault == "issue_duplicate" and n == 2:
                conn["nodes"] = [self.issue(1)]
            if self.fault == "issue_count":
                conn["totalCount"] = 4
            if self.fault == "count_drift" and n == 2:
                conn["totalCount"] = 4
            if self.fault == "cursor" and n == 2:
                conn["pageInfo"]["endCursor"] = "1"
            return {
                "data": {
                    "repository": {
                        "nameWithOwner": "wrong/repo"
                        if self.fault == "wrong_repo"
                        else "example-org/example-repo",
                        "issues": conn,
                    }
                }
            }
        if "projectItems(first:100,after:" in query:
            n = int(variables["issue"].split("_")[1])
            node = self.issue(n)
            node["projectItems"].update(nodes=[self.member(n)], pageInfo={"hasNextPage": False})
            if self.fault == "nested_wrong_issue":
                node["id"] = "DIFFERENT"
            if self.fault == "wrong_project_url":
                node["projectItems"]["nodes"][0]["project"] = {
                    "id": bot.PROJECT_ID,
                    "url": "https://github.com/orgs/example-org/projects/9",
                }
            if self.fault == "contradictory_project":
                node["projectItems"]["nodes"][0]["project"] = {
                    "id": "DIFFERENT",
                    "url": bot.PROJECT_URL,
                }
            if self.fault == "invalid_count":
                node["projectItems"]["totalCount"] = -1
            if self.fault == "nested_cursor":
                node["projectItems"]["pageInfo"] = {"hasNextPage": True, "endCursor": "member-1"}
            return {"data": {"node": node}}
        nodes = [copy.deepcopy(self.raw[x]) for x in reversed(variables["ids"])]
        if self.fault == "direct_count":
            nodes.pop()
        if self.fault == "direct_duplicate":
            nodes[-1] = nodes[0]
        if self.fault == "direct_null":
            nodes[0] = None
        if self.fault == "direct_project":
            nodes[0]["project"] = {"id": "OTHER", "url": bot.PROJECT_URL}
        if self.fault == "direct_issue":
            nodes[0]["content"]["id"] = "OTHER"
        if self.fault == "direct_archive":
            nodes[0]["isArchived"] = not nodes[0]["isArchived"]
        return {"data": {"nodes": nodes}}


class Reconcile(unittest.TestCase):
    def test_all_pages_union_dedupe_archive_and_native_creation_evidence(self):
        graph = Graph()
        result = bot.stable_collect(graph)
        self.assertEqual(set(result["items"]), set(graph.raw))
        self.assertTrue(result["items"]["ITEM_3"]["archived"])
        self.assertIn("urgent_creation", result["items"]["ITEM_2"]["_display"])
        direct = [c for c in graph.calls if "ids" in c["variables"]]
        self.assertEqual(len(direct), 2)
        self.assertEqual(set(direct[0]["variables"]["ids"]), {"ITEM_2", "ITEM_3"})

    def test_partial_wrong_identity_count_and_cursor_fail_the_whole_scope(self):
        for fault in (
            "partial",
            "wrong_repo",
            "bad_issue_url",
            "issue_duplicate",
            "issue_count",
            "count_drift",
            "cursor",
            "nested_wrong_issue",
            "wrong_project_url",
            "contradictory_project",
            "invalid_count",
            "nested_cursor",
            "direct_count",
            "direct_duplicate",
            "direct_null",
            "direct_project",
            "direct_issue",
            "direct_archive",
        ):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                bot.collect(Graph(fault))

    def test_invalid_selection_url_or_negative_connection_count(self):
        with self.assertRaises(ValueError):
            scope.item_selection("nodes{id")
        with self.assertRaises(ValueError):
            scope.get_reverse_items(None, bot.QUERY, bot.PROJECT_ID, "https://other.invalid", {})
        with self.assertRaises(ValueError):
            list(scope.pages({"totalCount": -1}, None))

    def test_subsequent_reverse_change_invalidates_the_stable_pair(self):
        graph = Graph()
        original = graph.request
        lookups = 0

        def changing(operation):
            nonlocal lookups
            result = original(operation)
            if "ids" in operation["variables"]:
                lookups += 1
                result["data"]["nodes"][0]["content"]["title"] = str(lookups)
            return result

        graph.request = changing
        with self.assertRaisesRegex(ValueError, "between reads"):
            bot.stable_collect(graph)

    def test_cli_reader_exposes_approved_generic_graphql_read(self):
        self.assertTrue(callable(bot.gh_graphql.request))
        with patch.object(bot.subprocess, "run") as command:
            command.return_value.returncode = 0
            command.return_value.stdout = '{"data": {"ok": true}}'
            self.assertTrue(bot.gh_request({"query": "query { viewer { login } }"})["data"]["ok"])

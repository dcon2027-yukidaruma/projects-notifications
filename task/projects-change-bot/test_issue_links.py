import copy
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from issue_links import integer_id, links
from project_bot import Journal, PROJECT_URL, collect, render
from test_project_bot import item, snapshot, page


class LinkTests(unittest.TestCase):
    def data(self, number=7, numeric="700000000000000017"):
        i = item()
        i["url"] = "https://github.com/example-org/fixture-repo/issues/" + str(number)
        i["_display"] = {
            "project_url": PROJECT_URL,
            "project_owner": "example-org",
            "project_number": 3,
            "item_database_id": numeric,
            "repository": "example-org/fixture-repo",
            "issue_number": number,
        }
        return i

    def test_exact_panel_from_real_fields_and_encoded_repository_number(self):
        i = self.data()
        value = links(i, PROJECT_URL)
        self.assertTrue(value["panel"])
        self.assertEqual(value["label"], "fixture-repo#7")
        query = parse_qs(urlsplit(value["project"]).query)
        self.assertEqual(
            query,
            {
                "pane": ["issue"],
                "itemId": ["700000000000000017"],
                "issue": ["example-org|fixture-repo|7"],
            },
        )
        self.assertIn("%7C", value["project"])
        self.assertNotIn("PVTI_", value["project"])

    def test_different_item_and_issue_never_reuses_sample_identifiers(self):
        one = links(self.data(7, "123"), PROJECT_URL)
        two = links(self.data(8, "456"), PROJECT_URL)
        self.assertIn("itemId=123", one["project"])
        self.assertIn("itemId=456", two["project"])
        self.assertIn("%7C8", two["project"])
        self.assertNotIn("600000010", two["project"])

    def test_bigint_precision_and_node_id_rejection(self):
        self.assertEqual(integer_id(2**63 - 1), str(2**63 - 1))
        self.assertEqual(integer_id(str(2**63 - 1)), str(2**63 - 1))
        for value in [0, -1, True, 1.0, "EXAMPLE_NODE_2", "01", "1e9", str(2**63), "１２３", None]:
            self.assertIsNone(integer_id(value))

    def test_missing_invalid_or_node_only_numeric_falls_back_to_issue(self):
        for value in [None, 0, "EXAMPLE_NODE_2", "6000000000000014.0"]:
            i = self.data(numeric=value)
            value = links(i, PROJECT_URL)
            self.assertFalse(value["panel"])
            self.assertEqual(value["primary"], i["url"])
            self.assertEqual(value["project"], PROJECT_URL)

    def test_draft_removed_and_repository_mismatch_do_not_build_stale_panel(self):
        draft = self.data()
        draft["kind"] = "DraftIssue"
        self.assertEqual(links(draft, PROJECT_URL)["primary"], PROJECT_URL)
        i = self.data()
        self.assertEqual(links(i, PROJECT_URL, removed=True)["primary"], i["url"])
        i["_display"]["repository"] = "example-org/different"
        self.assertFalse(links(i, PROJECT_URL)["panel"])

    def test_bad_project_or_issue_identity_falls_back_safely(self):
        for url in [
            "https://github.com.evil.test/x",
            "https://user@github.com/example-org/example-repo/issues/7",
            "javascript:bad",
            "https://[",
        ]:
            i = self.data()
            i["url"] = url
            self.assertEqual(links(i, PROJECT_URL)["primary"], PROJECT_URL)
        i = self.data()
        i["_display"]["project_number"] = 4
        self.assertFalse(links(i, PROJECT_URL)["panel"])

    def test_existing_legacy_event_without_metadata_still_has_issue_label(self):
        i = self.data()
        del i["_display"]
        r = links(i, PROJECT_URL)
        self.assertEqual(r["label"], "fixture-repo#7")
        self.assertFalse(r["panel"])

    def test_embed_contains_repository_number_and_item_specific_projects_link(self):
        i = self.data()
        p = render(
            {
                "event_id": "fixture",
                "kind": "changed",
                "before": i,
                "after": i,
                "changed_fields": [],
            }
        )
        self.assertIn("fixture-repo#7", p["embeds"][0]["title"])
        self.assertIn("itemId=700000000000000017", p["embeds"][0]["url"])
        self.assertIn("pane=issue", str(p["embeds"][0]["fields"]))

    def test_query_collects_full_database_id_not_opaque_id_as_number(self):
        response = page()
        project = response["data"]["organization"]["projectV2"]
        project["number"] = 3
        node = project["items"]["nodes"][0]
        node["id"] = "EXAMPLE_NODE_3"
        node["fullDatabaseId"] = "6000000000000014"
        node["content"].update(
            url="https://github.com/example-org/fixture-repo/issues/7",
            number=7,
            repository={"nameWithOwner": "example-org/fixture-repo"},
        )
        result = collect(lambda *a: response)
        ref = result["items"]["EXAMPLE_NODE_3"]["_display"]
        self.assertEqual(ref["item_database_id"], "6000000000000014")
        self.assertEqual(ref["issue_number"], 7)

    def test_metadata_enrichment_of_old_baseline_creates_no_events_or_deliveries(self):
        with tempfile.TemporaryDirectory() as tmp:
            j = Journal(Path(tmp) / "db")
            old = item()
            old["url"] = "https://github.com/example-org/fixture-repo/issues/7"
            j.observe(snapshot(old), "2026-11-08T01:00:00Z")
            enriched = copy.deepcopy(old)
            enriched["_display"] = self.data()["_display"]
            self.assertEqual(j.observe(snapshot(enriched), "2026-11-08T01:05:00Z"), [])
            self.assertEqual(j.db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
            self.assertEqual(j.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)
            saved = json.loads(j.db.execute("SELECT snapshot FROM baseline").fetchone()[0])
            self.assertIn("_display", saved["items"]["I1"])
            enriched["_display"]["item_database_id"] = "456"
            self.assertEqual(j.observe(snapshot(enriched), "2026-11-08T01:10:00Z"), [])
            j.close()

    def test_semantic_change_remains_one_event_without_display_field_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            j = Journal(Path(tmp) / "db")
            old = item()
            j.observe(snapshot(old), "2026-11-08T01:00:00Z")
            changed = copy.deepcopy(old)
            changed["_display"] = self.data()["_display"]
            changed["assignees"] = ["fixture-new"]
            self.assertEqual(len(j.observe(snapshot(changed), "2026-11-08T01:05:00Z")), 1)
            self.assertEqual(j.history()[0]["changed_fields"], ["assignees"])
            j.close()


if __name__ == "__main__":
    unittest.main()

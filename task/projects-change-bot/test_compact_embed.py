import copy
import unittest
from project_bot import render
from test_project_bot import item


def field(name, value):
    return {"field": {"id": "fixture", "name": name}, "text": value}


class CompactEmbedTests(unittest.TestCase):
    def added(self, **values):
        i = item()
        i.update(
            title="Fixture title",
            kind="Issue",
            state="OPEN",
            archived=False,
            url="https://github.com/example-org/fixture/issues/7",
            assignees=["fixture-user"],
            labels=[],
            milestone=None,
            fields={
                "title": field("Title", "Fixture title"),
                "due": {"field": {"id": "due", "name": "Deadline"}, "date": "2026-11-11"},
            },
        )
        i.update(values)
        return {
            "kind": "added",
            "before": None,
            "after": i,
            "changed_fields": list(i),
            "event_id": "fixture",
        }

    def fields(self, payload):
        return payload["embeds"][0]["fields"][:-1]

    def changed(self, before, after, keys):
        return {
            "kind": "changed",
            "before": before,
            "after": after,
            "changed_fields": keys,
            "event_id": "fixture",
        }

    def test_added_issue_hides_redundant_defaults_and_keeps_initial_details(self):
        p = render(self.added())
        fields = self.fields(p)
        names = [f["name"] for f in fields]
        self.assertEqual(names, ["担当者", "Deadline"])
        self.assertIn("fixture-user", fields[0]["value"])
        self.assertIn("2026-11-11", fields[1]["value"])
        self.assertNotIn("変更前", str(fields))
        self.assertNotIn("content", p)
        self.assertEqual(p["embeds"][0]["description"], "Fixture title")
        self.assertIn("fixture#7", p["embeds"][0]["title"])
        self.assertIn("参照", p["embeds"][0]["fields"][-1]["name"])

    def test_nontrivial_initial_state_archive_and_kind_are_kept(self):
        for kind in ["PullRequest", "DraftIssue"]:
            fields = self.fields(render(self.added(kind=kind, state="CLOSED", archived=True)))
            names = [f["name"] for f in fields]
            self.assertIn("種類", names)
            self.assertIn("状態", names)
            self.assertIn("アーカイブ", names)
            self.assertIn("完了", str(fields))
            self.assertIn("はい", str(fields))

    def test_added_empty_assignment_labels_and_milestone_are_omitted(self):
        fields = self.fields(render(self.added(assignees=[], labels=[], milestone=None, fields={})))
        self.assertEqual(fields, [])

    def test_title_mirror_change_is_one_explicit_old_to_new_diff(self):
        a = self.added()["after"]
        b = copy.deepcopy(a)
        b["title"] = "New title"
        b["fields"]["title"] = field("Title", "New title")
        p = render(self.changed(a, b, ["fields", "title"]))
        fields = self.fields(p)
        self.assertEqual(len(fields), 1)
        self.assertEqual(fields[0]["name"], "タイトル")
        self.assertIn("Fixture title", fields[0]["value"])
        self.assertIn("New title", fields[0]["value"])
        self.assertIn("変更前", fields[0]["value"])
        self.assertIn("変更後", fields[0]["value"])

    def test_mixed_change_preserves_archive_state_url_and_title_differences(self):
        a = self.added()["after"]
        b = copy.deepcopy(a)
        b.update(
            title="New",
            archived=True,
            state="CLOSED",
            url="https://github.com/example-org/fixture/issues/8",
        )
        b["fields"]["title"] = field("タイトル", "New")
        names = [
            f["name"]
            for f in self.fields(
                render(self.changed(a, b, ["archived", "fields", "state", "title", "url"]))
            )
        ]
        self.assertEqual(names.count("タイトル"), 1)
        self.assertIn("アーカイブ", names)
        self.assertIn("状態", names)
        self.assertIn("リンク", names)

    def test_no_title_change_or_alias_change_yields_no_title_field(self):
        a = self.added()["after"]
        b = copy.deepcopy(a)
        b["assignees"] = ["other"]
        self.assertEqual(
            [f["name"] for f in self.fields(render(self.changed(a, b, ["assignees"])))], ["担当者"]
        )

    def test_distinct_custom_title_is_not_discarded(self):
        a = self.added()["after"]
        a["fields"]["title"] = field("Title", "A separate custom value")
        b = copy.deepcopy(a)
        b["title"] = "New"
        b["fields"]["title"] = field("Title", "Different custom value")
        fields = self.fields(render(self.changed(a, b, ["title", "fields"])))
        self.assertEqual(
            [f["name"] for f in fields], ["タイトル", "タイトル（Projectsフィールド）"]
        )
        self.assertIn("Different custom value", fields[1]["value"])

    def test_initial_literal_unset_and_zero_values_are_meaningful(self):
        p = render(
            self.added(
                assignees=[],
                fields={
                    "text": field("Note", "未設定"),
                    "zero": {"field": {"name": "Budget"}, "number": 0},
                },
            )
        )
        self.assertEqual([f["name"] for f in self.fields(p)], ["Note", "Budget"])
        self.assertIn("0", self.fields(p)[1]["value"])

    def test_removed_event_keeps_its_real_state_information(self):
        a = self.added(state="CLOSED", archived=True)["after"]
        p = render(
            {"kind": "removed", "before": a, "after": None, "changed_fields": ["state", "archived"]}
        )
        self.assertEqual([f["name"] for f in self.fields(p)], ["状態", "アーカイブ"])


if __name__ == "__main__":
    unittest.main()

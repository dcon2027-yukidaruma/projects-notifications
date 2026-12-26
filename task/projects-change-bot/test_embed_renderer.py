import copy
import json
import unittest
from project_bot import PROJECT_URL
from embed_renderer import render_embed, units
from test_project_bot import item


class EmbedTests(unittest.TestCase):
    def test_ordinary_notice_omits_content_but_keeps_full_embed(self):
        p = render_embed(self.event(), PROJECT_URL)
        self.assertNotIn("content", p)
        self.assertTrue(p["embeds"][0]["title"])
        self.assertTrue(p["embeds"][0]["description"])
        self.assertTrue(p["embeds"][0]["fields"])
        self.assertTrue(p["embeds"][0]["url"])

    def event(self):
        before = item()
        after = copy.deepcopy(before)
        after["assignees"] = ["bob"]
        after["state"] = "CLOSED"
        after["fields"]["F1"]["date"] = "2026-11-12"
        return {
            "kind": "changed",
            "before": before,
            "after": after,
            "changed_fields": ["assignees", "fields", "state"],
            "event_id": "fixture-change",
            "observed_at": "2026-11-06T10:00:00Z",
        }

    def check_limits(self, payload):
        self.assertLessEqual(units(payload.get("content", "")), 2000)
        self.assertLessEqual(len(payload["embeds"]), 10)
        total = 0
        for e in payload["embeds"]:
            for key, limit in [("title", 256), ("description", 4096)]:
                self.assertLessEqual(units(e.get(key, "")), limit)
                total += units(e.get(key, ""))
            self.assertLessEqual(len(e.get("fields", [])), 25)
            for f in e.get("fields", []):
                self.assertLessEqual(units(f["name"]), 256)
                self.assertLessEqual(units(f["value"]), 1024)
                self.assertTrue(f["name"])
                self.assertTrue(f["value"])
                total += units(f["name"]) + units(f["value"])
            total += units(e.get("footer", {}).get("text", ""))
        self.assertLessEqual(total, 6000)

    def test_readable_diff_dates_and_link_not_json(self):
        p = render_embed(self.event(), PROJECT_URL)
        s = json.dumps(p, ensure_ascii=False)
        self.assertIn("変更前", s)
        self.assertIn("変更後", s)
        self.assertIn("2026-11-10", s)
        self.assertIn("2026-11-12", s)
        self.assertIn("担当者", s)
        self.assertNotIn("__typename", s)
        self.check_limits(p)

    def test_missing_optional_values_and_empty_event(self):
        for e in [
            {},
            {"kind": "added", "after": {"title": None}},
            {"kind": "removed", "before": item()},
        ]:
            self.check_limits(render_embed(e, PROJECT_URL))

    def test_long_emoji_and_many_fields_bounded_with_omission(self):
        e = self.event()
        e["after"]["title"] = "😀" * 10000
        e["changed_fields"] = ["fields"]
        e["before"]["fields"] = {}
        e["after"]["fields"] = {
            str(i): {"field": {"name": "項目" * 200}, "text": "長い値😀" * 3000} for i in range(80)
        }
        p = render_embed(e, PROJECT_URL)
        self.check_limits(p)
        self.assertIn("その他の変更", str(p))
        self.assertIn("項目。", str(p))

    def test_mentions_and_markdown_are_display_only(self):
        e = self.event()
        e["after"]["title"] = "@everyone <@700000000000000003> **x** `code` [label](evil)\x00"
        p = render_embed(e, PROJECT_URL)
        self.assertEqual(
            p["allowed_mentions"], {"parse": [], "users": [], "roles": [], "replied_user": False}
        )
        self.assertNotIn("@", p["embeds"][0]["description"])
        self.assertNotIn("\x00", p["embeds"][0]["description"])
        self.assertEqual(p["flags"], 0)

    def test_unsafe_links_fall_back(self):
        for url in [
            "javascript:bad",
            "https://github.com.evil.test/a",
            "https://github.com/other/private/issues/1",
            "https://user@github.com/example-org/example-repo/issues/1",
        ]:
            e = self.event()
            e["after"]["url"] = url
            self.assertEqual(render_embed(e, PROJECT_URL)["embeds"][0]["url"], PROJECT_URL)

    def test_approved_issue_link_and_timestamp(self):
        e = self.event()
        e["after"]["url"] = "https://github.com/example-org/example-repo/issues/42"
        p = render_embed(e, PROJECT_URL)
        self.assertEqual(p["embeds"][0]["url"], e["after"]["url"])
        self.assertEqual(p["embeds"][0]["timestamp"], "2026-11-06T10:00:00+00:00")

    def test_invalid_timestamp_and_unpaired_surrogates(self):
        e = self.event()
        e["observed_at"] = "bad"
        e["after"]["title"] = "bad\ud800"
        p = render_embed(e, PROJECT_URL)
        self.assertNotIn("timestamp", p["embeds"][0])
        self.check_limits(p)

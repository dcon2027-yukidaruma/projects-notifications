import unittest
import entrypoint as app


class EmptyRenderedBodyTests(unittest.TestCase):
    def test_null_full_body_becomes_empty_html_without_mutating_input(self):
        value = {"body": None, "body_html": None, "body_text": None, "node_id": "fixture"}
        self.assertEqual(app.normalize_empty_full_body(value), dict(value, body_html=""))
        self.assertIsNone(value["body_html"])

    def test_empty_text_representation_is_also_empty(self):
        value = {"body": None, "body_html": None, "body_text": ""}
        self.assertEqual(app.normalize_empty_full_body(value)["body_html"], "")

    def test_comment_list_normalizes_only_legitimately_empty_record(self):
        full = {"body": None, "body_html": None, "body_text": None}
        rendered = {"body": "fixture", "body_html": "<p>fixture</p>", "body_text": "fixture"}
        self.assertEqual(
            app.normalize_empty_full_body([full, rendered]), [dict(full, body_html=""), rendered]
        )

    def test_missing_rendered_keys_are_never_filled(self):
        for value in (
            {"body": None},
            {"body": None, "body_html": None},
            {"body_html": None, "body_text": None},
        ):
            self.assertEqual(app.normalize_empty_full_body(value), value)

    def test_nonempty_raw_mention_is_not_guessed(self):
        value = {"body": "@fixture", "body_html": None, "body_text": None}
        self.assertIsNone(app.normalize_empty_full_body(value)["body_html"])

    def test_inconsistent_or_invalid_representations_remain_blockable(self):
        for value in (
            {"body": None, "body_html": None, "body_text": "@fixture"},
            {"body": "", "body_html": None, "body_text": ""},
            {"body": None, "body_html": 12, "body_text": None},
        ):
            self.assertEqual(app.normalize_empty_full_body(value), value)


if __name__ == "__main__":
    unittest.main()

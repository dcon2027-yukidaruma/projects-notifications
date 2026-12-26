import copy
import unittest
from project_bot import render
from test_project_bot import item


def status(value, name="Status", typ="ProjectV2ItemFieldSingleSelectValue"):
    return {"__typename": typ, "field": {"id": "fixture-status", "name": name}, "name": value}


class StatusTests(unittest.TestCase):
    def payload(
        self,
        left="Todo",
        right="Done",
        old="OPEN",
        new="CLOSED",
        keys=None,
        field_name="Status",
        typ="ProjectV2ItemFieldSingleSelectValue",
    ):
        a = item()
        a.update(state=old, fields={"status": status(left, field_name, typ)})
        b = copy.deepcopy(a)
        b.update(state=new, fields={"status": status(right, field_name, typ)})
        return render(
            {
                "kind": "changed",
                "before": a,
                "after": b,
                "changed_fields": keys if keys is not None else ["state", "fields"],
            }
        )

    def names(self, p):
        return [f["name"] for f in p["embeds"][0]["fields"][:-1]]

    def test_completion_is_one_real_old_new_state(self):
        p = self.payload()
        self.assertEqual(self.names(p), ["状態"])
        self.assertIn("未完了", str(p))
        self.assertIn("完了", str(p))
        self.assertIn("変更前", str(p))
        self.assertIn("変更後", str(p))

    def test_reopening_equivalent_workflow_is_one_state(self):
        self.assertEqual(self.names(self.payload("Done", "Todo", "CLOSED", "OPEN")), ["状態"])

    def test_one_side_only_change_keeps_its_information(self):
        self.assertEqual(
            self.names(self.payload(old="OPEN", new="OPEN", keys=["fields"])), ["Status"]
        )
        self.assertEqual(
            self.names(self.payload(left="Todo", right="Todo", keys=["state"])), ["状態"]
        )

    def test_progress_or_different_old_workflow_phase_is_not_hidden(self):
        for value in ["In progress", "進行中", "Review", "Ready"]:
            self.assertEqual(self.names(self.payload(left=value)), ["状態", "Status"])

    def test_conflicting_transitions_are_not_hidden(self):
        self.assertEqual(
            self.names(self.payload("Todo", "Done", "CLOSED", "OPEN")), ["状態", "Status"]
        )

    def test_other_fields_or_wrong_type_are_not_inferred_equivalent(self):
        self.assertEqual(self.names(self.payload(field_name="Priority")), ["状態", "Priority"])
        self.assertEqual(
            self.names(self.payload(typ="ProjectV2ItemFieldTextValue")), ["状態", "Status"]
        )

    def test_added_nontrivial_closed_value_stays_visible_once(self):
        b = item()
        b.update(state="CLOSED", fields={"status": status("Done")})
        p = render(
            {"kind": "added", "before": None, "after": b, "changed_fields": ["state", "fields"]}
        )
        self.assertEqual(self.names(p), ["状態"])
        self.assertIn("完了", str(p))

    def test_added_distinct_initial_workflow_phase_is_kept(self):
        b = item()
        b.update(state="CLOSED", fields={"status": status("Review")})
        p = render(
            {"kind": "added", "before": None, "after": b, "changed_fields": ["state", "fields"]}
        )
        self.assertEqual(self.names(p), ["状態", "Status"])


if __name__ == "__main__":
    unittest.main()

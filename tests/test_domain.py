from unittest import TestCase

from app.domain.contracts import POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply

CONTEXT = {"actor": "demo-viewer", "role": "viewer", "generation": 1, "revision": 1}


class WorkflowTests(TestCase):
    def result(self, query, records=RECORDS, policy=POLICY):
        return evaluate(query, records, policy, CONTEXT)

    def test_live_change_recomputes_result(self):
        query = {'low': 11, 'high': 18, 'tray': 65, 'print_day': 50, 'limit': 3}
        change = apply('retire_filter', {'filter': 'OP-A2', 'revision': 1, 'ticket': 'OP-39'}, RECORDS, POLICY, CONTEXT)
        by_id = {row["id"]: row for row in RECORDS}
        for record in change.get("changes", []):
            if record.get("withdrawn"):
                by_id.pop(record["id"], None)
            else:
                by_id[record["id"]] = record
        before = self.result(query)["items"]
        after = self.result(query, list(by_id.values()), change.get("policy", POLICY))["items"]
        key = lambda matches: matches[0]["id"] if matches else None
        self.assertEqual(key(after), 'OP-B2')
        self.assertNotEqual(key(before), key(after))

    def test_all_levels_are_covered(self):
        query = {'low': 11, 'high': 18, 'tray': 65, 'print_day': 50, 'limit': 3}
        result = self.result(query)
        self.assertEqual(result["uncovered"], [])

    def test_two_cards_leave_levels(self):
        query = {'low': 11, 'high': 18, 'tray': 65, 'print_day': 50, 'limit': 2}
        result = self.result(query)
        self.assertEqual(len(result["uncovered"]), 2)

    def test_closest_cut_before_expiry(self):
        query = {'low': 11, 'high': 18, 'tray': 65, 'print_day': 55, 'limit': 3}
        result = self.result(query)
        self.assertEqual(result["items"][0]["id"], 'OP-A2')

    def test_cycle_end_hides_old_filter(self):
        query = {'low': 11, 'high': 18, 'tray': 65, 'print_day': 56, 'limit': 3}
        result = self.result(query)
        self.assertEqual(result["items"][0]["id"], 'OP-B2')

    def test_tray_is_hard_constraint(self):
        query = {'low': 11, 'high': 18, 'tray': 100, 'print_day': 50, 'limit': 3}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_scope_upper_bound_checked(self):
        query = {'low': 11, 'high': 18, 'tray': 65, 'print_day': 50, 'limit': 999}
        with self.assertRaises(ValueError):
            self.result(query)

    def test_boolean_print_day_rejected(self):
        query = {'low': 11, 'high': 18, 'tray': 65, 'print_day': True, 'limit': 3}
        with self.assertRaises(ValueError):
            self.result(query)

    def test_retirement_binds_independent_ticket(self):
        payload = {'filter': 'OP-A2', 'revision': 1, 'ticket': 'OP-11'}
        with self.assertRaisesRegex(ValueError, '试条'):
            apply('retire_filter', payload, RECORDS, POLICY, CONTEXT)

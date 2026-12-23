"""Run: python -m unittest discover tests

The bot emails only when a rate changed (SEND_ONLY_ON_CHANGE, set in the
workflow since the morning summary email carries the rates). A source that
fails one run and works the next must not count as a change.
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import interest_rate_emailer as emailer  # noqa: E402

BAD = {"ok": False, "error": "down"}


def results(policy=None, terms=None):
    return {
        "central_banks": {"State Bank of Vietnam": {
            "policy": {"ok": True, "rate": policy, "as_of": "Dec 2026"} if policy else BAD, "deposit": BAD}},
        "commercial_banks": {"Vietcombank": {"ok": True, "terms": terms} if terms else BAD},
        "special_products": {},
    }


TERMS = [{"term": "12 tháng", "counter": "4.6%", "online": "4.6%"}]


class SendOnChange(unittest.TestCase):
    def save_then_load(self, res, previous):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(emailer, "STATE_FILE", os.path.join(tmp, "last_rates.json")):
            emailer.save_rates(res, previous)
            with open(emailer.STATE_FILE) as f:
                return json.load(f)

    def test_failed_source_keeps_its_last_rate(self):
        first = self.save_then_load(results("4.50%", TERMS), None)
        second = self.save_then_load(results(None, None), first)
        self.assertEqual(second["central_banks"]["State Bank of Vietnam"]["policy"], "4.50%")
        self.assertEqual(second["commercial_banks"]["Vietcombank"], TERMS)

    def test_source_back_after_a_failure_is_not_a_change(self):
        state = {"central_banks": {}, "commercial_banks": {}, "special_products": {}}
        self.assertFalse(emailer.has_changed(results("4.50%", TERMS), state))

    def test_real_change_is_a_change(self):
        state = self.save_then_load(results("4.50%", TERMS), None)
        self.assertFalse(emailer.has_changed(results("4.5%", TERMS), state))
        self.assertTrue(emailer.has_changed(results("4.25%", TERMS), state))
        new_terms = [{"term": "12 tháng", "counter": "4.8%", "online": "4.6%"}]
        self.assertTrue(emailer.has_changed(results("4.50%", new_terms), state))

    def test_workflow_sends_only_on_change(self):
        with open(os.path.join(ROOT, ".github", "workflows", "send-interest-rate.yml"), encoding="utf-8") as f:
            self.assertIn('SEND_ONLY_ON_CHANGE: "true"', f.read())


if __name__ == "__main__":
    unittest.main()

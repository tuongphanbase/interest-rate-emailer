"""Run: python -m unittest discover tests

A run where every source fails sends nothing and leaves an error note for
the emailer dashboard; a partial failure leaves a warning.
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import interest_rate_emailer as emailer  # noqa: E402

BAD = {"ok": False, "error": "down"}
GOOD = {"ok": True, "rate": "4.50%", "as_of": "Dec 2026"}


def results(policy, bank):
    return {
        "central_banks": {"State Bank of Vietnam": {"policy": policy, "deposit": BAD}},
        "commercial_banks": {"Vietcombank": bank},
        "special_products": {},
    }


class StatusNotes(unittest.TestCase):
    def generate(self, res):
        cwd = os.getcwd()
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                with mock.patch.object(emailer, "collect_rates", return_value=res), \
                        mock.patch.object(emailer, "load_previous_rates", return_value={}), \
                        mock.patch.object(emailer, "has_changed", return_value=False), \
                        mock.patch.object(emailer, "SEND_ONLY_ON_CHANGE", True), \
                        mock.patch.object(emailer, "save_rates") as save, \
                        contextlib.redirect_stdout(out):
                    emailer.cmd_generate()
                with open(emailer.EMAIL_BODY_FILE) as f:
                    body = f.read()
            finally:
                os.chdir(cwd)
        return out.getvalue(), body, save

    def test_nothing_fetched_is_an_error(self):
        out, body, save = self.generate(results(BAD, BAD))
        self.assertIn("::error title=bot-status::", out)
        self.assertEqual(body, "")
        save.assert_not_called()

    def test_some_sources_failed_is_a_warning(self):
        out, _, _ = self.generate(results(GOOD, BAD))
        self.assertIn("::warning title=bot-status::1 nguồn lãi suất lỗi: Vietcombank.", out)
        self.assertNotIn("::error", out)

    def test_deposit_gaps_alone_are_quiet(self):
        out, _, _ = self.generate(results(GOOD, GOOD))
        self.assertNotIn("bot-status", out)


if __name__ == "__main__":
    unittest.main()

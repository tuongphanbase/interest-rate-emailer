"""Run: python -m unittest discover tests

Each rate source, read from a saved copy of its real page or answer
(tests/fixtures/sources/). Pages the bot renders in a headless browser are
saved as the rendered HTML. See tests/source_samples.py.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import source_samples  # noqa: E402
from test_settings import load  # noqa: E402

emailer = load()

# Pages loaded through this browser helper are saved as rendered HTML.
RECORDED_FUNCTIONS = ["render_js_page"]

# Name -> what to fetch. tools/capture_sources.py runs these live.
CHECKS = {
    "US Fed rate (FRED or New York Fed)": lambda m: m.fetch_fed_rate(),
    "US deposit rate (FRED)": lambda m: m.fetch_fred_latest(m.US_DEPOSIT_FRED_SERIES),
    "ECB rate": lambda m: m.fetch_ecb_rate(),
    "Bank of England rate": lambda m: m.fetch_boe_rate(),
    "Japan rate (TradingEconomics)": lambda m: m.fetch_boj_rate(),
    "China rate (TradingEconomics)": lambda m: m.fetch_pboc_rate(),
    "Vietnam rate (TradingEconomics)": lambda m: m.fetch_sbv_rate(),
    "Vietnam deposit rate (TradingEconomics)": lambda m: m.fetch_te_deposit_rate("vietnam"),
    "24hmoney.vn BIDV": lambda m: m.fetch_bank_all_rates("bidv"),
    "24hmoney.vn VPBank": lambda m: m.fetch_bank_all_rates("vpbank"),
    "Vietcombank CD": lambda m: m.fetch_vcb_certificate_of_deposit_rate(),
    "Techcombank CD": lambda m: m.fetch_tcb_certificate_of_deposit_rate(),
}
# Each bank the way the bot reads it: its own site, or 24hmoney.vn when the
# site fails. BIDV's own site needs a form filled in a live browser, so it
# isn't saved.
for _name, _fetcher in emailer.COMMERCIAL_BANK_FETCHERS:
    if _name != "BIDV":
        CHECKS[f"{_name} site"] = (
            lambda m, n=_name, f=_fetcher.__name__: m.fetch_with_24hmoney_fallback(n, getattr(m, f)))


def percent(text):
    match = re.search(r"-?\d+(?:[.,]\d+)?", text or "")
    return float(match.group(0).replace(",", ".")) if match else None


class SavedSources(source_samples.SampleTestCase):
    module = emailer
    checks = CHECKS
    recorded_functions = RECORDED_FUNCTIONS

    def assert_rate(self, result, low=-1.0, high=25.0):
        value = percent(result["rate"])
        self.assertIsNotNone(value, result)
        self.assertTrue(low <= value <= high, result)
        self.assertTrue(result.get("as_of"), result)

    def assert_terms(self, result):
        terms = emailer.drop_empty_terms(result["terms"])
        self.assertGreaterEqual(len(terms), 3, result["terms"][:5])
        values = [percent(t.get(k)) for t in terms for k in ("counter", "online")]
        values = [v for v in values if v is not None]
        self.assertGreaterEqual(len(values), 3)
        for value in values:
            self.assertTrue(0 <= value <= 15, (value, terms))
        self.assertTrue(any(v > 1 for v in values), "every rate is near zero")

    def test_central_banks(self):
        for name in ("US Fed rate (FRED or New York Fed)", "US deposit rate (FRED)", "ECB rate",
                     "Bank of England rate", "Japan rate (TradingEconomics)",
                     "China rate (TradingEconomics)", "Vietnam rate (TradingEconomics)",
                     "Vietnam deposit rate (TradingEconomics)"):
            with self.subTest(name):
                self.assert_rate(self.run_check(name))

    def test_24hmoney(self):
        for name in ("24hmoney.vn BIDV", "24hmoney.vn VPBank"):
            with self.subTest(name):
                self.assert_terms(self.run_check(name))

    def test_bank_sites(self):
        for name, _ in emailer.COMMERCIAL_BANK_FETCHERS:
            if name == "BIDV":
                continue
            with self.subTest(name):
                result = self.run_check(f"{name} site")
                if "via 24hmoney" in result.get("as_of", ""):
                    # The email still has this bank's rates, from 24hmoney.vn.
                    print(f"::warning::{name}: own site not readable, rates come from 24hmoney.vn",
                          file=sys.stderr)
                self.assert_terms(result)

    def test_certificates_of_deposit(self):
        for name in ("Vietcombank CD", "Techcombank CD"):
            with self.subTest(name):
                try:
                    result = self.run_check(name)
                except RuntimeError as e:
                    if "between issuances" in str(e):
                        self.skipTest(f"{name}: no issuance open right now")
                    raise
                self.assert_rate(result, low=1.0, high=15.0)


if __name__ == "__main__":
    unittest.main()

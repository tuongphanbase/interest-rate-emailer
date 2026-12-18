"""Offline tests for the Dec 2026 source fixes: ACB's Vietnamese rate page,
the 24hmoney.vn fallback, Techcombank's CD reference table and the
TradingEconomics deposit sentence."""
import os
import sys
import unittest
from unittest import mock

from bs4 import BeautifulSoup

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("GMAIL_USER", "x@example.com")
os.environ.setdefault("GMAIL_APP_PASSWORD", "x")
os.environ.setdefault("RECIPIENT", "x@example.com")

import interest_rate_emailer as emailer  # noqa: E402

ACB_HTML = """
<table>
<tr><th>Kỳ hạn</th><th>USD</th><th colspan=8>VND</th></tr>
<tr><td>1T</td><td rowspan=3>0,00</td><td>4,00</td><td></td><td></td><td>3,95</td><td>4,20</td><td>4,10</td><td>4,05</td><td>4,00</td></tr>
<tr><td>2T</td><td>4,00</td><td></td><td>3,95</td><td>3,90</td><td>4,20</td><td>4,10</td><td>4,05</td><td>4,00</td></tr>
<tr><td>12T</td><td>4,80</td><td>4,70</td><td>4,65</td><td>4,55</td><td>5,00</td><td>4,90</td><td>4,85</td><td>4,80</td></tr>
<tr><td>13T</td><td>4,90*</td><td>4,80</td><td>4,75</td><td>4,65</td><td>5,10</td><td>5,00</td><td>4,95</td><td>4,90</td></tr>
</table>
<h3>Tiền gửi Online (LCK)</h3>
<table>
<tr><th>Số tiền</th><th>1-3 tuần</th><th>1 tháng</th><th>2 tháng</th><th>3 tháng</th><th>6 tháng</th><th>9 tháng</th><th>12 tháng</th></tr>
<tr><td>&lt; 200</td><td>0,50</td><td>4,40</td><td>4,40</td><td>4,40</td><td>4,40</td><td>4,60</td><td>5,20</td></tr>
<tr><td>200 - 1000</td><td>0,50</td><td>4,45</td><td>4,45</td><td>4,45</td><td>4,45</td><td>4,65</td><td>5,25</td></tr>
</table>
"""


class AcbPage(unittest.TestCase):
    def test_reads_counter_and_online_rates(self):
        terms = {t["term"]: t for t in emailer.parse_acb_rate_tables(BeautifulSoup(ACB_HTML, "html.parser"))}
        self.assertEqual(terms["1 tháng"], {"term": "1 tháng", "counter": "4.00%", "online": "4.40%"})
        self.assertEqual(terms["2 tháng"]["counter"], "4.00%")
        self.assertEqual(terms["12 tháng"], {"term": "12 tháng", "counter": "4.80%", "online": "5.20%"})
        self.assertEqual(terms["13 tháng"]["counter"], "4.90%")
        self.assertEqual(terms["13 tháng"]["online"], "-")
        self.assertEqual(terms["6 tháng"], {"term": "6 tháng", "counter": "-", "online": "4.40%"})


class TwentyFourHMoneyFallback(unittest.TestCase):
    def test_official_success_is_used_as_is(self):
        data = {"as_of": "2026-12-18", "terms": []}
        self.assertIs(emailer.fetch_with_24hmoney_fallback("HDBank", lambda: data), data)

    def test_falls_back_when_official_fails(self):
        def broken():
            raise RuntimeError("PdfStreamError")
        fallback = {"as_of": "12/2026", "terms": [{"term": "1 Tháng", "counter": "3.5%", "online": "4.2%"}]}
        with mock.patch.object(emailer, "fetch_bank_all_rates", return_value=fallback) as f:
            data = emailer.fetch_with_24hmoney_fallback("HDBank", broken)
        f.assert_called_once_with("hdbank")
        self.assertIn("24hmoney.vn", data["as_of"])
        self.assertEqual(data["terms"], [{"term": "1 Tháng", "counter": "3.50%", "online": "4.20%"}])

    def test_both_failing_reports_both_errors(self):
        def broken():
            raise RuntimeError("official broke")
        with mock.patch.object(emailer, "fetch_bank_all_rates", side_effect=RuntimeError("404")):
            with self.assertRaises(RuntimeError) as ctx:
                emailer.fetch_with_24hmoney_fallback("VPBank", broken)
        self.assertIn("official broke", str(ctx.exception))
        self.assertIn("404", str(ctx.exception))

    def test_24hmoney_dash_stays_a_dash(self):
        html = "<table><tr><td>Kỳ hạn</td><td>Lãi suất</td></tr><tr><td>9 Tháng</td><td>-</td></tr><tr><td>1 Tháng</td><td>4.2</td></tr></table>"
        rates = emailer._parse_rate_table(BeautifulSoup(html, "html.parser").table)
        self.assertEqual(rates, {"9 Tháng": "-", "1 Tháng": "4.2%"})


class TechcombankCd(unittest.TestCase):
    def test_reference_table_three_month_row(self):
        text = ("reference yield table Holding period Private Priority Inspire Others "
                "<15 days 0.5% 0.5% 0.5% 0.5% 3 months -< 6 months 8.10% 7.80% 7.40% 7.00% "
                "6 months 8.10% 7.90% 7.50% 7.10%")
        self.assertEqual(emailer.tcb_cd_reference_table_rates(text), ["8.10", "7.80", "7.40", "7.00"])
        self.assertEqual(emailer.tcb_cd_reference_table_rates("no table here"), [])


class TradingEconomicsDeposit(unittest.TestCase):
    def _fetch(self, body):
        resp = mock.Mock(text=f"<html><body><p>{body}</p></body></html>", encoding="utf-8")
        resp.raise_for_status = lambda: None
        with mock.patch.object(emailer.requests, "get", return_value=resp), \
                mock.patch.object(emailer, "fix_encoding", lambda r: None):
            return emailer.fetch_te_deposit_rate("united-states")

    def test_old_sentence_still_parses(self):
        self.assertEqual(self._fetch("Deposit Interest Rate in Vietnam remained unchanged at 4.75 percent in 2024.")["rate"], "4.75%")

    def test_failure_includes_page_snippet(self):
        with self.assertRaises(RuntimeError) as ctx:
            self._fetch("Nothing useful about deposits here.")
        self.assertIn("Page text sample", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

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


class FakeResponse:
    def __init__(self, payload, status=200, text=""):
        self._payload = payload
        self.status_code = status
        self.text = text

    def json(self):
        return self._payload


class FredAndEmptyTerms(unittest.TestCase):
    def test_fred_skips_missing_dot_values(self):
        payload = {"observations": [
            {"date": "2026-12-20", "value": "."},
            {"date": "2026-12-19", "value": "3.75"},
        ]}
        with mock.patch.object(emailer, "FRED_API_KEY", "k"), \
                mock.patch.object(emailer.requests, "get", return_value=FakeResponse(payload)) as get:
            self.assertEqual(emailer.fetch_fed_rate(), {"rate": "3.75%", "as_of": "2026-12-19"})
        # The key travels in params, not in the URL an error message would show.
        self.assertNotIn("api_key", get.call_args.args[0])
        self.assertEqual(get.call_args.kwargs["params"]["series_id"], "DFEDTARU")

    def test_fred_http_error_does_not_leak_key(self):
        with mock.patch.object(emailer, "FRED_API_KEY", "secretkey123"), \
                mock.patch.object(emailer.requests, "get", return_value=FakeResponse({}, status=400)):
            with self.assertRaises(RuntimeError) as ctx:
                emailer.fetch_fred_latest("NDR12MCD")
        self.assertNotIn("secretkey123", str(ctx.exception))

    def test_us_deposit_uses_fred_cd_rate(self):
        payload = {"observations": [{"date": "2026-11-17", "value": "1.89"}]}
        with mock.patch.object(emailer, "FRED_API_KEY", "k"), \
                mock.patch.object(emailer.requests, "get", return_value=FakeResponse(payload)) as get, \
                mock.patch.object(emailer, "fetch_te_deposit_rate") as te:
            self.assertEqual(emailer.fetch_us_deposit_rate(), {"rate": "1.89%", "as_of": "2026-11-17"})
        self.assertEqual(get.call_args.kwargs["params"]["series_id"], emailer.US_DEPOSIT_FRED_SERIES)
        te.assert_not_called()

    def test_us_deposit_falls_back_to_tradingeconomics(self):
        with mock.patch.object(emailer, "FRED_API_KEY", ""), \
                mock.patch.object(emailer, "fetch_fred_csv_latest", side_effect=RuntimeError("csv down")), \
                mock.patch.object(emailer, "fetch_te_deposit_rate",
                                  return_value={"rate": "0.50%", "as_of": "2025"}) as te:
            self.assertEqual(emailer.fetch_us_deposit_rate()["rate"], "0.50%")
        te.assert_called_once_with("united-states")

    def test_us_deposit_error_names_both_sources(self):
        with mock.patch.object(emailer, "FRED_API_KEY", ""), \
                mock.patch.object(emailer, "fetch_fred_csv_latest", side_effect=RuntimeError("csv down")), \
                mock.patch.object(emailer, "fetch_te_deposit_rate", side_effect=RuntimeError("no page")):
            with self.assertRaises(RuntimeError) as ctx:
                emailer.fetch_us_deposit_rate()
        self.assertIn("csv down", str(ctx.exception))
        self.assertIn("no page", str(ctx.exception))

    def test_drop_empty_terms(self):
        terms = [
            {"term": "6 Tháng", "counter": "4.90%", "online": "5.00%"},
            {"term": "9 Tháng", "counter": "-", "online": "-"},
            {"term": "1 tháng", "counter": "-", "online": "4.50%"},
        ]
        self.assertEqual([t["term"] for t in emailer.drop_empty_terms(terms)], ["6 Tháng", "1 tháng"])


FRED_CSV = """observation_date,DFEDTARU
2026-12-17,4.25
2026-12-18,4.25
2026-12-19,4.00
2026-12-20,.
2026-12-21,
"""


class FredWithoutKey(unittest.TestCase):
    def test_parse_csv_takes_newest_numeric_row(self):
        self.assertEqual(emailer.parse_fred_csv(FRED_CSV, "DFEDTARU"),
                         {"rate": "4.00%", "as_of": "2026-12-19"})

    def test_parse_csv_old_date_header(self):
        text = "DATE,NDR12MCD\n2026-10-01,1.92\n2026-11-01,1.89\n"
        self.assertEqual(emailer.parse_fred_csv(text, "NDR12MCD"),
                         {"rate": "1.89%", "as_of": "2026-11-01"})

    def test_parse_csv_without_numbers_raises(self):
        with self.assertRaises(RuntimeError):
            emailer.parse_fred_csv("observation_date,X\n2026-12-20,.\n", "X")
        with self.assertRaises(RuntimeError):
            emailer.parse_fred_csv("<html>error</html>", "X")

    def test_no_key_reads_public_csv(self):
        with mock.patch.object(emailer, "FRED_API_KEY", ""), \
                mock.patch.object(emailer.requests, "get",
                                  return_value=FakeResponse({}, text=FRED_CSV)) as get:
            self.assertEqual(emailer.fetch_fed_rate(), {"rate": "4.00%", "as_of": "2026-12-19"})
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], emailer.FRED_CSV_URL)
        self.assertEqual(get.call_args.kwargs["params"]["id"], "DFEDTARU")
        self.assertNotIn("api_key", get.call_args.kwargs["params"])

    def test_api_failure_falls_back_to_csv(self):
        responses = [FakeResponse({}, status=400), FakeResponse({}, text=FRED_CSV)]
        with mock.patch.object(emailer, "FRED_API_KEY", "secretkey123"), \
                mock.patch.object(emailer.requests, "get", side_effect=responses) as get:
            self.assertEqual(emailer.fetch_fred_latest("DFEDTARU")["rate"], "4.00%")
        self.assertEqual(get.call_count, 2)
        self.assertNotIn("api_key", get.call_args.kwargs["params"])

    def test_fed_rate_falls_back_to_new_york_fed(self):
        nyfed = {"refRates": [{"effectiveDate": "2026-12-17", "type": "EFFR", "percentRate": 4.14,
                               "targetRateFrom": 4.0, "targetRateTo": 4.25}]}
        with mock.patch.object(emailer, "fetch_fred_latest", side_effect=RuntimeError("fred down")), \
                mock.patch.object(emailer.requests, "get", return_value=FakeResponse(nyfed)) as get:
            self.assertEqual(emailer.fetch_fed_rate(), {"rate": "4.25%", "as_of": "2026-12-17"})
        self.assertEqual(get.call_args.args[0], emailer.NYFED_EFFR_URL)

    def test_fed_rate_error_names_both_sources(self):
        with mock.patch.object(emailer, "fetch_fred_latest", side_effect=RuntimeError("fred down")), \
                mock.patch.object(emailer.requests, "get", return_value=FakeResponse({}, status=503)):
            with self.assertRaises(RuntimeError) as ctx:
                emailer.fetch_fed_rate()
        self.assertIn("fred down", str(ctx.exception))
        self.assertIn("NY Fed", str(ctx.exception))

    def test_us_deposit_without_key_uses_csv(self):
        text = "observation_date,NDR12MCD\n2026-11-01,1.89\n"
        with mock.patch.object(emailer, "FRED_API_KEY", ""), \
                mock.patch.object(emailer.requests, "get", return_value=FakeResponse({}, text=text)), \
                mock.patch.object(emailer, "fetch_te_deposit_rate") as te:
            self.assertEqual(emailer.fetch_us_deposit_rate(), {"rate": "1.89%", "as_of": "2026-11-01"})
        te.assert_not_called()


class CollectRatesWiring(unittest.TestCase):
    def test_us_row_and_empty_terms(self):
        ok = lambda: {"rate": "1%", "as_of": "x"}  # noqa: E731
        bank = lambda: {"as_of": "x", "terms": [  # noqa: E731
            {"term": "1 Tháng", "counter": "4.00%", "online": "4.50%"},
            {"term": "9 Tháng", "counter": "-", "online": "-"},
        ]}
        with mock.patch.object(emailer, "FETCHERS", [(n, ok) for n, _ in emailer.FETCHERS]), \
                mock.patch.object(emailer, "COMMERCIAL_BANK_FETCHERS", [("HDBank", bank)]), \
                mock.patch.object(emailer, "SPECIAL_PRODUCT_FETCHERS", []), \
                mock.patch.object(emailer, "fetch_us_deposit_rate", return_value={"rate": "1.89%", "as_of": "y"}), \
                mock.patch.object(emailer, "fetch_te_deposit_rate", return_value={"rate": "2%", "as_of": "z"}), \
                mock.patch.object(emailer, "_load_te_cache", return_value={}), \
                mock.patch.object(emailer, "_save_te_cache"):
            results = emailer.collect_rates()
        self.assertEqual(results["central_banks"]["US Federal Reserve"]["deposit"]["rate"], "1.89%")
        self.assertEqual(results["central_banks"]["Bank of Japan"]["deposit"]["rate"], "2%")
        self.assertEqual([t["term"] for t in results["commercial_banks"]["HDBank"]["terms"]], ["1 Tháng"])

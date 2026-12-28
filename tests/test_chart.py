"""The rate history and the chart drawn from it."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import interest_rate_emailer as bot  # noqa: E402


def results(fed="4.25%", banks=None):
    ok = {"ok": True, "as_of": "2026-12-20"}
    terms = banks or {"BIDV": "5.40%", "ACB": "5.20%"}
    return {
        "central_banks": {"US Federal Reserve": {"policy": {**ok, "rate": fed}, "deposit": {"ok": False, "error": "x"}}},
        "commercial_banks": {name: {"ok": True, "as_of": "today", "terms": [{"term": "6 Tháng", "counter": "1%", "online": "1%"},
                                                          {"term": "12 Tháng", "counter": "4%", "online": rate}]}
                             for name, rate in terms.items()},
        "special_products": {},
    }


class HistoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)

    def day(self, days_ago):
        return (bot.now_vn() - timedelta(days=days_ago)).date().isoformat()

    def history(self, *rows):
        with open(bot.RATE_HISTORY_FILE, "w") as f:
            f.write("date,name,rate\n" + "".join(f'{self.day(ago)},"{name}",{rate}\n' for ago, name, rate in rows))

    def test_rate_number(self):
        self.assertEqual(bot.rate_number("5,4%"), 5.4)
        self.assertEqual(bot.rate_number("4.25% - 4.50%"), 4.5)
        self.assertIsNone(bot.rate_number("N/A"))

    def test_only_changes_are_stored_and_a_failed_source_holds(self):
        self.history((9, "US Federal Reserve, policy", 4.5), (9, "BIDV, 12-month", 5.4), (9, "Old Bank, 12-month", 6))
        history = bot.update_rate_history(results())
        self.assertEqual([v for _, v in history["US Federal Reserve, policy"]], [4.5, 4.25])
        self.assertEqual([v for _, v in history["BIDV, 12-month"]], [5.4])
        self.assertEqual([v for _, v in history["Old Bank, 12-month"]], [6.0])
        self.assertNotIn("US Federal Reserve, deposit", history)
        self.assertEqual(bot.load_rate_history(), history)

    def test_chart_shows_what_moved(self):
        self.history((9, "US Federal Reserve, policy", 4.5), (9, "BIDV, 12-month", 5.0), (9, "ACB, 12-month", 5.2))
        chart = bot.history_chart(bot.update_rate_history(results()))
        self.assertEqual([t.split(":")[0] for t in chart["text"]],
                         ["- Average, 12-month deposit", "- BIDV, 12-month", "- US Federal Reserve, policy"])
        self.assertIn("5.30%, ▲ +0.20 pts", chart["text"][0])

    def test_average_ignores_banks_added_later(self):
        self.history((9, "BIDV, 12-month", 5.0), (3, "ACB, 12-month", 9.0))
        self.assertEqual([v for _, v in bot.average_series(bot.load_rate_history())], [5.0])

    def test_online_and_counter_rates_are_separate_lines(self):
        # MB Bank's own page has counter rates only: its counter rate gets a
        # line of its own and the online line holds, instead of a fake cut.
        self.history((9, "MB Bank, 12-month", 6.3), (9, "BIDV, 12-month", 5.4))
        res = results(banks={"BIDV": "5.40%", "MB Bank": "-"})
        res["commercial_banks"]["MB Bank"]["terms"][1]["counter"] = "5,70%"
        history = bot.update_rate_history(res)
        self.assertEqual([v for _, v in history["MB Bank, 12-month"]], [6.3])
        self.assertEqual([v for _, v in history["MB Bank, 12-month counter"]], [5.7])
        self.assertEqual([v for _, v in bot.average_series(history)], [5.85])  # online lines only

    def test_page_names_are_vietnamese(self):
        self.assertEqual(bot.page_name("MB Bank, 12-month counter"), "MB Bank, 12 tháng tại quầy")
        self.assertEqual(bot.page_name("MB Bank, 12-month"), "MB Bank, 12 tháng online")
        self.assertEqual(bot.page_name("US Federal Reserve, policy"), "US Federal Reserve, lãi suất điều hành")

    def test_nothing_moved(self):
        self.history((9, "BIDV, 12-month", 5.4), (9, "ACB, 12-month", 5.2))
        chart = bot.history_chart(bot.load_rate_history())
        self.assertIsNone(chart["png"])
        self.assertIn("None of the 2 tracked rates has changed", chart["html"])

    def test_first_run_then_a_change(self):
        with mock.patch.multiple(bot, GMAIL_ADDRESS="a@example.com", GMAIL_APP_PASSWORD="x",
                                 INTEREST_RATE_RECIPIENT="b@example.com"), \
                mock.patch.object(bot, "collect_rates", return_value=results()), \
                mock.patch.object(bot.botkit, "send_email") as send, contextlib.redirect_stdout(io.StringIO()):
            bot.cmd_generate()
            with open(bot.EMAIL_HTML_FILE) as f:
                self.assertIn("Not enough history", f.read())
            self.history((9, "US Federal Reserve, policy", 4.5))
            bot.cmd_generate()
            bot.cmd_send()
        self.assertEqual([p["Content-ID"] for p in send.call_args[0][0].walk() if p.get_content_type() == "image/png"],
                         ["<ratechart>"])


if __name__ == "__main__":
    unittest.main()

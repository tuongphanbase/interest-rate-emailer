"""Offline tests for the Dec 22 2026 readers of HDBank, TPBank, MB Bank and
VPBank's own pages. The page snippets copy the layout of each bank's real
page as it was seen on Dec 22 2026 (numbers shortened)."""
import os
import sys
import unittest

from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_settings import load  # noqa: E402

emailer = load()

TPBANK_HTML = """
<div id="tab-1"><h6>Biểu lãi suất tiền gửi dành cho Khách hàng Cá nhân</h6>
<table><thead><tr><th>KÌ HẠN</th><th>TIẾT KIỆM TRƯỜNG AN LỘC</th><th>TIẾT KIỆM ĐIỆN TỬ</th>
<th>TIẾT KIỆM TÍNH LÃI CUỐI KỲ</th></tr></thead><tbody>
<tr><td>1 THÁNG</td><td></td><td>4.75</td><td>4.10</td></tr>
<tr><td>3 THÁNG</td><td>4.10</td><td>4.75</td><td>4.10</td></tr>
<tr><td>12 THÁNG</td><td>5.30</td><td>5.50</td><td></td></tr>
</tbody></table>
<table><tr><td>Kỳ hạn</td><td>Lãi suất</td></tr><tr><td>6 tháng đầu</td><td>4.90</td></tr></table>
</div>
"""

MB_HTML = """
<p>Ngân hàng TMCP Quân đội (MB) gửi quý khách hàng Biểu lãi suất huy động vốn có hiệu lực từ ngày 21-10-2026</p>
<table><tr><td>Hạn mức vay</td><td>Thời gian vay</td></tr><tr><td>10 tỷ</td><td>15 năm</td></tr></table>
<table>
<tr><td>Kỳ hạn</td><td>Số tiền dưới 1 tỷ VND</td><td>Số tiền từ trên 1 tỷ VND</td></tr>
<tr><td>Lãi trả sau (%/năm)</td><td>Lãi trả trước (%/năm)</td><td>Lãi trả hàng tháng (%/năm)</td>
<td>Lãi trả sau (%/năm)</td><td>Lãi trả trước (%/năm)</td><td>Lãi trả hàng tháng (%/năm)</td></tr>
<tr><td>KKH</td><td>0.05%</td><td></td><td></td><td>0.05%</td><td></td><td></td></tr>
<tr><td>01 tuần</td><td>0.50%</td><td></td><td></td><td>0.50%</td><td></td><td></td></tr>
<tr><td>01 tháng</td><td>3.70%</td><td>3.68%</td><td></td><td>3.90%</td><td>3.88%</td><td></td></tr>
<tr><td>12 tháng</td><td>5.70%</td><td>5.39%</td><td>5.55%</td><td>5.80%</td><td>5.48%</td><td>5.65%</td></tr>
</table>
<table>
<tr><td>Kỳ hạn</td><td>Số tiền dưới 1 tỷ VND</td><td>Số tiền từ trên 1 tỷ VND</td></tr>
<tr><td>01 tháng</td><td>3.80%</td><td>3.78%</td><td></td><td>4.00%</td><td>3.98%</td><td></td></tr>
</table>
"""

VPBANK_DOCS_HTML = """
<h4>Biểu lãi suất huy động dành cho KHCN cập nhật từ ngày 02/11/2026</h4>
<a href="/-/media/vpbank-latest/tai-lieu-bieu-mau/lai-suat-huy-dong/khcn/2026/Bieu-lai-suat-02-11-2026.pdf">
Biểu lãi suất huy động dành cho KHCN cập nhật từ ngày 02/11/2026</a>
<a href="/-/media/vpbank-latest/tai-lieu-bieu-mau/lai-suat-huy-dong/khcn/2026/2.-20261126-Phu-luc-BLS-niem-yet.pdf">
Biểu lãi suất huy động dành cho KHCN cập nhật từ ngày 26/11/2026</a>
<a href="/-/media/vpbank-latest/tai-lieu-bieu-mau/bieu-mau/khcn/2026/Mau.pdf">Mẫu</a>
"""

VPBANK_PDF_TEXT = """BIỂU LÃI SUẤT HUY ĐỘNG VỐN BẰNG VND
DÀNH CHO KHÁCH HÀNG CÁ NHÂN
(Áp dụng từ ngày 26/11/2026)
1. Tiết kiệm thường/Tiền gửi có kỳ hạn lĩnh lãi cuối kỳ tại Quầy và Online
• Tại quầy
Kỳ Hạn
Mức tiền
1-3
tuần 1T 2T 3T 6T 12T 36T
< 1 tỷ 4.45 4.45 4.65 6.30 6.40 5.30
1 tỷ - < 3 tỷ 4.45 4.45 4.65 6.30 6.40 5.30
3 tỷ - < 10 tỷ 0.40 4.45 4.45 4.65 6.30 6.40 5.30
• Kênh Online
Kỳ Hạn
Mức tiền
1-3
tuần 1T 2T 3T 6T 12T 36T
< 1 tỷ 0.40 4.65 4.65 4.65 6.50 6.60 5.50
1 tỷ - < 3 tỷ 4.65 4.65 4.65 6.50 6.60 5.50
2. Tiết kiệm/Tiền gửi có kỳ hạn trả lãi trước tại Quầy và Online
< 1 tỷ 9.99 9.99 9.99 9.99 9.99 9.99
"""


class FakeResponse:
    def __init__(self, content, status=200, content_type="application/pdf"):
        self.content = content
        self.status_code = status
        self.headers = {"content-type": content_type}


def soup(html):
    return BeautifulSoup(html, "html.parser")


class TpbankPage(unittest.TestCase):
    def test_reads_counter_and_online_columns(self):
        terms = emailer.parse_tpbank_rate_table(soup(TPBANK_HTML))
        self.assertEqual(terms, [
            {"term": "1 tháng", "counter": "4.10%", "online": "4.75%"},
            {"term": "3 tháng", "counter": "4.10%", "online": "4.75%"},
            {"term": "12 tháng", "counter": "-", "online": "5.50%"},
        ])

    def test_decomposed_accents(self):
        # TPBank's real page writes its column names with decomposed accents.
        import unicodedata
        html = unicodedata.normalize("NFD", TPBANK_HTML)
        self.assertEqual(len(emailer.parse_tpbank_rate_table(soup(html))), 3)

    def test_no_table_gives_empty(self):
        self.assertEqual(emailer.parse_tpbank_rate_table(soup("<p>Lãi suất</p>")), [])


TPBANK_PAGE_SCRIPT = """
<script>
$('.tab-sidebar-menu li:eq(0)').addClass('current');
var path='/tpbank_data/sa-website/ty-gia-lai-suat-cong-cu-tinh-toan/lai-xuat/danh-cho-khach-hang-ca-nhan';
var fullPath = "/wps/wcm/connect"+path+"?source=library&srv=cmpnt&cmpntid=c3723702-cc5e-43bc-8123-867223571d0a";
$('#tab-1').load(fullPath );
</script>
"""


class TpbankTableAddress(unittest.TestCase):
    def test_address_from_page_script(self):
        self.assertEqual(
            emailer.tpbank_table_url(TPBANK_PAGE_SCRIPT),
            "https://tpb.vn/wps/wcm/connect/tpbank_data/sa-website/ty-gia-lai-suat-cong-cu-tinh-toan/"
            "lai-xuat/danh-cho-khach-hang-ca-nhan?source=library&srv=cmpnt"
            "&cmpntid=c3723702-cc5e-43bc-8123-867223571d0a")

    def test_no_script_gives_none(self):
        self.assertIsNone(emailer.tpbank_table_url("<html></html>"))


class MbBankPage(unittest.TestCase):
    def test_reads_first_vnd_table_under_1_billion(self):
        terms = emailer.parse_mb_rate_table(soup(MB_HTML))
        self.assertEqual(terms, [
            {"term": "1 tháng", "counter": "3.70%", "online": "-"},
            {"term": "12 tháng", "counter": "5.70%", "online": "-"},
        ])

    def test_effective_date(self):
        text = soup(MB_HTML).get_text(" ", strip=True)
        self.assertEqual(emailer._vn_date(text, r"hiệu lực từ ngày"), "2026-10-21")


class VpbankSheet(unittest.TestCase):
    def test_picks_newest_personal_sheet(self):
        url = emailer.pick_vpbank_rate_sheet(soup(VPBANK_DOCS_HTML), "https://www.vpbank.com.vn/tai-lieu-bieu-mau")
        self.assertEqual(url, "https://www.vpbank.com.vn/-/media/vpbank-latest/tai-lieu-bieu-mau/"
                              "lai-suat-huy-dong/khcn/2026/2.-20261126-Phu-luc-BLS-niem-yet.pdf")

    def test_reads_under_1_billion_row_of_both_channels(self):
        terms = emailer.parse_vpbank_rate_sheet(VPBANK_PDF_TEXT)
        by_term = {t["term"]: (t["counter"], t["online"]) for t in terms}
        self.assertEqual(by_term["1 tháng"], ("4.45%", "4.65%"))
        self.assertEqual(by_term["12 tháng"], ("6.40%", "6.60%"))
        self.assertEqual(by_term["36 tháng"], ("5.30%", "5.50%"))
        self.assertNotIn("9.99%", str(terms))
        self.assertEqual(emailer._vn_date(VPBANK_PDF_TEXT, r"từ ngày"), "2026-11-26")

    def test_unreadable_sheet_raises(self):
        with self.assertRaises(RuntimeError):
            emailer.parse_vpbank_rate_sheet("nothing here")

    def test_sheet_drawn_as_pictures_is_named(self):
        # The 26/11/2026 sheet: pypdf finds only bullet characters.
        with self.assertRaises(RuntimeError) as ctx:
            emailer.parse_vpbank_rate_sheet(" \n \n\uf0b7 \n\uf0b7 \n \n")
        self.assertIn("pictures", str(ctx.exception))


FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
OCR_EXPECTED = {
    "1 tháng": ("4.45%", "4.65%"), "6 tháng": ("6.30%", "6.50%"), "12 tháng": ("6.40%", "6.60%"),
    "15 tháng": ("6.40%", "7.10%"), "24 tháng": ("6.40%", "6.60%"), "36 tháng": ("5.30%", "5.50%"),
}


def saved_vpbank_pdf():
    """VPBank's 26/11/2026 sheet as Check sources saved it, or None."""
    import gzip
    import json
    folder = os.path.join(FIXTURES, "sources")
    with open(os.path.join(folder, "manifest.json")) as f:
        responses = json.load(f)["responses"]
    for key, entry in responses.items():
        if "vpbank" in key and key.endswith(".pdf"):
            with gzip.open(os.path.join(folder, entry["file"])) as f:
                return f.read()
    return None


class VpbankOcr(unittest.TestCase):
    """The 26/11/2026 sheet draws its tables as pictures. Numbers checked
    by eye against the sheet."""

    def check(self, terms):
        self.assertEqual(len(terms), 17)
        by_term = {t["term"]: (t["counter"], t["online"]) for t in terms}
        for term, rates in OCR_EXPECTED.items():
            self.assertEqual(by_term[term], rates, term)

    def test_saved_ocr_words(self):
        import gzip
        with gzip.open(os.path.join(FIXTURES, "vpbank_sheet_20261126_ocr.tsv.gz"), "rt") as f:
            self.check(emailer.parse_vpbank_ocr(f.read()))

    @unittest.skipUnless(__import__("shutil").which("tesseract") and __import__("shutil").which("pdftoppm"),
                         "tesseract-ocr / poppler-utils not installed")
    def test_saved_pdf_end_to_end(self):
        pdf = saved_vpbank_pdf()
        if pdf is None:
            self.skipTest("no saved VPBank sheet")
        self.check(emailer.parse_vpbank_ocr(emailer.ocr_pdf_first_page(pdf)))

    def test_wrong_layout_raises(self):
        with self.assertRaises(RuntimeError):
            emailer.parse_vpbank_ocr("level\tpage_num\n")

    def test_misread_digit_is_caught_by_24hmoney(self):
        ours = [{"term": "6 tháng", "counter": "8.30%", "online": "6.50%"}]
        ref = [{"term": "6 Tháng", "counter": "6.20%", "online": "6.20%"}]
        with self.assertRaises(RuntimeError):
            emailer.check_against_24hmoney(ours, ref)

    def test_small_difference_passes(self):
        ours = [{"term": "12 tháng", "counter": "6.40%", "online": "6.60%"}]
        ref = [{"term": "12 Tháng", "counter": "6.20%", "online": "6.20%"}, {"term": "9 Tháng", "counter": "-"}]
        self.assertEqual(emailer.check_against_24hmoney(ours, ref), 2)


class BlockedDownload(unittest.TestCase):
    def test_hdbank_block_page_is_named(self):
        body = (b'{\n  "error": "SEC-LIVE-CF-403",\n  "httpstatus": "403",\n'
                b'  "message": "Blocked by HDBank Security"\n}')
        with self.assertRaises(emailer.SourceBlockedError) as ctx:
            emailer.pdf_text_from_response(FakeResponse(body, content_type="application/json"), "HDBank")
        self.assertIn("HDBank site blocked", str(ctx.exception))

    def test_html_page_is_not_a_pdf(self):
        with self.assertRaises(RuntimeError) as ctx:
            emailer.pdf_text_from_response(FakeResponse("<!DOCTYPE html><html>Lãi suất</html>".encode(),
                                                        content_type="text/html"), "TPBank")
        self.assertIn("not a PDF", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, emailer.SourceBlockedError)


if __name__ == "__main__":
    unittest.main()

import unittest
from trade_hub.parser import parse_message


class ParserTests(unittest.TestCase):
    def test_btc_log_signal(self):
        text = """🟢 سیگنال خودکار
🟢 🟢 🟢 🟡 🔴 🔴 | PF_INJUSD | تغییر روزانه: -4.66% | ساعتی: +0.40% | ستاپ BUY
📌 ستاپ معاملاتی BUY
قیمت ورود: 5.053
حد ضرر: 4.938
حد سود: 5.45596068 (+7.97%)"""
        parsed = parse_message(text, 123, "-1001", 1700000000)
        self.assertEqual(parsed["symbol"], "PF_INJUSD")
        self.assertEqual(parsed["direction"], "BUY")
        self.assertEqual(parsed["entry"], 5.053)

    def test_portfolio_report_is_not_order(self):
        text = """🟢 🟢🟢 PF_BNBUSD | امتیاز: ناموجود/100
ورود: 463.54
🟥 حد ضرر: لمس شد (2027-01-01 18:04:03)
────────────────
🟢 🟢🟢 PF_INJUSD
ورود: 5.053
🟥 حد ضرر: لمس نشده
🟩 حد سود: لمس نشده"""
        parsed = parse_message(text, 124, "-1001", 1700000000)
        self.assertEqual(parsed["kind"], "portfolio_report")
        self.assertTrue(parsed["rows"][0]["stop_touched"])

    def test_invalid_buy_levels_rejected(self):
        text = """PF_INJUSD | ستاپ BUY
قیمت ورود: 5
حد ضرر: 5.2
حد سود: 6"""
        self.assertIsNone(parse_message(text))


if __name__ == "__main__":
    unittest.main()

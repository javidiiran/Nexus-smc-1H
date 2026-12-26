import unittest

from main import (
    build_engine1_report,
    build_entry_report,
    build_market_state_change_report,
    build_telegram_report,
    format_asset_summary,
)


class ReportHeaderOrderTests(unittest.TestCase):
    def setUp(self):
        self.btc = {
            "daily_trend": {"direction": "bearish", "trend_stage": "persistent"},
            "regime_analysis": {"timeframes": {
                "4h": {"direction": "bullish", "stage": "middle"},
                "1h": {"direction": "bearish", "stage": "early"},
            }},
            "four_hour_trend": {"direction": "bullish", "trend_stage": "persistent"},
        }
        self.gate = {
            "active": True, "direction": "bullish", "timeframe": "1h",
            "stage": "early", "stage_fa": "ابتدای روند",
        }
        self.context = {
            "btc": self.btc,
            "btc_gate": self.gate,
            "market": {},
            "assets": {},
            "leaders": [],
        }

    def assert_header_order(self, report):
        lines = report.splitlines()
        self.assertIn("جهت مجاز نهایی برای کل فهرست: صعودی", lines[0])
        self.assertIn("مجوز یک‌ساعته BTC: فعال", lines[0])
        self.assertIn("روند روزانه BTC: نزولی | مرحله: میانهٔ روند", lines[1])
        self.assertIn("روند چهارساعته BTC: صعودی | مرحله: میانهٔ روند", lines[2])
        self.assertIn("روند یک‌ساعته BTC: نزولی | مرحله: ابتدای روند", lines[3])

    def test_asset_rows_double_direction_circle_only_on_wrong_side_of_logreg(self):
        buy_below = format_asset_summary({
            "symbol": "PF_BUYUSD", "direction": "bullish",
            "asset_1h_log_regression_midline": {"candle_position": "below"},
        })
        buy_above = format_asset_summary({
            "symbol": "PF_BUYUSD", "direction": "bullish",
            "asset_1h_log_regression_midline": {"candle_position": "above"},
        })
        sell_above = format_asset_summary({
            "symbol": "PF_SELLUSD", "direction": "bearish",
            "asset_1h_log_regression_midline": {"candle_position": "above"},
            "daily_directional_top_10": True,
        })
        sell_below = format_asset_summary({
            "symbol": "PF_SELLUSD", "direction": "bearish",
            "asset_1h_log_regression_midline": {"candle_position": "below"},
            "daily_directional_top_10": False,
        })
        self.assertIn("🟢🟢 PF_BUYUSD", buy_below)
        self.assertIn("🟢 PF_BUYUSD", buy_above)
        self.assertNotIn("🟢🟢 PF_BUYUSD", buy_above)
        self.assertIn("🔴🔴🟣 PF_SELLUSD", sell_above)
        self.assertIn("🔴 PF_SELLUSD", sell_below)
        self.assertNotIn("🟣", sell_below)

    def test_all_report_types_start_with_permission_then_btc_trends(self):
        reports = [
            build_engine1_report(self.context),
            build_market_state_change_report("range", self.context, {}),
            build_telegram_report(
                {"universe_count": 0, "eligible_count": 0, "selected_top_20": [],
                 "btc_gate": self.gate},
                market_context=self.context,
            ),
            build_entry_report(
                {"candidate_count": 0, "setup_ready_count": 0, "plans": []},
                market_context=self.context,
            ),
        ]
        for report in reports:
            with self.subTest(report=report[:80]):
                self.assert_header_order(report)


if __name__ == "__main__":
    unittest.main()

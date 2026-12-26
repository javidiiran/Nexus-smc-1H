import unittest

from main import build_entry_report, build_market_context_header, build_market_state_change_report, build_telegram_report, format_market_asset_summary, format_asset_summary


class ReportingRegressionTests(unittest.TestCase):
    def test_directional_daily_top10_uses_purple_dot_only_when_aligned(self):
        marked = format_asset_summary({
            "symbol": "PF_TESTUSD", "direction": "bearish",
            "daily_directional_top_10": True, "daily_return_24h_pct": -12.0,
            "hourly": {"return_1h_pct": -0.5},
            "technical_rating": {"ratings": {}},
        })
        unmarked = format_asset_summary({
            "symbol": "PF_OTHERUSD", "direction": "bullish",
            "daily_directional_top_10": False, "daily_return_24h_pct": 1.0,
            "hourly": {"return_1h_pct": 0.5},
            "technical_rating": {"ratings": {}},
        })
        self.assertIn("🔴🟣 PF_TESTUSD", marked)
        self.assertIn("🟢 PF_OTHERUSD", unmarked)
        self.assertNotIn("🟣", unmarked)

    def test_entry_report_distinguishes_smc_permission_from_model_b_trend(self):
        report = build_entry_report({
            "plans": [{
                "symbol": "PF_TESTUSD", "direction": "bearish",
                "status": "waiting_confirmation",
                "15m_trigger": {}, "5m_alignment": {}, "1m_macd_alignment": {},
            }],
            "btc_gate": {"active": True, "direction": "bearish", "timeframe": "30m"},
        }, market_context={"btc": {"regime_analysis": {"timeframes": {
            "1h": {"direction": "bullish", "stage": "developing"},
        }}}})
        self.assertIn("جهت مجاز BTC از SMC 30M: نزولی", report)
        self.assertIn("روند Model B یک‌ساعته BTC: صعودی", report)

    def test_high_score_warning_is_embedded_once_in_engine2_report(self):
        ranked = {
            "generated_at": "2026-12-15T11:00:00Z",
            "btc_gate": {"active": True, "direction": "bullish", "timeframe": "30m",
                         "stage_fa": "شکست SMC نیم‌ساعته"},
            "universe_count": 100,
            "eligible_count": 2,
            "selected_top_20": [{
                "rank": 1, "symbol": "PF_TESTUSD", "direction": "bullish",
                "phase": "early_trend", "score": 84.5,
                "daily": {}, "hourly": {}, "evidence": [],
            }],
        }
        report = build_telegram_report(ranked, {}, {
            "market": {}, "btc": {"daily_trend": {"direction": "bullish"},
                "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                    "status": "ok", "direction": "bullish", "stage": "early",
                }}}}, "assets": {}
        })
        self.assertNotIn("هشدار امتیاز بسیار بالا", report)
        self.assertIn("PF_TESTUSD", report)
        self.assertEqual(report.count("امتیاز: 84.5"), 1)
        self.assertEqual(report.count("84.5"), 1)
        self.assertNotIn("گزارش تکراری جداگانه ارسال نمی‌شود", report)

    def test_btc_and_xaut_share_direction_first_full_technical_market_rows(self):
        ratings = {tf: value for tf, value in zip(
            ("5m", "15m", "30m", "1h", "4h", "1d"),
            ("BULLISH", "BEARISH", "NEUTRAL", "BULLISH", "BULLISH", "BEARISH"),
        )}
        btc = {
            "symbol": "PF_XBTUSD", "last_price": 90000,
            "daily_trend": {"direction": "bullish", "trend_stage": "persistent", "return_24h_pct": 2.5},
            "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                "status": "ok", "direction": "bullish", "stage": "middle",
            }}},
            "timeframes": {"1h": {"trend_score": 75, "momentum_pct": {"1bar": 0.8}}},
            "technical_rating": {"ratings": ratings},
        }
        xaut = {
            "symbol": "PF_XAUTUSD", "last_price": 2600,
            "daily_trend": {"direction": "bearish", "trend_stage": "developing", "return_24h_pct": -1.2},
            "timeframes": {"1h": {"trend_score": -55, "momentum_pct": {"1bar": -0.3}}},
            "technical_rating": {"ratings": {tf: "BEARISH" for tf in ratings}},
        }
        btc_line = format_market_asset_summary("PF_XBTUSD", btc)
        xaut_line = format_market_asset_summary("PF_XAUTUSD", xaut)
        self.assertIn("🟢 PF_XBTUSD | خستگی ۱H: نامشخص | رشد روزانه: +2.50% | رشد ساعتی: +0.80%", btc_line)
        self.assertIn("🔴 PF_XAUTUSD | خستگی ۱H: نامشخص | رشد روزانه: -1.20% | رشد ساعتی: -0.30%", xaut_line)
        self.assertIn("مرحله: میانه روند سالم", btc_line)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]: 🟢🔴🟡🟢🟢🔴", btc_line)
        self.assertNotIn("5m=صعودی", btc_line)
        self.assertIn("روند یک‌ساعته: صعودی | مرحله: میانه روند سالم", btc_line)
        header = build_market_context_header({"btc": btc, "assets": {"PF_XAUTUSD": xaut}, "market": {}}, None)
        joined = "\n".join(header)
        self.assertIn("🟢 PF_XBTUSD", joined)
        self.assertIn("🔴 PF_XAUTUSD", joined)

    def test_one_hour_signal_cooldown_is_reported_as_issuance_only(self):
        report = build_entry_report({
            "candidate_count": 1,
            "setup_ready_count": 0,
            "waiting_confirmation_count": 1,
            "planned_level_count": 1,
            "structural_target_count": 1,
            "fully_planned_count": 1,
            "plans": [{
                "symbol": "PF_TESTUSD", "direction": "bullish", "side": "long",
                "status": "waiting_confirmation",
                "signal_gate_status": "one_hour_duplicate_signal_cooldown",
                "planned_entry": 100.0, "entry_zone": {"low": 99.0, "high": 101.0},
                "stop_loss": 98.0, "targets": {"tp1": 103.0},
                "reason": "recent signal cooldown",
                "condition_status": {"live_market_entry_validated": True},
            }],
        }, market_context={"btc": {"daily_trend": {"direction": "bullish"}}})
        self.assertIn("سیگنال مشابه همین ارز و جهت در یک ساعت اخیر صادر شده", report)
        self.assertIn("نامزد و برنامه ورود حفظ شده", report)
        self.assertIn("برنامه کامل: 1/1", report)

    def test_market_transition_includes_numeric_breadth_and_btc_hourly_context(self):
        context = {
            "generated_at": "2026-12-15T11:00:00Z",
            "market": {
                "market_state": "strong_bullish",
                "perpetual_universe_count": 100,
                "bullish_count": 65, "bullish_pct": 65.0,
                "bearish_count": 20, "bearish_pct": 20.0,
                "neutral_count": 15,
            },
            "btc": {"daily_trend": {
                "status": "ok", "direction": "bearish", "trend_stage": "late_or_extended",
            }, "regime_analysis": {"status": "ok", "timeframes": {
                "1h": {"status": "ok", "direction": "bullish", "stage": "middle",
                       "stage_fa": "میانه روند", "trend_score": 72,
                       "trend_strength_fa": "زیاد", "confidence": 72},
                "4h": {"status": "ok", "direction": "bullish", "stage": "middle",
                       "stage_fa": "میانه روند", "trend_score": 68,
                       "trend_strength_fa": "زیاد"},
            }}},
            "assets": {},
        }
        report = build_market_state_change_report("range", context, {})
        self.assertIn("شاخص خالص پهنای بازار", report)
        self.assertIn("+45.0", report)
        self.assertIn("65.0%", report)
        self.assertIn("روند یک‌ساعته BTC: صعودی | مرحله: میانهٔ روند", report)
        self.assertNotIn("تأیید 4H BTC", report)
        self.assertNotIn("قدرت: زیاد", report)
        self.assertNotIn("ADX", report)
        self.assertNotIn("RSI", report)


    def test_report_header_orders_permission_then_btc_daily_4h_1h(self):
        from main import format_btc_regime_report_lines, format_final_direction_permission_lines

        btc = {
            "daily_trend": {"direction": "bearish", "trend_stage": "persistent"},
            "regime": {"1h": {"direction": "bullish", "stage": "early"},
                       "4h": {"direction": "bearish", "stage": "middle"}},
        }
        gate = {"active": True, "direction": "bullish", "timeframe": "1h",
                "stage": "early", "stage_fa": "ابتدای روند"}
        permission = format_final_direction_permission_lines(gate)[0]
        trends = format_btc_regime_report_lines(btc)
        self.assertIn("جهت مجاز نهایی برای کل فهرست: صعودی", permission)
        self.assertIn("مجوز یک‌ساعته BTC: فعال", permission)
        self.assertEqual(len(trends), 3)
        self.assertIn("روند روزانه BTC: نزولی | مرحله: میانهٔ روند", trends[0])
        self.assertIn("روند چهارساعته BTC: نزولی | مرحله: میانهٔ روند", trends[1])
        self.assertIn("روند یک‌ساعته BTC: صعودی | مرحله: ابتدای روند", trends[2])

    def test_four_hour_permission_stage_is_reported_from_four_hour_gate_snapshot(self):
        from main import format_btc_regime_report_lines, format_final_direction_permission_lines

        btc = {
            "daily_trend": {"direction": "bearish", "trend_stage": "persistent"},
            "four_hour_trend": {"direction": "neutral", "trend_stage": "transition",
                                "trend_stage_fa": "رنج"},
            "regime": {"1h": {"direction": "bullish", "stage": "early"},
                       "4h": {"direction": "bearish", "stage": "middle"}},
        }
        gate = {"active": False, "direction": None, "timeframe": "4h",
                "stage": "transition", "stage_fa": "گذار / روند نامطمئن"}
        permission = format_final_direction_permission_lines(gate)[0]
        trends = format_btc_regime_report_lines(btc)
        self.assertIn("جهت مجاز نهایی برای کل فهرست: بدون جهت مجاز", permission)
        self.assertIn("مجوز چهارساعته BTC: بسته", permission)
        self.assertIn("روند چهارساعته BTC: خنثی | مرحله: رنج", trends[1])
        self.assertIn("روند یک‌ساعته BTC: صعودی | مرحله: ابتدای روند", trends[2])


if __name__ == "__main__":
    unittest.main()

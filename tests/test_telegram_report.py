import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from main import (build_engine1_report, build_entry_report, build_telegram_report,
                  build_market_state_change_report, format_six_alignment_line,
                  format_asset_summary)


class TelegramReportTests(unittest.TestCase):
    def test_log_regression_position_and_slope_are_shown_in_asset_and_signal_reports(self):
        log_regression = {
            "status": "ok", "candle_position": "above", "direction": "bullish",
            "current_midline": 100.0, "last_closed_candle_close": 101.0,
        }
        candidate = {
            "symbol": "PF_LOGUSD", "direction": "bullish",
            "asset_1h_log_regression_midline": log_regression,
            "hourly": {}, "daily": {},
        }
        asset_row = format_asset_summary(candidate)
        self.assertIn("کندل ۱H نسبت به محور وسط Log Reg: بالای محور وسط", asset_row)
        self.assertIn("شیب خط میانی Log Reg: مثبت و رو به بالا", asset_row)

        signal_report = build_entry_report({
            "plans": [{
                "symbol": "PF_LOGUSD", "direction": "bullish",
                "asset_1h_log_regression_midline": log_regression,
                "hourly": {}, "daily": {},
                "status": "waiting_confirmation",
                "signal_gate_status": "waiting_for_5m_alignment",
            }],
            "candidate_count": 1, "setup_ready_count": 0,
        }, compact=True)
        self.assertIn("کندل ۱H نسبت به محور وسط Log Reg: بالای محور وسط", signal_report)
        self.assertIn("شیب خط میانی Log Reg: مثبت و رو به بالا", signal_report)

        bearish_row = format_asset_summary({
            **candidate,
            "asset_1h_log_regression_midline": {
                **log_regression, "candle_position": "below", "direction": "bearish",
            },
        })
        self.assertIn("کندل ۱H نسبت به محور وسط Log Reg: زیر محور وسط", bearish_row)
        self.assertIn("شیب خط میانی Log Reg: منفی و رو به پایین", bearish_row)


    def test_report_contains_selected_candidate_and_selection_evidence(self):
        ranked = {
            "universe_count": 120, "eligible_count": 14,
            "btc_gate": {"active": True, "direction": "bullish", "timeframe": "30m",
                         "stage": "smc_breakout", "stage_fa": "شکست SMC نیم‌ساعته"},
            "selected_top_20": [{
                "rank": 1, "symbol": "PF_TESTUSD", "direction": "bullish",
                "phase": "leader_wave2_early", "score": 91.2,
                "daily_leader": True, "daily_mover_top10_aligned": True, "six_hour_mover_top10_aligned": True,
                "daily": {"adx14": 31.0, "efficiency_ratio_7d": 0.62,
                          "efficiency_ratio_14d": 0.55,
                          "directional_consistency_7d": 0.86,
                          "return_7d_pct": 12.4, "atr_pct": 2.1},
                "hourly": {"direction": "bullish", "four_hour_direction": "bullish"},
                "evidence": [
                    "multi_day_adx_er_persistence_confirmed",
                    "daily_leader_recovered_from_exhaustion_and_new_wave_is_early",
                    "1h_trend_is_developing_in_daily_direction",
                ],
            }],
        }
        six_tf = {"PF_TESTUSD": {
            tf: {"status": "ok", "all_rating": "BULLISH"}
            for tf in ("5m", "15m", "30m", "1h", "4h", "1d")
        }}
        report = build_telegram_report(
            ranked, six_tf, market_context={"btc": {"daily_trend": {"direction": "bullish"},
                "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                    "status": "ok", "direction": "bullish", "stage": "early",
                }}}}}
        )
        self.assertIn("🟢 PF_TESTUSD", report)
        self.assertNotIn("🟡🟣 PF_TESTUSD", report)
        self.assertIn("مجوز نیم‌ساعته BTC: فعال", report)
        self.assertLess(report.index("جهت غالب بازار:"), report.index("PF_TESTUSD"))
        self.assertNotIn("شروع موج دوم", report)
        self.assertIn("⚪⚪⚪⚪⚪⚪", report)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]: 🟢🟢🟢🟢🟢🟢", report)
        self.assertNotIn("5m=صعودی", report)
        self.assertNotIn("ER7", report)
        self.assertNotIn("ADX", report)
        self.assertNotIn("RSI:", report)
        self.assertNotIn("دلایل:", report)

    def test_full_cycle_report_includes_market_btc_and_signal_direction(self):
        timeframes = ("5m", "15m", "30m", "1h", "4h", "1d")
        six_tf = {
            symbol: {
                tf: {"status": "ok", "all_rating": "BULLISH"}
                for tf in timeframes
            }
            for symbol in ("PF_XBTUSD", "PF_XAUTUSD", "PF_BUYUSD", "PF_SELLUSD")
        }
        ranked = {
            "generated_at": "2026-12-15T12:00:00Z",
            "btc_gate": {"active": True, "direction": "bullish", "timeframe": "30m",
                         "stage_fa": "شکست SMC نیم‌ساعته"},
            "universe_count": 120, "eligible_count": 2,
            "selected_top_20": [
                {"rank": 1, "symbol": "PF_BUYUSD", "direction": "bullish",
                 "phase": "early_trend", "score": 88.0, "daily": {}, "hourly": {},
                 "evidence": []},
                {"rank": 2, "symbol": "PF_SELLUSD", "direction": "bearish",
                 "phase": "early_trend", "score": 82.0, "daily": {}, "hourly": {},
                 "evidence": []},
            ],
        }
        context = {
            "market": {"market_state": "strong_bullish",
                       "market_phase": "strong_bullish_trend",
                       "bullish_count": 70, "bullish_pct": 58.3,
                       "bearish_count": 30, "bearish_pct": 25.0,
                       "neutral_count": 20},
            "btc": {"timeframes": {
                "1h": {"direction": "صعودی", "trend_score": 72, "trend_stage": "ابتدا"},
                "4h": {"direction": "صعودی", "trend_score": 68},
            }, "daily_trend": {"direction": "صعودی", "trend_stage": "ابتدا"},
                "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                    "status": "ok", "direction": "bullish", "stage": "early",
                }}}},
            "assets": {"PF_XAUTUSD": {"last_price": 2500, "timeframes": {
                "1h": {"direction": "صعودی"}, "4h": {"direction": "صعودی"}}}},
        }
        report = build_telegram_report(ranked, six_tf, context)
        self.assertIn("جهت غالب بازار: صعودی قدرتمند", report)
        self.assertIn("پهنای بازار: صعودی 70", report)
        self.assertIn("بیت‌کوین (BTC)", report)
        self.assertIn("طلا (XAUT)", report)
        self.assertIn("🟢 PF_BUYUSD | امتیاز: 88.0 | خستگی ۱H: نامشخص | رشد روزانه: ناموجود | رشد ساعتی: ناموجود", report)
        self.assertNotIn("PF_SELLUSD", report)
        self.assertIn("🟢🟢🟢🟢🟢🟢", report)
        self.assertIn("Technical Rating ALL", report)

    def test_btc_report_shows_lifecycle_stage_and_latest_15m_smc_box_color(self):
        context = {"market": {}, "btc": {
            "daily_trend": {"status": "ok", "direction": "bearish",
                            "trend_stage": "persistent"},
            "timeframes": {"1h": {"direction": "bearish", "trend_score": -72,
                                  "trend_lifecycle_stage_fa": "وسط روند"},
                           "4h": {"direction": "bearish", "trend_score": -60}},
            "regime_analysis": {"timeframes": {"1h": {
                "status": "ok", "direction": "bearish", "stage": "middle",
            }}},
            "smc_15m_latest_box": {"status": "ok", "color_fa": "قرمز (نزولی)"}}}
        report = build_entry_report({"candidate_count": 0, "setup_ready_count": 0,
            "waiting_confirmation_count": 0, "plans": []}, market_context=context)
        self.assertIn("نزولی", report)
        self.assertIn("روند یک‌ساعته BTC: نزولی | مرحله: میانهٔ روند", report)
        self.assertNotIn("شکست SMC", report)
        self.assertNotIn("RSI:", report)
        self.assertNotIn("MACD", report)

    def test_all_btc_reports_show_1h_direction_and_4h_confirmation(self):
        btc = {
            "daily_trend": {"status": "ok", "direction": "bearish",
                            "trend_stage": "persistent"},
            "regime_analysis": {"mode": "observe_only", "timeframes": {
                "1h": {"status": "ok", "direction": "bearish", "direction_fa": "نزولی",
                       "stage": "middle", "stage_fa": "وسط روند",
                       "trend_strength_fa": "زیاد", "confidence": 91.4,
                       "confidence_label_fa": "بسیار بالا",
                       "evidence_fa": ["ساختار سقف/کف هم‌جهت", "تأیید Supertrend"]},
                "4h": {"status": "ok", "direction": "bullish", "direction_fa": "صعودی",
                       "stage": "middle", "stage_fa": "وسط روند",
                       "trend_strength_fa": "متوسط", "confidence": 74.2,
                       "confidence_label_fa": "بالا"},
            }},
            "smc_15m_latest_box": {"status": "ok", "color_fa": "سبز (صعودی)"},
            "timeframes": {"1h": {"direction": "bullish", "trend_score": 70},
                           "4h": {"direction": "bullish", "trend_score": 60}},
        }
        context = {"market": {}, "btc": btc, "assets": {}, "leaders": []}
        ranked = {"universe_count": 0, "eligible_count": 0,
                  "btc_gate": {"active": True, "direction": "bearish", "timeframe": "30m"},
                  "selected_top_20": []}
        reports = [
            build_engine1_report(context),
            build_telegram_report(ranked, market_context=context),
            build_entry_report({"candidate_count": 0, "setup_ready_count": 0,
                                "waiting_confirmation_count": 0, "plans": []},
                               market_context=context),
            build_market_state_change_report("range", context, {}),
        ]
        for report in reports:
            self.assertIn("روند یک‌ساعته BTC: نزولی | مرحله: میانهٔ روند", report)
            self.assertNotIn("روند 1H BTC", report)
            self.assertNotIn("تأیید 4H BTC", report)
            self.assertNotIn("اطمینان:", report)
            self.assertNotIn("شکست SMC", report)
            self.assertNotIn("RSI:", report)
            self.assertNotIn("MACD", report)

    def test_asset_technical_rating_dots_always_show_buy_green_and_sell_red(self):
        item = {"symbol": "PF_TESTUSD", "direction": "bearish", "technical_rating": {
            "5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
            "1h": "BEARISH", "4h": "BULLISH", "1d": "BEARISH",
        }}
        expected = "🟢🔴🟡🔴🟢🔴"
        self.assertEqual(format_six_alignment_line(item), expected)
        item["direction"] = "bullish"
        self.assertEqual(format_six_alignment_line(item), expected)

    def test_neutral_is_yellow_and_missing_data_is_white(self):
        item = {"direction": "bullish", "technical_rating": {
            "5m": "NEUTRAL", "15m": "NEUTRAL", "30m": "BULLISH",
            "1h": "UNAVAILABLE", "4h": "BEARISH", "1d": "BULLISH",
        }}
        line = format_six_alignment_line(item)
        self.assertEqual(line, "🟡🟡🟢⚪🔴🟢")
        self.assertEqual(len(line), 6)


    def test_engine2_discovery_and_signal_reports_show_dots_not_indicator_breakdown(self):
        six_tf = {"PF_TESTUSD": {
            tf: {"status": "ok", "direction": "صعودی", "macd_direction": "صعودی",
                 "macd_line": 1.2, "signal_line": 1.0, "rsi14": 61}
            for tf in ("5m", "15m", "30m", "1h", "4h", "1d")
        }}
        ranked = {"universe_count": 1, "eligible_count": 1,
                  "btc_gate": {"active": True, "direction": "bullish", "timeframe": "30m"},
                  "selected_top_20": [{
            "rank": 1, "symbol": "PF_TESTUSD", "direction": "bullish",
            "phase": "early_trend", "score": 80, "daily": {}, "hourly": {}, "evidence": []
        }]}
        engine2 = build_telegram_report(ranked, six_tf, {"btc": {"daily_trend": {"direction": "bullish"},
                    "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                        "status": "ok", "direction": "bullish", "stage": "early",
                    }}}}})
        self.assertIn("⚪⚪⚪⚪⚪⚪", engine2)
        self.assertIn("Technical Rating ALL", engine2)
        self.assertIn("PF_TESTUSD", engine2)
        self.assertIn("PF_TESTUSD | امتیاز: 80.0", engine2)
        self.assertLess(engine2.index("جهت غالب بازار:"), engine2.index("PF_TESTUSD"))
        self.assertNotIn("MACD", engine2)
        self.assertNotIn("RSI:", engine2)
        entry = build_entry_report({"candidate_count": 2, "setup_ready_count": 1,
            "waiting_confirmation_count": 1, "plans": [
                {"symbol": "PF_READYUSD", "side": "long", "direction": "bullish", "status": "setup_ready",
                 "reason": "confirmed"},
                {"symbol": "PF_WAITUSD", "side": "long", "direction": "bullish", "status": "waiting_confirmation",
                 "reason": "waiting"},
            ]}, six_tf, {"btc": {"daily_trend": {"direction": "bullish"}}})
        self.assertIn("PF_READYUSD", entry)
        self.assertIn("PF_WAITUSD", entry)
        self.assertIn("📋 برنامه معاملاتی اولیه و وضعیت تأیید هر ارز", entry)
        self.assertLess(entry.index("PF_READYUSD"), entry.index("PF_WAITUSD"))
        self.assertIn("وضعیت: سیگنال نهایی صادر شده", entry)
        self.assertIn("وضعیت: در انتظار مرحله بعدی تأیید", entry)
        self.assertIn("تریگر ۱۵M", entry)
        self.assertNotIn("RSI:", entry)

    def test_entry_report_shows_ordered_15m_trigger_and_5m_final_confirmation(self):
        report = build_entry_report({
            "candidate_count": 2, "setup_ready_count": 0,
            "waiting_confirmation_count": 2,
            "plans": [
                {"symbol": "PF_FIRSTUSD", "direction": "bullish",
                 "status": "waiting_confirmation",
                 "15m_trigger": {"confirmed": True},
                 "5m_alignment": {"confirmed": False}},
                {"symbol": "PF_SECONDUSD", "direction": "bearish",
                 "status": "waiting_confirmation",
                 "15m_trigger": {"confirmed": False},
                 "5m_alignment": {"confirmed": False}},
            ],
        }, market_context={"btc": {"daily_trend": {"direction": "bullish"}}})
        self.assertIn("PF_FIRSTUSD", report)
        self.assertIn("تریگر ۱۵M: ✓ | تأیید نهایی ۵M: ✗ در انتظار", report)
        self.assertIn("PF_SECONDUSD", report)
        self.assertIn("تریگر ۱۵M: ✗ | تأیید نهایی ۵M: ✗ در انتظار", report)
        self.assertLess(report.index("PF_FIRSTUSD"), report.index("تریگر ۱۵M: ✓"))
        self.assertLess(report.index("تریگر ۱۵M: ✓"), report.index("PF_SECONDUSD"))
        self.assertLess(report.index("🎯 NEXUS FUTURES | موتور دوم"),
                        report.index("وضعیت تریگر ۱۵ دقیقه و تأیید نهایی ۵ دقیقه هر ارز"))
        self.assertLess(report.index("وضعیت تریگر ۱۵ دقیقه و تأیید نهایی ۵ دقیقه هر ارز"),
                        report.index("نامزدهای بررسی‌شده"))
        self.assertLess(report.index("وضعیت تریگر ۱۵ دقیقه و تأیید نهایی ۵ دقیقه هر ارز"),
                        report.index("📋 برنامه معاملاتی اولیه و وضعیت تأیید هر ارز"))

    def test_compact_entry_report_has_asset_row_and_only_filter_states_per_asset(self):
        plan = {
            "symbol": "PF_COMPACTUSD", "direction": "bullish", "score": 4.5,
            "hourly_fatigue_guard": {"score": 25, "status": "healthy"},
            "daily_return_24h_pct": 2.4,
            "hourly": {"return_1h_pct": 0.8},
            "technical_rating": {"5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
                                 "1h": "BULLISH", "4h": "BEARISH", "1d": "BULLISH"},
            "15m_trigger": {"confirmed": True},
            "5m_alignment": {"confirmed": False},
            "1m_macd_alignment": {"confirmed": True},
            "entry": 10.0, "stop_loss": 9.0, "targets": {"tp1": 12.0},
            "level_position": {"state": "inside_box_range", "extension_atr": 1.2},
        }
        report = build_entry_report({"plans": [plan]}, compact=True)
        self.assertIn("PF_COMPACTUSD", report)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]", report)
        self.assertIn("تریگر ۱۵M: ✓ | تأیید نهایی ۵M: ✗ در انتظار", report)
        self.assertNotIn("موقعیت نسبت به سطح ۱H", report)
        self.assertNotIn("نقطه ورود بهینه", report)
        self.assertNotIn("حد ضرر:", report)

    def test_entry_report_shows_one_hour_triggered_confirmation_basket(self):
        report = build_entry_report({"candidate_count": 1, "setup_ready_count": 0,
            "waiting_confirmation_count": 1, "plans": [{
                "symbol": "PF_BASKETUSD", "side": "short", "direction": "bearish",
                "status": "waiting_confirmation", "entry": 10.0, "stop_loss": 10.5,
                "targets": {"tp1": 9.0}, "risk_pct_price": 5.0,
                "signal_gate_status": "waiting_for_5m_alignment",
                "15m_trigger": {"confirmed": True},
                "5m_alignment": {"confirmed": False},
                "1m_macd_alignment": {"confirmed": True},
                "triggered_basket_status": "awaiting_5m_and_1m_alignment",
                "triggered_basket_confirmations": {
                    "5m_aligned": False, "1m_macd_aligned": True,
                    "remaining_seconds": 1800,
                },
                "15m_trigger_started_at": "2026-12-16T08:00:00+00:00",
            }]}, market_context={"btc": {"daily_trend": {"direction": "bearish"}}})
        self.assertNotIn("سبد تأیید پس از تریگر ۱۵M", report)
        self.assertNotIn("زمان باقی‌مانده سبد مستقل یک‌ساعته", report)
        self.assertIn("تریگر ۱۵M: ✓ | تأیید نهایی ۵M: ✗ در انتظار", report)

    def test_entry_report_explains_structural_geometry_wait_state(self):
        report = build_entry_report({"candidate_count": 1, "setup_ready_count": 0,
            "waiting_confirmation_count": 1, "plans": [{
                "symbol": "PF_GEOMETRYUSD", "side": "short", "direction": "bearish",
                "status": "waiting_confirmation",
                "signal_gate_status": "waiting_for_valid_live_risk_geometry",
                "reason": "سه تأیید فنی کامل است؛ حد ضرر یا هدف ساختاری در قیمت زنده معتبر نیست.",
            }]}, market_context={"btc": {"daily_trend": {"direction": "bearish"}}})
        self.assertIn("حد ضرر ۱۵M یا هدف ساختاری ۱H معتبر نیست", report)
        self.assertIn("هدف ساختاری", report)

    def test_engine2_signal_reports_missing_structural_target_as_wait_state(self):
        report = build_entry_report({"candidate_count": 1, "setup_ready_count": 0,
            "waiting_confirmation_count": 1, "plans": [{
                "symbol": "PF_TARGETUSD", "side": "long", "direction": "bullish",
                "status": "waiting_confirmation", "plan_status": "waiting_for_structural_target",
                "entry": 10.0, "stop_loss": 9.5, "entry_zone": {"low": 9.9, "high": 10.1},
                "targets": {}, "risk_pct_price": 5.0,
                "signal_gate_status": "waiting_for_structural_target",
                "signal_gate_reason": "No intact 1H target zone is available.",
            }]}, market_context={"btc": {"daily_trend": {"direction": "bullish"}}})
        self.assertIn("وضعیت: در انتظار مرحله بعدی تأیید", report)
        self.assertIn("هدف ساختاری معتبر هنوز پیدا نشده", report)
        self.assertIn("مقاومت/حمایت ساختاری معتبر در سمت معامله هنوز شناسایی نشده است.", report)

    def test_final_signal_report_shows_current_btc_direction_without_signal_window_timer(self):
        report = build_entry_report({"candidate_count": 1, "setup_ready_count": 1,
            "plans": [{
                "symbol": "PF_FINALUSD", "side": "short", "direction": "bearish",
                "status": "setup_ready", "signal_gate_status": "three_technical_confirmations_and_btc_1h_alignment",
                "btc_direction_current": "bearish",
            }]}, market_context={"btc": {"daily_trend": {"direction": "bearish"}}})
        self.assertTrue(report.startswith("جهت فعلی BTC هنگام صدور سیگنال: نزولی"))
        self.assertNotIn("پنجره", report)
    def test_final_signal_is_not_reported_as_waiting_for_setup(self):
        report = build_entry_report({"candidate_count": 1, "setup_ready_count": 0,
            "waiting_confirmation_count": 0, "plans": [{
                "symbol": "PF_FINALUSD", "side": "long", "direction": "bullish",
                "status": "signal_issued", "entry": 10.0, "stop_loss": 9.0,
                "entry_zone": {"low": 9.9, "high": 10.1}, "targets": {"tp1": 11.0},
                "volume_ratio_5m": 1.4, "volume_confirmation_floor": 0.75,
                "five_minute_volume_confirmed": True,
                "signal_gate_status": "signal_issued",
                "signal_gate_reason": "سیگنال نهایی ثبت شده است.",
            }]}, market_context={"btc": {"daily_trend": {"direction": "bullish"}}})
        self.assertIn("وضعیت: سیگنال نهایی صادر شده", report)
        self.assertIn("تأییدهای مرحله‌ای: تریگر ۱۵M", report)
        self.assertIn("وضعیت تریگر: سیگنال نهایی صادر شده", report)

    def test_entry_report_keeps_all_candidates_in_exact_engine2_order(self):
        entry = build_entry_report({"candidate_count": 3, "setup_ready_count": 1,
            "waiting_confirmation_count": 2, "plans": [
                {"symbol": "PF_WAIT1USD", "side": "long", "direction": "bullish", "status": "waiting_confirmation",
                 "reason": "waiting", "entry": 12.5, "stop_loss": 13.2, "score": 77.0, "rank": 2,
                 "phase": "early_trend", "technical_rating": {"5m": "BULLISH", "15m": "BEARISH",
                     "30m": "NEUTRAL", "1h": "BULLISH", "4h": "BULLISH", "1d": "BEARISH"},
                 "live_price": 12.6, "distance_live_to_entry_pct": 0.8, "live_price_inside_entry_zone": True,
                 "targets": {"tp1": 11.0}, "current_reference_price": 12.7,
                 "entry_zone": {"low": 12.4, "high": 12.6}, "risk_pct_price": 5.6,
                 "five_minute_trend_confirmed": False, "five_minute_volume_confirmed": True,
                 "volume_ratio_5m": 1.25, "volume_confirmation_floor": 0.75,
                 "signal_gate_status": "waiting_for_live_entry_zone",
                 "signal_gate_reason": "قیمت هنوز وارد محدوده نشده است.",
                 "trigger": "pullback_reclaim"},
                {"symbol": "PF_READYUSD", "side": "long", "direction": "bullish", "status": "setup_ready",
                 "reason": "confirmed"},
                {"symbol": "PF_WAIT2USD", "side": "long", "direction": "bullish", "status": "insufficient_data",
                 "reason": "not enough closed candles"},
            ]}, market_context={"btc": {"daily_trend": {"direction": "bullish"}}})
        self.assertLess(entry.index("PF_WAIT1USD"), entry.index("PF_READYUSD"))
        self.assertLess(entry.index("PF_READYUSD"), entry.index("PF_WAIT2USD"))
        self.assertIn("12.5", entry)
        self.assertIn("13.2", entry)
        self.assertIn("TP1: 11", entry)
        self.assertNotIn("pullback_reclaim", entry)
        self.assertIn("دادهٔ کافی برای محاسبهٔ معتبر سطوح ورود موجود نیست.", entry)
        fetch_failed = build_entry_report({"candidate_count": 1, "setup_ready_count": 0,
            "waiting_confirmation_count": 0, "plans": [{
                "symbol": "PF_FETCHUSD", "direction": "bullish", "side": "long",
                "status": "data_fetch_failed",
                "reason": "Kraken candle data could not be fetched; no trade plan generated.",
            }]}, market_context={"btc": {"daily_trend": {"direction": "bullish"}}})
        self.assertIn("وضعیت: خطای دریافت داده از Kraken", fetch_failed)
        self.assertIn("داده کندل از Kraken دریافت نشد", fetch_failed)
        self.assertIn("ورود بهینه اولیه", entry)
        self.assertIn("🟢 PF_WAIT1USD | امتیاز: 77.0 | خستگی ۱H: نامشخص | رشد روزانه: ناموجود | رشد ساعتی: ناموجود", entry)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]: 🟢🔴🟡🟢🟢🔴", entry)
        self.assertNotIn("5m=صعودی", entry)
        self.assertIn("قیمت زنده فعلی: 12.6", entry)
        self.assertIn("تأییدهای مرحله‌ای: تریگر ۱۵M", entry)
        self.assertIn("قیمت هنوز وارد محدوده نشده است", entry)

    def test_main_report_warns_if_previous_top_ten_was_older_than_30_minutes(self):
        now = datetime.now(timezone.utc)
        old_list = (now - timedelta(minutes=45)).isoformat()
        report = build_telegram_report(
            {"generated_at": now.isoformat(), "universe_count": 100,
             "eligible_count": 0, "selected_top_20": []},
            previous_scan_at=old_list,
        )
        self.assertIn("فهرست قبلی 45 دقیقه عمر داشت", report)
        self.assertIn("از حد ۳۰ دقیقه عبور کرده بود", report)
        self.assertIn("از نو اسکن و جایگزین شد", report)

    def test_market_state_change_report_contains_old_new_state_btc_and_gold(self):
        context = {
            "generated_at": "2026-12-15T10:00:00+00:00",
            "btc": {"timeframes": {
                "1h": {"direction": "نزولی", "trend_score": -75},
                "4h": {"direction": "نزولی", "trend_score": -70},
            }},
            "assets": {"PF_XAUTUSD": {"last_price": 2500, "timeframes": {
                "1h": {"direction": "صعودی", "trend_score": 40},
                "4h": {"direction": "صعودی", "trend_score": 55},
            }}},
        }
        six_tf = {
            "PF_XBTUSD": {tf: {"status": "ok", "direction": "نزولی"}
                          for tf in ("5m", "15m", "30m", "1h", "4h", "1d")},
            "PF_XAUTUSD": {tf: {"status": "ok", "direction": "صعودی"}
                           for tf in ("5m", "15m", "30m", "1h", "4h", "1d")},
        }
        report = build_market_state_change_report("strong_bullish", context, six_tf)
        self.assertIn("وضعیت قبلی: صعودی قدرتمند", report)
        self.assertIn("وضعیت جدید: رنج / بدون جهت غالب", report)
        self.assertIn("بیت‌کوین (BTC)", report)
        self.assertIn("طلا (XAUT)", report)
        self.assertNotIn("2500", report)
        self.assertGreaterEqual(len(report.splitlines()), 10)

    def test_engine1_report_shows_market_assets_six_source_ratings(self):
        six_tf = {"PF_XBTUSD": {tf: {"status": "ok", "all_rating": "BULLISH"} for tf in ("5m", "15m", "30m", "1h", "4h", "1d")},
                  "PF_XAUTUSD": {tf: {"status": "ok", "all_rating": "BEARISH"} for tf in ("5m", "15m", "30m", "1h", "4h", "1d")}}
        context = {
            "market": {}, "leaders": [],
            "btc": {"daily_trend": {"direction": "bullish", "trend_stage": "developing", "return_24h_pct": 1.5},
                    "timeframes": {"1h": {"trend_score": 70, "momentum_pct": {"1bar": 0.4}}},
                    "regime_analysis": {"timeframes": {"1h": {
                        "status": "ok", "direction": "bullish", "stage": "early",
                    }}}},
            "assets": {"PF_XAUTUSD": {
                "daily_trend": {"direction": "bearish", "trend_stage": "persistent", "return_24h_pct": -0.8},
                "timeframes": {"1h": {"trend_score": -65, "momentum_pct": {"1bar": -0.2}}},
            }},
        }
        report = build_engine1_report(context, six_tf)
        self.assertIn("🟢 PF_XBTUSD | خستگی ۱H: نامشخص | رشد روزانه: +1.50% | رشد ساعتی: +0.40%", report)
        self.assertIn("🔴 PF_XAUTUSD | خستگی ۱H: نامشخص | رشد روزانه: -0.80% | رشد ساعتی: -0.20%", report)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]:", report)
        self.assertIn("🟢🟢🟢🟢🟢🟢", report)
        self.assertNotIn("5m=صعودی", report)
        self.assertNotIn("RSI:", report)
        self.assertNotIn("MACD", report)
        self.assertIn("روند یک‌ساعته: صعودی | مرحله: ابتدای روند", report)
        self.assertIn("روند یک‌ساعته BTC: صعودی", report)

    def test_empty_selection_is_reported_without_filling_with_bad_assets(self):
        report = build_telegram_report({"universe_count": 80, "eligible_count": 0,
                                        "selected_top_20": []})
        self.assertIn("ارزی واجد شرایط انتخاب نشد", report)


if __name__ == "__main__":
    unittest.main()
